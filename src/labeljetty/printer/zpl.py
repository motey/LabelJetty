"""ZPL encoder: ``^GFA`` image jobs, ``~HS`` status, ``~HI`` identification.

Every label is sent as one format whose graphic covers the whole label::

    ^XA^PW{w}^LL{h}^LH0,0^FO0,0^GFA,{total},{total},{bytes_per_row},{data}^FS^PQ{n}^XZ

ZPL II limits the byte counts of one ``^GF`` to 99999. A taller label (from
about 125 mm at 4" width) is split into horizontal bands, one
``^FO0,{y}^GFA,...^FS`` field each, stacked without gaps.

No CR/LF is inserted anywhere: ZPL generally ignores them between commands, but
clone firmware is not guaranteed to, and they must never land inside the
graphic data.

Bit polarity: PIL mode ``"1"`` stores bit 1 = white; in ``^GF`` bit 1 = black.
The bytes are inverted (XOR 0xFF) before encoding. Padding columns added to
reach a multiple of 8 are white in PIL and therefore 0 (white) here.

Graphic data encodings (``ZPL_GRAPHIC_ENCODING``):

``rle`` (default)
    ZPL's own "compressed ASCII hex": repeat counts ``G``–``Y`` (1–19) and
    ``g``–``z`` (20–400) before a hex digit, ``,`` = rest of the row white,
    ``!`` = rest of the row black, ``:`` = repeat the previous row. Part of
    ZPL II for decades and decoded row by row, so clone firmware supports it
    far more widely than Z64. Labels are mostly white, so a full-label job
    shrinks from ~2x the bitmap size (plain hex) to a few percent of it. That
    matters on the 420B: its self-test reports 128 KB free DRAM, and a 100x149
    mm label is already ~119 KB as a bitmap and ~238 KB as plain hex.
``hex``
    Plain ASCII hex, 2 characters per byte. The most compatible form; use it
    if a printer misprints ``rle`` output.
``z64``
    ``:Z64:`` + base64(zlib) + ``:`` + CRC-16. Usually the smallest, but needs
    newer firmware; unverified on clones.
"""

from __future__ import annotations

import base64
import re
import zlib
from typing import ClassVar, List, Optional, Tuple

from PIL import Image
from pydantic import BaseModel

from labeljetty.printer.encoders import PrinterEncoder
from labeljetty.printer.status import PrinterStatus

ZPL_GRAPHIC_ENCODINGS: tuple[str, ...] = ("rle", "hex", "z64")

ZPL_STATUS_QUERY = b"~HS"
# CR/LF after ~HI: ZPL ignores it outside a format, and a printer that turns
# out to speak TSPL (line based) would otherwise keep "~HI" in its line buffer
# and glue it to the first line of the next job.
ZPL_IDENTIFY_QUERY = b"~HI\r\n"
# Maximum byte count of one ^GF field (ZPL II: 1-99999).
GF_MAX_BYTES = 99_999
STX = b"\x02"
ETX = b"\x03"

# Invert every byte (PIL bit 1 = white  ->  ^GF bit 1 = black).
_INVERT = bytes(255 - i for i in range(256))

_FRAME_RE = re.compile(rb"\x02([^\x02\x03]*)\x03")


# --------------------------------------------------------------------------- #
#  ^GF data: encoding
# --------------------------------------------------------------------------- #
def image_to_gf_bytes(img: Image.Image) -> Tuple[bytes, int]:
    """``(data, bytes_per_row)`` of a 1-bit image in ``^GF`` polarity (1 = black)."""
    if img.mode != "1":
        raise ValueError("Image must be 1-bit monochrome")
    if img.width % 8:
        raise ValueError("Image width must be a multiple of 8")
    return img.tobytes().translate(_INVERT), img.width // 8


def _repeat_prefix(count: int) -> str:
    """ZPL repeat-count characters for ``count`` (1..419)."""
    high, low = divmod(count, 20)
    out = ""
    if high:
        out += chr(ord("f") + high)  # g=20 ... z=400
    if low:
        out += chr(ord("F") + low)  # G=1 ... Y=19
    return out


def _compress_run(char: str, count: int) -> str:
    out = []
    while count > 0:
        n = min(count, 419)
        out.append(char * n if n <= 2 else _repeat_prefix(n) + char)
        count -= n
    return "".join(out)


