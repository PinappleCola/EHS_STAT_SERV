# ULTRA database storage

ULTRA writes local SQLite files under `DARTS/data/daily/`. It does not use a
shared or remote database server. Existing `TELEMETRY.db`, `AUDIT.db` and
`DATABASE.db` are neither read nor modified by the new storage service. Keep
them for manual extraction; this is a fresh start, not a data migration.
Generated files are ignored by Git. The already-tracked legacy files remain
in the repository until their owner has extracted them.

## Daily files

At startup all three files for the current recording window are created, even
before data arrives. Windows run from **03:00 to 03:00 Australia/Sydney**, using
local calendar dates rather than fixed 24-hour intervals. DST windows can be
23 or 25 hours. This is staggered from the default midnight 3D JSON export.
Restarting appends to the existing window rather than allocating another serial.
Missed database rollover is completed at startup.

Live files begin with `ACTIVE_`. When a window closes, WAL data is checkpointed,
connections are closed, and the files receive their final names:

```text
AUTO_TELEMETRY_AEDT_31DEC26_0654_CLEAN_003F.db
AUTO_AUDIT_AEDT_31DEC26_0654_CLEAN_003F.db
LOGS_AEDT_31DEC26_0654_CLEAN_003F.db
```

AEST replaces AEDT when appropriate. Date and HHMM come from each file's first
record, not the time the empty file was created. An entirely empty file uses
the window date and `0000` as a no-data time. All three files share a daily hex
serial and sticky CLEAN/ALERT summary. Any observed non-CLEAN TCAS value,
including UNKNOWN, makes the entire group ALERT; later CLEAN readings do not
clear it. Missing/default UI TCAS values are not observations. Daily serials
start at `0000`, are durable across restarts and have a minimum of four hex
digits; they do not wrap and overwrite existing files.

Events are assigned by UTC timestamp, so late events still reach their original
file. A late alert can rename an already-sealed CLEAN group to ALERT. Interrupted
renames are recovered through a durable old/new path record. Do not manually
move/delete active files or `state.db` while ULTRA is running. Copy sealed files
for analysis; opening a live database in a tool can block its WAL checkpoint.

## Schemas

All timestamps are integer **UTC epoch milliseconds**. Missing/invalid data is
`NULL`; numeric columns contain numbers, with units in their names.
Every daily file has a `file_info` row containing schema version, window,
timezone, serial, first/last record time, TCAS summary and sealed status.
Unsupported schema versions fail explicitly instead of applying ad hoc ALTERs.

| File | Tables |
| --- | --- |
| Telemetry | `observations`, `aircraft`, `capabilities`, `sightings`, `waypoint_scores`, `tcas_events`, `file_info` |
| Audit | `crossings`, `points`, `file_info` |
| Console | `entries`, `file_info` |

`observations` records one aircraft snapshot per sampling cycle (normally one
second), only on a value change or new recording window. Its timestamp is the
latest reception time, not a fabricated write time. Fields include identification,
position, pressure altitude/radio height, air/ground state, GS/TAS/IAS/Mach,
true track/track rate, magnetic heading/roll, vertical rates, weather,
MCP/FMS altitude, selected heading, barometric setting, autopilot modes,
NACp/SIL/NIC baro, RSSI and TCAS/threat data.

Raw true track (`track_deg_true`), magnetic heading (`heading_deg_mag`) and
autopilot selected heading (`selected_heading_deg`) remain **distinct**.
UI display-heading arbitration is not a logged travel bearing.
`aircraft` contains callsign, airline, emitter category and first/last seen.
`capabilities` contains supported-BDS JSON and the capability summary on change.
`sightings` records acquisition/reacquisition/farewell events.
`waypoint_scores` records scored crossing events with a stable waypoint key.
`tcas_events` preserves every received TCAS transition, including alerts that
appear and clear between one-second snapshots.

**Excluded from persistence:** intent/next-intent-waypoint fields; all VHF;
turbulence, hazard, wind shear, microburst, icing and wake fields; BDS 5,3
air-vector fields; quasi-static counters; decoder debug counters.
Weather is retained. These exclusions do not remove live UI fields.

`crossings` stores only audit-point crossings with an approved aircraft snapshot.
`points` stores the point coordinates, radii and colours actually in force for
each crossing, preserving historical settings. Ordinary waypoint scoring stays
in telemetry. `entries` stores complete ANSI-free console lines with time, level,
category, optional ICAO and message; terminal output itself is unchanged.
Console capture starts when storage initializes and includes normal shutdown.

## Permanent and rolling storage

`state.db` holds the durable delivery inbox, daily file catalogue/counter,
aircraft-history registry, audit-point settings, export history/3D export serial
and the pending automatic export boundary. Daily and 3D export counters are
independent. Audit settings are not reset on restart.

`DARTS/data/trails.db` remains the rolling map/3D-export store, with a default
26-hour retention window and one-second flush interval. Failed export windows are protected from pruning.
Daily telemetry/audit/log files are **not automatically deleted**: manage disk
space and back up archives and `state.db`. See [3D exports](TRAIL_EXPORTS.md).

## Reliability and latency

Reception and live WebSocket updates do not wait for daily SQLite writes.
Producers enqueue events; a separate worker samples/flushes approximately once
per second. There is no queue-depth telemetry dropping.

The worker commits events to a `synchronous=FULL` SQLite inbox in `state.db`
before delivering to daily files. Each event has an ID, so a crash after daily
commit but before inbox acknowledgement replays without duplicating its row.
Failed deliveries remain on disk for retry. If even the inbox cannot write,
the batch remains in memory and a storage error is printed repeatedly.
`/api/storage-status` and WebSocket `meta.storage` expose pending records,
errors and current file names. Normal shutdown stops producers and flushes
both daily records and pending trail rows.

This is **not** a promise of zero loss under all failures: a power cut can lose
the roughly one-second uncommitted sampling/queue interval (or more if storage
is stalled). Full disk, a failed drive or permission errors cannot magically
persist records; in-memory backlogs need working storage before shutdown.
No receiver data is recorded while the server is off. Intermediate non-TCAS
field changes within a one-second sampling interval are intentionally
coalesced into its latest snapshot. Live and disk latency are different; no
latency reduction is claimed without receiver benchmarking.
