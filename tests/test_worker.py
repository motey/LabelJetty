"""Print service worker: job dispatch, queue ordering, status, cleanup.

The print *path* is exercised against a fake connection — no subprocess is
spawned and no USB device is touched.
"""

import os
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import psutil
import pytest

from labeljetty.core import db
from labeljetty.core.db import PrintJob, WorkerStatus, get_session
from labeljetty.service import worker as worker_mod
from labeljetty.service.worker import PrintService, PrintServiceManager


# --------------------------------------------------------------------------- #
#  _dispatch routing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "job,method",
    [
        (PrintJob(job_type="text", params={"text": "hi"}), "print_text"),
        (PrintJob(job_type="markdown", params={"text": "# hi"}), "print_markdown"),
        (PrintJob(job_type="qrcode", params={"data": "x"}), "print_qrcode"),
        (
            PrintJob(job_type="qrcode", params={"data": "x", "text": "cap"}),
            "print_qrcode_with_text",
        ),
        (PrintJob(job_type="barcode", params={"data": "1"}), "print_barcode"),
        (
            PrintJob(job_type="barcode", params={"data": "1", "text": "c"}),
            "print_barcode_with_text",
        ),
        (PrintJob(job_type="png", input_file_name="a.png"), "print_png"),
        (PrintJob(job_type="pdf", input_file_name="a.pdf"), "print_pdf"),
    ],
)
def test_dispatch_routes_to_correct_method(job, method):
    printer = MagicMock()
    PrintService._dispatch(printer, job)
    getattr(printer, method).assert_called_once()


def test_dispatch_qrcode_passes_layout_options():
    printer = MagicMock()
    job = PrintJob(
        job_type="qrcode",
        params={
            "data": "x",
            "text": "cap",
            "text_position": "right",
            "margin_mm": 0.5,
            "quiet_zone": 1,
        },
    )
    PrintService._dispatch(printer, job)
    kwargs = printer.print_qrcode_with_text.call_args.kwargs
    assert kwargs["text_position"] == "right"
    assert kwargs["margin_mm"] == 0.5
    assert kwargs["border"] == 1


def test_dispatch_old_qrcode_job_uses_defaults():
    """Jobs stored before the layout options existed print as before."""
    printer = MagicMock()
    PrintService._dispatch(
        printer, PrintJob(job_type="qrcode", params={"data": "x", "text": "cap"})
    )
    kwargs = printer.print_qrcode_with_text.call_args.kwargs
    assert kwargs["text_position"] == "bottom"
    assert kwargs["margin_mm"] is None
    assert kwargs["border"] == 4


def test_dispatch_unknown_type_raises():
    with pytest.raises(ValueError):
        PrintService._dispatch(MagicMock(), PrintJob(job_type="bogus"))


# --------------------------------------------------------------------------- #
#  Queue ordering
# --------------------------------------------------------------------------- #
def test_get_next_returns_oldest_unstarted():
    older = PrintJob(job_type="text", created_at=datetime(2020, 1, 1))
    newer = PrintJob(job_type="text", created_at=datetime(2024, 1, 1))
    with get_session() as s:
        s.add(older)
        s.add(newer)
        s.commit()
        older_id = older.id

    nxt = PrintService().get_next_print_job()
    assert nxt.id == older_id


def test_get_next_skips_started_jobs():
    with get_session() as s:
        s.add(PrintJob(job_type="text", started_at=datetime.now()))
        s.commit()
    assert PrintService().get_next_print_job() is None


# --------------------------------------------------------------------------- #
#  Worker status
# --------------------------------------------------------------------------- #
def test_status_not_started():
    assert PrintServiceManager.get_worker_status().status == "not_started"


def test_status_running_for_live_pid():
    with get_session() as s:
        s.merge(WorkerStatus(id=1, process_id=os.getpid(), worker_error=None))
    assert PrintServiceManager.get_worker_status().status == "running"


def test_status_error_when_worker_error_set():
    with get_session() as s:
        s.merge(WorkerStatus(id=1, process_id=os.getpid(), worker_error="crashed"))
    assert PrintServiceManager.get_worker_status().status == "error"


def test_status_dead_when_process_gone(monkeypatch):
    with get_session() as s:
        s.merge(WorkerStatus(id=1, process_id=4242424, worker_error=None))

    def boom(_pid):
        raise psutil.NoSuchProcess(_pid)

    monkeypatch.setattr(worker_mod.psutil, "Process", boom)
    assert PrintServiceManager.get_worker_status().status == "dead"


