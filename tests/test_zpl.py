"""ZPL backend: ^GFA encoding (pixel-exact round trips), ~HS / ~HI parsing,
and the guarantee that each language only ever sends its own status query.

Every graphic test decodes the bytes that went over the (fake) wire back into an
image and compares it pixel by pixel with what was meant to print, so inverted
polarity, a wrong row width or a lost byte all fail.
"""

import pytest
from PIL import Image, ImageChops, ImageDraw

from labeljetty.printer.label_printer import LabelPrinter
from labeljetty.printer.status import PrinterStatus
from labeljetty.printer.tspl import TSPLEncoder
from labeljetty.printer.zpl import (
    GF_MAX_BYTES,
    ZPL_GRAPHIC_ENCODINGS,
    ZPLEncoder,
    crc16_ccitt,
    decode_graphic_data,
    encode_rle,
    parse_gfa_job,
    parse_hi,
    parse_hs,
)
from tests.conftest import (
    ZPL_HI_REPLY,
    ZPL_HS_LINE1,
    ZPL_HS_LINE2,
    ZPL_HS_LINE3,
    ZPL_HS_REPLY,
    FakeConnection,
)

ENCODINGS = list(ZPL_GRAPHIC_ENCODINGS)


def make_zpl_printer(encoding="rle", **fake_kwargs):
    con = FakeConnection(status_byte=None, **fake_kwargs)
    printer = LabelPrinter(
        connection=con,
        label_width_mm=57,
        label_height_mm=32,
        dpi=203,
        language="zpl",
        zpl_graphic_encoding=encoding,
    )
    return printer, con


def same_pixels(a: Image.Image, b: Image.Image) -> bool:
    assert a.mode == b.mode == "1"
    assert a.size == b.size
    return ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is None


def sample_images():
    """1-bit images covering the encoder's edge cases."""
    images = {}
    images["white"] = Image.new("1", (64, 5), 1)
    images["black"] = Image.new("1", (64, 5), 0)

    noise = Image.effect_noise((96, 40), 120).point(lambda v: 255 if v > 128 else 0)
    images["noise"] = noise.convert("1", dither=Image.Dither.NONE)

    stripes = Image.new("1", (48, 12), 1)
    d = ImageDraw.Draw(stripes)
    for x in range(0, 48, 3):
        d.line([(x, 0), (x, 5)], fill=0)  # rows 0-5 identical -> ':' repeats
    d.rectangle([20, 8, 47, 11], fill=0)  # rows ending in black -> '!'
    images["stripes"] = stripes

    # Wider than 419 hex digits per row: repeat counts must be split.
    wide = Image.new("1", (2000, 3), 1)
    ImageDraw.Draw(wide).line([(0, 1), (1999, 1)], fill=0)
    ImageDraw.Draw(wide).point([(1999, 2)], fill=0)
    images["wide"] = wide
    return images


# --------------------------------------------------------------------------- #
#  ^GFA round trips
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("name", list(sample_images()))
def test_encoder_round_trip_is_pixel_exact(encoding, name):
    img = sample_images()[name]
    job = ZPLEncoder(encoding).encode_image_job(img, copies=1)
    decoded, fields = parse_gfa_job(job)
    assert fields["bytes_per_row"] == img.width // 8
    assert fields["total"] == fields["field_count"] == img.width // 8 * img.height
    assert same_pixels(decoded, img)


