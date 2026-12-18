"""Cross-process lock around every use of the USB printer.

The print worker (its own process) and the web process (status polling every
8 s, the language check) both open the same USB device. Without coordination a
status probe that claims the device while a job prints makes the job's writes
fail with EBUSY, or the probe fails. Every opener therefore takes this lock:

- the worker waits for it (a probe holds it for a second or two at most),
- the web status probe waits for it only briefly and, while a print job runs,
  shows the last status the worker cached instead of touching the device.

Contention on the device lock alone does not say *who* holds it: it may be a
second browser tab probing at the same moment. The worker therefore also holds
a separate job marker (:func:`print_job_marker`) for the whole job, and only
that marker makes the status card say "printing" (:func:`job_in_progress`).

It is an ``fcntl.flock`` on a file next to the SQLite database, so it works
between processes and threads, and the kernel releases it if a process dies.
On platforms without ``fcntl`` (Windows) it degrades to no locking.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Linux
    fcntl = None

from labeljetty.config import get_config
from labeljetty.core.logging import get_logger

log = get_logger()

LOCK_FILE_SUFFIX = ".printer.lock"
JOB_MARKER_SUFFIX = ".printjob.lock"
_POLL_INTERVAL_S = 0.05


def lock_path() -> Path:
    """The device lock file: ``<SQLITE_PATH>.printer.lock``."""
    return Path(f"{get_config().SQLITE_PATH}{LOCK_FILE_SUFFIX}")


def job_marker_path() -> Path:
    """The job marker file: ``<SQLITE_PATH>.printjob.lock``."""
    return Path(f"{get_config().SQLITE_PATH}{JOB_MARKER_SUFFIX}")


@contextmanager
def _flock(path: Path, timeout_s: Optional[float]) -> Iterator[bool]:
    if fcntl is None:
        yield True
        return
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as e:
        # Unwritable data directory: better unlocked than not printing at all.
        log.warning(f"Printer lock unavailable ({e}); continuing without it")
        yield True
        return

    acquired = False
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                time.sleep(_POLL_INTERVAL_S)
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def printer_device_lock(timeout_s: Optional[float] = None) -> Iterator[bool]:
    """Hold the printer lock for the ``with`` block.

    ``timeout_s=None`` waits as long as needed, ``0`` tries once. Yields True
    if the lock is held, False if it could not be taken in time (the device is
    busy); the caller must then not open the device.
    """
    with _flock(lock_path(), timeout_s) as acquired:
        yield acquired


@contextmanager
def print_job_marker() -> Iterator[None]:
    """Mark "a print job is running" for the ``with`` block (worker only).

    Only one worker runs at a time, so this never waits in practice.
    """
    with _flock(job_marker_path(), None):
        yield


def job_in_progress() -> bool:
    """True while the worker is inside :func:`print_job_marker`."""
    if fcntl is None:
        return False
    with _flock(job_marker_path(), 0) as acquired:
        return not acquired
