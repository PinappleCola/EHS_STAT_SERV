# EHS_STAT_SERV — DART-B ADS-B Decoder

Real-time ADS-B/Mode-S decoder and surveillance display. Reads Beast-raw frames
from an **ADSBee 1090** USB receiver, decodes Extended Squitter and EHS (Enhanced
Surveillance) registers, and serves a live map and grid via WebSocket + HTTP.

Runs on **Raspberry Pi 5** and **Windows 10/11** (Python 3.8+).

---

## Requirements

Daily telemetry, audit and console databases are created automatically at
03:00 Australia/Sydney, with restart recovery and separate permanent settings.
See [ULTRA database storage](DARTS/DATABASES.md) for filenames, schemas,
legacy-file handling and the limits of the durability guarantee.

- Python 3.8 or later
- An [ADSBee 1090](https://adsbee.io) receiver connected via USB

---

## Quick Start

### Raspberry Pi 5 / Linux

1. **Grant serial port access** (one-time; log out and back in after):
   ```bash
   sudo usermod -aG dialout $USER
   ```

2. **Find your serial port:**
   ```bash
   ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null
   ```
   The ADSBee 1090 typically appears as `/dev/ttyACM0`.

3. **Configure the port** in `DARTS/runtime_config.json` if it differs from the
   default (`/dev/ttyACM0`):
   ```json
   {
       "port": "/dev/ttyACM0",
       "receiver_a": { "port": "/dev/ttyACM0" }
   }
   ```

4. **Run:**
   ```bash
   cd DARTS
   bash run.sh
   ```
   The script creates a virtual environment, installs dependencies, and starts DARTS.

---

### Windows 10 / 11

1. **Find your COM port:** open Device Manager → Ports (COM & LPT). The ADSBee 1090
   typically appears as *USB Serial Device (COMx)*.

2. **Configure the port** in `DARTS/runtime_config.json` if it differs from the
   default (`COM5`):
   ```json
   {
       "port": "COM5",
       "receiver_a": { "port": "COM5" }
   }
   ```

3. **Run** (double-click or from a Command Prompt):
   ```bat
   cd DARTS
   run.bat
   ```
   The script creates a virtual environment, installs dependencies, and starts DARTS.

4. **Testing commits and Stream Deck deployment:**
   For a streamlined Windows workflow that prevents folder confusion and automates testing, deployment, and rollback:
   ```powershell
   .\tools\dev.ps1 setup    # One-time setup: confirm authoritative repository
   .\tools\dev.ps1 status   # Check active commit & detect stray copies
   .\tools\dev.ps1 test     # Run regression test suite
   .\tools\dev.ps1 deploy   # Safely deploy plugin with automatic backup
   .\tools\dev.ps1 rollback # Restore last known good build
   ```
   See [DEV_WORKFLOW.md](DEV_WORKFLOW.md) for full instructions.

---

## Manual Setup (any platform)

```bash
cd DARTS
python3 -m venv .venv
# Linux/macOS:  source .venv/bin/activate
# Windows:      .venv\Scripts\activate.bat
pip install -r requirements.txt
python darts.py
```

---

## Documentation

| Guide | Contents |
|---|---|
| [Windows development workflow](DEV_WORKFLOW.md) | Testing commits, deploying the Stream Deck plugin, diagnostics, and rollback |
| [Stream Deck quickstart](DARTS/STREAMDECK.md) | API-driven keys, scripts, and endpoint reference |
| [Stream Deck plugin guide](DARTS/streamdeck/plugin/README.md) | Plugin installation, configuration, and troubleshooting |
| [Plugin build guide](DARTS/streamdeck/plugin/BUILD.md) | Native builds, validation, and packaging |
| [Button design specification](DARTS/streamdeck/plugin/BUTTON_SPEC.md) | Button behavior and guidance for adding controls |
| [Architecture](DARTS/ARCHITECTURE.md) | Data flow, heading arbitration, and known risks |
| [Data point reference](DARTS/DATA_POINTS.md) | Decoded telemetry fields and static map data |
| [Data validity model](DARTS/DATA_VALIDITY.md) | Confidence classifications and trust guidance |
| [3D trail exports](DARTS/TRAIL_EXPORTS.md) | Export schema, scheduling, retention, and filenames |
| [Sound files](DARTS/SOUND_FILES/README.md) | Sound naming, trigger IDs, and playback behavior |

The vendored Gorilla WebSocket README under `DARTS/streamdeck/plugin/src_go/vendor/`
documents that dependency rather than the DARTS application.

## Interfaces

| Interface | Default address | Description |
|-----------|----------------|-------------|
| WebSocket | `ws://localhost:8765` | Live aircraft state (1 Hz) |
| HTTP API  | `http://localhost:8766` | Field definitions, grid config |
| Live map  | `http://localhost:8766/map` | Browser map view |
| Live grid | `http://localhost:8766/grid` | Browser tabular view |

---

## Private visitor view

The optional visitor gateway serves a separate, read-only map and grid without
changing the local DARTS controls. Its map disables receiver, configuration,
element-management and export controls and omits the IFR waypoint layer.
The gateway blocks control APIs and discards visitor WebSocket messages; it
does not forward local Stream Deck commands to visitors.
Visitor WebSocket snapshots omit local audit configuration, audit alerts,
waypoint scoring and server performance metrics. As a result, live audit alerts
and waypoint scoring indicators are not available in the visitor map. Aircraft
and VDL-M2 data remain available; local system logs, receiver identifiers and
local feed paths are omitted from visitor responses.

Hosting is **off by default** on every DARTS installation and does not start
automatically when DARTS starts. On the hosting PC, open the local map at
`http://localhost:8766/map` and select **WEB HOSTING**. The menu saves settings
for that PC and starts or stops both the visitor gateway and its Cloudflare
tunnel process. It cannot control hosting on another PC. Stopping hosting
leaves DARTS running.

One-time Cloudflare setup on the hosting PC:

1. Install [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/)
   and make it available on your PATH, or provide its full executable path in
   the menu.
2. Create a **locally managed** tunnel. In a terminal, run
   `cloudflared tunnel login`, then `cloudflared tunnel create darts-live`.
   Cloudflare prints the tunnel ID and the path to its credentials JSON file.
   Keep that file and the Cloudflare login certificate private.
3. Create a DNS route with
   `cloudflared tunnel route dns darts-live live.example.com`, replacing the
   hostname with your own. Resolve any existing DNS record conflict in
   Cloudflare rather than replacing an unrelated site.
4. Configure a Cloudflare Access application and restrictive allow policy for
   the **entire** hostname. In WEB HOSTING, enter the hostname, tunnel ID,
   credential file path and cloudflared path. Enter your Access team domain
   (`https://YOUR-TEAM.cloudflareaccess.com`) and the application's Audience
   (AUD) tag from the Zero Trust dashboard. The credential file contents never
   go into the menu. Confirm Access is configured, then select **START HOSTING**.

The gateway validates a Cloudflare Access application token on every HTTP
request and WebSocket connection, including its signature, issuer, audience
and expiration. Requests without a valid token are denied even if the public
hostname is accidentally left unprotected. A WebSocket closes when its token
expires; reload the page to reconnect. The gateway must reach your team's
Cloudflare Access signing-key endpoint and fails closed if it cannot validate
the token. This check does not verify the allow policy itself: test that
unapproved visitors are denied. Hosting requires Python 3.9.2 or newer;
other DARTS functions continue to support Python 3.8.

The menu starts only processes it owns; it does not stop independently run
cloudflared services or other tunnel replicas. Its status reports whether those
processes are running, **not** whether Cloudflare is connected, Access is
enforced, or visitors can reach the site. Settings are saved in the ignored
`DARTS/hosting.local.json` file; it contains paths and identifiers, not the
credential file contents. Hosting is stopped when DARTS exits normally.

For manual troubleshooting, the gateway can also be started separately with
`DARTS\.venv\Scripts\python.exe DARTS\visitor_gateway.py --access-team https://YOUR-TEAM.cloudflareaccess.com --access-audience YOUR-APP-AUD`
on Windows, or the equivalent `DARTS/.venv/bin/python` command on Linux. It listens only on
`127.0.0.1:8767`, with local pages at `/map` and `/grid`. If DARTS uses
non-default ports, pass `--http-port` and `--ws-port`; `--port` changes the
gateway port. The menu does not manage a gateway started this way.

**The gateway requires Cloudflare Access to authenticate visitors.** Before
publishing it, configure Cloudflare Access for the entire visitor hostname with a restrictive allow
policy. The menu generates tunnel routing only to `http://127.0.0.1:8767`. Keep
ports 8765, 8766 and 8767 closed to the internet; do not forward them on the
router or point the tunnel at DARTS's local control ports. Verify that an
unauthorized browser is denied, an approved user can access both pages, and
the WebSocket connects through the same protected hostname. Never share
Cloudflare tunnel tokens or login codes. The gateway must remain running for
visitors to see the site.

Each viewer adds a DARTS WebSocket client and can request trail history. Monitor
receiver performance, CPU and network use when introducing visitors; the
gateway does not guarantee unchanged processing or delivery latency.

---

## Sound alerts

- Put alert WAV files in `DARTS/SOUND_FILES/` using `XX_description.wav`.
- IDs `01`-`07` are active sound triggers, while `08`-`10` are reserved for future use.
- DARTS ignores missing numbered files, so unconfigured sounds stay silent without failing the app.
- Sound playback happens in the browser live map over the existing localhost HTTP/WebSocket stack, so browser autoplay rules may require a click or other user interaction before audio can play.
- WAV clips under about five seconds are recommended; larger uncompressed files increase transfer, memory, and startup cost.

See `DARTS/SOUND_FILES/README.md` for the current ID map and duplicate-file behavior.

---

## Live map controls

The ULTRA clocks show ZULU and Sydney time, switching between AEST and AEDT automatically. Press **M** to hide or restore the overlays while keeping the logo and clocks visible, **C** to toggle the side menus, and **T** to toggle the timeline. These shortcuts do not activate while typing in a field. **ACARS** is a visual placeholder and does not yet display data.

## VDL2 live console

### Launching dumpvdl2 from HYPER

Open **DECODER MNGR** and use **DUMPVDL2 LAUNCHER (RTL-SDR)** to enter the full
path to your installed `dumpvdl2.exe` (Windows) or `dumpvdl2` (Linux/macOS).
The executable runs on the PC hosting the Python server, not the browser PC.
This launcher uses the existing native executable; it does not install drivers,
compile dumpvdl2, or invoke WSL.

The initial settings match the working Nooelec RTL-SDR command: device `0`,
gain `50`, bias-T enabled, filter `all,-avlc_s,-acars_nodata`, UTC, and
`136.975, 136.925, 136.875` MHz. Device can also be an RTL-SDR serial number.
Gain, bias-T, PPM correction, frequencies, filter, executable and archive directory
are editable. **Bias-T supplies antenna power: leave it enabled only for a
compatible antenna setup.** The installed build must support these switches,
including `--bias`.

**SAVE SETTINGS** persists settings under `vdl2_decoder` in
`DARTS/runtime_config.json`. **START** saves and launches them. Daily archives
are written under the archive directory (default `DARTS/auto_archive/VDL2`; relative
paths are resolved from `DARTS`):

- `VDL2_RAW_AEDT_31DEC26_2303_0000.txt`: dumpvdl2's human-readable decoded text.
- `VDL2_JSON_AEDT_31DEC26_2303_0000.txt`: unchanged newline-delimited dumpvdl2 JSON.

The files share a daily serial, and each filename uses its own first message's
Sydney date and time. AEST replaces AEDT when applicable. Empty live files
start with `ACTIVE_` and `0000` for the time, then are renamed on the first
message. Windows default to **00:30–00:30 Australia/Sydney**. Set
`VDL2_DAILY_ROLLOVER` in `runtime_config.json` to a four-digit local HHMM and
restart to change it. Existing windows finish before a changed schedule starts.
The midnight 3D export and 03:00 daily databases have separate runtime settings.
The former default `data/vdl2` is redirected to the new default; explicitly
configured custom archive directories are retained. Earlier files remain where
they were and are not moved or deleted.

dumpvdl2 writes unchanged text and JSON to a unique session spool; ULTRA copies
complete lines to the daily files, usually within one second. A durable journal
replays interrupted copies without duplicate bytes, and later starts append to
the same daily files. Date-suffixed text spools produced by Windows dumpvdl2
builds are also discovered in registered sessions. `decoder.log` holds the session
diagnostics. New session spools are kept in `auto_archive/VDL2/dumpvdl2_text_logs/`
(or `dumpvdl2_text_logs/` under a custom VDL2 archive directory), with a separate
subdirectory for each decoder start. Older spools remain where they were and
are still used for recovery. These files are decoded dumpvdl2 output, not raw RF
samples; the configured dumpvdl2 message filter still applies. The spool, archive
state and files are retained; they can require
roughly twice the VDL2 output size, so monitor disk usage and back them up
together. Do not move or delete them while ULTRA is running. A spool failure is
reported in Decoder Manager and the server console; retained data is retried when
storage recovers.
An unfinished line stays in its spool and is reported as unarchived bytes until
the line is completed; it is not silently discarded.
The raw-text header remains **UTC** (`GMT`), because dumpvdl2's unmodified
output is used consistently across supported platforms. The map also displays
Sydney time. These files are decoded dumpvdl2 output, not raw RF frames.

A running process is not proof of RF reception: check diagnostics and incoming
frames. A power cut, full disk, dumpvdl2's own output-queue overflow, or receiver
downtime can still lose data; the spool does not guarantee zero loss. Exit codes
and failures are displayed rather than silently restarting the decoder.

**STOP** terminates only the process HYPER started; an unresponsive process is
killed after five seconds. Archives remain available. Stop before changing
settings or selecting an external feed, and stop an independently launched
decoder yourself if it already owns the receiver. Normal HYPER shutdown also
stops its managed decoder. HYPER never auto-launches a decoder on startup.
For launch controls, open the server-hosted map at
`http://localhost:8766/map` (or your configured HTTP port) on the server PC.
Remote browser origins and standalone `file://` pages cannot control native
processes; the existing external-file feed still works as before. No shell
command or unrestricted extra-argument field is used.

### Using an independently launched decoder

In the live map, open **DECODER MNGR**, enter the full path to DumpVDL2's
newline-delimited JSON file under **VDL2 JSON FEED**, and select **SAVE**.
The path is persisted as `vdl2_json_path`. Use **VDL-M2** to show or hide map
elements and **VDL-M2 CONSOLE** to independently show or hide the
console; reading continues while either is hidden.

An independently selected external feed starts at the end of its file; a
managed decoder reads the entire current daily JSON archive, including messages
from previous launches that day. Both are polled approximately once per second.
The draggable, resizable console inspects **one selected
message**, with a scrollable payload, source/destination addresses and any
currently matched live ADS-B callsigns, radio telemetry, and reception times
in Zulu and Sydney local time (AEDT/AEST). Its layout is saved in the browser.
**LIVE** follows the latest received message; turn it off or use the arrow
buttons to browse every message available in the selected daily archive (or
observed during the current external-feed session).
Reception continues while browsing, and the counter shows how many newer
messages are waiting. Returning to LIVE does not replay old typing effects.
Only newly received messages type out; polling, ADS-B refreshes, historical
selection and reopening the console never retype an existing message.
History uses offsets into the original JSON file, not an unlimited in-memory
payload buffer. The counter shows the selected index and total scrollable daily
messages for the managed decoder. Switching feeds or replacing/truncating the
file starts a new history session; keep the archive file available while browsing.
Clicking an envelope toggles a small floating box beside it containing only
its ACARS message, with the coordinate string used for the fix highlighted.
Click the same envelope again or elsewhere on the map to dismiss it; the live
console continues displaying the stream independently. The live stream highlights coordinate strings
accepted by the position parser, even after the associated marker expires.
The source is decoded JSON, not the original radio-frame bytes.
Frames are not deduplicated or reassembled by DARTS. File
errors and counts of invalid JSON lines are displayed in the console status.
The ADS-B MATCH badge is green when either aircraft endpoint matches an active
ADS-B track in the map's live aircraft list (not limited to the viewport).
The badge and resolved callsigns follow the map's active/inactive classification and clear when
the ADS-B WebSocket disconnects; ground-station addresses are not highlighted.
The VDL-M2 layer shows cyan envelope markers for validated H1/M1 `POSS` position
reports, labeled with the ICAO and message type. Each ICAO/message type keeps a
10-minute history with a fading trail; a selected message box follows its envelope
as the map moves and closes when the fix expires or the VDL2 layer is hidden.
Validated ADS-C Basic Reports on the same layer use a small aircraft silhouette
at the reported latitude/longitude, rotated to the valid true-track value when
available. Its ICAO and `ADS-C BASIC` label use the same data-tag styling; when
track is unavailable, the map uses a point marker rather than implying direction.
VDL2 markers also support the map's measurement tool: Ctrl-click a marker to
start a measurement, then Ctrl-click another marker, waypoint, or aircraft to
lock the other endpoint. Hovering previews a snapped measurement; an ordinary
click still opens the message popup.
Complete CRC-valid H1/DF `RSI` reports are also plotted as aircraft silhouettes
using the decimal-degree `LAT`/`LON` row and `TTRK` (true track). Negative tracks
are normalized to 0–360 degrees (`-73` becomes `287`); reports with invalid
coordinates, invalid date/time, or a missing/nonzero `POS-ERR` are not decoded
as position fixes. RSI fixes expire ten minutes after the payload UTC date/time
and use the same source labels, measurement controls, and configurable extracted
value text color as ADS-C reports.
ADS-C waypoint-change events also plot the reported current fix, labeled
`ADS-C WPT CHANGE`. Basic and waypoint-change reports can include predicted
`NEXT` and `NEXT+1` points, shown as separate triangle markers linked from the
reported current position by a dotted route, not as observed
aircraft history. Their tags include the ICAO and predicted-point type; clicking
one shows its coordinates and available predicted altitude and ETA with an
explicit prediction notice.
The current fix uses valid true track when supplied, otherwise a direction-neutral
point. ADS-C altitude-range and lateral-deviation events also plot their reported
positions, labeled `ADS-C ALT RANGE` and `ADS-C LAT DEV`; the event type does not
identify the trigger threshold. Their popups show available altitude and reported
position accuracy. ADS-C report timestamps use seconds past the UTC hour resolved
against reception; Basic reports without a timestamp use capture time. Reports
and their predictions expire together after ten minutes. These decoded reports
are excluded from ADS-B-correlated message dots.
Validated XID handoff aircraft-location parameters (`ac_location`) are plotted
as a point with a dotted circle. XID coordinates are rounded to one decimal
degree, so the circle's roughly 4 NM radius near Sydney is a conservative
coordinate-rounding estimate, **not reported sensor accuracy**. The XID marker
uses the frame capture time, retains any decoded altitude for measurement, and
opens the full decoded payload on click. Its extracted coordinates, altitude,
and estimated radius are shown in the console using the configurable position
data text color.

Other newly observed VDL2 messages with an aircraft source ICAO matching an
active ADS-B track create small dots on the **VDL-M2** layer. Successfully
decoded POSS, ADS-C reports, RSI, and XID locations do not also create these dots.
Each dot is anchored to the ADS-B coordinates available when the browser first
receives the message, with the altitude-trail color for that observed altitude.
This is a correlation point, **not a position reported by the VDL2 message**.
Dots do not move with the aircraft. Click to toggle the full ACARS text (or
decoded JSON for messages without ACARS text); Ctrl-click supports measurement.
Dots persist while their ICAO remains in the live ADS-B aircraft list, including
its inactive/coasting period, and are permanently removed on disappearance or
ADS-B disconnection. Reappearing aircraft start fresh; old buffered messages
are never restored. Reloading the map or changing/restarting the VDL2 feed starts
a new dot session without replaying its initial buffer. Reading and correlation
continue while the layer is hidden. Live snapshots retain a bounded recent
buffer; newly read batches are sent separately so larger batches can still
create message dots. The inspector browses the full current-session history
independently of that buffer.
The **EXTRACTED DATA** collection shows bright-yellow chips for available
positions, altitude, accuracy, true track, predictions, rounding radius, airport
references and matched IFR identifiers from `DARTS/IFR_WAYPOINTS.geojson`.
Corresponding values are highlighted yellow in the selected payload. Position,
prediction and geolocated airport chips focus a separate map highlight without
changing ADS-B tracks; unavailable airport coordinates are identified in the
chip tooltip. **IFR chips are informational only**: no plotting, route inference,
or next/visited semantics. An ADS-B POSITION chip is shown only when an actual
browser-observed correlation point exists for that message, never by assigning
the aircraft's current coordinates to an old message.
The VDL2 console adds the extracted position and true track to the report.
Inspector chips and extracted payload values are always bright yellow.
Map message popups use yellow by default; set `vdl2_position_data_colour` in
`DARTS/runtime_config.json` to an opaque `#RGB` or `#RRGGBB` color to change it,
then restart DARTS. ADS-C and ACARS position reports require complete, CRC-valid
messages and valid coordinates; XID locations require an aircraft source,
valid coordinates, and a decoded `ac_location` parameter. XID locations use
the VDL2 frame capture time, while reports with payload timestamps use those
timestamps for their ten-minute lifetime.
The console, marker labels, and message boxes use the aircraft data-tag font.
Newly received VDL2 message batches play sound `08` (New VDL2 Message), using
the existing browser audio system after user interaction. Initial buffered
messages and repeated polls do not replay alerts; notifications continue while
the VDL2 layer is hidden. Batches share one notification to avoid overlapping
audio during bursts.
The embedded VDL2 console types out new text using small, scheduled updates,
preserving its existing text colors without additional visual effects.
Unchanged text is not retyped. Large updates finish within roughly 0.75 seconds
under normal browser scheduling; hiding the console shows the full text without
animation. This affects only display, not feed ingestion or position plotting.
The console scale defaults to `1`. Adjust the marker-label and message-box scale with `vdl2_position_label_scale` in
`DARTS/runtime_config.json` (default `1`, accepted range `0.5`–`3`). Restart
DARTS after changing the setting. Fixes remain visible for ten minutes from
their payload UTC report time (resolved relative to capture time), or from the
frame capture time for XID. Reports that fail their parser's validation are not
plotted.
These markers are independent of ADS-B positions and do not alter its tracks.

### VDL2 airport lookup

The bundled airport database is `DARTS/airports.JSON` (case-sensitive filename
on Linux), a JSON object keyed by four-character airport identifiers, for example:

```json
{
  "YSSY": {"icao": "YSSY", "name": "Sydney Airport"},
  "YPAD": {"icao": "YPAD", "name": "Adelaide Airport"}
}
```

The full database retains local identifiers containing digits or underscores,
but only four-letter alphabetic codes are used for automatic ICAO matching.
The bundled Australian IFR waypoints are in `DARTS/IFR_WAYPOINTS.geojson`.
Update these files inside `DARTS`, not at the repository root.

Additional fields such as IATA code, coordinates, city, and timezone are
accepted but are not used for matching. Each newly received VDL2 message is
checked for complete four-letter codes in decoded ACARS/XID payload values.
Matching is case-insensitive; embedded strings such as `XYSSYX`, `YSSY123`,
or `YSSYYPAD` are not matched. Matches use the existing configurable yellow
position-data text color in both the console and message popup. Each associated
observed VDL2 fix or ADS-B-correlated message dot gets a sorted, deduplicated
airport-code tag; multiple codes are references, not inferred departure,
destination, or route information.

The lookup is cached and reloaded when the file changes. Changes apply to new
messages, not previously buffered fixes or dots. A missing or malformed file
disables airport matching and displays a lookup warning in the VDL2 console;
VDL2 reception and position parsing continue. No airport lookup is performed
in the ADS-B decoder, WebSocket emission, or map redraw loop. VDL2 data does
not modify ADS-B aircraft state, but the server and browser still share CPU
resources, so high message volumes can affect responsiveness.

## Configuration (`DARTS/runtime_config.json`)

The ULTRA logo and clocks use `NO_SERVER_COLOUR`, `SERVER_NO_DATA_COLOUR`,
and `SERVER_ACTIVE_DATA_COLOUR` for disconnection, a connected server without
recent ADS-B data, and active ADS-B data respectively. TCAS RA remains red.
`TIME_FONT` changes the clock font only; `TOGGLE_BUTTON_FONT` changes the side
buttons. Both default to `Hornet Display`, which must be installed locally (a
sans-serif fallback is used otherwise). Set `OFF_TOGGLE_FILL_COLOUR`,
`OFF_TOGGLE_FONT_COLOUR`, `ON_TOGGLE_FILL_COLOUR`, and `ON_TOGGLE_FONT_COLOUR`
to customize the side-button colors. Receiver A/B text retains its status colors.
Colors accept `#RGB` or `#RRGGBB`. Restart DARTS after editing these settings.

| Key | Default (Windows) | Default (Pi/Linux) | Description |
|-----|------------------|--------------------|-------------|
| `port` | `COM5` | `/dev/ttyACM0` | Primary receiver serial port |
| `baud` | `115200` | `115200` | Baud rate |
| `ws_host` | `localhost` | `localhost` | WebSocket bind address |
| `ws_port` | `8765` | `8765` | WebSocket port |
| `http_port` | `8766` | `8766` | HTTP API port |
| `rx_mode` | `A` | `A` | Receiver mode: `A`, `B`, or `DUAL` |

All keys can also be overridden with environment variables:
`EHS_PORT`, `EHS_BAUD`, `EHS_WS_HOST`, `EHS_WS_PORT`, `EHS_HTTP_PORT`, `EHS_RECEIVER_ID`.

### Aircraft DATA TAG appearance

Edit the nested `data_tag_style` object in `DARTS/runtime_config.json`, for example:

```json
"data_tag_style": {
    "font_family": "Courier New",
    "font_size_px": 16,
    "text_colour": null,
    "active_text_colour": "#ffd166",
    "inactive_text_colour": "#94a3b8"
}
```

- `font_family`: one installed font family name (not a CSS font declaration or
  comma-separated list), 1–100 ASCII letters/digits/spaces/underscores/hyphens,
  starting with a letter. Default: `"B612 Mono"`. The browser uses the named
  font if available, then B612 Mono, Consolas, and monospace. Generic families
  such as `"monospace"` and `"sans-serif"` are also supported. This setting does
  not download additional fonts.
- `font_size_px`: a finite JSON number from **8 to 32** inclusive; fractional
  sizes are supported. Default: `11`. Line spacing, padding, and tag boxes scale
  with size and measured text; selected tags remain bold.
- `active_text_colour` / `inactive_text_colour`: independently set **tag text only**
  using opaque hex colours (`"#RGB"` or `"#RRGGBB"`), or `null` (default).
  Aircraft become non-active at **10 seconds or more since last_seen**, and return
  to active on a fresh update. The separate five-second symbol/trail coasting
  behavior is unchanged.
- `text_colour`: legacy active-colour fallback, with the same hex validation.
  Active text uses `active_text_colour`, then `text_colour`, then the original
  cyan (`#38bdf8`). Inactive text uses `inactive_text_colour`, then the original
  grey (`rgba(148, 163, 184, 0.9)`), **never** the legacy colour. The shipped JSON
  explicitly uses cyan and opaque grey (`#94a3b8`); remove or set the active
  override to `null` to use a legacy `text_colour` setting.
  Selected tags stay white; emergency squawk and active TCAS RA fields stay red,
  taking precedence even on selected tags. Symbols, boxes, leader lines, trails,
  other map labels, the grid, and Stream Deck are unaffected.

Missing/invalid settings fall back independently to their defaults; missing or
malformed files use defaults. For each colour, `null`, missing, or invalid values
mean no override and follow the fallback order above, without discarding other
valid settings. Restart DARTS after editing the JSON, then refresh the map
browser. The map reads the validated settings from `GET /api/data-tag-style`
on page load; an unavailable/malformed API response also leaves safe defaults.
Receiver configuration saves preserve these settings. No localStorage edits
are needed.

---

## 3D trail exports (Kepler.gl)

The **EXPORT 3D** button downloads `/api/trails/export3d.geojson`; automatic
exports are also supported. See the [3D trail export guide](DARTS/TRAIL_EXPORTS.md)
for the schema, filenames, scheduling, retention, and Kepler.gl workflow. These
decoder-derived values are for visualisation, not safety-critical decisions; see
[Data Validity](DARTS/DATA_VALIDITY.md).

---

## Waypoint Scoring LUT

Waypoint scoring defaults and score-to-colour bands are configured in:

- `DARTS/waypoint_scoring_lut.json`

Supported keys:
- `SCORING_RAD_INNER` (NM)
- `SCORING_RAD_OUTER` (NM)
- `POINTS_DECAY_PER_HOUR`
- `RAD_OUT_CROSS_AWARD`
- `RAD_IN_CROSS_AWARD`
- `SCORE_TABLE` entries with `SCORE` and `COLOUR_STATE` (`[R,G,B]`)

---

## Dual-Receiver Mode (SIGINT triangulation)

Set `"rx_mode": "DUAL"` and configure both `receiver_a` and `receiver_b` ports.
DARTS will deduplicate frames received by both antennas and use time-difference
of arrival to triangulate transmitter positions.
