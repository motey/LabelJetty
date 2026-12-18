"""1-bit conversion: hard threshold for black-and-white sources, dithering for
photos, identical in preview and print."""

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

from labeljetty.printer.label_printer import (
    BILEVEL_INFO_KEY,
    DEFAULT_FONT_PATH,
    LabelPrinter,
    looks_bilevel,
)
from labeljetty.printer.render import render_label_image
from labeljetty.printer.zpl import parse_gfa_job
from tests.conftest import FakeConnection


def shipping_label(size=(456, 255), mode="1"):
    """Black-and-white label with barcode bars and anti-aliased text."""
    img = Image.new("L", size, 255)
    d = ImageDraw.Draw(img)
    x = 20
    for i in range(60):
        w = 1 + (i * 7) % 3
        if i % 2 == 0:
            d.rectangle([x, 20, x + w - 1, 140], fill=0)
        x += w
    d.text((20, 160), "DHL Paket 0034 0434", font=ImageFont.truetype(DEFAULT_FONT_PATH, 28), fill=0)
    return img.convert("1", dither=Image.Dither.NONE) if mode == "1" else img


def photo(size=(400, 300)):
    grad = Image.linear_gradient("L").resize(size)
    return Image.merge("RGB", (grad, grad.rotate(90).resize(size), grad))


def photo_on_white(size=(800, 800)):
    bg = Image.new("L", size, 255)
    bg.paste(Image.linear_gradient("L").resize((300, 300)), (250, 250))
    return bg


@pytest.mark.parametrize(
    "image,expected",
    [
        (shipping_label(), True),
        (shipping_label(mode="L"), True),
        (photo(), False),
        (photo_on_white(), False),
    ],
)
def test_looks_bilevel(image, expected):
    assert looks_bilevel(image) is expected


def test_anti_aliased_text_counts_as_bilevel():
    img = Image.new("L", (600, 200), 255)
    d = ImageDraw.Draw(img)
    for i, size in enumerate((12, 20, 40)):
        d.text((5, 5 + i * 60), "Musterstrasse 12", font=ImageFont.truetype(DEFAULT_FONT_PATH, size), fill=0)
    assert looks_bilevel(img)


def test_resampled_label_is_thresholded_not_dithered(tmp_path):
    # 456 px source on a 455 px label: the resize creates gray edge pixels.
    # Thresholding must turn them into clean edges, with no dither dots.
    path = tmp_path / "label.png"
    shipping_label().save(path)
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True)
    canvas = printer.build_png_image(str(path))
    assert canvas.info[BILEVEL_INFO_KEY] is True
    out = printer._prepare_1bit(canvas)
    expected = canvas.convert("1", dither=Image.Dither.NONE)
    assert ImageChops.difference(out.crop((0, 0, 455, 255)).convert("L"),
                                 expected.convert("L")).getbbox() is None


def test_photo_is_still_dithered(tmp_path):
    path = tmp_path / "photo.png"
    photo().save(path)
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True)
    canvas = printer.build_png_image(str(path))
    assert canvas.info[BILEVEL_INFO_KEY] is False
    out = printer._prepare_1bit(canvas)
    dithered = canvas.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    assert out.crop((0, 0, dithered.width, dithered.height)).tobytes() == dithered.tobytes()


@pytest.mark.parametrize("mode,threshold", [("dither", False), ("threshold", True)])
def test_mode_override(tmp_path, mode, threshold):
    path = tmp_path / "label.png"
    shipping_label().save(path)
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True, monochrome=mode)
    canvas = printer.build_png_image(str(path))
    dither = Image.Dither.NONE if threshold else Image.Dither.FLOYDSTEINBERG
    expected = canvas.convert("1", dither=dither)
    assert printer._prepare_1bit(canvas).crop((0, 0, 455, 255)).tobytes() == expected.tobytes()


def test_rotation_keeps_the_bilevel_tag(tmp_path):
    path = tmp_path / "label.png"
    shipping_label().save(path)
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True)
    assert printer.build_png_image(str(path), rotate=90).info[BILEVEL_INFO_KEY] is True


def test_transparent_background_becomes_white(tmp_path):
    img = Image.new("RGBA", (100, 50), (0, 0, 0, 0))  # transparent black
    ImageDraw.Draw(img).rectangle([10, 10, 30, 30], fill=(0, 0, 0, 255))
    path = tmp_path / "t.png"
    img.save(path)
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True)
    out = printer._prepare_1bit(printer.build_png_image(str(path)))
    histogram = out.convert("L").histogram()
    assert histogram[255] > histogram[0] > 0  # mostly white, square still black


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        LabelPrinter(None, 57, 32, 203, monochrome="halftone")


@pytest.mark.parametrize("source", ["label", "photo"])
def test_preview_matches_zpl_print(tmp_path, source):
    path = tmp_path / "in.png"
    (shipping_label() if source == "label" else photo()).save(path)
    preview = render_label_image("png", {}, width_mm=57, height_mm=32, dpi=203,
                                 input_file_path=path)
    con = FakeConnection(status_byte=None)
    LabelPrinter(con, 57, 32, 203, language="zpl").print_png(str(path))
    printed, _ = parse_gfa_job(con.wire_bytes())
    assert printed.tobytes() == preview.tobytes()
