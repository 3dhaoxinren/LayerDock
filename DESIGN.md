# LayerDock architecture

## Local desktop boundary

The supported entry point is `marsdesk.webapp`. A pywebview / Edge WebView2 window
embeds local HTML, CSS, JavaScript, translations and images. `DesktopBridge`
exposes an explicit command allowlist to that window; no browser-facing control
HTTP server is opened. `DeskService` owns devices, files, cameras, queue state,
locks and confirmations. The older Tk `app.py` is a historical Chinese developer fallback.

This reuses native desktop file dialogs and supports a web UI without maintaining
an Electron runtime or separately managed web server. The internal executable,
settings folder and mutex remain MarsDesk for compatibility with existing installs.

## Device protocols and capability gates

- `sdcp.py`: discovery, protocol selection, slice extensions, status interpretation,
  SDCP V1 MQTT control and temporary HTTP pull upload.
- `sdcp_v3.py`: V3 WebSocket commands, HTTP multipart chunks, complete file paths,
  known-model HEAD sizes and GOO preview reading.
- `legacy_chitu.py`: bounded legacy UDP upload only.
- `epax_smb.py`: Windows SMB upload only, explicit EPAX models and discovered credentials.
- `printer_controls.py`: bounded device rename, timelapse and history queries.
- `camera.py`: manual camera lifecycle and isolated, resource-limited decoding.
- `terminal_files.py`: optional pre-existing maintenance terminal, path/token checks,
  Windows DPAPI credentials. It never enables terminals or edits firmware.

Discovery metadata is untrusted. Printer identity, protocol, addresses, filenames
and local resources are validated. FDM families are filtered. A model image does
not grant protocol support. Unsupported features remain unavailable.

## Work scheduling and persistence

File operations are serialized. Connection epochs invalidate old dialogs and
stale requests. Print/control operations are never replayed automatically.
A completed printer state is distinct from busy and unknown states.

`watcher.py` observes stable files in explicitly chosen folder roots.
`pool_dispatch.py` assigns each stable file once to a same-model, uniquely
identified idle printer. Existing queue pressure and historical assignments guide
selection. Transfers remain serial rather than increasing simultaneous upload load.
`dispatch_store.py` writes sending intent before external I/O. An ambiguous result
stays pinned to the original target as `uncertain`; a user must resolve it.

Automatic jobs and dedupe keys persist in SQLite. Folder rules are restored
disabled. Manual jobs are process-local. Neither automatic uploads nor restart
recovery starts printing. There is no content-based slice conversion.

## UI and resources

Default theme is light; dark mode shares the same tokens. Snapshot revisions,
bounded preview caches, visibility-aware polling and demand-only cameras limit
resource use. Only changed snapshots are serialized. Camera frames are separate
from ordinary polling, capped at 640 pixels / 4 fps with no audio.

Model aliases match normalized exact names. Local PNG assets have size bounds,
path containment and ambiguous-alias rejection. Manufacturer images retain
upstream ownership and provenance in the manifest; see THIRD_PARTY_NOTICES.md.
Original mascot assets are separate.

## Language and updates (0.4.0)

`web/en.json` maps application UI strings and parameterized templates.
`web/i18n.js` records static text/attributes once; dynamic rendering calls `t`.
Changing language repaints the same window without restarting services or
losing the transfer queue. Parameters are inserted once, never recursively
translated. User files, paths, device names and IDs remain verbatim.

`i18n.py` translates only presentation message fields in bridge responses using
`messages.en.json`, leaving service/journal data unchanged. Native confirmations
use the selected locale. Unrecognized OS or firmware diagnostics remain original.
Settings schema stays at version 1; missing language/update preferences default
to zh-CN and startup checks enabled.

`updates.py` uses one daemon worker outside printer locks. It fetches only
`https://api.github.com/repos/3dhaoxinren/LayerDock/releases/latest`, with normal
TLS validation, no authentication, redirects disabled, an 8-second socket timeout,
a 512 KiB response bound and a minimum one-minute interval. Stable numeric
semantic-version tags are compared numerically. Drafts/prereleases are rejected
and release URLs must match the fixed repository. Errors become bounded status
codes; response bodies and private network details are not displayed.

The startup check is optional and runs once. A manual button can retry. Release
links use fixed HTTPS destinations, ignoring caller-supplied URLs. No artifact is
downloaded, installed or executed. Replacement stays outside live transfers.
The canonical version is `marsdesk.__version__`; packaging reads it directly and
tests verify the Windows version resource. Real update detection is checked again
against the published Release API after publication.

## Security review and constraints

- Local HTML/SVG templates use innerHTML with escaped dynamic data. Translations
  are local resources, not network HTML. UI tests include malicious-looking names.
- SQLite uses parameters. Terminal paths are confined to known storage roots;
  names are validated/quoted and mutations check file tokens.
- SMB uses validated printer IPv4 and flat CTB names. Worker-owned temporary
  sessions are released without deleting unrelated SMB sessions.
- MD5/Check fields ensure protocol compatibility, not authentication.
- Legacy LAN protocols are not encrypted/authenticated management channels.
  Use trusted networks; do not expose printer management to the public Internet.
- Camera session leaks may require an idle-device reboot; the app cannot evict
  unknown viewers. No firmware update, movement, exposure, heating or pump controls.
- The release EXE is unsigned. Source excludes credentials, printer dumps, private
  diagnostics, vendor executables and local reverse-engineering artifacts.
- Static-scanner innerHTML findings are fixed templates/escaped values; SMB path
  findings are bounded to validated printer shares. Protocol MD5 is deliberate.
- The updater's urllib `open` is flagged as file-path traversal by the generic
  scanner. It opens a constant HTTPS API endpoint with redirects rejected, not a
  user-selected filesystem path; tests verify the URL/redirect boundary.

Unit tests use loopback services, mocks and temporary files. UI tests use offline
fixtures. Hardware verification scope appears in both READMEs; protocol simulation
is not represented as completed live-print validation.