def test_small_label_is_one_graphic_field_at_the_origin():
    img = Image.new("1", (456, 255), 1)
    job = ZPLEncoder("hex").encode_image_job(img)
    assert job.count(b"^GFA,") == 1
    assert b"^LH0,0^FO0,0^GFA,14535,14535,57," in job


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_tall_label_is_split_into_bands_under_the_gf_limit(encoding):
    # 100 x 150 mm @ 203 dpi: 800 x 1199 dots = 119900 bytes, over the
    # 99999-byte limit of one ^GF field. Rows repeat across the band border,
    # so an rle ':' must not continue into the next band.
    img = Image.new("1", (800, 1199), 1)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 799, 1198], outline=0)
    d.rectangle([100, 950, 300, 1100], fill=0)
    for x in range(0, 800, 40):
        d.line([(x, 1100), (x, 1198)], fill=0)

    job = ZPLEncoder(encoding).encode_image_job(img, copies=2)
    decoded, fields = parse_gfa_job(job)
    assert fields["bands"] == 2
    assert all(t <= GF_MAX_BYTES for t in fields["band_totals"])
    assert fields["band_totals"] == [999 * 100, 200 * 100]
    assert b"^FO0,0^GFA," in job and b"^FO0,999^GFA," in job
    assert (fields["pw"], fields["ll"], fields["pq"]) == (800, 1199, 2)
    assert job.count(b"^XA") == 1 and job.count(b"^XZ") == 1
    assert same_pixels(decoded, img)


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_polarity_black_pixel_is_a_one_bit(encoding):
    # PIL: bit 1 = white. ^GF: bit 1 = black. A single black pixel top-left
    # must become 0x80 in the first byte, everything else 0.
    img = Image.new("1", (16, 2), 1)
    img.putpixel((0, 0), 0)
    job = ZPLEncoder(encoding).encode_image_job(img)
    data = decode_graphic_data(
        job.split(b"^GFA,")[1].split(b",", 3)[3].split(b"^FS")[0], 4, 2
    )
    assert data == b"\x80\x00\x00\x00"


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_print_text_wire_bytes_decode_to_the_rendered_label(encoding):
    printer, con = make_zpl_printer(encoding)
    printer.print_text("ZPL TEST äöü 123", copies=3)

    # One raw write: nothing appended or stripped by _to_wire.
    assert len(con.wire) == 1
    job = con.wire[0]
    assert con.sent == [job]
    assert job.startswith(b"^XA") and job.endswith(b"^XZ")
    assert b"\n" not in job and b"\r" not in job

    decoded, fields = parse_gfa_job(job)
    # 57 mm @ 203 dpi = 455 dots, padded to 456 (57 whole bytes per row).
    assert fields["bytes_per_row"] == 57
    assert (fields["pw"], fields["ll"], fields["pq"]) == (456, 255, 3)
    expected = printer._prepare_1bit(printer.build_text_image("ZPL TEST äöü 123"))
    assert same_pixels(decoded, expected)
    # Sanity: the label is not blank and not inverted (mostly white).
    histogram = decoded.convert("L").histogram()
    assert 0 < histogram[0] < histogram[255]


def test_job_header_matches_spec():
    img = Image.new("1", (16, 3), 1)
    job = ZPLEncoder("hex").encode_image_job(img, copies=2)
    assert job == b"^XA^PW16^LL3^LH0,0^FO0,0^GFA,6,6,2,000000000000^FS^PQ2^XZ"


def test_rle_known_rows():
    # all white -> ','   all black -> '!'   repeated row -> ':'
    assert encode_rle(b"\x00\x00\x00\x00", 4) == ","
    assert encode_rle(b"\xff\xff\xff\xff", 4) == "!"
    assert encode_rle(b"\x0f\x00" * 2, 2) == "0F,:"
    # 9 x 'A' then rest white: 'O' = 9 repeats
    assert encode_rle(b"\xaa" * 4 + b"\xa0" + b"\x00" * 3, 8) == "OA,"


def test_rle_saves_space_on_a_real_label():
    printer, _ = make_zpl_printer("hex")
    img = printer._prepare_1bit(printer.build_text_image("Hello"))
    hex_job = ZPLEncoder("hex").encode_image_job(img)
    rle_job = ZPLEncoder("rle").encode_image_job(img)
    assert len(rle_job) < len(hex_job) / 4


def test_decoder_rejects_malformed_data():
    with pytest.raises(ValueError, match="overflows"):
        decode_graphic_data("K0", 2, 2)  # 5 hex digits in a 4-digit row
    with pytest.raises(ValueError, match="expected"):
        decode_graphic_data("0000", 4, 2)  # one row missing
    with pytest.raises(ValueError, match="CRC"):
        decode_graphic_data(":Z64:eJxjYAAAAAQAAQ==:0000", 1, 1)


def test_crc16_known_vector():
    assert crc16_ccitt(b"123456789") == 0x31C3  # CRC-16/XMODEM check value


def test_unknown_encoding_rejected():
    with pytest.raises(ValueError):
        ZPLEncoder("base91")


# --------------------------------------------------------------------------- #
#  Barcodes and other jobs go through ^GFA, identical to the preview
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", [None, "CAPTION"])
def test_barcode_prints_the_preview_image(text):
    printer, con = make_zpl_printer()
    if text:
        printer.print_barcode_with_text("ABC-123", text=text, copies=2)
    else:
        printer.print_barcode("ABC-123", copies=2)
    decoded, fields = parse_gfa_job(con.wire_bytes())
    expected = printer._prepare_1bit(printer.build_barcode_image("ABC-123", text=text))
    assert same_pixels(decoded, expected)
    assert fields["pq"] == 2
    assert b"BARCODE" not in con.wire_bytes()


