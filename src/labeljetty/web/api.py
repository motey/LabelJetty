from typing import Annotated, List, Literal, Optional
from datetime import datetime
from pathlib import Path
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path as PathParam,
    Query,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field

from labeljetty.service.worker import PrintServiceManager, WorkerStatusResponse
from labeljetty.core.db import get_session, PrintJob
from labeljetty.printer import JobType, PrinterStatus, QRTextPosition
from labeljetty.printer.actions import LanguageCheckResult
from labeljetty.service.printer_status import (
    PrinterBusyError,
    probe_printer_status,
    run_language_check,
)
from labeljetty.printer.render import render_label_png_bytes
from labeljetty.web.auth import require_access
from labeljetty.config import Config, get_config
from labeljetty.core.logging import get_logger
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

config = get_config()
log = get_logger()


fast_api_router: APIRouter = APIRouter()


# --------------------------------------------------------------------------- #
#  Request bodies
# --------------------------------------------------------------------------- #
# Content rotation, in clockwise degrees. Snapped to these four steps; the label
# format is unchanged — only the content is turned (see LabelPrinter._apply_rotation).
Rotation = Literal[0, 90, 180, 270]


class LabelOptions(BaseModel):
    label_width_mm: Optional[int] = Field(
        default=None, description="Override label width in mm (else server default)."
    )
    label_height_mm: Optional[int] = Field(
        default=None, description="Override label height in mm (else server default)."
    )
    dpi: Optional[int] = Field(default=None, description="Override DPI.")
    copies: int = Field(default=1, ge=1)


class TextPrintRequest(LabelOptions):
    text: str
    font_size: Optional[int] = Field(
        default=None, description="Fixed font size in px; auto-fits the label if omitted."
    )
    fit: Literal["fill", "width"] = Field(
        default="fill",
        description="Auto-fit mode when font_size is omitted: 'fill' grows to fill "
        "the label; 'width' sizes to the label width keeping line breaks.",
    )
    rotate: Rotation = Field(
        default=0,
        description="Rotate the text by 0/90/180/270° clockwise on the same "
        "label; auto-fit adapts to the rotated shape.",
    )


class MarkdownPrintRequest(LabelOptions):
    text: str
    fit: Literal["fill", "width"] = Field(
        default="fill", description="Auto-fit mode (see /print/text)."
    )
    rotate: Rotation = Field(
        default=0, description="Rotate the content by 0/90/180/270° clockwise."
    )


class BarcodePrintRequest(LabelOptions):
    data: str
    barcode_type: str = "128"
    text: Optional[str] = Field(
        default=None, description="Optional human text printed above the barcode."
    )


class QRCodePrintRequest(LabelOptions):
    data: str
    ecc_level: str = "M"
    text: Optional[str] = Field(
        default=None, description="Optional human text printed alongside the QR code."
    )
    text_position: QRTextPosition = Field(
        default="bottom",
        description="Where the caption goes: 'bottom' or 'top' (one line below or "
        "above the QR), 'right' or 'left' (QR as tall as the label, caption wrapped "
        "and auto-sized beside it), or 'auto' ('right' on labels at least 1.5 times "
        "wider than tall, else 'bottom'). Ignored without a caption.",
    )
    margin_mm: Optional[float] = Field(
        default=None,
        ge=0,
        le=10,
        description="Blank outer margin in mm. Default: 8 dots (1 mm at 203 dpi) "
        "with a caption; without a caption the QR fills 90% of the shorter label side.",
    )
    quiet_zone: int = Field(
        default=4,
        ge=0,
        le=4,
        description="White border around the QR in modules. 4 is the spec value; "
        "1 or 2 usually scans fine on a white label and gives a bigger QR.",
    )


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _require_worker_running() -> None:
    worker_status = PrintServiceManager.get_worker_status()
    if worker_status.status != "running":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Printing service not running (status: {worker_status.status}).",
        )


def _store_bytes(data: bytes, suffix: str) -> str:
    """Persist raw bytes to the image storage dir, return the generated filename."""
    storage_dir = Path(config.IMAGE_STORAGE_DIRECTORY)
    storage_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4()}{suffix}"
    (storage_dir / filename).write_bytes(data)
    return filename


def _store_upload(upload: UploadFile, suffix: str) -> str:
    """Persist an uploaded file to the image storage dir, return its filename."""
    return _store_bytes(upload.file.read(), suffix)


def _require_printable(job_type: JobType, params: dict) -> None:
    """Reject barcodes the configured printer language cannot print, now
    instead of as a failed job: ZPL prints barcodes as images, and not every
    TSPL barcode type has an image mapping."""
    if job_type != "barcode" or config.PRINTER_LANGUAGE == "tspl":
        return
    from labeljetty.printer.label_printer import LabelPrinter

    try:
        LabelPrinter._barcode_modules(
            params.get("data", ""), params.get("barcode_type", "128")
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{e} (printer language {config.PRINTER_LANGUAGE.upper()})",
        )


