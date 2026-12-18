"""Printer-language encoders: the only place that knows TSPL or ZPL syntax.

:class:`~labeljetty.printer.label_printer.LabelPrinter` renders every label to a
1-bit PIL image and hands it to an encoder, which turns it into the bytes of one
complete print job. The encoder also owns the language's status query and its
reply parser, so a status command is never sent in the wrong language.

Adding a language means one subclass of :class:`PrinterEncoder` and one entry in
:func:`create_encoder`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, Optional

from PIL import Image

from labeljetty.printer.status import PRINTER_LANGUAGES, PrinterStatus

if TYPE_CHECKING:
    from labeljetty.printer.connection import PrinterConnectionUSB


class PrinterEncoder(ABC):
    """One printer language: job encoding plus status query and parsing."""

    #: Value of ``PRINTER_LANGUAGE`` this encoder implements.
    language: ClassVar[str]
    #: True if :meth:`LabelPrinter.print_barcode` should use printer-native
    #: barcode commands. False sends barcodes through the image path, so the
    #: printed barcode is exactly the previewed one.
    native_barcodes: ClassVar[bool] = False
    #: Total time a status read may take (all packets together), in seconds.
    status_timeout_s: ClassVar[float] = 1.0

    @abstractmethod
    def encode_image_job(self, img: Image.Image, copies: int = 1) -> bytes:
        """Bytes of one complete job that prints ``img`` ``copies`` times.

        ``img`` is mode ``"1"`` (PIL: bit 1 = white) with a width that is a
        multiple of 8, as produced by ``LabelPrinter._prepare_1bit``. The result
        is sent in one piece with ``raw=True``.
        """

    @abstractmethod
    def feed(self) -> bytes:
        """Bytes that advance the media by one blank label."""

    @abstractmethod
    def status_query(self) -> bytes:
        """The real-time status query of this language."""

    @abstractmethod
    def status_complete(self, reply: bytes) -> bool:
        """True once ``reply`` holds the whole status answer (stop reading)."""

    @abstractmethod
    def parse_status(self, reply: bytes) -> Optional[PrinterStatus]:
        """Decode a status reply; ``None`` if it is empty or not this language's."""

    def read_status(self, connection: "PrinterConnectionUSB") -> Optional[PrinterStatus]:
        """Query the printer and decode the answer (``None`` = no usable answer).

        Uses ``query_until``: stale input is drained first and the reply may
        arrive over several USB packets within ``status_timeout_s``.
        """
        reply = connection.query_until(
            self.status_query(),
            self.status_complete,
            timeout_s=self.status_timeout_s,
            raw=True,
        )
        if not reply:
            return None
        return self.parse_status(reply)


def create_encoder(
    language: str,
    *,
    width_mm: float,
    height_mm: float,
    zpl_graphic_encoding: str = "rle",
) -> PrinterEncoder:
    """The encoder for ``language`` (``"tspl"`` or ``"zpl"``)."""
    language = (language or "tspl").lower()
    if language == "tspl":
        from labeljetty.printer.tspl import TSPLEncoder

        return TSPLEncoder(width_mm=width_mm, height_mm=height_mm)
    if language == "zpl":
        from labeljetty.printer.zpl import ZPLEncoder

        return ZPLEncoder(graphic_encoding=zpl_graphic_encoding)
    raise ValueError(
        f"Unknown printer language {language!r}; expected one of "
        f"{', '.join(PRINTER_LANGUAGES)}"
    )