def test_qrcode_uses_gfa():
    printer, con = make_zpl_printer()
    printer.print_qrcode("https://example.com")
    decoded, _ = parse_gfa_job(con.wire_bytes())
    expected = printer._prepare_1bit(printer.build_qrcode_image("https://example.com"))
    assert same_pixels(decoded, expected)


def test_tspl_only_commands_refuse_in_zpl_mode():
    printer, con = make_zpl_printer()
    for call in (printer.cls, printer.print_label, printer._set_size):
        with pytest.raises(NotImplementedError, match="TSPL"):
            call()
    printer.formfeed()
    assert con.wire == [b"~PH"]


def test_dry_run_prints_readable_zpl(capsys):
    printer = LabelPrinter(None, 57, 32, 203, dry_run_mode=True, language="zpl")
    printer.print_text("x")
    out = capsys.readouterr().out
    assert out.startswith("^XA^PW456^LL255")


# --------------------------------------------------------------------------- #
#  ~HS status parsing (real reply from the 420B as fixture)
# --------------------------------------------------------------------------- #
def test_parse_hs_real_line1_only():
    status = parse_hs(ZPL_HS_LINE1)
    assert status.language == "zpl"
    assert status.ready and not status.error
    assert status.label_length_dots == 1195
    assert status.formats_in_buffer == 0
    assert status.raw_status_byte is None
    assert "150,0,0,1195" in status.raw_response


def test_parse_hs_full_reply():
    # The real idle reply of the 420B clone: ready, although its "labels
    # remaining" field is non-zero.
    status = parse_hs(ZPL_HS_REPLY)
    assert status.ready and not status.printing
    assert status.labels_remaining == 273504
    assert status.error_message() is None


@pytest.mark.parametrize(
    "line1,line2,attr,blocks",
    [
        (b"150,1,0,1195,000,0,0,0,000,0,0,0", None, "paper_empty", True),
        (b"150,0,1,1195,000,0,0,0,000,0,0,0", None, "paused", False),
        (b"150,0,0,1195,000,1,0,0,000,0,0,0", None, "buffer_full", False),
        (b"150,0,0,1195,000,0,0,0,000,0,0,1", None, "over_temperature", True),
        (b"150,0,0,1195,000,0,0,0,000,1,0,0", None, "corrupt_ram", True),
        (None, b"000,0,1,0,0,2,6,0,00000000,1,000", "head_opened", True),
        (None, b"000,0,0,1,1,2,6,0,00000000,1,000", "ribbon_empty", True),
    ],
)
def test_parse_hs_flags(line1, line2, attr, blocks):
    l1 = line1 or b"150,0,0,1195,000,0,0,0,000,0,0,0"
    l2 = line2 or b"000,0,0,0,0,2,6,0,00000000,1,000"
    status = parse_hs(b"\x02" + l1 + b"\x03\r\n\x02" + l2 + b"\x03\r\n" + ZPL_HS_LINE3)
    assert getattr(status, attr) is True
    assert not status.ready
    assert status.error is blocks
    assert status.paper_jam is False  # ~HS has no jam flag
    assert status.error_message()


def test_parse_hs_labels_remaining_alone_is_not_printing():
    status = parse_hs(
        b"\x02150,0,0,1195,000,0,0,0,000,0,0,0\x03"
        b"\x02000,0,0,0,0,2,6,0,00000003,1,000\x03" + ZPL_HS_LINE3
    )
    assert status.ready and not status.printing


def test_parse_hs_printing_is_derived_and_not_an_error():
    status = parse_hs(
        b"\x02150,0,0,1195,001,0,0,0,000,0,0,0\x03"
        b"\x02000,0,0,0,0,2,6,0,00000003,1,000\x03" + ZPL_HS_LINE3
    )
    assert status.printing and not status.ready and not status.error
    assert status.formats_in_buffer == 1 and status.labels_remaining == 3
    assert status.error_message() is None


def test_parse_hs_ignores_garbage_and_foreign_frames():
    reply = b"junk\x03\r\n" + ZPL_HI_REPLY + ZPL_HS_REPLY
    status = parse_hs(reply)
    assert status.ready and status.label_length_dots == 1195


