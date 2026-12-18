"""Status polling vs. printing: device lock, status cache, language check.

The web status probe must never open the USB device while the worker prints
(EBUSY collision); it shows the worker's cached status instead. The language
check is an explicit action that only reports.
"""

import asyncio
import threading

import pytest

from labeljetty.core.db import PrintJob, get_session, load_printer_status
from contextlib import contextmanager

from labeljetty.core.device_lock import (
    job_in_progress,
    print_job_marker,
    printer_device_lock,
)
from labeljetty.service.worker import PrintService
from labeljetty.printer.zpl import ZPL_IDENTIFY_QUERY
from tests.conftest import ZPL_HI_REPLY, ZPL_HS_REPLY


@contextmanager
def worker_printing():
    """What the worker holds while it prints: job marker + device lock."""
    with print_job_marker(), printer_device_lock(timeout_s=0) as held:
        assert held
        yield


@pytest.fixture
def zpl_config(monkeypatch):
    """PRINTER_LANGUAGE=zpl on the shared config singleton for one test."""
    from labeljetty.config import get_config

    monkeypatch.setattr(get_config(), "PRINTER_LANGUAGE", "zpl")


# --------------------------------------------------------------------------- #
#  Lock
# --------------------------------------------------------------------------- #
def test_lock_is_exclusive_across_openers():
    with printer_device_lock(timeout_s=0) as first:
        assert first is True
        with printer_device_lock(timeout_s=0) as second:
            assert second is False
    with printer_device_lock(timeout_s=0) as again:
        assert again is True


def test_lock_waits_until_released():
    release = threading.Event()
    holding = threading.Event()

    def holder():
        with printer_device_lock():
            holding.set()
            release.wait(2)

    t = threading.Thread(target=holder)
    t.start()
    holding.wait(2)
    threading.Timer(0.2, release.set).start()
    with printer_device_lock(timeout_s=2) as acquired:
        assert acquired is True
    t.join()


# --------------------------------------------------------------------------- #
#  Status probe
# --------------------------------------------------------------------------- #
def test_status_while_printing_uses_cache_and_skips_device(client, patch_printer_connection):
    con = patch_printer_connection
    PrintService().print_job(PrintJob(job_type="text", params={"text": "x"}))
    assert load_printer_status() is not None
    con.wire.clear()

    with worker_printing():
        body = client.get("/api/printer/status").json()
        html = client.get("/ui/status").text

    assert body["busy"] is True and body["reachable"] is True
    assert body["status"]["ready"] is True and body["cached_at"]
    assert "printing" in html and "not queried" in html
    assert con.wire == []  # the device was not touched
    assert con.connected is False


def test_status_while_printing_without_cache(client, patch_printer_connection):
    with worker_printing():
        body = client.get("/api/printer/status").json()
    assert body["busy"] is True and body["status"] is None
    assert body["status_supported"] is False


def test_job_marker_is_what_says_printing():
    assert job_in_progress() is False
    with printer_device_lock(timeout_s=0):  # e.g. another status probe
        assert job_in_progress() is False
    with print_job_marker():
        assert job_in_progress() is True
    assert job_in_progress() is False


def test_concurrent_probe_waits_instead_of_reporting_printing(client, patch_printer_connection):
    # Another tab's probe holds the device briefly: this probe waits for it
    # and reads live, it must not claim a job is printing.
    holding = threading.Event()

    def other_probe():
        with printer_device_lock():
            holding.set()
            threading.Event().wait(0.3)

    t = threading.Thread(target=other_probe)
    t.start()
    holding.wait(2)
    body = client.get("/api/printer/status").json()
    t.join()
    assert body["busy"] is False and body["cached_at"] is None
    assert body["status"]["ready"] is True
    assert patch_printer_connection.wire == [b"\x1b!?"]


def test_probe_lock_timeout_without_job_is_not_printing(client, patch_printer_connection,
                                                        monkeypatch):
    from labeljetty.service import printer_status

    monkeypatch.setattr(printer_status, "PROBE_LOCK_WAIT_S", 0.05)
    with printer_device_lock(timeout_s=0):
        body = client.get("/api/printer/status").json()
        html = client.get("/ui/status").text
    assert body["busy"] is False and body["reachable"] is True
    assert ">printing</span>" not in html and "not queried" not in html
    assert patch_printer_connection.wire == []


def test_status_card_does_not_read_descriptors_while_printing(client, patch_printer_connection,
                                                              monkeypatch):
    calls = []
    real_info = type(patch_printer_connection).info
    monkeypatch.setattr(type(patch_printer_connection), "info",
                        lambda self: calls.append(1) or real_info(self))
    html = client.get("/ui/status").text  # idle: reads them under the lock
    assert calls == [1] and "vid:2d37:pid:62de" in html
    with worker_printing():
        html = client.get("/ui/status").text
    assert calls == [1]  # not touched while printing
    assert "vid:2d37:pid:62de" in html  # last known facts still shown


