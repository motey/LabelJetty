"""Language-neutral label printer: renders labels, delegates the wire format.

:class:`LabelPrinter` turns every job (text, markdown, PNG, PDF, QR, barcode,
test pattern) into a 1-bit, label-sized PIL image with the ``build_*`` methods,
then hands it to the encoder of the configured printer language
(:mod:`labeljetty.printer.tspl` or :mod:`labeljetty.printer.zpl`), which
produces the bytes of one complete job. Status queries go through the same
encoder, so a status command is never sent in the wrong language.

``TSPLPrinter`` (in :mod:`labeljetty.printer.tspl` and the package) is the
historical name of this class and defaults to TSPL, so existing callers keep
working unchanged.
"""

import re
import sys
from typing import List, Optional, Union, IO, Literal
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, _typing
from labeljetty.printer.connection import PrinterConnectionUSB
from labeljetty.printer.encoders import PrinterEncoder, create_encoder
from labeljetty.printer.status import PrinterStatus

DEFAULT_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

# The set of renderer kinds the library/service can produce. Lives here (the
# library) rather than in the persistence layer so the printer package stays
# free of any internal dependency.
JobType = Literal["png", "pdf", "text", "markdown", "barcode", "qrcode"]

# Where a QR code's caption goes relative to the QR. "bottom"/"top" stack them
# vertically (caption below/above), "right"/"left" put them side by side (caption
# right of the QR, i.e. QR on the left, and the mirror). "auto" picks "right" on
# labels clearly wider than tall and "bottom" otherwise.
QRTextPosition = Literal["bottom", "top", "right", "left", "auto"]
QR_TEXT_POSITIONS: tuple[str, ...] = ("bottom", "top", "right", "left", "auto")

# Outer margin of QR labels when no ``margin_mm`` is given (the historical fixed
# value; 1 mm at 203 dpi). Kept as the default so existing labels do not change.
QR_DEFAULT_MARGIN_PX = 8
# Minimum white space between the QR's dark modules and its caption. The quiet
# zone counts towards it, so with the default quiet zone of 4 modules this
# rarely adds anything.
QR_CAPTION_GAP_MM = 1.0
# "auto" text position: side by side once the label is at least this much wider
# than tall.
QR_AUTO_HORIZONTAL_RATIO = 1.5
# Side by side: the QR takes at most this share of the usable width, so the
# caption keeps some room on square labels.
QR_SIDE_MAX_WIDTH_FRACTION = 0.6


# How images that are not already 1-bit become 1-bit (MONOCHROME_MODE):
# "auto" thresholds sources that are essentially black and white (shipping
# labels, barcodes, documents) and dithers everything else (photos);
# "dither" / "threshold" force one method.
MonochromeMode = Literal["auto", "dither", "threshold"]
MONOCHROME_MODES: tuple[str, ...] = ("auto", "dither", "threshold")

# Key in ``Image.info`` under which the label builders record whether the
# *source* image was black and white. Detection has to look at the source:
# after resampling to the label (even 456 -> 455 px) a pure black-and-white
# image is full of gray edge pixels and can no longer be told from a photo.
BILEVEL_INFO_KEY = "labeljetty.bilevel"

# Black-and-white detection thresholds (see ``looks_bilevel``).
_DARK_MAX = 64  # gray < 64 counts as black
_LIGHT_MIN = 192  # gray >= 192 counts as white
_BILEVEL_MAX_PURE_MID = 0.005  # at most 0.5 % gray pixels: plain black and white
_BILEVEL_MAX_MID = 0.15  # more than 15 % gray pixels: never black and white
_BILEVEL_MIN_EDGE_SHARE = 0.9  # >= 90 % of gray pixels are anti-aliased edges
_BILEVEL_ANALYSIS_MAX_PIXELS = 4_000_000


def looks_bilevel(img: Image.Image) -> bool:
    """True if ``img`` is essentially black and white (and should be
    thresholded, not dithered).

    Plain black-and-white images (≤ 0.5 % gray pixels) qualify directly.
    Otherwise the gray pixels must be anti-aliasing: at most 15 % of the image,
    and at least 90 % of them must have both a black and a white pixel within
    two pixels. Smoothly shaded areas (photos, gradients) fail that test even
    on a white background. Measured: anti-aliased text 0.97–1.0 edge share,
    photos 0.0.
    """
    if img.mode == "1":
        return True
    gray = _flatten(img).convert("L")
    if gray.width * gray.height > _BILEVEL_ANALYSIS_MAX_PIXELS:
        # NEAREST keeps the original pixel values (no new gray from averaging).
        factor = ((gray.width * gray.height) / _BILEVEL_ANALYSIS_MAX_PIXELS) ** 0.5
        gray = gray.resize(
            (max(1, int(gray.width / factor)), max(1, int(gray.height / factor))),
            Image.Resampling.NEAREST,
        )
    total = gray.width * gray.height
    hist = gray.histogram()
    mid = sum(hist[_DARK_MAX:_LIGHT_MIN])
    if mid <= total * _BILEVEL_MAX_PURE_MID:
        return True
    if mid > total * _BILEVEL_MAX_MID:
        return False

    def mask(src: Image.Image, test) -> Image.Image:
        return src.point(lambda v: 255 if test(v) else 0).convert("1")

    mid_mask = mask(gray, lambda v: _DARK_MAX <= v < _LIGHT_MIN)
    near_dark = mask(gray.filter(ImageFilter.MinFilter(5)), lambda v: v < _DARK_MAX)
    near_light = mask(gray.filter(ImageFilter.MaxFilter(5)), lambda v: v >= _LIGHT_MIN)
    edge = ImageChops.logical_and(ImageChops.logical_and(mid_mask, near_dark), near_light)
    edge_pixels = edge.convert("L").histogram()[255]
    return edge_pixels >= mid * _BILEVEL_MIN_EDGE_SHARE


def _flatten(img: Image.Image) -> Image.Image:
    """Composite images with transparency onto white.

    A plain ``convert("L")`` drops the alpha channel and turns transparent
    pixels into whatever color they carry, usually black."""
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")
    return img


