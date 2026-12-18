"""Persistence layer: PrintJob status machine, paths, and status (de)serialization."""

import uuid
from datetime import datetime

from labeljetty.core import db
from labeljetty.core.db import PrintJob, get_session
from labeljetty.printer.status import PrinterStatus
from labeljetty.printer.tspl import TSPLPrinterStatusMessage  # legacy name still importable


# --------------------------------------------------------------------------- #
#  get_status() state machine
# --------------------------------------------------------------------------- #
def test_status_queued():
    assert PrintJob(job_type="text").get_status() == "queued"


def test_status_processing():
    job = PrintJob(job_type="text", started_at=datetime.now())
    assert job.get_status() == "processing"


def test_status_done():
    job = PrintJob(
        job_type="text", started_at=datetime.now(), finished_at=datetime.now()
    )
    assert job.get_status() == "done"


def test_status_failed():
    job = PrintJob(
        job_type="text",
        started_at=datetime.now(),
        finished_at=datetime.now(),
        error="boom",
    )
    assert job.get_status() == "failed"


# --------------------------------------------------------------------------- #
#  Input file path
# --------------------------------------------------------------------------- #
def test_input_file_path_none_when_no_file():
    assert PrintJob(job_type="text").get_input_file_path() is None


def test_input_file_path_under_storage_dir():
    job = PrintJob(job_type="png", input_file_name="abc.png")
    path = job.get_input_file_path()
    assert path is not None
    assert path.name == "abc.png"


# --------------------------------------------------------------------------- #
#  Round-trip through SQLite (incl. status serialization + JSON params)
# --------------------------------------------------------------------------- #
def test_roundtrip_persists_params_and_status():
    status = PrinterStatus.from_tspl_byte(0x04)
    job = PrintJob(
        job_type="qrcode",
        params={"data": "x", "ecc_level": "M"},
        printer_status_on_finished=status,
    )
    with get_session() as session:
        session.add(job)
        session.commit()
        job_id = job.id

    with get_session() as session:
        loaded = session.get(PrintJob, job_id)
        assert loaded.params == {"data": "x", "ecc_level": "M"}
        # NOTE: SQLAlchemy loads bypass pydantic validators, so the status comes
        # back as the stored dict (not a re-hydrated model). What matters is that
        # the content survives the JSON round-trip intact.
        stored = loaded.printer_status_on_finished
        as_dict = stored.model_dump() if hasattr(stored, "model_dump") else stored
        assert as_dict["paper_empty"] is True
        assert as_dict["raw_status_byte"] == 4


def test_get_session_rolls_back_on_error():
    try:
        with get_session() as session:
            session.add(PrintJob(job_type="text"))
            raise RuntimeError("force rollback")
    except RuntimeError:
        pass
    with get_session() as session:
        from sqlmodel import select

        assert session.exec(select(PrintJob)).all() == []


def test_zpl_status_round_trip():
    from labeljetty.printer.zpl import parse_hs
    from tests.conftest import ZPL_HS_REPLY

    job = PrintJob(job_type="text", printer_status_on_finished=parse_hs(ZPL_HS_REPLY))
    with get_session() as session:
        session.add(job)
        session.commit()
        job_id = job.id
    with get_session() as session:
        stored = session.get(PrintJob, job_id).printer_status_on_finished
    assert stored["language"] == "zpl"
    assert stored["raw_status_byte"] is None
    assert stored["label_length_dots"] == 1195


# A row exactly as written before ZPL support (TSPLPrinterStatusMessage JSON).
OLD_ROW_STATUS = (
    '{"ready": false, "head_opened": false, "paper_jam": false, '
    '"paper_empty": true, "ribbon_empty": false, "paused": false, '
    '"printing": false, "other_error": false, "raw_status_byte": 4}'
)


def _insert_old_row() -> str:
    import uuid as _uuid

    from sqlalchemy import text

    job_id = _uuid.uuid4()
    with get_session() as session:
        session.add(PrintJob(id=job_id, job_type="text", params={"text": "old"}))
    with get_session() as session:
        session.exec(
            text("UPDATE printjob SET printer_status_on_finished = :s WHERE id = :i"),
            params={"s": OLD_ROW_STATUS, "i": job_id.hex},
        )
    return str(job_id)


def test_old_status_row_loads_and_validates():
    from labeljetty.printer.status import PrinterStatus

    job_id = _insert_old_row()
    import uuid as _uuid

    with get_session() as session:
        stored = session.get(PrintJob, _uuid.UUID(job_id)).printer_status_on_finished
    assert stored["raw_status_byte"] == 4
    status = PrinterStatus(**stored)
    assert status.paper_empty and status.language is None


def test_old_status_row_served_by_api(client):
    job_id = _insert_old_row()
    resp = client.get(f"/api/jobs/{job_id}")
    assert resp.status_code == 200
    status = resp.json()["job"]["printer_status_on_finished"]
    assert status["paper_empty"] is True and status["raw_status_byte"] == 4
    assert status["language"] is None  # normalized: new fields present, empty
    resp = client.get("/api/jobs")
    assert resp.status_code == 200