# --------------------------------------------------------------------------- #
#  Cleanup of obsolete jobs
# --------------------------------------------------------------------------- #
def test_clean_obsolete_jobs_removes_old_rows_and_files(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_mod.config, "DELETE_OLD_JOBS_AFTER_DAYS", 10)
    monkeypatch.setattr(worker_mod.config, "IMAGE_STORAGE_DIRECTORY", str(tmp_path))
    # PrintJob.get_input_file_path() resolves files via the db module's config.
    monkeypatch.setattr(db.config, "IMAGE_STORAGE_DIRECTORY", str(tmp_path))
    old_file = tmp_path / "old.png"
    old_file.write_bytes(b"x")

    with get_session() as s:
        s.add(
            PrintJob(
                job_type="png",
                input_file_name="old.png",
                created_at=datetime.now() - timedelta(days=100),
            )
        )
        s.add(PrintJob(job_type="text", created_at=datetime.now()))
        s.commit()

    PrintService().clean_obsolete_print_jobs()

    from sqlmodel import select

    with get_session() as s:
        remaining = s.exec(select(PrintJob)).all()
    assert len(remaining) == 1
    assert remaining[0].job_type == "text"
    assert not old_file.exists()


# --------------------------------------------------------------------------- #
#  Full print path against the fake connection
# --------------------------------------------------------------------------- #
def test_print_job_marks_done(patch_printer_connection):
    job = PrintJob(job_type="text", params={"text": "hi"})
    with get_session() as s:
        s.add(job)
        s.commit()
        s.refresh(job)
        s.expunge(job)

    PrintService().print_job(job)

    with get_session() as s:
        loaded = s.get(PrintJob, job.id)
    assert loaded.started_at is not None
    assert loaded.finished_at is not None
    assert loaded.error is None
    # The fake connection received a real TSPL job.
    assert any("BITMAP" in str(c) for c in patch_printer_connection.sent)


# --------------------------------------------------------------------------- #
#  Printer language: picked up per job, without a restart
# --------------------------------------------------------------------------- #
@pytest.fixture
def language_override():
    """Store PRINTER_LANGUAGE in the settings overlay (as the settings UI does)
    and restore the process-wide config afterwards."""
    import json

    from labeljetty.config import reload_config
    from labeljetty.core.db import clear_setting_overrides, set_setting_overrides

    def _set(language: str):
        set_setting_overrides({"PRINTER_LANGUAGE": json.dumps(language)})

    yield _set
    clear_setting_overrides()
    reload_config()


def _stored_job(**kwargs) -> PrintJob:
    job = PrintJob(**kwargs)
    with get_session() as s:
        s.add(job)
        s.commit()
        s.refresh(job)
        s.expunge(job)
    return job


def test_worker_switches_language_on_the_next_job(patch_printer_connection, language_override):
    from tests.conftest import ZPL_HS_REPLY

    con = patch_printer_connection
    con.responses[b"~HS"] = ZPL_HS_REPLY

    PrintService().print_job(_stored_job(job_type="text", params={"text": "one"}))
    assert any(w.startswith(b"SIZE ") for w in con.wire)
    assert b"~HS" not in con.wire

    # Changed in the settings UI (another process): the next job uses ZPL.
    language_override("zpl")
    con.wire.clear()
    job = _stored_job(job_type="text", params={"text": "two"}, copies=2)
    PrintService().print_job(job)

    jobs = [w for w in con.wire if w.startswith(b"^XA")]
    assert len(jobs) == 1 and b"^GFA," in jobs[0] and b"^PQ2^XZ" in jobs[0]
    assert b"\x1b!?" not in con.wire  # never the TSPL status query
    with get_session() as s:
        loaded = s.get(PrintJob, job.id)
    assert loaded.error is None
    assert loaded.printer_status_on_finished["language"] == "zpl"


def test_worker_reads_final_status_once(patch_printer_connection):
    con = patch_printer_connection
    PrintService().print_job(_stored_job(job_type="text", params={"text": "x"}))
    # before the job (wait_until_ready), after it, and the stored final reading
    assert con.wire.count(b"\x1b!?") == 3


def test_worker_stores_error_from_the_same_reading(patch_printer_connection):
    con = patch_printer_connection
    con.status_byte = 0x04  # paper out
    job = _stored_job(job_type="text", params={"text": "x"})
    import labeljetty.printer.label_printer as lp

    original = lp.LabelPrinter.wait_until_ready
    lp.LabelPrinter.wait_until_ready = lambda self, timeout=30, poll_interval=0.5: False
    try:
        PrintService().print_job(job)
    finally:
        lp.LabelPrinter.wait_until_ready = original
    with get_session() as s:
        loaded = s.get(PrintJob, job.id)
    assert loaded.printer_status_on_finished["paper_empty"] is True
    assert loaded.error == "Paper/label out"


def test_markdown_job_honours_copies():
    printer = MagicMock()
    job = PrintJob(job_type="markdown", params={"text": "# hi"}, copies=4)
    PrintService._dispatch(printer, job)
    assert printer.print_markdown.call_args.kwargs["copies"] == 4
