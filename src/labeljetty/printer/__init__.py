"""Label printer library: USB connection, label rendering, TSPL and ZPL encoding.

Self-contained (no dependency on the rest of the application) so it can be reused
or extracted as a standalone package.

The ``TSPL*`` names are kept as aliases of the language-neutral classes.
"""

from labeljetty.printer.connection import (
    PrinterConnectionUSB,
    PrinterWriteError,
    TSPLPrinterConnectionUSB,
)
from labeljetty.printer.encoders import PrinterEncoder, create_encoder
from labeljetty.printer.label_printer import (
    MONOCHROME_MODES,
    JobType,
    LabelPrinter,
    MonochromeMode,
    QRTextPosition,
    TSPLPrinter,
)
from labeljetty.printer.status import (
    PRINTER_LANGUAGES,
    PrinterLanguage,
    PrinterStatus,
    TSPLPrinterStatusMessage,
)

__all__ = [
    "PrinterConnectionUSB",
    "PrinterWriteError",
    "LabelPrinter",
    "PrinterStatus",
    "PrinterEncoder",
    "create_encoder",
    "PrinterLanguage",
    "PRINTER_LANGUAGES",
    "MonochromeMode",
    "MONOCHROME_MODES",
    "JobType",
    "QRTextPosition",
    # historical names
    "TSPLPrinterConnectionUSB",
    "TSPLPrinter",
    "TSPLPrinterStatusMessage",
]