def _compress_row(row_hex: str) -> str:
    """Compress one row of hex digits (ZPL compressed ASCII)."""
    stripped = row_hex.rstrip("0")
    tail = ""
    if len(stripped) < len(row_hex):
        tail = ","  # rest of the row is 0 (white)
    else:
        stripped_f = row_hex.rstrip("F")
        if len(stripped_f) < len(row_hex) - 1:
            stripped, tail = stripped_f, "!"  # rest of the row is F (black)
    out = []
    i = 0
    while i < len(stripped):
        j = i
        while j < len(stripped) and stripped[j] == stripped[i]:
            j += 1
        out.append(_compress_run(stripped[i], j - i))
        i = j
    return "".join(out) + tail


def encode_rle(data: bytes, bytes_per_row: int) -> str:
    """ZPL compressed-ASCII form of ``data`` (rows of ``bytes_per_row``)."""
    rows = [data[i : i + bytes_per_row] for i in range(0, len(data), bytes_per_row)]
    out: List[str] = []
    previous: Optional[bytes] = None
    for row in rows:
        if previous is not None and row == previous:
            out.append(":")  # repeat previous row (never used for the first row)
        else:
            out.append(_compress_row(row.hex().upper()))
        previous = row
    return "".join(out)


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/XMODEM (poly 0x1021, init 0), the checksum after ``:Z64:`` data."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def encode_z64(data: bytes) -> str:
    b64 = base64.b64encode(zlib.compress(data, 9))
    return f":Z64:{b64.decode('ascii')}:{crc16_ccitt(b64):04X}"


def encode_graphic_data(data: bytes, bytes_per_row: int, encoding: str = "rle") -> str:
    if encoding == "hex":
        return data.hex().upper()
    if encoding == "rle":
        return encode_rle(data, bytes_per_row)
    if encoding == "z64":
        return encode_z64(data)
    raise ValueError(
        f"Unknown ZPL graphic encoding {encoding!r}; expected one of "
        f"{', '.join(ZPL_GRAPHIC_ENCODINGS)}"
    )


# --------------------------------------------------------------------------- #
#  ^GF data: decoding (tests, diagnostics)
# --------------------------------------------------------------------------- #
def _repeat_value(char: str) -> int:
    if "G" <= char <= "Y":
        return ord(char) - ord("F")
    if "g" <= char <= "z":
        return (ord(char) - ord("f")) * 20
    return 0


def decode_graphic_data(data: str | bytes, total_bytes: int, bytes_per_row: int) -> bytes:
    """Decode ``^GFA`` data (plain hex, compressed ASCII or ``:Z64:``) to bytes.

    Strict: raises ``ValueError`` on anything malformed (bad CRC, a row that
    overflows, a length that does not match ``total_bytes``), so tests catch
    encoder bugs instead of silently decoding garbage.
    """
    if isinstance(data, bytes):
        data = data.decode("ascii")
    if data.startswith(":Z64:") or data.startswith(":B64:"):
        kind = data[1:4]
        body, _, crc = data[5:].rpartition(":")
        if not body:
            raise ValueError("Z64/B64 data without CRC")
        if crc and int(crc, 16) != crc16_ccitt(body.encode("ascii")):
            raise ValueError("Z64/B64 CRC mismatch")
        raw = base64.b64decode(body)
        out = zlib.decompress(raw) if kind == "Z64" else raw
    else:
        row_chars = 2 * bytes_per_row
        rows: List[str] = []
        current: List[str] = []
        count = 0

        def finish_row():
            nonlocal current
            rows.append("".join(current))
            current = []

        for char in data:
            if char in " \r\n\t":
                continue
            repeat = _repeat_value(char)
            if repeat:
                count += repeat
                continue
            if char in "0123456789ABCDEFabcdef":
                current.append(char.upper() * (count or 1))
                count = 0
                filled = sum(len(c) for c in current)
                if filled > row_chars:
                    raise ValueError(f"row {len(rows)} overflows ({filled} > {row_chars})")
                if filled == row_chars:
                    finish_row()
            elif char in ",!":
                filled = sum(len(c) for c in current)
                current.append(("0" if char == "," else "F") * (row_chars - filled))
                finish_row()
            elif char == ":":
                if current or not rows:
                    raise ValueError("':' must follow a complete row")
                rows.append(rows[-1])
            else:
                raise ValueError(f"unexpected character {char!r} in graphic data")
        if current:
            raise ValueError("graphic data ends in the middle of a row")
        out = bytes.fromhex("".join(rows))
    if len(out) != total_bytes:
        raise ValueError(f"decoded {len(out)} bytes, expected {total_bytes}")
    return out