def _enqueue(
    job_type: JobType,
    *,
    opts: Optional[LabelOptions] = None,
    params: Optional[dict] = None,
    input_file_name: Optional[str] = None,
) -> PrintJob:
    """Create + persist a print job; the worker picks it up from the DB."""
    _require_worker_running()
    _require_printable(job_type, params or {})
    job = PrintJob(
        job_type=job_type,
        params=params or {},
        input_file_name=input_file_name,
        label_width_mm=opts.label_width_mm if opts else None,
        label_height_mm=opts.label_height_mm if opts else None,
        dpi=opts.dpi if opts else None,
        copies=opts.copies if opts else 1,
    )
    with get_session() as session:
        session.add(job)
        session.commit()
        session.refresh(job)
    return job


# --------------------------------------------------------------------------- #
#  Print endpoints
# --------------------------------------------------------------------------- #
@fast_api_router.post("/print/png", tags=["Print"])
async def print_png(
    access: Annotated[bool, Depends(require_access)],
    file: Annotated[UploadFile, File()],
    fit: Annotated[Literal["fit", "fill", "stretch", "original"], Form()] = "fit",
    rotate: Annotated[Rotation, Form()] = 0,
    label_width_mm: Annotated[Optional[int], Form()] = None,
    label_height_mm: Annotated[Optional[int], Form()] = None,
    dpi: Annotated[Optional[int], Form()] = None,
    copies: Annotated[int, Form()] = 1,
) -> PrintJob:
    filename = _store_upload(file, ".png")
    opts = LabelOptions(
        label_width_mm=label_width_mm,
        label_height_mm=label_height_mm,
        dpi=dpi,
        copies=copies,
    )
    return _enqueue(
        "png", opts=opts, params={"fit": fit, "rotate": rotate}, input_file_name=filename
    )


@fast_api_router.post("/print/pdf", tags=["Print"])
async def print_pdf(
    access: Annotated[bool, Depends(require_access)],
    file: Annotated[UploadFile, File()],
    page: Annotated[str, Form()] = "0",
    fit: Annotated[Literal["fit", "fill", "stretch", "original"], Form()] = "fit",
    rotate: Annotated[Rotation, Form()] = 0,
    label_width_mm: Annotated[Optional[int], Form()] = None,
    label_height_mm: Annotated[Optional[int], Form()] = None,
    dpi: Annotated[Optional[int], Form()] = None,
    copies: Annotated[int, Form()] = 1,
) -> PrintJob:
    filename = _store_upload(file, ".pdf")
    opts = LabelOptions(
        label_width_mm=label_width_mm,
        label_height_mm=label_height_mm,
        dpi=dpi,
        copies=copies,
    )
    # "all" or a page index
    page_param = page if page == "all" else int(page)
    return _enqueue(
        "pdf",
        opts=opts,
        input_file_name=filename,
        params={"page": page_param, "fit": fit, "rotate": rotate},
    )


@fast_api_router.post("/print/text", tags=["Print"])
async def print_text(
    access: Annotated[bool, Depends(require_access)],
    body: TextPrintRequest,
) -> PrintJob:
    return _enqueue(
        "text",
        opts=body,
        params={
            "text": body.text,
            "font_size": body.font_size,
            "fit": body.fit,
            "rotate": body.rotate,
        },
    )


@fast_api_router.post("/print/markdown", tags=["Print"])
async def print_markdown(
    access: Annotated[bool, Depends(require_access)],
    body: MarkdownPrintRequest,
) -> PrintJob:
    return _enqueue(
        "markdown",
        opts=body,
        params={"text": body.text, "fit": body.fit, "rotate": body.rotate},
    )


@fast_api_router.post("/print/barcode", tags=["Print"])
async def print_barcode(
    access: Annotated[bool, Depends(require_access)],
    body: BarcodePrintRequest,
) -> PrintJob:
    return _enqueue(
        "barcode",
        opts=body,
        params={
            "data": body.data,
            "barcode_type": body.barcode_type,
            "text": body.text,
        },
    )


@fast_api_router.post("/print/qrcode", tags=["Print"])
async def print_qrcode(
    access: Annotated[bool, Depends(require_access)],
    body: QRCodePrintRequest,
) -> PrintJob:
    return _enqueue(
        "qrcode",
        opts=body,
        params={
            "data": body.data,
            "ecc_level": body.ecc_level,
            "text": body.text,
            "text_position": body.text_position,
            "margin_mm": body.margin_mm,
            "quiet_zone": body.quiet_zone,
        },
    )


