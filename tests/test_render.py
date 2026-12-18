"""Headless rendering: every job type renders to a label-sized 1-bit PNG.

This is the same engine the web preview and the Homebox push endpoint use, so
it must produce correct output *without* a printer.
"""

import io
from pathlib import Path

import pytest
from PIL import Image

from labeljetty.printer.render import render_label_image, render_label_png_bytes

FIXTURES = Path(__file__).parent / "fixtures"

# Geometry from conftest (57x32mm @ 203dpi). Width is padded to a multiple of 8.
GEOM = dict(width_mm=57, height_mm=32, dpi=203)
EXPECTED_W = 456  # int(57/25.4*203)=455 → padded up to 456
EXPECTED_H = 255  # int(32/25.4*203)=255


def _open(png_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png_bytes))


@pytest.mark.parametrize(
    "job_type,params",
    [
        ("text", {"text": "Hello world"}),
        ("text", {"text": "x", "font_size": 24, "fit": "width"}),
        ("markdown", {"text": "# Title\n\nbody line"}),
        ("barcode", {"data": "12345678", "barcode_type": "128"}),
        ("barcode", {"data": "ABC", "text": "caption"}),
        ("qrcode", {"data": "https://example.com"}),
        ("qrcode", {"data": "https://example.com", "text": "Scan me"}),
    ],
)
def test_renders_label_sized_1bit(job_type, params):
    img = render_label_image(job_type, params, **GEOM)
    assert img.mode == "1"
    assert img.size == (EXPECTED_W, EXPECTED_H)
    assert img.width % 8 == 0


@pytest.mark.parametrize(
    "job_type,params",
    [
        ("text", {"text": "hi"}),
        ("qrcode", {"data": "x"}),
        ("barcode", {"data": "123"}),
    ],
)
def test_png_bytes_are_valid_png(job_type, params):
    data = render_label_png_bytes(job_type, params, **GEOM)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert _open(data).size == (EXPECTED_W, EXPECTED_H)


@pytest.mark.parametrize("barcode_type", ["NOPE", "93", "UPCE"])
def test_barcode_type_without_image_mapping_raises(barcode_type):
    # No silent fallback to Code 128: with ZPL that would print a different
    # symbology than requested. "93" and "UPCE" only exist natively in TSPL.
    with pytest.raises(ValueError, match="cannot be rendered as an image"):
        render_label_image("barcode", {"data": "123456", "barcode_type": barcode_type}, **GEOM)


def test_barcode_with_invalid_data_raises():
    with pytest.raises(ValueError, match="Invalid data"):
        render_label_image("barcode", {"data": "12ab", "barcode_type": "EAN13"}, **GEOM)


def test_unknown_job_type_raises():
    with pytest.raises(ValueError):
        render_label_image("hologram", {}, **GEOM)


def test_png_preview_requires_input_file():
    with pytest.raises(ValueError):
        render_label_image("png", {}, **GEOM)


def test_renders_png_from_fixture():
    img = render_label_image(
        "png", {"fit": "fit"}, input_file_path=FIXTURES / "label_test.png", **GEOM
    )
    assert img.size == (EXPECTED_W, EXPECTED_H)


def test_renders_pdf_page(tmp_path):
    # Build a one-page PDF on the fly (PIL can save images as PDF).
    pdf_path = tmp_path / "page.pdf"
    Image.new("RGB", (400, 200), "white").save(pdf_path, "PDF")
    img = render_label_image(
        "pdf", {"page": 0, "fit": "fit"}, input_file_path=pdf_path, **GEOM
    )
    assert img.size == (EXPECTED_W, EXPECTED_H)


def test_qrcode_layout_params_reach_the_renderer():
    """text_position / margin_mm / quiet_zone change the preview; a stored job
    without them (an older job) renders exactly like the explicit defaults."""
    base = {"data": "https://example.com", "text": "Scan me"}
    old_job = render_label_image("qrcode", base, **GEOM)
    defaults = render_label_image(
        "qrcode",
        {**base, "text_position": "bottom", "margin_mm": None, "quiet_zone": 4},
        **GEOM,
    )
    side = render_label_image(
        "qrcode",
        {**base, "text_position": "right", "margin_mm": 1.0, "quiet_zone": 1},
        **GEOM,
    )
    assert list(old_job.getdata()) == list(defaults.getdata())
    assert list(side.getdata()) != list(old_job.getdata())
    assert side.size == (EXPECTED_W, EXPECTED_H)


def test_qrcode_captionless_quiet_zone_and_margin():
    a = render_label_image("qrcode", {"data": "x"}, **GEOM)
    b = render_label_image(
        "qrcode", {"data": "x", "quiet_zone": 1, "margin_mm": 0.5}, **GEOM
    )
    # A bigger QR inks more dots.
    assert b.histogram()[0] > a.histogram()[0]