_GFA_RE = re.compile(rb"\^FO(\d+),(\d+)\^GFA,(\d+),(\d+),(\d+),([^\^]*)\^FS")


def parse_gfa_job(job: bytes) -> Tuple[Image.Image, dict]:
    """Extract the image from a job made by :meth:`ZPLEncoder.encode_image_job`.

    Returns ``(img, fields)``: ``img`` in PIL mode ``"1"`` polarity (so it can
    be compared directly with the input image) and the header fields
    (``total``, ``field_count``, ``bytes_per_row``, ``pw``, ``ll``, ``pq``,
    ``bands``; the counts summed over all bands, ``band_totals`` per band).
    Bands must be stacked from y=0 without gaps or overlap.
    """
    bands = list(_GFA_RE.finditer(job))
    if not bands:
        raise ValueError("no ^FO..^GFA field found")
    bprs = {int(m.group(5)) for m in bands}
    if len(bprs) != 1:
        raise ValueError(f"bands differ in bytes per row: {sorted(bprs)}")
    bpr = bprs.pop()
    data = bytearray()
    band_totals = []
    field_count = 0
    for m in bands:
        x, y = int(m.group(1)), int(m.group(2))
        total, count = int(m.group(3)), int(m.group(4))
        if x != 0 or y != len(data) // bpr:
            raise ValueError(f"band at {x},{y} does not continue the image")
        data += decode_graphic_data(m.group(6), total, bpr)
        band_totals.append(total)
        field_count += count
    height = len(data) // bpr
    img = Image.frombytes("1", (bpr * 8, height), bytes(data).translate(_INVERT))

    def _num(cmd: bytes) -> Optional[int]:
        m = re.search(rb"\^" + cmd + rb"(\d+)", job)
        return int(m.group(1)) if m else None

    return img, {
        "total": len(data),
        "field_count": field_count,
        "bytes_per_row": bpr,
        "pw": _num(b"PW"),
        "ll": _num(b"LL"),
        "pq": _num(b"PQ"),
        "bands": len(bands),
        "band_totals": band_totals,
    }


# --------------------------------------------------------------------------- #
#  Replies: ~HS and ~HI
# --------------------------------------------------------------------------- #
def split_frames(reply: bytes) -> List[str]:
    """The STX…ETX framed strings in ``reply`` (garbage around them ignored)."""
    return [m.decode("ascii", "replace").strip() for m in _FRAME_RE.findall(reply)]


def _is_hs_line(fields: List[str], count: int) -> bool:
    return len(fields) == count and all(f.strip().isdigit() for f in fields)


def _hs_lines(reply: bytes) -> Tuple[Optional[List[str]], Optional[List[str]], Optional[List[str]]]:
    """Pick the three ``~HS`` strings out of a reply by their shape.

    String 1 has 12 numeric fields, string 2 has 11, string 3 has 2. Matching
    by shape instead of position means a stray frame (a late ``~HI`` answer,
    say) can never be read as status."""
    line1 = line2 = line3 = None
    for frame in split_frames(reply):
        fields = [f.strip() for f in frame.split(",")]
        if _is_hs_line(fields, 12):
            line1 = fields
        elif _is_hs_line(fields, 11):
            line2 = fields
        elif _is_hs_line(fields, 2):
            line3 = fields
    return line1, line2, line3


def hs_reply_complete(reply: bytes) -> bool:
    return all(line is not None for line in _hs_lines(reply))


