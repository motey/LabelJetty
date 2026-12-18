"""Barcode image rendering: whole-dot module widths and explicit errors."""

import re

import pytest

from labeljetty.printer.label_printer import LabelPrinter


def renderer(width_mm=57, height_mm=32):
    return LabelPrinter(None, width_mm, height_mm, 203, dry_run_mode=True)


def bar_runs(img, y):
    """Run lengths (color, length) along row ``y`` of a mode-'1' image."""
    runs = []
    for x in range(img.width):
        black = img.getpixel((x, y)) == 0
        if runs and runs[-1][0] == black:
            runs[-1][1] += 1
        else:
            runs.append([black, 1])
    return runs


@pytest.mark.parametrize(
    "barcode_type,data",
    [("128", "ABC-123"), ("EAN13", "400638133393"), ("EAN8", "1234567"),
     ("39", "AB12"), ("UPCA", "03600029145"), ("I25", "12345678"),
     ("128M", "x")],
)
@pytest.mark.parametrize("size", [(57, 32), (100, 50), (40, 30)])
def test_bars_are_whole_modules_and_decode_back(barcode_type, data, size):
    printer = renderer(*size)
    img = printer.build_barcode_image(data, barcode_type=barcode_type, readable=False)
    assert img.mode == "1"
    modules, _ = LabelPrinter._barcode_modules(data, barcode_type)

    runs = bar_runs(img, img.height // 2)
    inner = runs[1:-1]  # drop the white margins on both ends
    # Pattern units per run, and the dots per unit the renderer must have used.
    pattern_runs = [len(r) for r in re.findall(r"0+|1+", modules.strip("0"))]
    unit_px = inner[0][1] // pattern_runs[0]
    assert unit_px >= 1
    # Every bar and space is exactly (pattern units x unit_px) dots wide.
    assert [length for _, length in inner] == [n * unit_px for n in pattern_runs]
    # Quiet zone of at least 10 narrow elements on each side.
    narrow_px = min(pattern_runs) * unit_px
    assert runs[0][1] >= 10 * narrow_px and runs[-1][1] >= 10 * narrow_px


def test_module_width_is_as_large_as_fits():
    printer = renderer(100, 50)
    modules, _ = LabelPrinter._barcode_modules("12345678", "128")
    img = printer.build_barcode_image("12345678", readable=False)
    inner = bar_runs(img, img.height // 2)[1:-1]
    module_px = min(length for _, length in inner)
    avail = printer.width_px - 16
    total = len(modules) + 20
    assert module_px == avail // total


def test_barcode_too_long_for_label_raises():
    with pytest.raises(ValueError, match="too wide"):
        renderer(20, 20).build_barcode_image("X" * 60)


def test_readable_text_and_caption_drawn():
    printer = renderer(100, 50)
    plain = printer.build_barcode_image("ABC", readable=False)
    readable = printer.build_barcode_image("ABC", readable=True)
    captioned = printer.build_barcode_image("ABC", readable=False, text="CAP")
    # The readable line and the caption take room from the bars.
    def first_bar_column(img):
        return next(x for x in range(img.width) if img.getpixel((x, img.height // 2)) == 0)

    def bar_rows(img):
        x = first_bar_column(img)
        return [y for y in range(img.height) if img.getpixel((x, y)) == 0]

    assert max(bar_rows(readable)) < max(bar_rows(plain))
    assert min(bar_rows(captioned)) > min(bar_rows(plain))
    assert readable.tobytes() != plain.tobytes()
    assert captioned.tobytes() != plain.tobytes()


def test_tspl_still_uses_native_barcode_with_escaped_quotes():
    from tests.conftest import FakeConnection

    con = FakeConnection()
    printer = LabelPrinter(con, 57, 32, 203, language="tspl")
    printer.print_barcode('A"B', barcode_type="128")
    wire = con.wire_bytes()
    assert b'"A\\["]B"' in wire
    assert len(con.wire) == 1 and wire.endswith(b"PRINT 1\n")