# --------------------------------------------------------------------------- #
#  Meta
# --------------------------------------------------------------------------- #
class VersionResponse(BaseModel):
    name: str = Field(description="Configured application name (APP_NAME).")
    version: str = Field(description="Running release version (from the git tag at build time).")


@fast_api_router.get("/version", tags=["Meta"])
async def version() -> VersionResponse:
    # Public on purpose: the web UI footer (incl. the login page) shows it, and a
    # version string is not sensitive. No `require_access` dependency.
    from labeljetty.version import get_version

    return VersionResponse(name=config.APP_NAME, version=get_version())


class UpdateResponse(BaseModel):
    current: str = Field(description="Running release version.")
    latest: Optional[str] = Field(
        default=None, description="Latest GitHub release tag, if known."
    )
    update_available: bool = Field(
        description="True when a newer release than the running one is available."
    )
    release_url: Optional[str] = Field(
        default=None, description="GitHub release page for `latest`."
    )
    checked: bool = Field(
        description="False when the update check is disabled or GitHub was unreachable."
    )


# Sync (threadpool) on purpose: check_for_update() may do a blocking GitHub call
# on a cache miss. require_access — it can trigger an outbound request.
@fast_api_router.get("/update", tags=["Meta"])
def update_info(
    access: Annotated[bool, Depends(require_access)],
) -> UpdateResponse:
    from labeljetty.update import check_for_update

    return UpdateResponse(**vars(check_for_update()))


# --------------------------------------------------------------------------- #
#  Job status
# --------------------------------------------------------------------------- #
class JobStatusResponse(BaseModel):
    job: PrintJob
    status: str


def _job_response(job: PrintJob) -> JobStatusResponse:
    return JobStatusResponse(job=job, status=job.get_status())


@fast_api_router.get("/jobs", tags=["Jobs"])
async def list_jobs(
    access: Annotated[bool, Depends(require_access)],
    limit: int = 100,
) -> List[JobStatusResponse]:
    with get_session() as session:
        stmt = select(PrintJob).order_by(PrintJob.created_at.desc()).limit(limit)
        jobs = session.exec(stmt).all()
        return [_job_response(j) for j in jobs]


@fast_api_router.get("/jobs/{job_id}", tags=["Jobs"])
async def get_job(
    access: Annotated[bool, Depends(require_access)],
    job_id: Annotated[uuid.UUID, PathParam()],
) -> JobStatusResponse:
    with get_session() as session:
        job = session.get(PrintJob, job_id)
        if job is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Job not found"
            )
        return _job_response(job)


# --------------------------------------------------------------------------- #
#  Printer / worker status
# --------------------------------------------------------------------------- #
@fast_api_router.get("/worker/status", tags=["Status"])
async def worker_status(
    access: Annotated[bool, Depends(require_access)],
) -> WorkerStatusResponse:
    return PrintServiceManager.get_worker_status()


class PrinterStatusResponse(BaseModel):
    reachable: bool = Field(description="Whether the printer's USB device was opened.")
    status_supported: bool = Field(
        description="Whether the printer answered the status query."
    )
    status: Optional[PrinterStatus] = Field(
        default=None,
        description="Decoded status, or null if the printer does not report it.",
    )
    busy: bool = Field(
        default=False,
        description="True while a print job holds the printer. The device is then "
        "not queried; `status` is the last reading, taken at `cached_at`.",
    )
    cached_at: Optional[datetime] = Field(
        default=None,
        description="When the cached `status` was read; set only when the device "
        "was not queried (busy, or held by another status read).",
    )
    language: str = Field(
        default="tspl", description="Configured printer language (PRINTER_LANGUAGE)."
    )


# Sync (threadpool) on purpose: the status query is blocking USB I/O.
@fast_api_router.get("/printer/status", tags=["Status"])
def printer_status(
    access: Annotated[bool, Depends(require_access)],
) -> PrinterStatusResponse:
    probe = probe_printer_status(config)
    if not probe.reachable:
        # Could not even open/talk to the device.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not reach printer: {probe.error}",
        )
    return PrinterStatusResponse(
        reachable=True,
        status_supported=probe.supported,
        status=probe.status,
        busy=probe.busy,
        cached_at=probe.cached_at,
        language=probe.language,
    )


# Sync (threadpool): blocking USB I/O. POST, because it sends a command to the
# printer (a harmless identify query), and it is never run automatically.
@fast_api_router.post("/printer/check-language", tags=["Status"])
def printer_check_language(
    access: Annotated[bool, Depends(require_access)],
) -> LanguageCheckResult:
    """Ask the printer whether it speaks ZPL (``~HI``) and compare that with
    the configured PRINTER_LANGUAGE. Changes nothing."""
    try:
        return run_language_check(config)
    except PrinterBusyError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not reach printer: {e}",
        )


