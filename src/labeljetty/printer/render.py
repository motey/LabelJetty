"""Headless label rendering.

Renders any supported job type to a PIL image / PNG bytes **without** a printer
connection, by driving the same ``LabelPrinter.build_*`` methods the print path
uses (independent of the printer language). This is the single source of truth for:

  - the web UI label **preview**, and
  - the Homebox **push** endpoint (which must return an ``image/*`` to Homebox).

Because it reuses the printer's build methods, a preview reflects what will
actually be printed (same fonts, layout, auto-fit and 1-bit conversion). Pass
the same ``monochrome`` mode the worker uses (``MONOCHROME_MODE``). Barcodes
match the print exactly for ZPL; TSPL prints them with native commands.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Dict, Optional

from PIL import Image

from labeljetty.printer.label_printer import JobType, LabelPrinter


def _printer(
    width_mm: int, height_mm: int, dpi: int, monochrome: str = "auto", language: str = "tspl"
) -> LabelPrinter:
    """A connection-less printer instance usable only for rendering."""
    return LabelPrinter(
        connection=None,
        label_width_mm=width_mm,
        label_height_mm=height_mm,
        dpi=dpi,
        dry_run_mode=True,
        language=language,
        monochrome=monochrome,
    )


def render_label_image(
    job_type: JobType,
    params: Optional[Dict[str, Any]] = None,
    *,
    width_mm: int,
    height_mm: int,
    dpi: int,
    input_file_path: Optional[Path] = None,
    monochrome: str = "auto",
    language: str = "tspl",
) -> Image.Image:
    """Render a job to a 1-bit, label-sized PIL image (exactly what would print).

    The label geometry (``width_mm``/``height_mm``/``dpi``) and ``monochrome``
    mode are passed in — callers resolve their own defaults — so this module
    stays free of any config import. ``language`` matters for barcodes only:
    ZPL prints the barcode image shown here, TSPL draws barcodes natively, so
    its preview is an approximation (Code 128 for types without an image
    mapping, as before).
    """
    params = params or {}
    printer = _printer(width_mm, height_mm, dpi, monochrome, language)
    rotate = params.get("rotate", 0)

    if job_type == "png":
        if input_file_path is None:
            raise ValueError("png preview requires an input file")
        img = printer.build_png_image(
            str(input_file_path),
            fit=params.get("fit", "fit"),
            margin_mm=params.get("margin_mm", 0.0),
            rotate=rotate,
        )
    elif job_type == "pdf":
        if input_file_path is None:
            raise ValueError("pdf preview requires an input file")
        img = printer.build_pdf_image(
            str(input_file_path),
            page=params.get("page", 0),
            fit=params.get("fit", "fit"),
            margin_mm=params.get("margin_mm", 0.0),
            rotate=rotate,
        )
    elif job_type == "text":
        img = printer.build_text_image(
            params.get("text", ""),
            font_size=params.get("font_size"),
            fit=params.get("fit", "fill"),
            rotate=rotate,
        )
    elif job_type == "markdown":
        img = printer.build_markdown_image(
            params.get("text", ""), fit=params.get("fit", "fill"), rotate=rotate
        )
    elif job_type == "barcode":
        img = printer.build_barcode_image(
            params.get("data", ""),
            barcode_type=params.get("barcode_type", "128"),
            text=params.get("text"),
            approximate=printer.encoder.native_barcodes,
        )
    elif job_type == "qrcode":
        # Jobs stored before these options existed lack the keys: the defaults
        # reproduce the old layout.
        if params.get("text"):
            img = printer.build_qrcode_with_text_image(
                params.get("data", ""),
                text=params["text"],
                text_position=params.get("text_position") or "bottom",
                ecc_level=params.get("ecc_level", "M"),
                border=params.get("quiet_zone", 4),
                margin_mm=params.get("margin_mm"),
            )
        else:
            img = printer.build_qrcode_image(
                params.get("data", ""),
                ecc_level=params.get("ecc_level", "M"),
                border=params.get("quiet_zone", 4),
                margin_mm=params.get("margin_mm"),
            )
    else:
        raise ValueError(f"Unknown job_type for preview: {job_type}")

    return printer._prepare_1bit(img)


def render_label_png_bytes(
    job_type: JobType,
    params: Optional[Dict[str, Any]] = None,
    *,
    width_mm: int,
    height_mm: int,
    dpi: int,
    input_file_path: Optional[Path] = None,
    monochrome: str = "auto",
    language: str = "tspl",
) -> bytes:
    """Render a job and return PNG-encoded bytes (for HTTP responses)."""
    img = render_label_image(
        job_type,
        params,
        width_mm=width_mm,
        height_mm=height_mm,
        dpi=dpi,
        input_file_path=input_file_path,
        monochrome=monochrome,
        language=language,
    )
    buf = io.BytesIO()
    # Convert 1-bit → for broad browser compatibility keep as PNG (mode "1" is fine).
    img.save(buf, format="PNG")
    return buf.getvalue()