@pytest.mark.parametrize("reply", [b"", b"\x04", ZPL_HI_REPLY, b"\x02150,0,0\x03"])
def test_parse_hs_without_line1_is_none(reply):
    assert parse_hs(reply) is None


def test_get_status_over_several_packets():
    packets = [ZPL_HS_REPLY[:7], ZPL_HS_REPLY[7:40], ZPL_HS_REPLY[40:]]
    printer, con = make_zpl_printer(responses={b"~HS": packets})
    status = printer.get_status()
    assert status.ready and status.labels_remaining == 273504
    assert con.wire == [b"~HS"]


def test_get_status_drains_stale_bytes_first():
    # An earlier, unread reply says "paper out"; it must not be taken as the answer.
    stale = b"\x02150,1,0,1195,000,0,0,0,000,0,0,0\x03\r\n"
    printer, con = make_zpl_printer(stale=stale, responses={b"~HS": ZPL_HS_REPLY})
    status = printer.get_status()
    assert not status.paper_empty and status.ready


def test_get_status_partial_reply_still_parses(monkeypatch):
    printer, _ = make_zpl_printer(responses={b"~HS": ZPL_HS_LINE1})
    printer.encoder.status_timeout_s = 0.05
    status = printer.get_status()
    assert status.ready and status.labels_remaining is None


def test_get_status_no_reply_is_none():
    printer, _ = make_zpl_printer()
    printer.encoder.status_timeout_s = 0.05
    assert printer.get_status() is None
    assert printer.is_ready() is True  # unknown status never blocks printing


# --------------------------------------------------------------------------- #
#  Language separation of status queries
# --------------------------------------------------------------------------- #
def test_zpl_never_sends_the_tspl_status_query():
    printer, con = make_zpl_printer(responses={b"~HS": ZPL_HS_REPLY})
    printer.print_text("x")
    printer.wait_until_ready(timeout=1)
    printer.get_error_message()
    assert b"\x1b!?" not in con.wire_bytes()
    assert con.wire.count(b"~HS") == 2


def test_tspl_never_sends_hs():
    con = FakeConnection(status_byte=0)
    printer = LabelPrinter(con, 57, 32, 203, language="tspl")
    printer.print_text("x")
    printer.wait_until_ready(timeout=1)
    printer.get_error_message()
    assert b"~HS" not in con.wire_bytes()
    assert b"~HI" not in con.wire_bytes()
    assert con.wire.count(b"\x1b!?") == 2


def test_tspl_reads_a_zpl_frame_as_no_status_not_paper_jam():
    # A printer in ZPL mode (or a late ZPL reply) answers with STX...ETX. Its
    # leading 0x02 is the TSPL "paper jam" bit and must not be read as one.
    con = FakeConnection(responses={b"\x1b!?": ZPL_HS_REPLY})
    printer = LabelPrinter(con, 57, 32, 203, language="tspl")
    assert printer.get_status() is None


def test_tspl_reads_a_zpl_frame_split_after_stx_as_no_status():
    con = FakeConnection(responses={b"\x1b!?": [b"\x02", ZPL_HS_LINE1[1:]]})
    printer = LabelPrinter(con, 57, 32, 203, language="tspl")
    assert printer.get_status() is None


def test_tspl_lone_stx_byte_is_paper_jam():
    # Only a lone 0x02 with nothing following within the timeout is the
    # documented TSPL jam status.
    con = FakeConnection(status_byte=0x02)
    printer = LabelPrinter(con, 57, 32, 203, language="tspl")
    printer.encoder.status_timeout_s = 0.05
    status = printer.get_status()
    assert status.paper_jam and status.language == "tspl"


def test_tspl_status_complete_rules():
    enc = TSPLEncoder(57, 32)
    assert enc.status_complete(b"\x00")
    assert enc.status_complete(b"\x04")
    assert not enc.status_complete(b"\x02")
    assert enc.status_complete(b"\x02abc\x03")


# --------------------------------------------------------------------------- #
#  ~HI identification
# --------------------------------------------------------------------------- #
def test_parse_hi_real_reply():
    ident = parse_hi(ZPL_HI_REPLY)
    assert ident.model == "420B"
    assert ident.firmware == "V1.037"
    assert ident.dots_per_mm == "8.0"
    assert ident.memory == "2631KB"


@pytest.mark.parametrize("reply", [b"", b"\x00", ZPL_HS_REPLY])
def test_parse_hi_rejects_non_identification(reply):
    assert parse_hi(reply) is None