def parse_hs(reply: bytes) -> Optional[PrinterStatus]:
    """Decode a ``~HS`` (host status) reply into :class:`PrinterStatus`.

    String 1 ``aaa,b,c,dddd,eee,f,g,h,iii,j,k,l``: b paper out, c pause,
    dddd label length (dots), eee formats in the receive buffer, f buffer full,
    j corrupt RAM, k under temperature, l over temperature.
    String 2 ``mmm,n,o,p,q,r,s,t,uuuuuuuu,v,www``: o head up, p ribbon out,
    uuuuuuuu labels remaining in the batch.

    Returns ``None`` without string 1. Without string 2 (a partial reply),
    head-open and ribbon-out are reported as False. ``~HS`` has no "printing"
    flag; it is derived from formats waiting in the buffer only. "Labels
    remaining" is reported but not used: the 420B clone (firmware 1.037)
    answers 00273504 there while idle. "Paper jam" does not exist in ``~HS``
    and is always False.
    """
    line1, line2, _line3 = _hs_lines(reply)
    if line1 is None:
        return None

    def flag(value: str) -> bool:
        return value.strip() == "1"

    paper_out = flag(line1[1])
    paused = flag(line1[2])
    label_length = int(line1[3])
    formats = int(line1[4])
    buffer_full = flag(line1[5])
    corrupt_ram = flag(line1[9])
    under_temp = flag(line1[10])
    over_temp = flag(line1[11])

    head_up = ribbon_out = False
    labels_remaining: Optional[int] = None
    if line2 is not None:
        head_up = flag(line2[2])
        ribbon_out = flag(line2[3])
        labels_remaining = int(line2[8])

    printing = formats > 0
    other_error = corrupt_ram or over_temp
    ready = not (
        paper_out
        or paused
        or head_up
        or ribbon_out
        or other_error
        or buffer_full
        or printing
    )
    raw = " | ".join(frame for frame in split_frames(reply))
    return PrinterStatus(
        ready=ready,
        head_opened=head_up,
        paper_jam=False,
        paper_empty=paper_out,
        ribbon_empty=ribbon_out,
        paused=paused,
        printing=printing,
        other_error=other_error,
        raw_status_byte=None,
        raw_response=raw,
        language="zpl",
        buffer_full=buffer_full,
        over_temperature=over_temp,
        under_temperature=under_temp,
        corrupt_ram=corrupt_ram,
        formats_in_buffer=formats,
        labels_remaining=labels_remaining,
        label_length_dots=label_length,
    )


class ZPLIdentity(BaseModel):
    """Decoded ``~HI`` reply, e.g. ``420B,V1.037,8.0,2631KB``."""

    model: Optional[str] = None
    firmware: Optional[str] = None
    dots_per_mm: Optional[str] = None
    memory: Optional[str] = None
    raw: str


def parse_hi(reply: bytes) -> Optional[ZPLIdentity]:
    """Decode a ``~HI`` reply; ``None`` if it holds no framed answer."""
    for frame in split_frames(reply):
        fields = [f.strip() for f in frame.split(",")]
        if _is_hs_line(fields, 12) or _is_hs_line(fields, 11) or _is_hs_line(fields, 2):
            continue  # a stray ~HS line, not an identification
        padded = fields + [None] * (4 - len(fields))
        return ZPLIdentity(
            model=padded[0] or None,
            firmware=padded[1],
            dots_per_mm=padded[2],
            memory=padded[3],
            raw=frame,
        )
    return None


# --------------------------------------------------------------------------- #
#  Encoder
# --------------------------------------------------------------------------- #
class ZPLEncoder(PrinterEncoder):
    """ZPL: whole-label ``^GFA`` jobs, ``~HS`` status."""

    language = "zpl"
    native_barcodes = False
    # Up to three framed strings, possibly in several packets.
    status_timeout_s: ClassVar[float] = 1.5

    def __init__(self, graphic_encoding: str = "rle"):
        if graphic_encoding not in ZPL_GRAPHIC_ENCODINGS:
            raise ValueError(
                f"Unknown ZPL graphic encoding {graphic_encoding!r}; expected one "
                f"of {', '.join(ZPL_GRAPHIC_ENCODINGS)}"
            )
        self.graphic_encoding = graphic_encoding

    def encode_image_job(self, img: Image.Image, copies: int = 1) -> bytes:
        data, bpr = image_to_gf_bytes(img)
        rows_per_band = max(1, GF_MAX_BYTES // bpr)
        fields = []
        for y in range(0, img.height, rows_per_band):
            band = data[y * bpr:(y + rows_per_band) * bpr]
            total = len(band)
            graphic = encode_graphic_data(band, bpr, self.graphic_encoding)
            fields.append(f"^FO0,{y}^GFA,{total},{total},{bpr},{graphic}^FS")
        return (
            f"^XA^PW{img.width}^LL{img.height}^LH0,0"
            + "".join(fields)
            + f"^PQ{max(1, int(copies))}^XZ"
        ).encode("ascii")

    def feed(self) -> bytes:
        # ~PH "slew to home": feeds to the next label. Unverified on the 420B.
        return b"~PH"

    def status_query(self) -> bytes:
        return ZPL_STATUS_QUERY

    def status_complete(self, reply: bytes) -> bool:
        return hs_reply_complete(reply)

    def parse_status(self, reply: bytes) -> Optional[PrinterStatus]:
        return parse_hs(reply)
