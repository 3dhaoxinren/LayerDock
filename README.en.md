# LayerDock

[简体中文](README.md) · [Download](https://github.com/3dhaoxinren/LayerDock/releases/latest) · [Supported printers](#supported-printers)

<img src="src/marsdesk/web/brand/layerdock-128.png" width="80" alt="LayerDock mascot">

A Windows desktop manager for resin printers on your local network. Discover and
switch between printers, manage slice files, view cameras, and send completed
slices from a watched folder to a specific printer or a pool of the same model.
Transfers show progress and speed. **Uploading never starts a print automatically.**

Version **0.4.0** adds persistent Chinese/English switching and GitHub Release
update checks. The local WebView2 interface has light and dark themes and needs
no browser server or cloud account. Formerly called Mars Desk, the executable
remains `MarsDesk.exe` to preserve existing settings and firewall rules.

## Install and connect

1. Download `LayerDock-0.4.0-windows-x64.zip` from [Releases](https://github.com/3dhaoxinren/LayerDock/releases/latest).
   Extract it and run `MarsDesk.exe`. Windows 10/11 x64 and the Microsoft Edge
   WebView2 Runtime are required. The executable is not code-signed.
2. Connect your computer and printers to the same trusted LAN. LayerDock opens
   Devices and scans once on startup. Click a device card or enter its IPv4
   address in Connection settings.
3. Use Add all to save discovered resin printers. The top-bar selector controls
   which printer is shown in files, manual uploads, camera and print controls.
4. Open Slice files to upload one or more supported slices. Each queued task keeps
   its original target even when you switch the currently viewed device.
5. Open **App settings → Language** to select English or 简体中文. Changes apply
   immediately without restarting printer services. Filenames, paths and custom
   printer names remain unchanged. Dark theme is a separate preference.

Legacy UDP/SMB connections show Upload only. This does not mean the printer is
idle: confirm on the device before sending. Failed uploads are not silently
retried; unfinished queued tasks can be cancelled.

## Supported printers

Features are enabled by the device's reported protocol and capabilities.
**Having a model thumbnail is not compatibility certification.**

| Printer / protocol | Implemented features | Hardware validation and limits |
|---|---|---|
| **ELEGOO Mars 4 Ultra** · SDCP V1 | Connection, status, GOO upload, watched-folder sending; optional existing maintenance terminal adds file list, preview, rename and delete | Connection, upload and maintenance file management verified on hardware. Some stock firmware lacks an SDCP file-list API. Print commands are implemented and simulated; acceptance did not start a physical print. |
| **ELEGOO Saturn 4 Ultra 16K** · SDCP V3 | Status, file list/sizes, GOO preview, upload/delete, manual print controls, camera, device name, timelapse setting and history | Discovery, connection, attributes, status, files, sizes, preview and camera verified. Actual uploads, deletions, settings changes and print controls still require corresponding hardware acceptance. |
| **ELEGOO Mars 5 Ultra** · SDCP V3 | Same capability-gated V3 features | Same validation scope as above. |
| Other SDCP V1 / V3 resin printers | Protocol- and capability-dependent features | Compatibility candidates, not individually certified models. |
| CHITU legacy UDP 3000 | Manual `.ctb` / `.cbddlp` uploads or recognized device-reported formats | Adapter and simulated tests only; hardware acceptance pending. No reliable status, file list, auto sending or print controls. |
| **EPAX X10 8K/8kW**, **EPAX DX10 PRO 8K/8KW** · SMB | Windows manual CTB copy to the `emmc` share, without overwriting | Requires SMB credentials in discovery data. Adapter and simulated tests only; hardware acceptance pending. No live status, file management or auto sending. |

FDM devices (including identified Centauri Carbon/Neptune families), unverified
SDCP V2 and proprietary cloud protocols are unsupported. This repository does
not contain printer firmware or a Tango browser extension.

The file picker and watcher use recognized formats in `SupportFileType`.
Conservative defaults are `.goo` for V1, `.ctb` for V3/SMB, and `.ctb`/`.cbddlp`
for legacy UDP. Other recognized formats such as `.prz` are eligible only when
reported by the device. An accepted extension does not certify correct exposure,
material or model parameters. LayerDock never converts slice files.

## Files and print controls

Files load after connecting and can be refreshed, searched and sorted by name
or size. On the verified Mars 5 Ultra / Saturn 4 Ultra 16K paths, a refresh uses
HTTP HEAD to retrieve internal GOO/CTB file sizes without downloading slices.
Selecting a GOO file reads about 191 KiB for its embedded 290 × 290 thumbnail.
CTB thumbnails and unverified USB HTTP paths are not currently supported.

Starting a print requires a native confirmation showing the target IP and file
name, followed by checks of the connection identity, file metadata and live idle
status. A completed job can accept new transfers; 100% progress alone never
establishes idle status. Commands with unknown results are not automatically
replayed. Pause/resume/stop are capability-dependent. Deletion is permanent after
confirmation. Device renaming is distinct from file renaming; V3 does not expose
an unverified file-rename command.

Some Mars 4 Ultra firmware has no SDCP network file-list implementation. You may
configure an **already enabled maintenance terminal** under Connection settings →
File access settings. LayerDock does not enable a terminal or change firmware.
This path supports root-folder `.goo` browsing, preview, rename and deletion with
file-token checks, without overwriting existing files. Start unverified USB-path
files from the printer screen. A blank password keeps the previously saved one.

## Watched folders and printer pools

1. Discover, save and connect to the target printers to confirm their model,
   board ID and accepted slice formats.
2. In Auto transfer, select Single printer or Same-model pool, choose the target
   device(s), and choose your slicer's output folder.
3. Enable watching and automatic uploads, then save the binding. You can also
   choose discovery only. Existing files are ignored unless explicitly included.
4. Only the selected folder's first level is scanned. A file must stop changing,
   and the receiving printer must be confirmed idle, before an automatic send.

Bindings work independently of the viewed printer. Transfers are globally serial;
offline/busy targets wait while other ready targets can proceed. Each pool needs
**2–16 printers of the same model, unique board IDs, a common slice format, and
SDCP V1/V3 status support**. One file goes to one device, favoring lighter queued
work and fewer historical assignments. If none are available, the job waits.

To pin a pool task to a specific member, pause the rule, select its queue target,
and enable the rule again. A pinned job waits for that device; it does not silently
move elsewhere. Legacy UDP/SMB devices cannot join automatic pools.

Automatic jobs and dedupe records persist in SQLite, keyed by binding/target,
normalized path, size and nanosecond modification time. Restored rules start
paused until enabled. Manual queues exist only in the running process. Renamed
or re-exported slices count as new versions; there is no whole-content dedupe.

If a transfer is interrupted or confirmation is lost, its result becomes
unconfirmed and stays pinned to the original printer. Check the printer's files
and select Confirm delivered, or End task and upload manually if needed.
Unconfirmed tasks are never automatically resent or reassigned. Resolve pending
jobs before changing/removing their rule. Do not delete the database to clear
the queue: doing so loses dedupe history. No uploads start printing automatically.

Pool assignment, interruptions and restart dedupe have simulated test coverage;
same-model multi-printer hardware uploads remain unverified.

## Camera, device settings and history

- Open the current device camera manually. Video is capped at a 640-pixel long
  edge and 4 fps, without audio. Leaving Devices, switching printers, minimizing
  or closing the window stops playback. Reopen manually after returning.
- Decoding runs in a separate process. Some firmware retains stale sessions after
  an abnormal disconnect. Close other viewers, or reboot an idle printer if the
  camera session limit remains full. LayerDock cannot evict unknown viewers.
- Device rename and print timelapse settings require reported capability, idle
  checks and native confirmation.
- Fetch the latest 30 print-history entries on demand. Historical video downloads
  are not implemented.
- UV/vat temperatures, heater state, film usage and remaining storage are shown
  only when reported. There are no axis, exposure, heater, fan or pump commands.

Idle UI polling checks changes every 2 seconds, every second during uploads and
every 10 seconds while minimized. Stable images are cached and omitted from
unchanged snapshots. The single-instance guard prevents duplicate windows.

## GitHub update checks

**App settings → Check for updates** reads this repository's latest stable GitHub
Release. Startup performs one optional background check; repeated checks have a
minimum one-minute interval. The UI reports current/new version, no release,
network failure or rate limiting. Drafts, prereleases and malformed tags are rejected.

No GitHub login or token is needed. Printer IPs, filenames, folders, credentials
and slices are not sent. GitHub receives normal HTTP connection metadata and the
application version in the User-Agent. Nothing is downloaded, installed or
executed automatically.

Open View releases to download an update. Finish transfers and close LayerDock,
then replace `MarsDesk.exe` at its original location and reopen it. Keeping the
path preserves existing firewall rules. Data in `%APPDATA%\MarsDesk` remains;
restored folder rules still require manual enabling. Future stable tags such as
`v0.4.1` published to `3dhaoxinren/LayerDock` are detected automatically.

## Network and local data

| Flow | Direction / port |
|---|---|
| Discovery | Computer broadcasts UDP 3000 |
| SDCP V1 | Printer connects to computer TCP 1883; pulls files from TCP 1884 during uploads |
| SDCP V3 | Computer connects to printer TCP 3030 for WebSocket / HTTP |
| Legacy CHITU | Computer and printer communicate on UDP 3000 |
| EPAX SMB | Computer accesses the printer's Windows SMB `emmc` share |
| Updates | Computer accesses `api.github.com` over HTTPS 443 |

LayerDock never changes firewall rules automatically. V1 may need a narrow private
network inbound exception for the printer to reach MarsDesk.exe on TCP 1883/1884.
Allowing only 1883 may connect successfully while uploads stall at 0%. V3 does not
use those inbound listeners. Camera playback uses printer RTSP/UDP and a local
decoder proxy, without opening a public management service.

V1's temporary file server restricts source IP and uses a random path token.
V3 chunks carry protocol MD5/Check fields; legacy UDP uses offsets and checksum
bytes. These are transport protocol checks, not validation of printer-specific
slice parameters. There is no additional full-file readback after an upload.

Settings, rotating logs and automatic jobs reside in `%APPDATA%\MarsDesk`:
`settings.json`, `marsdesk.log`, and `dispatch.sqlite3`. Maintenance passwords
are Windows-user DPAPI-encrypted in `terminal-profiles.json`; moving to another
computer/user requires reconfiguration. EPAX discovery credentials stay in memory.
Terminal/SDCP/legacy transports are for trusted LANs, not Internet exposure.

## Development and builds

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\python -m marsdesk

.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m unittest discover -s tests -q
.venv\Scripts\python -m PyInstaller --noconfirm --clean MarsDesk.spec
```

Development uses Python 3.12; minimum version is 3.11. For offline UI acceptance,
run `tools/test_ui_i18n.py` with Playwright and an installed Edge browser. It uses
mock devices and does not send printer commands. The published entry point is
the WebView2 desktop; `app.py` is a historical Chinese Tk fallback.

The local model catalog contains 173 models across 24 brands. Image provenance
and upstream ownership are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Original code, documentation and mascot artwork use [MITNC-1.1](LICENSE); third-party
model images/libraries retain their own terms. See [DESIGN.md](DESIGN.md) for
architecture and operating limits.
