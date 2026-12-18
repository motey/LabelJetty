"""Explicit device actions (run on user request, never automatically).

Each action is a plain function of an open connection, so it does not care who
runs it: today the web handler (under the cross-process device lock), later a
control job in the print worker, should actions with side effects (resetting
the printer, switching its language) be added. None of these actions change
the printer's state or LabelJetty's settings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Optional

from pydantic import BaseModel

from labeljetty.printer.zpl import ZPL_IDENTIFY_QUERY, parse_hi

if TYPE_CHECKING:
    from labeljetty.printer.connection import PrinterConnectionUSB

LANGUAGE_CHECK_TIMEOUT_S = 1.5


class LanguageCheckResult(BaseModel):
    """Outcome of :func:`check_printer_language`."""

    configured: str
    #: "zpl" if the printer answered ~HI. TSPL cannot be detected: the
    #: reference printer never answers TSPL queries in TSPL mode.
    detected: Optional[Literal["zpl"]] = None
    #: True/False when the result is certain, None when it cannot be decided.
    matches: Optional[bool] = None
    level: Literal["ok", "warn", "error"]
    message: str
    model: Optional[str] = None
    firmware: Optional[str] = None
    raw_response: Optional[str] = None


def check_printer_language(
    connection: "PrinterConnectionUSB",
    configured: str,
    timeout_s: Optional[float] = None,
) -> LanguageCheckResult:
    """Send ZPL ``~HI`` (identify) and compare the answer with ``configured``.

    A framed answer means the printer is in ZPL mode. No answer is consistent
    with TSPL mode (or a printer that answers nothing at all). Does not change
    anything; the caller decides what to tell the user.
    """
    reply = connection.query_until(
        ZPL_IDENTIFY_QUERY,
        lambda r: parse_hi(r) is not None,
        timeout_s=LANGUAGE_CHECK_TIMEOUT_S if timeout_s is None else timeout_s,
        raw=True,
    )
    ident = parse_hi(reply)
    raw = reply.decode("latin-1") if reply else None
    configured = (configured or "tspl").lower()

    if ident is not None:
        who = ", ".join(
            part for part in (ident.model, ident.firmware and f"firmware {ident.firmware}") if part
        )
        if configured == "zpl":
            return LanguageCheckResult(
                configured=configured, detected="zpl", matches=True, level="ok",
                message=f"The printer answers in ZPL ({who}). This matches the "
                "configured language.",
                model=ident.model, firmware=ident.firmware, raw_response=raw,
            )
        return LanguageCheckResult(
            configured=configured, detected="zpl", matches=False, level="error",
            message=f"The printer answers in ZPL ({who}), but the configured "
            f"language is {configured.upper()}. Set the printer language to ZPL; "
            "LabelJetty does not switch the printer's mode.",
            model=ident.model, firmware=ident.firmware, raw_response=raw,
        )

    if configured == "zpl":
        return LanguageCheckResult(
            configured=configured, detected=None, matches=None, level="warn",
            message="The printer did not answer the ZPL identify query (~HI), but "
            "the configured language is ZPL. It is probably in TSPL mode (or does "
            "not answer queries at all). Labels sent in ZPL would then be ignored.",
            raw_response=raw,
        )
    return LanguageCheckResult(
        configured=configured, detected=None, matches=None, level="ok",
        message="The printer did not answer in ZPL, which fits the configured "
        "language TSPL. (TSPL itself cannot be confirmed: these printers do not "
        "answer TSPL queries.)",
        raw_response=raw,
    )
