"""Language-neutral printer status.

Both backends map their native status reply onto the same boolean fields, so the
worker, the API, the web UI and stored job rows never need to know which
language the printer speaks:

- TSPL: the single byte answered to ``<ESC>!?`` (see ``tspl.py``).
- ZPL:  the three ``~HS`` host-status strings (see ``zpl.py``).

Rows stored before ZPL existed (``printer_status_on_finished`` in SQLite) carry
only the boolean fields and ``raw_status_byte``; every newer field is optional,
so they still load.
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel

PrinterLanguage = Literal["tspl", "zpl"]
PRINTER_LANGUAGES: tuple[str, ...] = ("tspl", "zpl")


class PrinterStatus(BaseModel):
    """Decoded printer status (same fields for every printer language)."""

    ready: bool
    head_opened: bool
    paper_jam: bool
    paper_empty: bool
    ribbon_empty: bool
    paused: bool
    printing: bool
    other_error: bool
    # TSPL: the raw status byte. ``None`` for ZPL (it has no such byte).
    raw_status_byte: Optional[int] = None
    # The undecoded reply, for diagnostics (TSPL: hex of the byte, ZPL: the
    # ~HS strings). ``None`` on rows stored before this field existed.
    raw_response: Optional[str] = None
    # Which language produced this status. ``None`` on old (TSPL-era) rows.
    language: Optional[PrinterLanguage] = None

    # ZPL ~HS extras. ``None`` when the language does not report them.
    buffer_full: Optional[bool] = None
    over_temperature: Optional[bool] = None
    under_temperature: Optional[bool] = None
    corrupt_ram: Optional[bool] = None
    formats_in_buffer: Optional[int] = None
    labels_remaining: Optional[int] = None
    label_length_dots: Optional[int] = None

    @property
    def error(self) -> bool:
        """True if the printer reports a fault that blocks printing."""
        return (
            self.head_opened
            or self.paper_jam
            or self.paper_empty
            or self.ribbon_empty
            or self.other_error
        )

    def error_message(self) -> Optional[str]:
        """Human-readable problem summary, or ``None`` when the printer is fine."""
        if self.ready and not self.error:
            return None

        errors: List[str] = []
        if self.head_opened:
            errors.append("Print head open")
        if self.paper_jam:
            errors.append("Paper jam detected")
        if self.paper_empty:
            errors.append("Paper/label out")
        if self.ribbon_empty:
            errors.append("Ribbon out")
        if self.over_temperature:
            errors.append("Print head too hot")
        if self.corrupt_ram:
            errors.append("Printer memory corrupt")
        if self.paused:
            errors.append("Printer paused")
        if self.buffer_full:
            errors.append("Receive buffer full")
        if self.other_error and not errors:
            errors.append("Unknown error")
        if not self.ready and not errors:
            if self.printing:
                return None  # busy, not a problem
            errors.append("Printer not ready")

        return "; ".join(errors) if errors else "Unknown status"

    # ------------------------------------------------------------------ #
    #  TSPL byte decoding (kept here for the historical API)
    # ------------------------------------------------------------------ #
    @classmethod
    def from_tspl_byte(cls, response: int | bytes) -> "PrinterStatus":
        """Decode the TSPL real-time status byte (answer to ``<ESC>!?``).

        Byte map (TSPL/TSPL2 programming manual): 0x00 ready, 0x01 head opened,
        0x02 paper jam, 0x04 out of paper, 0x08 out of ribbon, 0x10 pause,
        0x20 printing, 0x80 other error. The bits combine (0x05 = out of
        paper + head opened). ``bytes`` input uses the first byte; deciding
        whether a reply is a TSPL status byte at all is the encoder's job.
        """
        status_byte = int(response[0]) if isinstance(response, (bytes, bytearray)) else int(response)
        return cls(
            ready=(status_byte == 0),
            head_opened=bool(status_byte & 0x01),
            paper_jam=bool(status_byte & 0x02),
            paper_empty=bool(status_byte & 0x04),
            ribbon_empty=bool(status_byte & 0x08),
            paused=bool(status_byte & 0x10),
            printing=bool(status_byte & 0x20),
            other_error=bool(status_byte & 0x80),
            raw_status_byte=status_byte,
            raw_response=f"{status_byte:02x}",
            language="tspl",
        )

    # Historical name used by callers and tests of TSPLPrinterStatusMessage.
    from_raw_response = from_tspl_byte

    @classmethod
    def ready_status(cls, language: Optional[str] = None) -> "PrinterStatus":
        """A synthetic all-clear status (dry-run mode)."""
        return cls(
            ready=True,
            head_opened=False,
            paper_jam=False,
            paper_empty=False,
            ribbon_empty=False,
            paused=False,
            printing=False,
            other_error=False,
            raw_status_byte=0 if language in (None, "tspl") else None,
            language=language,
        )


# Historical name: the model used to be TSPL-only.
TSPLPrinterStatusMessage = PrinterStatus