def test_cache_write_failure_does_not_hide_a_good_reading(client, patch_printer_connection,
                                                          monkeypatch):
    from labeljetty.service import printer_status

    def locked(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(printer_status, "save_printer_status", locked)
    r = client.get("/api/printer/status")
    assert r.status_code == 200
    assert r.json()["reachable"] is True and r.json()["status"]["ready"] is True


def test_live_status_updates_cache_and_reports_language(client, patch_printer_connection):
    body = client.get("/api/printer/status").json()
    assert body["busy"] is False and body["language"] == "tspl"
    cached = load_printer_status()
    assert cached.language == "tspl" and cached.status["ready"] is True


def test_zpl_status_endpoint(client, patch_printer_connection, zpl_config):
    con = patch_printer_connection
    con.responses[b"~HS"] = ZPL_HS_REPLY
    body = client.get("/api/printer/status").json()
    assert body["language"] == "zpl"
    assert body["status"]["language"] == "zpl"
    assert body["status"]["label_length_dots"] == 1195
    assert con.wire == [b"~HS"]
    assert "ZPL" in client.get("/ui/status").text


def test_status_handlers_run_in_threadpool():
    # Blocking USB I/O must not run on the event loop: the routes are sync.
    from labeljetty.web import api, ui

    for fn in (api.printer_status, api.printer_check_language, ui.ui_status,
               ui.ui_check_language):
        assert not asyncio.iscoroutinefunction(fn)


def test_worker_waits_for_a_probe_holding_the_lock(patch_printer_connection):
    job = PrintJob(job_type="text", params={"text": "x"})
    with get_session() as s:
        s.add(job)
        s.commit()
        s.refresh(job)
        s.expunge(job)

    probing = threading.Event()

    def probe():
        with printer_device_lock():
            probing.set()
            threading.Event().wait(0.3)  # a status read in progress

    t = threading.Thread(target=probe)
    t.start()
    probing.wait(2)
    PrintService().print_job(job)  # waits for the probe, then prints
    t.join()
    with get_session() as s:
        assert s.get(PrintJob, job.id).error is None
    assert any(w.startswith(b"SIZE ") for w in patch_printer_connection.wire)


# --------------------------------------------------------------------------- #
#  Language check (explicit action)
# --------------------------------------------------------------------------- #
def test_check_language_detects_zpl_mismatch(client, patch_printer_connection):
    con = patch_printer_connection
    con.responses[ZPL_IDENTIFY_QUERY] = ZPL_HI_REPLY
    body = client.post("/api/printer/check-language").json()
    assert body["detected"] == "zpl" and body["configured"] == "tspl"
    assert body["matches"] is False and body["level"] == "error"
    assert "ZPL" in body["message"] and "TSPL" in body["message"]
    assert body["model"] == "420B" and body["firmware"] == "V1.037"
    assert con.wire == [ZPL_IDENTIFY_QUERY]  # only the identify query, nothing else
    # Never switches anything.
    from labeljetty.config import get_config

    assert get_config().PRINTER_LANGUAGE == "tspl"


def test_check_language_match(client, patch_printer_connection, zpl_config):
    patch_printer_connection.responses[ZPL_IDENTIFY_QUERY] = ZPL_HI_REPLY
    body = client.post("/api/printer/check-language").json()
    assert body["matches"] is True and body["level"] == "ok"


def test_check_language_no_answer_with_zpl_configured(client, patch_printer_connection, zpl_config, monkeypatch):
    from labeljetty.printer import actions

    monkeypatch.setattr(actions, "LANGUAGE_CHECK_TIMEOUT_S", 0.05)
    body = client.post("/api/printer/check-language").json()
    assert body["detected"] is None and body["level"] == "warn"
    assert "TSPL mode" in body["message"]


def test_check_language_busy(client, patch_printer_connection, monkeypatch):
    from labeljetty.service import printer_status

    monkeypatch.setattr(printer_status, "LANGUAGE_CHECK_LOCK_WAIT_S", 0.05)
    with printer_device_lock(timeout_s=0):
        resp = client.post("/api/printer/check-language")
    assert resp.status_code == 409
    assert patch_printer_connection.wire == []


def test_check_language_ui_fragment(client, patch_printer_connection):
    patch_printer_connection.responses[ZPL_IDENTIFY_QUERY] = ZPL_HI_REPLY
    html = client.post("/ui/printer/check-language").text
    assert "answers in ZPL" in html and "var(--err)" in html


def test_index_has_language_check_button_outside_polling(client):
    html = client.get("/").text
    assert 'hx-post="/ui/printer/check-language"' in html
    status_block = html.split('id="status"')[1].split("</div>")[0]
    assert "check-language" not in status_block
