# Roadmap

Where LabelJetty is heading. The core (library, REST API, job queue + worker, web UI, Homebox
integration, and multi-token / multi-user auth) is functional today; see [Design](design.md) for
how it all fits together. This page tracks what's planned next.

> This is an early project, still tested as a beta by the developer - priorities may shift.
> Feedback and pull requests are very welcome: open an [issue](../../issues).

## Recently shipped

- **ZPL support** - set `PRINTER_LANGUAGE=zpl` for printers in ZPL mode (the reference 420B
  can be switched into it, and then ignores TSPL). Labels go out as one compressed `^GFA`
  bitmap (in bands on labels taller than ~125 mm), barcodes print exactly as previewed, status comes from `~HS`, and a *Check printer
  language* button asks the printer which language it speaks. Along with it: chunked, checked
  USB writes that never re-send half a job, sharper black-and-white images and barcodes, and
  status polling that no longer collides with a running print. See
  [Printer language](configuration.md#printer-language-tspl-or-zpl).

- **Config via the web UI** - set `SETTINGS_UI_ENABLED=true` for a `/ui/settings` page that
  edits the operational settings (label defaults/profiles, printer selector, Homebox, job
  retention, log level) at runtime. Edits are stored in the database and **override env vars**
  (UI > env > default); secrets and infrastructure stay env-only, and `SETTINGS_LOCKED_KEYS`
  pins chosen fields read-only. The form is generated from the settings model, so new editable
  settings are one metadata flag. See [Settings via the web UI](configuration.md#settings-via-the-web-ui).

- **Printer auto-discovery** - leave `PRINTER_USB` unset and LabelJetty auto-detects a
  connected label printer (matching known vendor ids and USB printer-class devices). It uses
  the printer when exactly one is found, and lists candidates as copy-paste selectors when
  several are. Run `labeljetty-testbench list-printers` to see what it finds. See
  [Find your printer](advanced-usage.md#find-your-printer).

## Planned

### OIDC / SSO authentication

The auth layer is already built around a pluggable provider model and a `Principal` identity
(see [Design → Authentication](design.md#authentication)), specifically so that **OIDC slots in
as a third provider** alongside API tokens and local users - reusing the same session, with no
route changes. The plan is to add `AUTH_OIDC_*` settings and an OIDC callback so the service can
sit behind an identity provider for single sign-on.

### Config via UI — follow-ups

The operational settings page shipped (see [Recently shipped](#recently-shipped)). Still open:

- **Secrets in the UI** (masked, write-only): `HOMEBOX_API_KEY` and friends, so a Pi image can
  be fully provisioned from the browser. The field metadata already carries a `secret` flag.
- **A role model** (`admin` users) so the page can be exposed safely in `open` mode and offer
  true per-admin vs per-user hierarchy — today it's gated only by `SETTINGS_UI_ENABLED` + auth.
- **API tokens in the UI** (`AUTH_TOKENS`) — login users and `AUTH_MODE` are now editable from
  the settings page (passwords hashed server-side, anti-lockout guard enforced); machine tokens
  and `SESSION_SECRET` stay env-only for now.

### Increase gama for images

On my printer any images are very dark. Lets have a gamme slider for image printing to make images brighter


### ZPL — follow-ups

- **Device actions as worker control jobs**: feed, reset (`~JR` / `^JUF`), and maybe switching
  the printer back to TSPL, queued through the worker instead of run from a web handler. Needs
  verification on real hardware first: it is not known which of these commands the 420B
  firmware honours.
- **Native ZPL barcodes** (`^BC`, `^BE`, … with `^FH` escaping) as an option, for printers
  where printer-rendered bars are preferred over the image path.
- **Media settings** (`^MN`, `^MT`, darkness) for printers whose stored defaults are wrong
  after a factory reset.
- **Recovery after an interrupted job**: if a USB write fails halfway, the printer may still
  hold the unfinished job (a TSPL `BITMAP` waiting for its remaining bytes would swallow the
  start of the next job). The job is reported as failed and never re-sent, but nothing resets
  the printer's parser yet.

## Possible / under consideration

These are ideas, not commitments (carried over from [Design → Non-goals](design.md#non-goals)):

- **Raw port-9100 (JetDirect) socket** so power users can add LabelJetty as a network printer
  manually. (Full IPP Everywhere / driverless discovery is project-sized and fights the "minimal
  dependency" principle - better as its own repo.)
- **Label template library** - named, reusable layouts beyond the Homebox one.
- **Multi-printer support** - the architecture currently assumes a single printer.
- **Broader hardware coverage** - verified support for printers other than the reference Vretti
  420B. This grows from user reports; see [Hardware](hardware.md) and please share your results.
- **Batch printing**: Print a label multiple times
- **Batch template printing**: some kind of simple template designer to print batches of labels given sequential numbers or a csv list to fill out the template.
- **Image image manipulation** Let the user crop and/or rotate an uploaded image to better fit a label

## Explicit non-goals

See [Design → Non-goals](design.md#non-goals): replacing CUPS / being a full spooler, printer
languages beyond TSPL and ZPL, and cloud / multi-tenant hosting.
