"""TSPL encoder: job bytes, status query and status parsing for TSPL printers.

Also the historical import location of the printer classes
(``from labeljetty.printer.tspl import TSPLPrinter``); those names are now
aliases of the language-neutral classes and resolve lazily (see
``__getattr__``) to avoid an import cycle with ``label_printer``.
"""

from __future__ import annotations

from typing import Optional

from PIL import Image

from labeljetty.printer.encoders import PrinterEncoder
from labeljetty.printer.status import PrinterStatus

# TSPL real-time status query <ESC>!? — must be sent raw (no newline).
TSPL_STATUS_QUERY = b"\x1b!?"
_STX = 0x02
_ETX = b"\x03"


def tspl_quote(value: str) -> str:
    """Escape a value for a double-quoted TSPL string parameter.

    TSPL writes a literal double quote inside a quoted string as ``\\["]``;
    a bare ``"`` would end the string and break the command."""
    return str(value).replace('"', '\\["]')


class TSPLEncoder(PrinterEncoder):
    """TSPL: ``SIZE`` / ``CLS`` / ``BITMAP`` / ``PRINT`` jobs, ``<ESC>!?`` status."""

    language = "tspl"
    native_barcodes = True
    status_timeout_s = 1.0

    def __init__(self, width_mm: float, height_mm: float):
        self.width_mm = width_mm
        self.height_mm = height_mm

    # ------------------------------------------------------------------ #
    #  Job encoding
    # ------------------------------------------------------------------ #
    def size_command(self) -> str:
        return f"SIZE {self.width_mm} mm,{self.height_mm} mm\n"

    @staticmethod
    def bitmap_command(img: Image.Image, x: int = 0, y: int = 0) -> bytes:
        """``BITMAP x,y,width_bytes,height,0,<data>`` for a 1-bit image.

        Mode 0 (overwrite) with PIL's bit order unchanged: one byte per 8
        pixels, MSB first, bit 1 = white, which is what TSPL expects (verified
        on the reference printer). Only ZPL needs the bits inverted.
        """
        if img.mode != "1":
            raise ValueError("Image must be 1-bit monochrome")
        w, h = img.size
        header = f"BITMAP {x},{y},{w // 8},{h},0,".encode("ascii")
        return header + img.tobytes() + b"\n"

    def encode_image_job(self, img: Image.Image, copies: int = 1) -> bytes:
        return (
            self.size_command().encode("ascii")
            + b"CLS\n"
            + self.bitmap_command(img)
            + f"PRINT {int(copies)}\n".encode("ascii")
        )

    def encode_barcode_job(
        self,
        data: str,
        *,
        x: int,
        y: int,
        barcode_type: str,
        height: int,
        readable: bool,
        rotation: int,
        narrow_bar: int,
        wide_bar: int,
        copies: int,
        text: Optional[str] = None,
        text_y: int = 10,
    ) -> bytes:
        """A job with a native ``BARCODE`` (and optional built-in-font ``TEXT``)."""
        out = self.size_command() + "CLS\n"
        if text:
            out += f'TEXT 10,{text_y},"3",0,1,1,"{tspl_quote(text)}"\n'
        out += (
            f'BARCODE {x},{y},"{tspl_quote(barcode_type)}",{height},'
            f"{1 if readable else 0},{rotation},{narrow_bar},{wide_bar},"
            f'"{tspl_quote(data)}"\n'
        )
        out += f"PRINT {int(copies)}\n"
        return out.encode("utf-8")

    def feed(self) -> bytes:
        return b"FORMFEED\n"

    # ------------------------------------------------------------------ #
    #  Status
    # ------------------------------------------------------------------ #
    def status_query(self) -> bytes:
        return TSPL_STATUS_QUERY

    def status_complete(self, reply: bytes) -> bool:
        # A TSPL status is one byte. A leading STX (0x02) is ambiguous: alone it
        # is the "paper jam" bit, but it also starts a ZPL frame. Keep reading
        # then, until an ETX shows it is a frame or the timeout shows it was a
        # lone byte.
        if not reply:
            return False
        if reply[0] == _STX:
            return _ETX in reply
        return True

    def parse_status(self, reply: bytes) -> Optional[PrinterStatus]:
        """Decode the ``<ESC>!?`` reply.

        A reply that starts with STX and has more bytes is a ZPL frame (a
        printer in ZPL mode, or a late answer to a ZPL query), never a TSPL
        status: it returns ``None`` instead of being misread as "paper jam".
        """
        if not reply:
            return None
        if reply[0] == _STX and len(reply) > 1:
            return None
        return PrinterStatus.from_tspl_byte(reply[0])


# --------------------------------------------------------------------------- #
#  Historical names (lazy, to avoid importing label_printer at module load)
# --------------------------------------------------------------------------- #
_LEGACY = {
    "TSPLPrinter": ("labeljetty.printer.label_printer", "LabelPrinter"),
    "TSPLPrinterStatusMessage": ("labeljetty.printer.status", "PrinterStatus"),
    "JobType": ("labeljetty.printer.label_printer", "JobType"),
    "QRTextPosition": ("labeljetty.printer.label_printer", "QRTextPosition"),
    "QR_TEXT_POSITIONS": ("labeljetty.printer.label_printer", "QR_TEXT_POSITIONS"),
    "DEFAULT_FONT_PATH": ("labeljetty.printer.label_printer", "DEFAULT_FONT_PATH"),
    "TSPLPrinterConnectionUSB": ("labeljetty.printer.connection", "PrinterConnectionUSB"),
}


def __getattr__(name: str):
    if name in _LEGACY:
        import importlib

        module, attr = _LEGACY[name]
        return getattr(importlib.import_module(module), attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
