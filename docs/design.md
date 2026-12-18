# Design

How **LabelJetty** is put together, what the moving parts are, and why it's built this way.

- [Goals](#goals)
- [Architecture](#architecture)
- [The layers](#the-layers)
- [The job model](#the-job-model)
- [Rendering](#rendering)
- [Authentication](#authentication)
- [Homebox integration](#homebox-integration)
- [Design principles & trade-offs](#design-principles--trade-offs)
- [Non-goals](#non-goals)

## Goals

There are two intertwined goals:

1. **Primary - Homebox label printing.** Make it trivial to print labels (QR code + item
   name / asset ID) for items in a self-hosted
   [Homebox](https://github.com/sysadminsmedia/homebox) inventory. This is the concrete itch why i build this.
2. **Side quest - a generic USB label printer interface.** The Homebox use case sits on top of
   a general-purpose library + service that can drive TSPL and ZPL printers over USB and print
   PDFs, images, text, barcodes and QR codes. Useful on its own, independent of Homebox.

The development/reference hardware is a **Vretti 420B** (a Poskey-class USB printer, ~203 dpi,
USB id `2d37:62de`) that speaks TSPL or, after a firmware mode switch, ZPL.

## Architecture

Four layers, each depending only on the one below it, with the lowest dependency footprint
possible - we talk to the printer **directly over USB** rather than relying on CUPS or a vendor
driver.

```
┌────────────────────────────────────────────────────┐
│  Web UI (mobile + desktop)        REST API (tokens)  │  ← interface layer
├────────────────────────────────────────────────────┤
│  Print service: job queue (sqlite) + worker process  │  ← service layer
├────────────────────────────────────────────────────┤
│  LabelPrinter library (render → 1-bit image)          │  ← library layer
│    └ encoder: TSPL or ZPL (image → job bytes, status) │
├────────────────────────────────────────────────────┤
│  PrinterConnectionUSB (pyusb send/receive)            │  ← connection layer
└────────────────────────────────────────────────────┘
                         │ USB
                   ┌───────────┐
                   │  Printer  │
                   └───────────┘
```

This maps onto the package layout under [`src/labeljetty/`](../src/labeljetty):

| Subpackage | Layer | Responsibility |
| --- | --- | --- |
| [`printer/`](../src/labeljetty/printer) | connection + library | USB I/O, rendering, TSPL and ZPL encoding. Zero internal deps - extractable as a standalone library. |
| [`core/`](../src/labeljetty/core) | persistence | SQLModel job/worker models, the SQLite engine, logging, custom SQL types. |
| [`service/`](../src/labeljetty/service) | service | the background worker that owns the printer and processes jobs. |
| [`integrations/`](../src/labeljetty/integrations) | integration | the Homebox client. |
| [`web/`](../src/labeljetty/web) | interface | FastAPI app, REST API, web UI (Jinja2 + HTMX), auth. |
| [`config.py`](../src/labeljetty/config.py) | - | one `Config` (pydantic-settings) read from `.env` / env vars, with an optional DB overlay edited via the [settings UI](configuration.md#settings-via-the-web-ui) layered on top (DB > env > default); sits at the package root on purpose - the first thing people look for. |

## The layers

### Connection layer - `printer/connection.py`

Raw USB endpoint I/O via `pyusb`/libusb: device discovery (the `PRINTER_USB` selector strategies
- `vid:pid`, `serial`, `port`, `path`, `bus:addr`), lazy connect + endpoint setup, and fast-fail
on `EACCES` with a hint pointing at the udev rule. No web or server concerns, and no knowledge
of the printer language.

Writes go out in 16 KiB blocks with a timeout each, and the byte count is checked. A job is
never re-sent once any of it reached the printer (that would print twice or garble the label);
the write raises `PrinterWriteError` instead. `query_until` drains stale input, sends a query
and collects a reply that may span several USB packets.

### Library layer - `printer/`

`LabelPrinter` (`label_printer.py`) renders PDFs / PNGs / text / markdown / barcodes / QR
codes into a 1-bit, label-sized image. The printer language lives only in the **encoders**
(`encoders.py`, `tspl.py`, `zpl.py`): each turns that image into the bytes of one complete job
and owns its language's status query and reply parser, so a status command is never sent in
the wrong language. The language comes from `PRINTER_LANGUAGE` and is fixed per printer
instance.

| | TSPL | ZPL |
| --- | --- | --- |
| Image job | `SIZE` / `CLS` / `BITMAP` / `PRINT n` | `^XA ^PW ^LL ^FO0,0 ^GFA… ^FS ^PQn ^XZ` |
| Bitmap bits | as PIL stores them (1 = white) | inverted (1 = black) |
| Barcodes | native `BARCODE` command | the preview image, via `^GFA` |
| Status | `<ESC>!?` → one byte | `~HS` → three framed strings |

Each job goes out as one raw write. ZPL II caps one `^GF` field at 99999 bytes, so labels
taller than about 125 mm (at 4" width) are split into horizontal bands, one `^FO0,y^GFA` field
each, stacked without gaps in the same format. Status is a language-neutral `PrinterStatus` (same flags for
both; `raw_status_byte` only for TSPL). Usable as a standalone Python library:
`from labeljetty.printer import LabelPrinter` (`TSPLPrinter` remains as an alias). A `dry_run`
mode prints the generated job to stdout instead of sending it to the device, for development
without hardware.

`JobType` lives here too, so the printer package has **zero internal dependencies** and could be
lifted out into its own library.

### Service layer - `service/worker.py` + `core/db.py`

A persistent **job queue** (SQLite) decouples requests from the physical print and survives
restarts. A **single background worker** (multiprocessing + a watchdog with retry/backoff) owns
the printer and processes jobs one at a time, so concurrent web/API requests never collide on the
one physical device. The worker persists each job's lifecycle: queued → started → finished, plus
final printer status and any error. Old jobs and their files are cleaned up after
`DELETE_OLD_JOBS_AFTER_DAYS`.

The worker and the web process (status polling, the language check) are separate processes
that both open the USB device. A file lock next to the database (`core/device_lock.py`)
serialises them. The worker holds it for a whole job, together with a second lock, the job
marker, that only the worker takes. The status poll checks the marker first: while a job is
printing it shows the status the worker cached after its last job (`PrinterStatusCache`)
instead of touching the device. Otherwise it waits up to 3 s for the device lock, so two
browser tabs polling at once wait for each other instead of one of them claiming "printing".
The USB descriptors shown on the status card are read under the same lock. The worker reloads the configuration
for every job, so `PRINTER_LANGUAGE` and the label defaults apply without a restart.

Device actions with side effects (resetting the printer, switching its language) are not
implemented. The read-only language check is a plain function of a connection
(`printer/actions.py`), so such actions can later run as control jobs in the worker rather
than from a web handler.

### Interface layer - `web/`

A FastAPI app exposing the [REST API](advanced-usage.md#the-rest-api) (for machines) and a
mobile-first [web UI](advanced-usage.md#the-web-ui) (for humans) built with Jinja2 templates +
HTMX - no front-end build step, served directly by FastAPI from `templates/` and `static/`. Both
the UI and API enqueue jobs through the same service layer, so they're always at feature parity.

## The job model

`PrintJob` ([`core/db.py`](../src/labeljetty/core/db.py)) is deliberately generic so one model
and one worker dispatch loop cover every payload type:

- `job_type` - one of `png` / `pdf` / `text` / `markdown` / `barcode` / `qrcode`.
- `params` - a JSON dict (stored via a custom `SqlJsonText` type) carrying the per-type
  parameters (e.g. the text and fit mode, the barcode type, the QR ECC level).
- optional `input_file_name` - for the file-based types (PNG/PDF).
- per-job `label_width_mm` / `label_height_mm` / `dpi` / `copies` - overriding the
  `DEFAULT_LABEL_*` config when set.

Sessions use `expire_on_commit=False` and the worker persists detached jobs via `session.merge`,
so a job object stays usable across the request/worker boundary.

## Rendering

Everything ends up as a 1-bit bitmap printed through a shared `_render_and_print_image` path:
convert to 1 bit → pad width to a multiple of 8 → encode one job for the printer language.
Images that are essentially black and white (shipping labels, barcodes, documents) are
thresholded so edges stay sharp; photos are Floyd–Steinberg dithered (`MONOCHROME_MODE`).
That decision is made on the source image, before it is scaled to the label, because
resampling turns even a pure black-and-white image gray at every edge. The web preview runs
the same code, so it shows what will print.

- **PDF** is rendered with [`pypdfium2`](https://github.com/pypdfium2-team/pypdfium2) - no system
  dependencies.
- **QR codes** are rendered to a bitmap with [`segno`](https://github.com/heuer/segno), scaled to
  fill the label and centered (optionally with an auto-sized caption below, above or beside
  it, with configurable margin and quiet zone) - also zero system deps.
- **Barcodes**: `python-barcode` supplies the module pattern (Code128, EAN, UPC, Code39,
  ITF); LabelJetty draws it with a whole number of dots per module and a quiet zone, since a
  non-integer scale makes equal bars unequal. In ZPL, types without a mapping (Code 93,
  UPC-E) and invalid data are rejected when the job is queued (`422`), instead of silently
  becoming Code 128; so is `128M` with TSPL's manual code-set syntax (`!104…`). TSPL prints
  barcodes natively, so there the preview stays an approximation and falls back to Code 128
  for these types.
- **Text & markdown** auto-fit to the label by default (see
  [auto-fit](advanced-usage.md#text-rendering--auto-fit)); markdown keeps `#`/`##` headings
  proportionally larger.

Picking pure-wheel libraries for PDF and QR keeps the "minimal dependency" promise - the whole
thing installs and runs on a Raspberry Pi without dragging in a system print stack.

## Authentication

Auth is off by default (`AUTH_MODE=open`) for trusted-LAN convenience and on-demand
(`protected`). The design is a **pluggable provider model** behind a single seam,
`web/auth.py::require_access`, which returns a `Principal` (subject / kind / display name /
claims) rather than a bare boolean. Two providers ship today and can be active at once:

- `TokenAuthenticator` - multi-token `AUTH_TOKENS`, `Authorization: Bearer`, constant-time
  comparison.
- `SessionAuthenticator` - multi-user `AUTH_USERS`, a `/login` form, and a signed cookie via
  Starlette's `SessionMiddleware`. Passwords are stdlib pbkdf2_sha256
  ([`web/password.py`](../src/labeljetty/web/password.py) + the `labeljetty-hash-password` CLI).

Returning a `Principal` and centralising the check makes the layer **OIDC-ready**: OIDC slots in
as a third provider reusing the same session, with no route changes. Browsers (Accept:
text/html) get a `303 → /login`; API clients get `401`. The lock-out guard (`protected` with no
providers is rejected) runs as a model validator, so it protects edits from the
[settings UI](configuration.md#settings-via-the-web-ui) — where login users and `AUTH_MODE` can be
managed — exactly as it does at startup. `require_access` rebuilds the providers from the live
config per request, so such changes take effect without a restart.

See [Advanced usage → Authentication](advanced-usage.md#authentication) for configuration.

## Homebox integration

A **self-contained, optional module**, config-gated on `HOMEBOX_URL` + `HOMEBOX_API_KEY`. With
nothing set, there is no trace of Homebox in the app - this keeps the generic-printer side-quest
cleanly separable from the primary goal.

It targets **Homebox v0.26.0+**, where items and locations merged into a single **entity** model
(`/v1/entities`; the old `/v1/items*` and `/v1/locations*` are gone). Three connection paths
(pull / push / print-command) are documented in
[Advanced usage → Homebox integration](advanced-usage.md#homebox-integration). The key design
decision: the in-app *pull* path prints **Homebox's own label** (fetched from its labelmaker API),
so there is one source of label rendering controlled by Homebox's `HBOX_LABEL_MAKER_*` sizing,
rather than a second renderer to keep in sync.

## Design principles & trade-offs

- **No CUPS, no vendor driver.** A single thermal printer doesn't need a spooler, PPDs, and a
  print queue. Talking TSPL or ZPL directly over USB is simpler to reason about and behaves
  identically on every host.
- **Lowest dependency cost possible.** Pure-wheel libraries everywhere (`pypdfium2`, `segno`,
  `pillow`, `python-barcode`); the only system libs are libusb and a TrueType font. Runs happily
  on a Pi.
- **Generic core, optional integrations.** The printer service knows nothing about Homebox;
  Homebox is a module that appears only when configured.
- **One worker, one printer.** A single physical device is serialised behind a queue + worker, so
  the concurrency story is trivial and correct. (Multi-printer is a possible future, not a current
  target.)
- **Status degrades gracefully.** Many cheap clones are write-only for status; the code treats an
  unreadable status as "ready" and never blocks printing on it.
- **Extractable printer library.** `printer/` has zero internal dependencies by design, so it can
  become a standalone package if that's ever useful.

## Non-goals

- Replacing CUPS or being a full print spooler.
- Printer languages beyond TSPL and ZPL (EPL, ESC/POS, ...). The encoder interface would allow
  one, but there is no current target.
- Switching the printer's language or resetting it from LabelJetty. Which commands do that
  reliably on clone firmware is unverified; `PRINTER_LANGUAGE` only selects what LabelJetty
  sends.
- Cloud / multi-tenant hosting; this is a single-LAN, single-printer appliance.

Stretch ideas that might relax some of these (raw port-9100 socket, a label template library,
multi-printer) are tracked in the [Roadmap](roadmap.md#possible--under-consideration).
