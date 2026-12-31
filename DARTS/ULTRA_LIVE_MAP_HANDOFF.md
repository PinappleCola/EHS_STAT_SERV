# ULTRA Live Map Upgrade - Developer Handoff

This guide records the live-map and static-map-data changes made on 16-17
December 2026. It is intended to let the next developer understand the
resulting UI, its data flow, configuration, migration requirements, and the
tests to run before extending it.

The work was delivered in three merged pull requests:

- [#82 - Upgrade live map overlay and rename map sources](https://github.com/PinappleCola/EHS_STAT_SERV/pull/82)
- [#83 - Refine ULTRA overlay controls and clocks](https://github.com/PinappleCola/EHS_STAT_SERV/pull/83)
- [#84 - Customize ULTRA controls and status styling](https://github.com/PinappleCola/EHS_STAT_SERV/pull/84)

## Scope and guardrails

### Aircraft display controls

The left column contains AIRCRAFT, DYNAMIC AIRCRAFT, ICON COLOUR,
PHOSPHOR GLOW and SMALL/NORM/LARGE ICON controls. MAP COLOUR uses the same
colour-picker style as ICON COLOUR. ADS-B on the right controls trail lines
only; FEELER controls the forward stick independently, subject to AIRCRAFT.
Turning AIRCRAFT off hides icons and feelers but retains data tags when
ADS-B is on. Turning both off hides aircraft tags as well. Neither toggle
stops reception, trail collection or database logging.

Feelers are 32 screen pixels from the aircraft centre, independent of speed,
zoom and icon size. They use the same colour and bearing as the aircraft.
ICON COLOUR sets the ordinary aircraft/feeler colour; emergency squawks,
TCAS alerts and ground-state colours still take precedence.

Aircraft orientation prefers valid ground track, including zero degrees,
then display heading. Autopilot selected heading is never used as a travel
bearing. The old one-minute speed vector and truthiness checks could produce
long feelers and incorrect northbound orientation. The server's arbitrated
display heading may still differ from actual ground track; raw track,
magnetic heading and selected heading must remain distinct in database
schemas. This change does not alter receiver data or database values.

On page launch: ADS-B, AIRCRAFT, FEELER, LANDMARKS, AERODROME and MAP are on;
MAP MONO, VDL-M2, ACARS, IFR, VFR, AUDIT and VDL-M2 CONSOLE are off.
The basemap starts enabled when Leaflet is available. Appearance settings
(dynamic icons, glow, size and icon colour) are stored in browser localStorage;
aircraft and feeler visibility reset to on each launch.

- The map, aircraft rendering, trails, basemap providers, and existing map
  tools were intended to retain their behavior. The major UI changes are to
  the overlay around the map.
- Keep ADS-B aircraft/trails, VDL-M2 positions, the VDL-M2 console, and static
  GeoJSON sources as separate concerns. In particular, hiding VDL-M2 map
  elements must not hide its console or alter ADS-B state.
- Static GeoJSON is loaded by the backend and served as source collections
  through `/api/map-data`; filenames are backend file paths, not API source
  names.
- `DARTS/live_map.html` and `DARTS/darts.py` use CRLF line endings. Preserve
  those line endings when editing either file.
- Configurable color/font values are validated on the server before being
  exposed to the browser. Preserve that validation rather than inserting
  arbitrary runtime-config text into CSS.

## Change history

### Static GeoJSON source names

The five source files are now:

| Runtime file | Internal `/api/map-data` source key | Purpose |
| --- | --- | --- |
| `DARTS/AERODROME.geojson` | `airspace` | Aerodrome-associated features, such as runways, towers, and DMEs |
| `DARTS/AUDIT_POINTS.geojson` | `audit_points` | Audit point features; stable point names remain important to audit configuration |
| `DARTS/IFR_WAYPOINTS.geojson` | `ifr_waypoints` | IFR waypoint features |
| `DARTS/VFR_WAYPOINTS.geojson` | `vfr_waypoints` | VFR waypoint features |
| `DARTS/LANDMARKS.geojson` | `unclassified_waypoints` | Miscellaneous/landmark features and legacy waypoints without a trusted IFR/VFR classification |

The lower-case internal source keys remain unchanged so the live map, scoring,
audit handling, WebSocket revisions, and existing API consumers do not need to
know the disk filenames. The files are expected to contain GeoJSON
`FeatureCollection` objects.

Waypoint sources retain their existing conventions: classified waypoint
points should use `icon: "WAYPOINT"` and the appropriate `flight_rules`
(`IFR` or `VFR`); stable `fix_id`/`canonical_id` values are useful when the
same fix appears in both classified datasets. Legacy waypoints in
`LANDMARKS.geojson` must be explicitly identified as `WAYPOINT` or `WPT` to
remain eligible for waypoint scoring. Other landmarks remain ordinary map
features and are not scored as waypoints.

The new source files are loaded together by the backend and published as one
map-data snapshot. The browser requests `/api/map-data`; WebSocket messages
carry the map-data revision so the browser knows when to fetch a new snapshot.
The **ELEMENT REFRESH** control requests a server reload of all sources.

**Upgrade existing local data carefully:** back up locally edited GeoJSON,
then transfer/merge its features to the new filenames before upgrading. The
backend uses the new names; it does not automatically merge old filenames into
the new files. Review any miscellaneous features remaining in the former
`airspace.geojson` and put those that are not aerodrome features in
`LANDMARKS.geojson`. The existing legacy-feature migration in the backend is
for recognizable audit/waypoint point features found in the loaded aerodrome
source; it is not a general old-filename migration.

Related implementation and documentation:

- File paths and loading: `DARTS/darts.py`, around `AIRSPACE_GEOJSON_PATH`,
  `WAYPOINT_GEOJSON_PATHS`, and `MAP_SOURCE_PATHS`.
- Source semantics and migration note: `DARTS/DATA_POINTS.md`.
- Focused backend coverage: `DARTS/tests/test_map_data_sources.py`.

### ULTRA overlay and controls

The live map now places these elements over the full-screen map/canvas:

- **Top left:** ULTRA logo and two clock lines. The logo and both clock lines
  receive the same server/data status color.
- **Left side:** basemap selector, map monochrome toggle/color picker, decoder
  manager, audit configuration, data-tag configuration, export controls,
  trail capture, element refresh, and snap-location control.
- **Right side:** map layer toggles followed by a spacer and the secondary
  controls: Element Manager, VDL-M2 Console, PERF, A-RX, B-RX, and DUAL.
- **Bottom:** the two-ended trail slider and a single readout containing the
  delta/span and start/end times. Editable start/end text inputs were removed.
- **Bottom right, above the timeline:** **MAP LUMA**, the map brightness
  slider.

The former **UTILITY** dropdown and **ELEMENT TOGGLE** control are removed.
The old status/link and radar-scale readouts are also removed from the
visible UI. Existing map-rendering internals continue to calculate their
state as before, but no longer present the "ONLINE - STREAMING RAMPED",
"MANUAL OVR", zoom-level, or auto-range strings in the overlay.

The basemap selector remains available even when the MAP layer is off. It
changes the selected Leaflet basemap; the MAP button controls whether the
online basemap is shown.

#### Layer and secondary controls

- **ADS-B** controls aircraft and ADS-B trail rendering. Hiding it does not
  discard the received aircraft state, trail history, or static map data.
- **VDL-M2** controls the visibility of VDL-2 position/message map elements
  only. It does not open or close the console.
- **VDL-M2 CONSOLE** independently shows/hides the live decoded VDL-2 console.
  Feed reading and polling continue independently of console visibility.
- **ACARS** is currently a functional visual placeholder: clicking it toggles
  its on/off style, but it does not yet show an ACARS data source.
- **IFR**, **VFR**, **AUDIT**, **LANDMARKS**, and **AERODROME** control the
  corresponding static source visibility.
- **MAP** switches between the offline/radar presentation and the selected
  online Leaflet basemap.
- **ELEMENT MANAGER** opens the existing map-feature manager.
- **PERF** toggles the existing canvas performance overlay.
- **A-RX**, **B-RX**, and **DUAL** are a single receiver-mode selection. They
  continue to call the existing receiver configuration endpoint. The selected
  button uses the on-state fill; the A/B labels retain their offline/idle/
  active status text colors.

All side controls use a shared on/off style. The left-side action controls
share the same base/off style; controls that are true toggles can use the on
style. The HTML classes and CSS custom properties are the presentation layer;
keep `aria-pressed` in sync for controls that expose it.

The **MAP LUMA** slider preserves the existing map-only filter behavior:
brightness and monochrome affect `.leaflet-tile-pane`, rather than the
aircraft, controls, or canvas. Its user brightness continues to multiply the
configured night-map brightness.

### Keyboard visibility controls

Shortcuts are handled by the live map's document-level `keydown` handler:

| Key | Action |
| --- | --- |
| `M` | Hide/show overlays, while always leaving the ULTRA logo and clocks visible |
| `C` | Hide/show both left and right control menus |
| `T` | Hide/show only the bottom timeline |

`M` is the overall overlay switch. The C/T hidden state is kept separately, so
using M to hide and then restore overlays restores whether the menus or
timeline were already hidden. C/T only toggle while the overall overlay is
visible. The shortcuts ignore repeated keydown events, modified shortcuts
(Ctrl/Alt/Meta), composition/default-prevented events, and key events while an
input, textarea, select, or content-editable element is being edited.

The existing **N** night-mode shortcut remains. It still snapshots/restores
the trail span and overlay visibility as part of night-mode behavior. The
existing Stream Deck OSD command also continues to use the map's reported
`osdVisible` state.

### Clocks and status colors

Clock strings are rendered on two separate lines, aligned alongside ULTRA:

```text
ZULU HH:MM:SS DDMMMYY
AEDT HH:MM:SS DDMMMYY
```

The second line is automatically `AEST` or `AEDT` using the browser's
`Australia/Sydney` time-zone rules. Its date may differ from the ZULU date
near midnight. The time font is configurable independently; it does not
change the ULTRA logo font. The examples describe formatting, not literal
clock values.

Status color precedence:

1. **TCAS RA active:** hard-coded `#ff0000`, when the WebSocket server is
   connected and any currently streamed aircraft has an active `tcas_ra`
   value (not empty, `----`, or `CLEAN`). This color is deliberately not
   configurable.
2. **ADS-B data active:** `SERVER_ACTIVE_DATA_COLOUR`, if a connected receiver
   reports a recent ADS-B DF17/DF18 Beast frame (under 2 seconds old).
3. **Server connected, no recent ADS-B data:** `SERVER_NO_DATA_COLOUR`. This
   covers no receiver connected, a receiver without recent ADS-B frames, or
   receiver-status data temporarily unavailable while the WebSocket is up.
4. **Server disconnected:** `NO_SERVER_COLOUR`.

The backend exposes receiver connection and ADS-B frame age through
`/api/rx-status`. A/RX B/RX receiver text colors remain their established
offline (red), idle (amber), and active (green) colors; those are not replaced
by the configurable layer-button font colors.

### Runtime style configuration

Edit the top-level keys in `DARTS/runtime_config.json`, then restart DARTS so
the process loads the new values. The live map fetches normalized styles from
`GET /api/ultra-style` when its WebSocket connects.

| Key | Default | Applies to |
| --- | --- | --- |
| `NO_SERVER_COLOUR` | `#ffffff` | ULTRA logo and both clock lines while disconnected |
| `SERVER_NO_DATA_COLOUR` | `#1e3a8a` | ULTRA logo and clocks while connected without recent ADS-B |
| `SERVER_ACTIVE_DATA_COLOUR` | `#a8e6a3` | ULTRA logo and clocks while recent ADS-B data is arriving |
| TCAS RA | `#ff0000` | Fixed active-resolution-advisory status; not a runtime key |
| `TIME_FONT` | `Hornet Display` | Clock text only; does not affect ULTRA |
| `TOGGLE_BUTTON_FONT` | `Hornet Display` | Left and right side controls |
| `OFF_TOGGLE_FILL_COLOUR` | `#475569` | Toggle off-state background |
| `OFF_TOGGLE_FONT_COLOUR` | `#ffffff` | Toggle off-state text |
| `ON_TOGGLE_FILL_COLOUR` | `#e5e7eb` | Toggle on/selected background |
| `ON_TOGGLE_FONT_COLOUR` | `#111827` | Toggle on/selected text |

Example:

```json
{
  "NO_SERVER_COLOUR": "#ffffff",
  "SERVER_NO_DATA_COLOUR": "#1e3a8a",
  "SERVER_ACTIVE_DATA_COLOUR": "#a8e6a3",
  "TIME_FONT": "Hornet Display",
  "TOGGLE_BUTTON_FONT": "Hornet Display",
  "OFF_TOGGLE_FILL_COLOUR": "#475569",
  "OFF_TOGGLE_FONT_COLOUR": "#ffffff",
  "ON_TOGGLE_FILL_COLOUR": "#e5e7eb",
  "ON_TOGGLE_FONT_COLOUR": "#111827"
}
```

Color values accept `#RGB` and `#RRGGBB`. Font values are trimmed, limited to
100 characters, and validated to letters, digits, spaces, underscores, and
hyphens; invalid values warn and fall back to defaults. A font name does not
install that font: **Hornet Display must be installed/available to the
browser**. The CSS has a sans-serif fallback.

The API response is normalized from the running `RUNTIME_CONFIG`; the UI does
not expose an editor for these settings. Restart the backend after editing
the JSON, and reconnect/reload the map to fetch the values. If an updated
style is not showing, check the DARTS process working directory/config path,
the `/api/ultra-style` response, and the browser console.

## Files changed and ownership

- `DARTS/live_map.html`: overlay markup/CSS, clock formatting, style loading,
  layer and receiver controls, shortcuts, timeline, and map interactions.
- `DARTS/darts.py`: GeoJSON paths, ULTRA style defaults/validation and API,
  ADS-B receiver frame age used by the status indicator, and landmark/waypoint
  source handling.
- `DARTS/runtime_config.json`: default ULTRA colors and fonts. This is the
  runtime instance's configuration; deployments may have their own local
  edits.
- `DARTS/AERODROME.geojson`, `AUDIT_POINTS.geojson`, `IFR_WAYPOINTS.geojson`,
  `VFR_WAYPOINTS.geojson`, `LANDMARKS.geojson`: renamed/reorganized
  FeatureCollections.
- `DARTS/DATA_POINTS.md`, `README.md`, and
  `DARTS/streamdeck/plugin/README.md`: source and UI behavior documentation.
- Tests under `DARTS/tests/`: map source loading, receiver activity, ULTRA
  status/clock formatting, runtime styles, shortcut behavior, map visuals,
  and VDL-M2 layer/console separation.

When modifying control markup, search for both its element ID and its handler.
Several controls are also referenced by WebSocket/Stream Deck behavior or
regression tests. Do not remove hidden/internal API state simply because a
visible label has been removed.

## Verification

From the repository root, run the focused Python checks:

```sh
python -m unittest \
  DARTS.tests.test_map_data_sources \
  DARTS.tests.test_ultra_receiver_status \
  DARTS.tests.test_ultra_style
```

Run the frontend regression tests with Node:

```sh
for test in DARTS/tests/*regression.test.js; do
  node "$test" || exit 1
done
```

The focused ULTRA tests are:

```sh
node DARTS/tests/ultra_overlay_regression.test.js
node DARTS/tests/ultra_style_regression.test.js
node DARTS/tests/ui_commands_regression.test.js
node DARTS/tests/map_visuals_regression.test.js
node DARTS/tests/vdl2_console_regression.test.js
```

To visually verify with a running DARTS backend, open the live map, check the
two-line clock/date and status colors, exercise M/C/T, switch every layer,
switch A/B/DUAL, open the VDL-M2 console independently from its layer, change
MAP LUMA, select a basemap while MAP is off, and confirm map labels/menus stay
usable at the target display size. Use actual receiver data to verify the
configured no-data vs. active-ADS-B color transition and a real TCAS RA to verify
fixed red; mocks can verify logic but not the physical receiver pipeline.

## Known limitations and non-goals

- ACARS is only a toggle-state placeholder. It does not load or render a
  separate ACARS layer.
- Hornet Display is a local font requirement; browser fallback is expected
  when it is unavailable.
- Status colors depend on server WebSocket state, receiver status polling,
  recent ADS-B Beast frame detection, and current aircraft `tcas_ra` values.
  Test against the actual deployment to validate hardware and timing.
- GeoJSON rename does not automatically migrate user-edited data from the old
  filenames.
- The UI changes do not replace the separate VDL-M2 map data, VDL-M2 console
  feed, ADS-B aircraft/trails, or server-side GeoJSON source model.
