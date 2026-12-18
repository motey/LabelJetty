"""Printer status and device actions for the web process.

Both run blocking USB I/O, so web handlers call them from sync (threadpool)
routes. Both take the cross-process device lock so they never open the printer
while the worker prints (see :mod:`labeljetty.core.device_lock`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from labeljetty.config import Config
from labeljetty.core.db import load_printer_status, save_printer_status
from labeljetty.core.device_lock import job_in_progress, printer_device_lock
from labeljetty.core.logging import get_logger
from labeljetty.printer.actions import LanguageCheckResult, check_printer_language
from labeljetty.printer.status import PrinterStatus

log = get_logger()

# How long the language check waits for a running job before giving up.
LANGUAGE_CHECK_LOCK_WAIT_S = 5.0
# How long a status probe waits for another probe (a second browser tab, the
# API, the language check) to release the device. A ZPL status read takes up
# to ~1.5 s when the printer sends only part of its ~HS reply.
PROBE_LOCK_WAIT_S = 3.0

# Last USB facts per selector, shown while a job holds the device. Reading them
# fetches string descriptors from the printer, so it happens under the lock.
_last_info: dict = {}


class PrinterProbe(BaseModel):
    """What the status card and ``/api/printer/status`` show."""

    reachable: bool
    supported: bool = False
    status: Optional[PrinterStatus] = None
    #: True while the worker holds the device: ``status`` is then the cached
    #: reading from ``cached_at``, the device itself was not touched.
    busy: bool = False
    cached_at: Optional[datetime] = None
    language: str
    error: Optional[str] = None
    #: USB facts (``connection.info()``) if asked for; while busy the last
    #: ones read, if any.
    info: Optional[dict] = None


def probe_printer_status(config: Config, connection=None, with_info: bool = False) -> PrinterProbe:
    """Read the live status, or the cached one while a job is printing.

    ``connection`` may be a connection already resolved by the caller; it is
    opened here and always released again. ``with_info`` also reads the USB
    facts for the status card - under the lock, like every other device access.
    """
    language = config.PRINTER_LANGUAGE
    con = connection
    if job_in_progress():
        return _cached_probe(config, con)

    with printer_device_lock(timeout_s=PROBE_LOCK_WAIT_S) as acquired:
        if not acquired:
            # Held longer than any probe takes: a job that started meanwhile,
            # or something stuck on the device. Either way: don't touch it.
            return _cached_probe(config, con)

        info = None
        try:
            if con is None:
                con = config.get_printer_connection()
            if with_info:
                # Descriptors need no claim, so they show even if the status
                # query below fails.
                info = con.info()
                _last_info[config.PRINTER_USB] = info
            # Fail fast (max_retries=1): report the device as unreachable
            # rather than looping.
            con.connect(max_retries=1)
            printer = config.create_printer(con)
            status = printer.get_status()
        except Exception as e:
            return PrinterProbe(reachable=False, error=str(e), language=language, info=info)
        finally:
            if con is not None:
                con.disconnect()

    try:
        save_printer_status(status, language)
    except Exception as e:  # a busy database must not hide a good reading
        log.warning(f"Could not cache the printer status: {e}")
    return PrinterProbe(
        reachable=True,
        supported=status is not None,
        status=status,
        language=language,
        info=info,
    )


def _cached_probe(config: Config, connection) -> PrinterProbe:
    """The status the worker cached, without touching the device."""
    status = None
    cached = None
    try:
        cached = load_printer_status()
        if cached is not None and cached.status is not None:
            status = PrinterStatus(**cached.status)
    except Exception as e:
        log.warning(f"Could not load the cached printer status: {e}")
    return PrinterProbe(
        reachable=True,
        busy=job_in_progress(),
        supported=status is not None,
        status=status,
        cached_at=cached.updated_at if cached else None,
        language=config.PRINTER_LANGUAGE,
        info=_last_info.get(config.PRINTER_USB),
    )


class PrinterBusyError(RuntimeError):
    """The worker holds the printer; try again when the job is done."""


def run_language_check(config: Config) -> LanguageCheckResult:
    """Explicit user action: send ZPL ``~HI`` and compare with the setting.

    Waits briefly for a running job, then raises :class:`PrinterBusyError`.
    Never changes the setting or the printer.
    """
    with printer_device_lock(timeout_s=LANGUAGE_CHECK_LOCK_WAIT_S) as acquired:
        if not acquired:
            raise PrinterBusyError(
                "The printer is busy with a print job. Try again when it is done."
            )
        con = config.get_printer_connection()
        try:
            con.connect(max_retries=1)
            return check_printer_language(con, config.PRINTER_LANGUAGE)
        finally:
            con.disconnect()
