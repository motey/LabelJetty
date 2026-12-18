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
from labeljetty.core.device_lock import printer_device_lock
from labeljetty.core.logging import get_logger
from labeljetty.printer.actions import LanguageCheckResult, check_printer_language
from labeljetty.printer.status import PrinterStatus

log = get_logger()

# How long the language check waits for a running job before giving up.
LANGUAGE_CHECK_LOCK_WAIT_S = 5.0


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


def probe_printer_status(config: Config, connection=None) -> PrinterProbe:
    """Read the live status, or the cached one while a job is printing.

    ``connection`` may be a connection already resolved by the caller (the UI
    reads USB descriptors from it first); it is opened here and always
    released again.
    """
    language = config.PRINTER_LANGUAGE
    with printer_device_lock(timeout_s=0) as acquired:
        if not acquired:
            cached = load_printer_status()
            status = None
            if cached is not None and cached.status is not None:
                status = PrinterStatus(**cached.status)
            return PrinterProbe(
                reachable=True,
                busy=True,
                supported=status is not None,
                status=status,
                cached_at=cached.updated_at if cached else None,
                language=language,
            )

        con = connection
        try:
            if con is None:
                con = config.get_printer_connection()
            # Fail fast (max_retries=1): report the device as unreachable
            # rather than looping.
            con.connect(max_retries=1)
            printer = config.create_printer(con)
            status = printer.get_status()
            save_printer_status(status, language)
            return PrinterProbe(
                reachable=True,
                supported=status is not None,
                status=status,
                language=language,
            )
        except Exception as e:
            return PrinterProbe(reachable=False, error=str(e), language=language)
        finally:
            if con is not None:
                con.disconnect()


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