class LabelPrinter:
    """Label printer for TSPL or ZPL printers.

    Every ``print_*`` method renders the label with the matching ``build_*``
    method, converts it to 1 bit (:meth:`_prepare_1bit`) and sends one job
    encoded by the language's encoder. Exception: TSPL barcodes use the
    printer's native ``BARCODE`` command (historical behaviour); ZPL barcodes
    go through the image path, so print and preview match.
    """

    def __init__(
        self,
        connection: Union[PrinterConnectionUSB, None],
        label_width_mm: int = 100,
        label_height_mm: int = 30,
        dpi: int = 203,
        dry_run_mode: bool = False,
        language: str = "tspl",
        zpl_graphic_encoding: str = "rle",
        monochrome: str = "auto",
    ):
        """
        Args:
            connection: An open (or openable) USB connection, or ``None`` for
                rendering/dry-run only.
            label_width_mm, label_height_mm, dpi: Label geometry.
            dry_run_mode: Print the job bytes to stdout instead of sending.
            language: Printer language, ``"tspl"`` or ``"zpl"``.
            zpl_graphic_encoding: ``^GFA`` data encoding for ZPL (``"rle"``,
                ``"hex"`` or ``"z64"``, see :mod:`labeljetty.printer.zpl`).
            monochrome: ``"auto"``, ``"dither"`` or ``"threshold"``; how
                grayscale/color images become 1-bit (see :meth:`_prepare_1bit`).
        """
        if monochrome not in MONOCHROME_MODES:
            raise ValueError(
                f"Unknown monochrome mode {monochrome!r}; expected one of "
                f"{', '.join(MONOCHROME_MODES)}"
            )

        self.connection: PrinterConnectionUSB = connection
        self.width_mm = label_width_mm
        self.height_mm = label_height_mm
        self.dpi = dpi
        self.dry_run_mode: bool = dry_run_mode
        self.monochrome: str = monochrome
        self.encoder: PrinterEncoder = create_encoder(
            language,
            width_mm=label_width_mm,
            height_mm=label_height_mm,
            zpl_graphic_encoding=zpl_graphic_encoding,
        )
        self.language: str = self.encoder.language

        # Compute pixel size of the label
        self.width_px = int((label_width_mm / 25.4) * dpi)
        self.height_px = int((label_height_mm / 25.4) * dpi)

    # ------------------------------------------------------------ #
    #  Low-level send function
    # ------------------------------------------------------------ #
    def _send(self, data: str | bytes, raw: bool = False):
        if self.dry_run_mode:
            self._dry_run_print(data)
            return
        self.connection.send(data, raw=raw)

    def _send_job(self, job: bytes):
        """Send one complete, encoder-built job in a single raw write.

        Raw, because the line-oriented path strips newlines at both ends,
        which would corrupt bitmap data that starts or ends with 0x0A."""
        self._send(job, raw=True)

    @staticmethod
    def _dry_run_print(data: str | bytes):
        """Dry run: print text jobs (ZPL, TSPL commands) readably and binary
        data (TSPL bitmaps) as a short repr."""
        if isinstance(data, bytes):
            try:
                text = data.decode("ascii")
            except UnicodeDecodeError:
                text = None
            if text is None or not all(c.isprintable() or c in "\r\n" for c in text):
                sys.stdout.write(f"<{len(data)} bytes> {data[:200]!r}...\n")
                return
            data = text
        print(data)

    def _send_many(self, data: Union[List[str], tuple[str, ...]]):
        if self.dry_run_mode:
            print(data)
            return
        self.connection.send_many(data)

    # ------------------------------------------------------------ #
    #  Basic commands
    # ------------------------------------------------------------ #

    def formfeed(self):
        """Advance to the next label (TSPL ``FORMFEED``, ZPL ``~PH``)."""
        self._send(self.encoder.feed(), raw=True)

    def _require_tspl(self, what: str):
        if self.language != "tspl":
            raise NotImplementedError(
                f"{what} is a TSPL command; this printer is set to "
                f"{self.language.upper()}"
            )

    def cls(self):
        """Clear image buffer (TSPL only)."""
        self._require_tspl("CLS")
        self._send("CLS\n")

    def print_label(self, copies=1):
        """Print out current buffered image (TSPL only)."""
        self._require_tspl("PRINT")
        self._send(f"PRINT {copies}\n")

    def set_reference_point(self, x: int = 0, y: int = 0):
        """
        Set the reference point (origin) for label printing.

        Args:
            x: X-axis reference point in dots (default: 0)
            y: Y-axis reference point in dots (default: 0)

        By default, many printers center content. Setting this to 0,0
        will align content to the top-left corner of the label.
        """
        self._require_tspl("REFERENCE")
        self._send(f"REFERENCE {x},{y}\n")

    def set_shift(self, dots: int = 0):
        """
        Set vertical shift of the print position.

        Args:
            dots: Negative values move content up, positive moves down
        """
        self._require_tspl("SHIFT")
        self._send(f"SHIFT {dots}\n")

    def set_direction(self, direction: int = 0):
        """
        Set print direction.
        0 = no mirror, 1 = mirror
        """
        self._require_tspl("DIRECTION")
        self._send(f"DIRECTION {direction}\n")

    def get_status(self) -> Optional[PrinterStatus]:
        """Query the live printer status in the configured language.

        TSPL sends ``<ESC>!?`` (one status byte back), ZPL sends ``~HS`` (three
        framed strings back). Stale input is drained first; the reply may span
        several USB packets.

        Returns ``None`` when the printer does not answer. Many cheap clones
        never reply to status queries — callers must treat ``None`` as "status
        unavailable" rather than an error, so printing is never blocked by an
        unreadable status (see ``is_ready``).
        """
        if self.dry_run_mode:
            return PrinterStatus.ready_status(self.language)
        return self.encoder.read_status(self.connection)

    def is_ready(self) -> bool:
        """
        Check if the printer is ready to accept new print jobs.

        If the printer does not report status at all (``get_status`` is
        ``None``), we cannot know — assume ready so printing isn't blocked.
        """
        status = self.get_status()
        if status is None:
            return True
        return status.ready and not status.error

    def wait_until_ready(self, timeout: float = 30, poll_interval: float = 0.5) -> bool:
        """
        Wait until printer is ready.

        Args:
            timeout: Maximum time to wait in seconds
            poll_interval: Time between status checks in seconds

        Returns:
            bool: True if printer became ready, False if timeout
        """
        import time

        start_time = time.time()

        while time.time() - start_time < timeout:
            if self.is_ready():
                return True
            time.sleep(poll_interval)

        return False

    def get_error_message(
        self, status: Optional[PrinterStatus] = None
    ) -> str | None:
        """
        Human-readable error message for ``status`` (queried if not given), or
        ``None`` if the printer is fine or does not report its status.

        Pass a status you already have to avoid a second query whose answer
        could disagree with the first.
        """
        if status is None:
            status = self.get_status()
        if status is None:
            return None
        return status.error_message()

    # ------------------------------------------------------------ #
    # Convert PIL image → TSPL BITMAP command
    # ------------------------------------------------------------ #

    def _bitmap_tspl(self, img: Image.Image, x=0, y=0):
        """Convert a 1-bit Pillow image into TSPL BITMAP command bytes."""
        from labeljetty.printer.tspl import TSPLEncoder

        return TSPLEncoder.bitmap_command(img, x, y)

    def _set_size(self):
        """Send the SIZE command for the configured label dimensions (TSPL only)."""
        self._require_tspl("SIZE")
        self._send(f"SIZE {self.width_mm} mm,{self.height_mm} mm\n")

    def _use_threshold(self, img: Image.Image) -> bool:
        """Threshold (True) or dither (False) this image? See ``monochrome``."""
        if self.monochrome == "threshold":
            return True
        if self.monochrome == "dither":
            return False
        tagged = img.info.get(BILEVEL_INFO_KEY)
        if tagged is not None:
            return bool(tagged)
        return looks_bilevel(img)

    def _prepare_1bit(self, img: Image.Image) -> Image.Image:
        """Convert an image to 1-bit and pad its width to a multiple of 8.

        This is exactly what is sent to the printer, for both languages. Images
        that are essentially black and white (``monochrome="auto"`` and the
        source passed :func:`looks_bilevel`, e.g. a shipping label with
        barcodes) get a hard threshold at 50 % gray, so bar edges stay sharp;
        everything else (photos) gets Floyd–Steinberg dithering. The width is
        padded with white to a multiple of 8, as TSPL ``BITMAP`` and ZPL
        ``^GF`` both need whole bytes per row. Shared by the print pipeline and
        the headless preview renderer so a preview shows what will actually
        print.
        """
        if img.mode != "1":
            use_threshold = self._use_threshold(img)
            gray = _flatten(img).convert("L")
            img = gray.convert(
                "1",
                dither=Image.Dither.NONE if use_threshold else Image.Dither.FLOYDSTEINBERG,
            )

        # Ensure image width is a multiple of 8 (whole bytes per row)
        if img.width % 8 != 0:
            new_width = ((img.width + 7) // 8) * 8
            padded = Image.new("1", (new_width, img.height), 1)  # 1 = white
            padded.paste(img, (0, 0))
            img = padded
        return img

    def _compose_on_canvas(
        self, img: Image.Image, x: int = 0, y: int = 0
    ) -> Image.Image:
        """Paste ``img`` onto a full white label-sized canvas at ``(x, y)``.

        Used so that a rendered preview always represents the whole label, even
        when the source image (a resized PNG/PDF page, a barcode) is smaller than
        the label. Records whether the source was black and white (see
        ``BILEVEL_INFO_KEY``).
        """
        canvas = Image.new("L", (self.width_px, self.height_px), 255)
        canvas.paste(_flatten(img).convert("L"), (x, y))
        canvas.info[BILEVEL_INFO_KEY] = looks_bilevel(img)
        return canvas

    def _fit_image(
        self, img: Image.Image, fit: str = "fit", margin_mm: float = 0.0
    ) -> Image.Image:
        """Scale ``img`` onto a full label canvas according to ``fit``.

        Modes (preserving aspect ratio except ``stretch``):
          - ``fit``      contain — scale so the whole image fits inside the label
                         (scales small images *up* too), centered, may leave margins.
          - ``fill``     cover — scale to cover the whole label, centered, overflow
                         cropped (no margins).
          - ``stretch``  resize to the exact label size, ignoring aspect ratio.
          - ``original`` keep the image's own pixel size, centered (cropped if larger).

        ``margin_mm`` reserves a blank safety border (all four sides) by fitting
        into the label *minus* that margin. It is a safe inset used e.g. for
        Homebox labels whose own content sits too close to the edge; the image is
        still centered on the full label canvas.

        Records on the result whether the *source* was black and white (see
        ``BILEVEL_INFO_KEY``), since resampling blurs that distinction.
        """
        canvas = Image.new("L", (self.width_px, self.height_px), 255)
        canvas.info[BILEVEL_INFO_KEY] = looks_bilevel(img)
        img = _flatten(img).convert("L")
        iw, ih = img.size
        margin_px = max(0, round((margin_mm / 25.4) * self.dpi)) if margin_mm else 0
        # Clamp so a too-large margin can never collapse the usable area to <1px.
        margin_px = min(margin_px, (self.width_px - 1) // 2, (self.height_px - 1) // 2)
        lw, lh = self.width_px - 2 * margin_px, self.height_px - 2 * margin_px

        if fit == "original":
            scaled = img
        elif fit == "stretch":
            scaled = img.resize((lw, lh), Image.Resampling.LANCZOS)
        else:
            ratio = (max if fit == "fill" else min)(lw / iw, lh / ih)
            scaled = img.resize(
                (max(1, round(iw * ratio)), max(1, round(ih * ratio))),
                Image.Resampling.LANCZOS,
            )

        # Compose onto an inset sub-canvas first so the safety border always holds:
        # ``fill``/``original`` overflow is cropped *to the inset area*, never bleeding
        # into the margin band. With margin_px == 0 this is just the full canvas.
        inset = Image.new("L", (lw, lh), 255)
        inset.paste(scaled, ((lw - scaled.width) // 2, (lh - scaled.height) // 2))
        canvas.paste(inset, (margin_px, margin_px))
        return canvas

    def _apply_rotation(self, build_fn, rotate: int) -> Image.Image:
        """Build a label image under an optionally-rotated geometry, then rotate
        the finished bitmap back onto the real label.

        ``rotate`` is a clockwise angle in degrees, snapped to 0/90/180/270 (any
        other value is treated as 0). For 90°/270° the label geometry is
        transposed (width ↔ height, in both mm and px) *while* ``build_fn`` runs,
        so auto-fit — text sizing, image scaling — targets the rotated aspect
        ratio; the result is then rotated to land back on the real label. 180°
        needs no swap, just a flip. ``build_fn`` takes no arguments and returns a
        full label-sized PIL image.

        Rotation direction matches the printer's ``BARCODE``/QR convention
        (``rotate=90`` turns the content a quarter-turn clockwise).
        """
        rotate = int(rotate or 0) % 360
        if rotate not in (90, 180, 270):
            return build_fn()

        swap = rotate in (90, 270)
        if swap:
            self.width_mm, self.height_mm = self.height_mm, self.width_mm
            self.width_px, self.height_px = self.height_px, self.width_px
        try:
            img = build_fn()
        finally:
            if swap:
                self.width_mm, self.height_mm = self.height_mm, self.width_mm
                self.width_px, self.height_px = self.height_px, self.width_px

        # Negative angle = clockwise in PIL; expand keeps the exact transposed
        # size (a 90° multiple never introduces gaps to fill).
        rotated = img.rotate(-rotate, expand=True)
        rotated.info.update(img.info)  # keep the black-and-white tag
        return rotated

    def _render_and_print_image(
        self, img: Image.Image, x: int = 0, y: int = 0, copies: int = 1
    ):
        """
        Shared pipeline: take any PIL image, convert it to 1-bit (see
        :meth:`_prepare_1bit`), and send it as one job encoded for the printer
        language (TSPL: SIZE → CLS → BITMAP → PRINT; ZPL: ^XA … ^GFA … ^PQ ^XZ).
        Reused by every image-based print method. ``img`` is a full label;
        ``x``/``y`` are kept for compatibility and must be 0.
        """
        if x or y:
            raise ValueError("Image offsets are not supported; compose the label image instead")
        img = self._prepare_1bit(img)
        self._send_job(self.encoder.encode_image_job(img, copies=copies))

    # ------------------------------------------------------------ #
    #  Public: Print a PNG on the label
    # ------------------------------------------------------------ #

    def build_png_image(
        self,
        png: _typing.StrOrBytesPath | IO[bytes],
        fit: str = "fit",
        width: int = None,
        height: int = None,
        x: int = 0,
        y: int = 0,
        margin_mm: float = 0.0,
        rotate: int = 0,
    ) -> Image.Image:
        """Load a PNG and scale it onto a full label canvas (no print).

        ``fit`` selects the scaling mode (see :meth:`_fit_image`). When an
        explicit ``width``/``height`` is given those take precedence (legacy
        exact sizing), composed at ``(x, y)``. ``margin_mm`` reserves a blank
        safety border (ignored under explicit ``width``/``height``). ``rotate``
        turns the content by 0/90/180/270° clockwise on the same label (see
        :meth:`_apply_rotation`).
        """
        if rotate % 360:
            return self._apply_rotation(
                lambda: self.build_png_image(
                    png, fit=fit, width=width, height=height, x=x, y=y,
                    margin_mm=margin_mm,
                ),
                rotate,
            )
        img = Image.open(png)

        if width is not None or height is not None:
            # Explicit sizing (legacy) — preserve aspect when only one is given.
            if width is not None and height is not None:
                img = img.resize((width, height), Image.Resampling.LANCZOS)
            elif width is not None:
                h = int(width * img.height / img.width)
                img = img.resize((width, h), Image.Resampling.LANCZOS)
            else:
                w = int(height * img.width / img.height)
                img = img.resize((w, height), Image.Resampling.LANCZOS)
            return self._compose_on_canvas(img, x, y)

        return self._fit_image(img, fit, margin_mm=margin_mm)

    def print_png(
        self,
        png: _typing.StrOrBytesPath | IO[bytes],
        fit: str = "fit",
        width: int = None,
        height: int = None,
        x: int = 0,
        y: int = 0,
        copies: int = 1,
        margin_mm: float = 0.0,
        rotate: int = 0,
    ):
        """
        Print a PNG image on the label.

        Args:
            png: Path to PNG file or file-like object.
            fit: Scaling mode — ``fit`` (contain), ``fill`` (cover/crop),
                ``stretch`` or ``original`` (see :meth:`_fit_image`). Ignored when
                an explicit ``width``/``height`` is given.
            width, height: Optional explicit target size in pixels (legacy).
            x, y: Position in pixels when explicit sizing is used.
            copies: Number of labels to print.
            margin_mm: Blank safety border to reserve on all sides (see
                :meth:`_fit_image`).
            rotate: Rotate the content by 0/90/180/270° clockwise on the same
                label (see :meth:`_apply_rotation`).
        """
        img = self.build_png_image(
            png, fit=fit, width=width, height=height, x=x, y=y,
            margin_mm=margin_mm, rotate=rotate,
        )
        self._render_and_print_image(img, 0, 0, copies=copies)

    # ------------------------------------------------------------ #
    #  Public: Print a PDF on the label
    # ------------------------------------------------------------ #

    def print_pdf(
        self,
        pdf: _typing.StrOrBytesPath | IO[bytes],
        page: Union[int, Literal["all"]] = 0,
        fit: str = "fit",
        copies: int = 1,
        margin_mm: float = 0.0,
        rotate: int = 0,
    ):
        """
        Render PDF page(s) to a label-sized bitmap and print.

        Uses pypdfium2 (a self-contained wheel, no system dependency). Each page
        is scaled onto the label per ``fit`` (``fit``/``fill``/``stretch``/
        ``original`` — see :meth:`_fit_image`) and printed as a separate label.

        Args:
            pdf: Path to a PDF file or a file-like object / bytes.
            page: Zero-based page index, or "all" to print every page.
            fit: Scaling mode for each page.
            copies: Copies per page.
            margin_mm: Blank safety border to reserve on all sides.
            rotate: Rotate each page by 0/90/180/270° clockwise on the same
                label (see :meth:`_apply_rotation`).
        """
        for img in self._render_pdf_pages(pdf, page):
            page_img = self._apply_rotation(
                lambda img=img: self._fit_image(img, fit, margin_mm=margin_mm), rotate
            )
            self._render_and_print_image(page_img, 0, 0, copies=copies)

    def _render_pdf_pages(
        self,
        pdf: _typing.StrOrBytesPath | IO[bytes],
        page: Union[int, Literal["all"]] = 0,
    ):
        """Yield PIL images for the requested PDF page(s), at a bounded resolution.

        Each page is rendered at its natural aspect ratio with the longer side at
        ~1.5× the longer label side — enough detail for any fit mode (incl. crop)
        without rendering huge bitmaps. Scaling to the label happens later via
        :meth:`_fit_image`.
        """
        import pypdfium2 as pdfium

        # pypdfium2 accepts a path or bytes; normalize file-like objects to bytes.
        if hasattr(pdf, "read"):
            pdf_input = pdf.read()
        else:
            pdf_input = pdf

        target_long = max(1, round(1.5 * max(self.width_px, self.height_px)))
        doc = pdfium.PdfDocument(pdf_input)
        try:
            if page == "all":
                page_indices = range(len(doc))
            else:
                if page < 0 or page >= len(doc):
                    raise ValueError(
                        f"PDF page {page} out of range (document has {len(doc)} pages)"
                    )
                page_indices = [page]

            for index in page_indices:
                pdf_page = doc[index]
                point_w, point_h = pdf_page.get_size()  # points (1/72 inch)
                point_long = max(point_w, point_h) or 1
                # pypdfium render scale is relative to 72 dpi: px = points * scale.
                scale = target_long / point_long
                bitmap = pdf_page.render(scale=scale, draw_annots=True)
                yield bitmap.to_pil()
        finally:
            doc.close()

    def build_pdf_image(
        self,
        pdf: _typing.StrOrBytesPath | IO[bytes],
        page: Union[int, Literal["all"]] = 0,
        fit: str = "fit",
        margin_mm: float = 0.0,
        rotate: int = 0,
    ) -> Image.Image:
        """Render a single PDF page to a label image (no print).

        For a preview, ``"all"`` falls back to the first page. ``rotate`` turns
        the page by 0/90/180/270° clockwise on the same label (see
        :meth:`_apply_rotation`).
        """
        index = 0 if page == "all" else page
        for img in self._render_pdf_pages(pdf, index):
            return self._apply_rotation(
                lambda: self._fit_image(img, fit, margin_mm=margin_mm), rotate
            )
        raise ValueError("PDF has no pages to render")

    # ------------------------------------------------------------ #
    #  Public: Print plain text
    # ------------------------------------------------------------ #

    @staticmethod
    def _wrap_to_width(draw, text: str, font, max_w: int) -> List[str]:
        """Word-wrap ``text`` so each line's rendered width fits ``max_w`` pixels.

        A single word wider than ``max_w`` is kept on its own line (it overflows
        rather than being split).
        """
        lines: List[str] = []
        current = ""
        for word in text.split(" "):
            trial = f"{current} {word}".strip()
            if not current or draw.textlength(trial, font=font) <= max_w:
                current = trial
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    def _render_text_block(
        self,
        items: List[tuple[str, float]],
        x: int,
        y: int,
        base_size: Optional[int] = None,
        fit: str = "fill",
        line_spacing: int = 4,
        font_path: str = DEFAULT_FONT_PATH,
        min_size: int = 8,
    ) -> Image.Image:
        """Render text lines onto a label canvas, optionally auto-fitting size.

        ``items`` is a list of ``(text, weight)`` pairs; each line's font size is
        ``base_size * weight`` (so e.g. a markdown ``#`` heading with weight 2.0
        is twice the body size).

        When ``base_size`` is ``None`` the size is chosen automatically per
        ``fit``:
          - ``"fill"`` (default): the largest size whose *word-wrapped* block fits
            the label's printable area (width and height) — text grows to fill the
            label, wrapping as needed.
          - ``"width"``: the largest size at which every line fits the label
            *width without wrapping* (preserving your line breaks); height may be
            left partly blank. Falls back to ``"fill"`` if a line is too long to
            fit unwrapped at the minimum size.
        When ``base_size`` is given it is used as-is (``fit`` still controls
        whether long lines are wrapped).
        """
        scratch = ImageDraw.Draw(Image.new("1", (1, 1), 1))
        avail_w = max(1, self.width_px - 2 * x)
        avail_h = max(1, self.height_px - 2 * y)

        def layout(base: int, wrap: bool):
            """Return (total_height, max_width, [(chunk, font), ...])."""
            rendered: List[tuple[str, ImageFont.FreeTypeFont]] = []
            total_h = 0
            max_w = 0
            for text, weight in items:
                font = ImageFont.truetype(font_path, max(1, int(round(base * weight))))
                ascent, descent = font.getmetrics()
                line_height = ascent + descent + line_spacing
                if not text:
                    total_h += line_height
                    continue
                chunks = (
                    self._wrap_to_width(scratch, text, font, avail_w)
                    if wrap
                    else [text]
                )
                for chunk in chunks:
                    rendered.append((chunk, font))
                    max_w = max(max_w, int(scratch.textlength(chunk, font=font)))
                    total_h += line_height
            return total_h, max_w, rendered

        def largest_fitting(wrap: bool, hi: int) -> int:
            lo, best = min_size, min_size
            while lo <= hi:
                mid = (lo + hi) // 2
                total_h, max_w, _ = layout(mid, wrap)
                if total_h <= avail_h and max_w <= avail_w:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            return best

        wrap = True
        if base_size is None:
            if fit == "width" and layout(min_size, wrap=False)[1] <= avail_w:
                # Every line fits unwrapped at the floor: size to width, no wrapping.
                base_size = largest_fitting(wrap=False, hi=max(avail_w, avail_h))
                wrap = False
            else:
                # "fill" (or a line too long for "width" → fall back to fill).
                base_size = largest_fitting(wrap=True, hi=avail_h)
        else:
            wrap = fit != "width"

        rendered = layout(base_size, wrap)[2]

        img = Image.new("1", (self.width_px, self.height_px), 1)
        draw = ImageDraw.Draw(img)
        offset = y
        for chunk, font in rendered:
            ascent, descent = font.getmetrics()
            draw.text((x, offset), chunk, font=font, fill=0)
            offset += ascent + descent + line_spacing
        return img

    def print_text(
        self,
        text: str,
        x: int = 10,
        y: int = 10,
        font_size: Optional[int] = None,
        fit: str = "fill",
        font_path: str = DEFAULT_FONT_PATH,
        copies: int = 1,
        rotate: int = 0,
    ):
        """
        Render plain text to the label with word wrapping.

        Args:
            text: The text to print (newlines preserved, long lines wrapped).
            x, y: Top-left origin / margin in pixels.
            font_size: Font size in pixels. If ``None`` (default), the text is
                auto-scaled; pass a value to fix the size.
            fit: Auto-scale mode when ``font_size`` is None — ``"fill"`` (grow to
                fill width and height, wrapping as needed) or ``"width"`` (size to
                the label width, keeping your line breaks).
            font_path: TrueType font to use.
            copies: Number of labels to print.
            rotate: Rotate the text by 0/90/180/270° clockwise on the same label;
                auto-fit adapts to the rotated shape (see :meth:`_apply_rotation`).
        """
        img = self.build_text_image(
            text, x=x, y=y, font_size=font_size, fit=fit, font_path=font_path,
            rotate=rotate,
        )
        self._render_and_print_image(img, 0, 0, copies=copies)

    def build_text_image(
        self,
        text: str,
        x: int = 10,
        y: int = 10,
        font_size: Optional[int] = None,
        fit: str = "fill",
        font_path: str = DEFAULT_FONT_PATH,
        rotate: int = 0,
    ) -> Image.Image:
        """Render plain text to a full label image (no print). See ``print_text``."""
        if rotate % 360:
            return self._apply_rotation(
                lambda: self.build_text_image(
                    text, x=x, y=y, font_size=font_size, fit=fit, font_path=font_path
                ),
                rotate,
            )
        items = [(line.rstrip(), 1.0) for line in (text.splitlines() or [""])]
        return self._render_text_block(
            items, x, y, base_size=font_size, fit=fit, font_path=font_path
        )

    # ------------------------------------------------------------ #
    #  Public: Print an alignment / sizing test pattern (#1B)
    # ------------------------------------------------------------ #

    def print_test_pattern(self, copies: int = 1):
        """
        Print a diagnostic pattern to verify positioning and sizing on hardware:
        a full border, corner ticks, mm ruler ticks along the top/left edges, a
        centered crosshair, and the label's mm/px dimensions as text. A correctly
        configured label shows the border flush to all four edges with the ruler
        ticks landing on whole millimetres.
        """
        img = Image.new("1", (self.width_px, self.height_px), 1)
        draw = ImageDraw.Draw(img)
        w, h = self.width_px - 1, self.height_px - 1
        dots_per_mm = self.dpi / 25.4

        # Full border
        draw.rectangle([0, 0, w, h], outline=0, width=1)

        # mm ruler ticks: long every 5mm, short otherwise
        mm = 0
        while mm * dots_per_mm <= w:
            px = int(mm * dots_per_mm)
            length = 12 if mm % 5 == 0 else 6
            draw.line([(px, 0), (px, length)], fill=0, width=1)
            mm += 1
        mm = 0
        while mm * dots_per_mm <= h:
            py = int(mm * dots_per_mm)
            length = 12 if mm % 5 == 0 else 6
            draw.line([(0, py), (length, py)], fill=0, width=1)
            mm += 1

        # Centered crosshair
        cx, cy = self.width_px // 2, self.height_px // 2
        draw.line([(cx, cy - 15), (cx, cy + 15)], fill=0, width=1)
        draw.line([(cx - 15, cy), (cx + 15, cy)], fill=0, width=1)

        # Dimension label
        try:
            font = ImageFont.truetype(DEFAULT_FONT_PATH, 20)
        except Exception:
            font = ImageFont.load_default()
        draw.text(
            (16, 16),
            f"{self.width_mm}x{self.height_mm}mm @ {self.dpi}dpi "
            f"= {self.width_px}x{self.height_px}px",
            font=font,
            fill=0,
        )

        self._render_and_print_image(img, 0, 0, copies=copies)

    # ------------------------------------------------------------ #
    #  Public: Print basic markdown
    # ------------------------------------------------------------ #

    # Relative font-size weights for markdown line types (× base body size).
    _MD_H1_WEIGHT = 2.0
    _MD_H2_WEIGHT = 1.5
    _MD_BODY_WEIGHT = 1.0

    def print_markdown(
        self,
        md_text,
        x=10,
        y=10,
        font_path=DEFAULT_FONT_PATH,
        base_font_size: Optional[int] = None,
        fit: str = "fill",
        copies: int = 1,
        rotate: int = 0,
    ):
        """
        Very basic markdown → text rendering:
          # Heading        -> large, uppercase
          ## Subheading    -> medium, uppercase
          * bullet lists   -> body
          **bold**         -> uppercase
          normal paragraphs-> body

        Headings keep their relative size (# = 2× body, ## = 1.5×). If
        ``base_font_size`` is ``None`` (default) the body size is auto-scaled
        per ``fit`` (``"fill"`` = grow to fill the label, ``"width"`` = size to
        the label width keeping line breaks); pass a value to fix the body size.
        """
        img = self.build_markdown_image(
            md_text, x=x, y=y, font_path=font_path, base_font_size=base_font_size,
            fit=fit, rotate=rotate,
        )
        self._render_and_print_image(img, 0, 0, copies=copies)

    def build_markdown_image(
        self,
        md_text,
        x=10,
        y=10,
        font_path=DEFAULT_FONT_PATH,
        base_font_size: Optional[int] = None,
        fit: str = "fill",
        rotate: int = 0,
    ) -> Image.Image:
        """Render basic markdown to a full label image (no print). See ``print_markdown``."""
        if rotate % 360:
            return self._apply_rotation(
                lambda: self.build_markdown_image(
                    md_text, x=x, y=y, font_path=font_path,
                    base_font_size=base_font_size, fit=fit,
                ),
                rotate,
            )
        items: List[tuple[str, float]] = []
        for line in md_text.splitlines():
            line = line.strip()

            if not line:
                items.append(("", self._MD_BODY_WEIGHT))
            elif line.startswith("## "):
                items.append((line[3:].upper(), self._MD_H2_WEIGHT))
            elif line.startswith("# "):
                items.append((line[2:].upper(), self._MD_H1_WEIGHT))
            else:
                if line.startswith("* "):
                    txt = "• " + line[2:]
                else:
                    txt = line
                if "**" in txt:
                    txt = txt.replace("**", "").upper()
                items.append((txt, self._MD_BODY_WEIGHT))

        return self._render_text_block(
            items, x, y, base_size=base_font_size, fit=fit, font_path=font_path
        )

    def print_barcode(
        self,
        data: str,
        x: int = None,
        y: int = None,
        barcode_type: str = "128",
        height: int = None,
        readable: bool = True,
        rotation: int = 0,
        narrow_bar: int = 2,
        wide_bar: int = 6,
        copies: int = 1,
    ):
        """
        Print a barcode on the label.

        TSPL uses the printer's native ``BARCODE`` command (``x``, ``y``,
        ``height``, ``narrow_bar`` and ``wide_bar`` apply there). ZPL renders
        the barcode as an image with :meth:`build_barcode_image` (integer
        module widths, scaled to the label), so it prints exactly like the
        preview; the native-only arguments are ignored there.

        Args:
            data: Barcode data to encode
            x: X position in pixels (TSPL; default: 10% from left)
            y: Y position in pixels (TSPL; default: 10% from top)
            barcode_type: Barcode type. Options:
                - "128" (Code 128, default - good for alphanumeric)
                - "128M" (Code 128 Manual)
                - "EAN13" (EAN-13, requires 12-13 digits)
                - "EAN8" (EAN-8, requires 7-8 digits)
                - "39" (Code 39)
                - "93" (Code 93, TSPL only)
                - "UPCA" (UPC-A, requires 11-12 digits)
                - "UPCE" (UPC-E, TSPL only)
                - "I25" (Interleaved 2 of 5)
            height: Barcode height in pixels (TSPL; default: 40% of label height)
            readable: Show human-readable text below barcode
            rotation: Rotation angle (0, 90, 180, 270)
            narrow_bar: Width of narrow bar in dots (TSPL; 1-10, default: 2)
            wide_bar: Width of wide bar in dots (TSPL; 2-30, default: 6)
        """
        if not self.encoder.native_barcodes:
            img = self._apply_rotation(
                lambda: self.build_barcode_image(
                    data, barcode_type=barcode_type, readable=readable
                ),
                rotation,
            )
            self._render_and_print_image(img, 0, 0, copies=copies)
            return

        # Set defaults based on label size
        if height is None:
            height = int(self.height_px * 0.4)  # 40% of label height

        if x is None:
            # Center horizontally (approximate, depends on barcode width)
            x = int(self.width_px * 0.1)  # Start at 10% from left

        if y is None:
            y = int(self.height_px * 0.1)  # 10% from top

        # Ensure height is reasonable
        height = min(height, int(self.height_px * 0.8))

        self._send_job(
            self.encoder.encode_barcode_job(
                data,
                x=x,
                y=y,
                barcode_type=barcode_type,
                height=height,
                readable=readable,
                rotation=rotation,
                narrow_bar=narrow_bar,
                wide_bar=wide_bar,
                copies=copies,
            )
        )

    # Barcode-type code (the TSPL names, which are also the API values) →
    # python-barcode class used for image rendering. Types missing here can only
    # be printed natively (TSPL); rendering them raises a clear error.
    _BARCODE_TYPE_MAP = {
        "128": "code128",
        "128M": "code128",
        "EAN13": "ean13",
        "EAN8": "ean8",
        "39": "code39",
        "UPCA": "upca",
        "I25": "itf",
    }
    # Quiet zone on each side, in narrow-element widths (Code 128 and ITF need
    # 10, EAN/UPC 7-9).
    BARCODE_QUIET_ZONE_MODULES = 10

    @classmethod
    def _barcode_modules(cls, data: str, barcode_type: str) -> tuple[str, str]:
        """``(modules, human_text)`` for ``data``: one ``'1'``/``'0'`` per module."""
        import barcode as _barcode

        key = (barcode_type or "128").upper()
        name = cls._BARCODE_TYPE_MAP.get(key)
        if name is None:
            supported = ", ".join(cls._BARCODE_TYPE_MAP)
            raise ValueError(
                f"Barcode type {barcode_type!r} cannot be rendered as an image "
                f"(supported: {supported})."
            )
        if key == "128M" and "!" in str(data):
            # TSPL's manual code-set syntax (e.g. "!104"); as an image it would
            # be encoded as literal text, a valid but wrong barcode.
            raise ValueError(
                "Barcode type '128M' with manual code-set switches ('!...') is "
                "TSPL only; use '128' (automatic code sets) instead."
            )
        try:
            obj = _barcode.get_barcode_class(name)(str(data), writer=None)
            modules = "".join(obj.build())
            text = obj.get_fullcode()
        except Exception as e:
            raise ValueError(f"Invalid data for barcode type {barcode_type!r}: {e}") from e
        if not modules or set(modules) - {"0", "1"}:
            raise ValueError(f"Unexpected module pattern for barcode type {barcode_type!r}")
        return modules, text

    def build_barcode_image(
        self,
        data: str,
        barcode_type: str = "128",
        text: Optional[str] = None,
        readable: bool = True,
        font_path: str = DEFAULT_FONT_PATH,
        approximate: bool = False,
    ) -> Image.Image:
        """Render a barcode to a full label image (no print).

        Used for the preview and, with ZPL, for printing. Every module (the
        narrowest bar or space) is a whole number of dots wide: the largest
        integer width at which the barcode plus its quiet zones fits the label.
        Scaling a rendered barcode by a non-integer factor (as this method once
        did) makes equal bars come out 1 dot wider or narrower and hurts
        scanning. The human-readable line goes below the bars, an optional
        ``text`` caption above them (matching ``print_barcode_with_text``).

        Raises ``ValueError`` for barcode types without an image mapping
        (see ``_BARCODE_TYPE_MAP``), for data the symbology rejects, and when
        the barcode does not fit the label width even at 1 dot per module.
        ``approximate=True`` (preview of a TSPL job, which the printer draws
        natively) instead falls back to Code 128 for types or data that have
        no image mapping.
        """
        try:
            modules, human_text = self._barcode_modules(data, barcode_type)
        except ValueError:
            if not approximate:
                raise
            modules, human_text = self._barcode_modules(data, "128")

        canvas = Image.new("1", (self.width_px, self.height_px), 1)
        draw = ImageDraw.Draw(canvas)
        margin = 8
        avail_w = max(1, self.width_px - 2 * margin)

        # Optional caption above the barcode.
        top = margin
        if text:
            band = min(self.height_px // 3, max(16, int(self.height_px * 0.25)))
            font = self._fit_single_line_font(draw, text, avail_w, band, font_path)
            ascent, descent = font.getmetrics()
            caption = " ".join(text.split())
            tw = int(draw.textlength(caption, font=font))
            draw.text((max(0, (self.width_px - tw) // 2), margin), caption, font=font, fill=0)
            top = margin + ascent + descent + margin

        # Quiet zone in narrow-element widths: python-barcode draws ITF with a
        # narrow bar of 2 pattern units (2:5 ratio), every other type with 1.
        narrow = min(len(run) for run in re.findall(r"0+|1+", modules))
        quiet = self.BARCODE_QUIET_ZONE_MODULES * narrow
        total_modules = len(modules) + 2 * quiet
        module_px = avail_w // total_modules
        if module_px < 1:
            raise ValueError(
                f"Barcode too wide for the label: it needs {total_modules} dots "
                f"(incl. quiet zones) at 1 dot per module, the label has {avail_w}."
            )
        bars_w = len(modules) * module_px
        bx = (self.width_px - bars_w) // 2

        # Human-readable line below the bars.
        bottom = self.height_px - margin
        if readable and human_text:
            band = max(10, int((bottom - top) * 0.22))
            font = self._fit_single_line_font(
                draw, human_text, max(1, bars_w), band, font_path
            )
            ascent, descent = font.getmetrics()
            text_h = ascent + descent
            tw = int(draw.textlength(human_text, font=font))
            draw.text(
                (max(0, (self.width_px - tw) // 2), bottom - text_h),
                human_text, font=font, fill=0,
            )
            bottom -= text_h + max(2, margin // 2)

        bar_h = max(1, bottom - top)
        x = bx
        i = 0
        while i < len(modules):
            j = i
            while j < len(modules) and modules[j] == modules[i]:
                j += 1
            run_px = (j - i) * module_px
            if modules[i] == "1":
                draw.rectangle([x, top, x + run_px - 1, top + bar_h - 1], fill=0)
            x += run_px
            i = j

        canvas.info[BILEVEL_INFO_KEY] = True
        return canvas

    def _qr_image(self, data: str, ecc_level: str = "M", border: int = 4) -> Image.Image:
        """Build a 1-bit QR image at 1 pixel per module (incl. quiet zone).

        Rendered with segno and scaled later with nearest-neighbour so modules
        stay crisp. ``border`` is the quiet-zone width in modules (4 = the QR
        spec minimum for reliable scanning).
        """
        import segno

        qr = segno.make(str(data), error=ecc_level.lower())
        matrix = list(qr.matrix)
        n = len(matrix)

        framed = Image.new("1", (n + 2 * border, n + 2 * border), 1)  # white
        px = framed.load()
        for r, row in enumerate(matrix):
            for c, bit in enumerate(row):
                if bit:
                    px[c + border, r + border] = 0  # black module
        return framed

    def _scaled_qr(self, data: str, ecc_level: str, target_px: int, border: int) -> Image.Image:
        """Return a QR image scaled (nearest-neighbour) to ~``target_px`` square."""
        qr = self._qr_image(data, ecc_level, border)
        module_px = max(1, target_px // qr.width)
        size = module_px * qr.width
        return qr.resize((size, size), Image.NEAREST)

    def _qr_margin_px(self, margin_mm: Optional[float]) -> int:
        """Outer QR label margin in dots: ``margin_mm`` converted, or the default.

        Clamped so the usable area never collapses below 1 dot.
        """
        if margin_mm is None:
            margin_px = QR_DEFAULT_MARGIN_PX
        else:
            margin_px = max(0, round((float(margin_mm) / 25.4) * self.dpi))
        return min(margin_px, (self.width_px - 1) // 2, (self.height_px - 1) // 2)

    def print_qrcode(
        self,
        data: str,
        x: int = None,
        y: int = None,
        ecc_level: str = "M",
        scale: float = 0.9,
        border: int = 4,
        rotation: int = 0,
        copies: int = 1,
        margin_mm: Optional[float] = None,
    ):
        """
        Print a QR code, scaled to fill the label and centered.

        The QR is rendered to a bitmap (via segno) sized to ``scale`` × the
        smaller label dimension, then printed through the shared image pipeline —
        so it is as large as fits and properly centered, regardless of how many
        modules the data needs.

        Args:
            data: Data to encode (text / URL / asset id).
            x, y: Top-left position in pixels (default: centered).
            ecc_level: Error correction level "L" / "M" / "Q" / "H".
            scale: Fraction of the smaller label dimension to fill (0–1, default 0.9).
                Ignored when ``margin_mm`` is given.
            border: Quiet-zone width in modules (default 4, the spec minimum).
            rotation: 0/90/180/270 degrees.
            copies: Number of labels to print.
            margin_mm: Outer margin in mm. When given, the QR fills the smaller
                label dimension minus this margin on both sides (instead of
                ``scale``).
        """
        canvas = self.build_qrcode_image(
            data, x=x, y=y, ecc_level=ecc_level, scale=scale, border=border,
            rotation=rotation, margin_mm=margin_mm,
        )
        self._render_and_print_image(canvas, 0, 0, copies=copies)

    def build_qrcode_image(
        self,
        data: str,
        x: int = None,
        y: int = None,
        ecc_level: str = "M",
        scale: float = 0.9,
        border: int = 4,
        rotation: int = 0,
        margin_mm: Optional[float] = None,
    ) -> Image.Image:
        """Render a centered QR to a full label image (no print). See ``print_qrcode``."""
        if margin_mm is not None:
            margin = self._qr_margin_px(margin_mm)
            target = max(1, min(self.width_px, self.height_px) - 2 * margin)
        else:
            target = max(1, int(min(self.width_px, self.height_px) * scale))
        qr_img = self._scaled_qr(data, ecc_level, target, border)
        if rotation in (90, 180, 270):
            qr_img = qr_img.rotate(-rotation, expand=True)

        canvas = Image.new("1", (self.width_px, self.height_px), 1)
        qx = x if x is not None else (self.width_px - qr_img.width) // 2
        qy = y if y is not None else (self.height_px - qr_img.height) // 2
        canvas.paste(qr_img, (max(0, qx), max(0, qy)))
        return canvas

    def print_barcode_with_text(
        self,
        barcode_data: str,
        text: str = None,
        barcode_type: str = "128",
        font_size: int = 3,
        copies: int = 1,
    ):
        """
        Print a barcode with custom text above it.

        TSPL: native ``TEXT`` (built-in font ``font_size`` 1-8) plus native
        ``BARCODE``. ZPL: rendered with :meth:`build_barcode_image` (caption
        auto-sized, ``font_size`` ignored), identical to the preview.

        Args:
            barcode_data: Data to encode in barcode
            text: Additional text to print (default: None, only barcode printed)
            barcode_type: Barcode type (see print_barcode for options)
            font_size: Font size for text (TSPL only, 1-8)
        """
        if not self.encoder.native_barcodes:
            img = self.build_barcode_image(barcode_data, barcode_type=barcode_type, text=text)
            self._render_and_print_image(img, 0, 0, copies=copies)
            return

        # Calculate layout
        text_height = 20 * font_size if text else 0
        barcode_height = int((self.height_px - text_height - 20) * 0.8)

        # Print barcode below text
        barcode_y = text_height + 10 if text else int(self.height_px * 0.1)
        barcode_x = int(self.width_px * 0.1)

        self._send_job(
            self.encoder.encode_barcode_job(
                barcode_data,
                x=barcode_x,
                y=barcode_y,
                barcode_type=barcode_type,
                height=barcode_height,
                readable=True,
                rotation=0,
                narrow_bar=2,
                wide_bar=6,
                copies=copies,
                text=text,
                text_y=10,
            )
        )

    def _fit_single_line_font(
        self, draw, text: str, max_w: int, max_h: int, font_path: str, min_size: int = 8
    ) -> ImageFont.FreeTypeFont:
        """Largest font at which ``text`` fits on one line within max_w × max_h."""
        # PIL's textlength() raises on embedded newlines; this fitter is single
        # line by contract, so flatten defensively regardless of caller (#5).
        text = " ".join(text.split())
        lo, hi, best = min_size, max(min_size, max_h), min_size
        while lo <= hi:
            mid = (lo + hi) // 2
            font = ImageFont.truetype(font_path, mid)
            ascent, descent = font.getmetrics()
            if draw.textlength(text, font=font) <= max_w and ascent + descent <= max_h:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ImageFont.truetype(font_path, best)

    def print_qrcode_with_text(
        self,
        qr_data: str,
        text: str = None,
        text_position: QRTextPosition = "bottom",
        ecc_level: str = "M",
        font_size: int = None,
        font_path: str = DEFAULT_FONT_PATH,
        border: int = 4,
        copies: int = 1,
        margin_mm: Optional[float] = None,
    ):
        """
        Print a QR code with a text caption, both scaled to the label.

        The QR fills the area not used by the text; the caption is sized to fit
        its area (or fixed via ``font_size``). Everything is rendered to a
        bitmap and printed through the shared image pipeline. With no ``text``
        this behaves like :meth:`print_qrcode`.

        Args:
            qr_data: Data to encode (text / URL / asset id).
            text: Caption to display (default: None).
            text_position: Where the caption goes (default: "bottom"):
                "bottom" / "top": caption below / above the QR, on one line
                sized to the label width.
                "right" / "left": caption right / left of the QR. The QR is as
                tall as the label allows, the caption fills the remaining width,
                wrapped over several lines with the largest font that fits,
                vertically centered.
                "auto": "right" on labels at least 1.5 times wider than tall,
                else "bottom".
            ecc_level: Error correction level "L" / "M" / "Q" / "H".
            font_size: Fixed caption font size in px (default: auto-fit).
            border: QR quiet-zone width in modules (default 4).
            copies: Number of labels to print.
            margin_mm: Outer margin in mm (default: 8 dots, 1 mm at 203 dpi).
        """
        if not text:
            return self.print_qrcode(
                qr_data, ecc_level=ecc_level, border=border, copies=copies,
                margin_mm=margin_mm,
            )
        canvas = self.build_qrcode_with_text_image(
            qr_data, text=text, text_position=text_position, ecc_level=ecc_level,
            font_size=font_size, font_path=font_path, border=border,
            margin_mm=margin_mm,
        )
        self._render_and_print_image(canvas, 0, 0, copies=copies)

    def _resolve_qr_text_position(self, text_position: Optional[str]) -> str:
        """Validate a caption position and resolve ``"auto"`` for this label."""
        position = (text_position or "bottom").lower()
        if position not in QR_TEXT_POSITIONS:
            raise ValueError(
                f"Unknown QR text position {text_position!r}; "
                f"expected one of {', '.join(QR_TEXT_POSITIONS)}"
            )
        if position == "auto":
            wide = self.width_px >= QR_AUTO_HORIZONTAL_RATIO * self.height_px
            return "right" if wide else "bottom"
        return position

    def _qr_caption_gap_px(self, border: int, module_px: int) -> int:
        """Extra dots between QR and caption so at least ``QR_CAPTION_GAP_MM`` of
        white separates the dark modules from the text (the quiet zone counts)."""
        min_gap = round((QR_CAPTION_GAP_MM / 25.4) * self.dpi)
        return max(0, min_gap - border * module_px)

    def _fit_wrapped_text(
        self,
        draw,
        text: str,
        max_w: int,
        max_h: int,
        font_path: str,
        font_size: Optional[int] = None,
        min_size: int = 8,
    ) -> tuple[ImageFont.FreeTypeFont, List[str], int, int]:
        """Wrap ``text`` into a ``max_w`` × ``max_h`` box with the largest font that fits.

        Explicit line breaks are kept, long lines are word-wrapped (see
        :meth:`_wrap_to_width`). With ``font_size`` the size is fixed and only the
        wrapping is done. Returns ``(font, lines, line_height, block_height)``;
        ``line_height`` includes the line spacing.
        """
        paragraphs = [" ".join(p.split()) for p in text.splitlines()] or [""]

        def layout(size: int):
            font = ImageFont.truetype(font_path, size)
            ascent, descent = font.getmetrics()
            line_h = ascent + descent + max(1, size // 10)
            lines: List[str] = []
            for paragraph in paragraphs:
                lines.extend(self._wrap_to_width(draw, paragraph, font, max_w))
            widest = max(int(draw.textlength(line, font=font)) for line in lines)
            block_h = len(lines) * line_h - max(1, size // 10)
            return font, lines, line_h, block_h, widest

        if font_size is None:
            lo, hi, best = min_size, max(min_size, max_h), min_size
            while lo <= hi:
                mid = (lo + hi) // 2
                _, _, _, block_h, widest = layout(mid)
                if block_h <= max_h and widest <= max_w:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            font_size = best
        font, lines, line_h, block_h, _ = layout(font_size)
        return font, lines, line_h, block_h

    def build_qrcode_with_text_image(
        self,
        qr_data: str,
        text: str = None,
        text_position: QRTextPosition = "bottom",
        ecc_level: str = "M",
        font_size: int = None,
        font_path: str = DEFAULT_FONT_PATH,
        border: int = 4,
        margin_mm: Optional[float] = None,
    ) -> Image.Image:
        """Render a QR + caption to a full label image (no print). See ``print_qrcode_with_text``."""
        if not text:
            return self.build_qrcode_image(
                qr_data, ecc_level=ecc_level, border=border, margin_mm=margin_mm
            )

        position = self._resolve_qr_text_position(text_position)
        margin = self._qr_margin_px(margin_mm)
        qr = self._qr_image(qr_data, ecc_level, border)
        if position in ("left", "right"):
            return self._build_qr_side_by_side(
                qr, text, position, margin, border, font_size, font_path
            )

        # Caption is a single line; flatten any newlines so PIL's textlength()
        # (used to fit and to place the caption) never sees multiline text (#5).
        text = " ".join(text.split())

        canvas = Image.new("1", (self.width_px, self.height_px), 1)
        draw = ImageDraw.Draw(canvas)
        avail_w = max(1, self.width_px - 2 * margin)

        # Reserve a band for the caption (~18% of height), then size its font.
        text_band = min(self.height_px - 2 * margin, max(24, int(self.height_px * 0.18)))
        if font_size is not None:
            font = ImageFont.truetype(font_path, font_size)
        else:
            font = self._fit_single_line_font(draw, text, avail_w, text_band, font_path)
        ascent, descent = font.getmetrics()
        text_h = ascent + descent

        # QR fills the remaining square area, keeping a small gap to the caption.
        qr_area_h = self.height_px - 2 * margin - text_h
        module_px = max(1, min(avail_w, qr_area_h) // qr.width)
        gap = self._qr_caption_gap_px(border, module_px)
        qr_area_h -= gap
        module_px = max(1, min(avail_w, qr_area_h) // qr.width)
        size = module_px * qr.width
        qr_img = qr.resize((size, size), Image.NEAREST)

        if position == "top":
            text_y = margin
            qr_top = margin + text_h + gap
        else:
            qr_top = margin
            text_y = self.height_px - margin - text_h

        qr_x = (self.width_px - qr_img.width) // 2
        qr_y = qr_top + (qr_area_h - qr_img.height) // 2
        canvas.paste(qr_img, (max(0, qr_x), max(0, qr_y)))

        text_w = int(draw.textlength(text, font=font))
        draw.text(
            (max(0, (self.width_px - text_w) // 2), text_y), text, font=font, fill=0
        )

        return canvas

    def _build_qr_side_by_side(
        self,
        qr: Image.Image,
        text: str,
        position: str,
        margin: int,
        border: int,
        font_size: Optional[int],
        font_path: str,
    ) -> Image.Image:
        """QR and caption next to each other (``position`` = side of the caption).

        The QR is as tall as the label minus the margins (at most
        ``QR_SIDE_MAX_WIDTH_FRACTION`` of the usable width, so the caption keeps
        some room on square labels) and sits against the outer margin; the
        caption is wrapped and auto-sized into the remaining box, vertically
        centered and aligned towards the QR.
        """
        canvas = Image.new("1", (self.width_px, self.height_px), 1)
        avail_w = max(1, self.width_px - 2 * margin)
        avail_h = max(1, self.height_px - 2 * margin)

        target = min(avail_h, int(avail_w * QR_SIDE_MAX_WIDTH_FRACTION))
        module_px = max(1, target // qr.width)
        size = module_px * qr.width
        qr_img = qr.resize((size, size), Image.NEAREST)
        gap = self._qr_caption_gap_px(border, module_px)

        box_w = max(1, avail_w - size - gap)
        box_h = avail_h
        if position == "right":
            qr_x = margin
            box_x = margin + size + gap
        else:
            qr_x = self.width_px - margin - size
            box_x = margin
        canvas.paste(qr_img, (max(0, qr_x), max(0, (self.height_px - size) // 2)))

        # Draw the caption on its own box-sized image, so text that cannot fit
        # even at the minimum size is cut at the box instead of running into the
        # QR or the margin.
        box = Image.new("1", (box_w, box_h), 1)
        draw = ImageDraw.Draw(box)
        font, lines, line_h, block_h = self._fit_wrapped_text(
            draw, text, box_w, box_h, font_path, font_size=font_size
        )
        block_w = max(int(draw.textlength(line, font=font)) for line in lines)
        x0 = 0 if position == "right" else max(0, box_w - block_w)
        y = max(0, (box_h - block_h) // 2)
        for line in lines:
            draw.text((x0, y), line, font=font, fill=0)
            y += line_h
        canvas.paste(box, (box_x, margin))
        return canvas


# Historical name: the class used to speak TSPL only. Defaults to TSPL.
TSPLPrinter = LabelPrinter