class PrinterInfoResponse(BaseModel):
    autodetected: bool = Field(
        description="True if the device was auto-detected (PRINTER_USB unset) "
        "rather than pinned to an explicit selector."
    )
    configured_selector: Optional[str] = Field(
        default=None,
        description="The configured PRINTER_USB value, or null when auto-detecting.",
    )
    selector: str = Field(
        description="The vid:..:pid:.. selector that pins this exact device — "
        "set it as PRINTER_USB to stop relying on auto-detection."
    )
    vendor_id: str = Field(description="USB vendor id (hex, e.g. '2d37').")
    product_id: str = Field(description="USB product id (hex, e.g. '62de').")
    bus: Optional[int] = Field(default=None, description="USB bus number.")
    address: Optional[int] = Field(default=None, description="USB device address.")
    port_path: Optional[str] = Field(
        default=None, description="USB port path (e.g. '3-1-2'), stable per port."
    )
    device_path: Optional[str] = Field(
        default=None, description="Kernel device path (e.g. '/dev/bus/usb/001/004')."
    )
    serial: Optional[str] = Field(default=None, description="USB serial number, if any.")
    manufacturer: Optional[str] = Field(default=None, description="USB manufacturer string.")
    product: Optional[str] = Field(default=None, description="USB product string.")
    description: Optional[str] = Field(
        default=None, description="Human-friendly device label."
    )
    known_vendor: Optional[str] = Field(
        default=None, description="Label for a recognised printer vendor, if matched."
    )


@fast_api_router.get("/printer/info", tags=["Status"])
def printer_info(  # sync: descriptor reads are blocking USB I/O
    access: Annotated[bool, Depends(require_access)],
) -> PrinterInfoResponse:
    """USB facts about the selected printer. Resolves the device (running
    auto-discovery when PRINTER_USB is unset) but does not claim it, so it is
    safe to call while the worker is printing."""
    try:
        con = config.get_printer_connection()
    except Exception as e:
        # 0 or several candidates during auto-discovery, or a bad selector.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not resolve printer: {e}",
        )
    return PrinterInfoResponse(
        autodetected=not config.PRINTER_USB,
        configured_selector=config.PRINTER_USB,
        **con.info(),
    )


# --------------------------------------------------------------------------- #
#  Homebox push: external label service
# --------------------------------------------------------------------------- #
#  Homebox can delegate label *rendering* to an HTTP service via
#  HBOX_LABEL_MAKER_LABEL_SERVICE_URL. It issues a GET with TitleText /
#  DescriptionText / URL / Width / Height / Dpi / … and expects an image/* back.
#  We render the label with our own engine (tuned to our configured stock — the
#  same QR+text renderer as the pull module) and, by default, enqueue the print
#  as a side effect, then return the PNG.
#
#  NOTE(auth): Homebox fetches this URL with no custom headers, so it cannot
#  send a bearer token — this endpoint is intentionally outside the auth seam.
#  The planned auth session should add an optional URL-embedded token here.
@fast_api_router.get("/homebox/label", tags=["Homebox"])
async def homebox_label_service(
    TitleText: str = Query(default=""),
    DescriptionText: str = Query(default=""),
    URL: str = Query(default=""),
    # Homebox also sends Width/Height/Dpi (pixels); we render to OUR stock and
    # accept them only as informational — ignored on purpose for consistent output.
    Width: Optional[int] = Query(default=None),
    Height: Optional[int] = Query(default=None),
    Dpi: Optional[int] = Query(default=None),
):
    if not config.HOMEBOX_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    # Homebox item descriptions may contain newlines; the QR caption is a single
    # line, so collapse any run of whitespace (incl. \r\n) to single spaces. Left
    # unflattened this reaches PIL as multiline text and 500s the request (#5).
    title = " ".join(TitleText.split())
    description = " ".join(DescriptionText.split())
    caption = title
    if description:
        caption = f"{title} · {description}" if title else description
    params = {
        "data": URL or TitleText or "",
        "text": caption or None,
        "ecc_level": "M",
    }

    # Rendering is CPU work: keep it off the event loop.
    png = await run_in_threadpool(
        render_label_png_bytes,
        "qrcode",
        params,
        width_mm=config.DEFAULT_LABEL_WIDTH_MM,
        height_mm=config.DEFAULT_LABEL_HEIGHT_MM,
        dpi=config.DEFAULT_DPI,
        monochrome=config.MONOCHROME_MODE,
        language=config.PRINTER_LANGUAGE,
    )

    if config.HOMEBOX_LABEL_SERVICE_AUTOPRINT:
        # Side-effect print; never let a queue/print problem fail the image response.
        try:
            _enqueue("qrcode", params=params)
        except Exception as e:
            log.warning(f"Homebox label-service autoprint failed to enqueue: {e}")

    return Response(content=png, media_type="image/png")
