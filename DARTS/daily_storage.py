"""Daily ULTRA SQLite storage with a durable, idempotent delivery inbox."""

import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import datetime, time as day_time, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo


SYDNEY = ZoneInfo("Australia/Sydney")
UTC = timezone.utc
VERSION = 1
STREAMS = {"telemetry": "AUTO_TELEMETRY", "audit": "AUTO_AUDIT", "logs": "LOGS"}
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
          "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

# Output column, live field. Display composites and unvalidated fields are absent.
NUMERIC_FIELDS = {
    "lat": "lat", "lon": "lon", "altitude_ft": "alt", "radio_height_ft": "radio_height",
    "groundspeed_kt": "speed", "tas_kt": "tas", "ias_kt": "ias", "mach": "mach",
    "track_deg_true": "track", "track_rate_dps": "track_rate", "heading_deg_mag": "heading",
    "roll_deg": "roll", "vert_rate_fpm": "vert_rate", "vert_rate_baro_fpm": "vert_rate_baro",
    "vert_rate_inertial_fpm": "vert_rate_inertial", "inertial_vr_fpm": "inertial_vr",
    "wind_speed_kt": "wind_speed", "wind_dir_deg": "wind_direction",
    "temperature_c": "sat", "pressure_hpa": "static_pressure", "humidity_pct": "humidity",
    "mcp_alt_ft": "alt_mcp", "fms_alt_ft": "alt_fms", "selected_heading_deg": "selected_heading",
    "baro_hpa": "baro", "nac_p": "nac_p", "sil": "sil", "nic_baro": "nic_baro",
    "rssi_dbfs": "rssi_dbfs", "threat_range_nm": "threat_range_nm",
    "threat_bearing_deg": "threat_bearing_deg",
}
TEXT_FIELDS = {
    "callsign": "callsign", "squawk": "squawk", "weather_source": "meteo_source",
    "selected_alt_source": "selected_alt_source", "autopilot_mode": "autopilot_mode",
    "vnav_mode": "vnav_mode", "alt_hold_mode": "alt_hold_mode", "approach_mode": "approach_mode",
    "lnav_mode": "lnav_mode", "tcas_operational": "tcas_operational", "tcas_ra": "tcas_ra",
    "threat_icao": "threat_icao",
}
OBSERVATION_COLUMNS = tuple(NUMERIC_FIELDS) + tuple(TEXT_FIELDS) + ("on_ground",)
OBSERVATION_SQL = ", ".join(
    [f"{name} REAL" for name in NUMERIC_FIELDS]
    + [f"{name} TEXT" for name in TEXT_FIELDS] + ["on_ground INTEGER"])
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def text(value):
    if value is None:
        return None
    value = str(value).strip()
    return None if value in ("", "----", "?") else value


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def observation(aircraft):
    result = {name: number(aircraft.get(field)) for name, field in NUMERIC_FIELDS.items()}
    # BARO is a display value such as "1013.2 hPa"; don't parse arbitrary text as numeric data.
    baro = aircraft.get("baro")
    if isinstance(baro, str) and re.fullmatch(r"\s*\d+(?:\.\d+)?\s+hPa\s*", baro):
        result["baro_hpa"] = number(baro.split()[0])
    result.update({name: text(aircraft.get(field)) for name, field in TEXT_FIELDS.items()})
    if not aircraft.get("_tcas_ra_update_time"):
        result["tcas_ra"] = None
    ground = aircraft.get("air_ground")
    result["on_ground"] = 1 if ground == "GROUND" or aircraft.get("alt") == "GROUND" else (0 if ground == "AIR" else None)
    if result["on_ground"] == 1:
        result["altitude_ft"] = None
    for name, lower, upper in (("lat", -90, 90), ("lon", -180, 180)):
        if result[name] is not None and not lower <= result[name] <= upper:
            result[name] = None
    result.update(icao=aircraft["icao"], airline=text(aircraft.get("airline")),
                  emitter_category=text(aircraft.get("emitter_category")))
    return result


def daily_window(ts_ms):
    local = datetime.fromtimestamp(ts_ms / 1000, UTC).astimezone(SYDNEY)
    date = local.date() - timedelta(days=local.hour < 3)
    start = datetime.combine(date, day_time(3), SYDNEY)
    end = datetime.combine(date + timedelta(days=1), day_time(3), SYDNEY)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def stamp(ts_ms):
    local = datetime.fromtimestamp(ts_ms / 1000, UTC).astimezone(SYDNEY)
    return local.tzname(), f"{local.day:02d}{MONTHS[local.month - 1]}{local.year % 100:02d}", local.strftime("%H%M")


class DailyStore:
    """One writer; producers enqueue without doing SQLite I/O.

    flush() commits queued events to state.db before delivering them to daily
    files. Event IDs make replay safe even after a crash between the two commits.
    """

    def __init__(self, directory, clock=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.lock = threading.RLock()
        self.queue_lock = threading.Lock()
        self.events = deque()
        self.staging = []
        self.last_samples = {}
        self.last_capabilities = {}
        self.initialized_days = set()
        self.last_error = None
        self.closed = False
        self._status = {"pending": 0, "last_error": None, "files": [], "sightings": 0}
        self.connection = self._connect(self.directory / "state.db")
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, VERSION):
            self.connection.close()
            raise RuntimeError(f"Unsupported state database version: {version}")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS days (
                start_ms INTEGER PRIMARY KEY, end_ms INTEGER NOT NULL,
                serial INTEGER UNIQUE NOT NULL, alert INTEGER NOT NULL DEFAULT 0, dirty INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS files (
                day_ms INTEGER NOT NULL, stream TEXT NOT NULL, path TEXT NOT NULL,
                pending_path TEXT, first_ms INTEGER, last_ms INTEGER, sealed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(day_ms, stream));
            CREATE TABLE IF NOT EXISTS inbox (
                event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, ts_ms INTEGER NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS aircraft_history (
                icao TEXT PRIMARY KEY, latest_callsign TEXT, airline TEXT,
                last_lat REAL, last_lon REAL, total_spots INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_config (
                point_name TEXT PRIMARY KEY, outer_radius_nm REAL NOT NULL, inner_radius_nm REAL NOT NULL,
                colour_r INTEGER NOT NULL, colour_g INTEGER NOT NULL, colour_b INTEGER NOT NULL);
            PRAGMA user_version=1;
        """)
        self.pending_count = self.connection.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
        try:
            self.flush()
        except (OSError, sqlite3.Error, RuntimeError, ValueError):
            self.connection.close()
            self.closed = True
            raise

    @staticmethod
    def _connect(path):
        connection = sqlite3.connect(str(path), timeout=5, check_same_thread=False)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def submit(self, kind, ts_ms, payload):
        if kind not in {"observation", "capabilities", "sighting", "registry", "audit", "score", "log", "tcas"}:
            raise ValueError(f"Unknown storage event: {kind}")
        encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
        event = (uuid.uuid4().hex, kind, int(ts_ms), encoded)
        with self.queue_lock:
            if self.closed:
                raise RuntimeError("Daily storage is closed")
            self.events.append(event)

    def sample(self, aircraft, ts_ms):
        present = set()
        for plane in aircraft:
            row = observation(plane)
            key = plane["icao"]
            present.add(key)
            received = number(plane.get("last_seen"))
            record_ms = min(ts_ms, int(received * 1000)) if received is not None else ts_ms
            window = daily_window(record_ms)[0]
            signature = (window, json.dumps(row, sort_keys=True))
            if self.last_samples.get(key) != signature:
                self.submit("observation", record_ms, row)
                self.last_samples[key] = signature
            capabilities = {"icao": key, "supported_bds": plane.get("supported_bds") or [],
                            "capability_summary": text(plane.get("capability_summary"))}
            signature = (window, json.dumps(capabilities, sort_keys=True))
            if (capabilities["supported_bds"] or capabilities["capability_summary"]) and self.last_capabilities.get(key) != signature:
                self.submit("capabilities", record_ms, capabilities)
                self.last_capabilities[key] = signature
        for cache in (self.last_samples, self.last_capabilities):
            for key in set(cache) - present:
                del cache[key]

    def _ensure_day(self, ts_ms):
        start, end = daily_window(ts_ms)
        with self.connection:
            if self.connection.execute("SELECT 1 FROM days WHERE start_ms=?", (start,)).fetchone() is None:
                serial = self.get_setting("next_daily_serial", 0)
                self.connection.execute("INSERT INTO days(start_ms,end_ms,serial) VALUES(?,?,?)", (start, end, serial))
                self.connection.execute("INSERT OR REPLACE INTO settings VALUES('next_daily_serial',?)", (json.dumps(serial + 1),))
            serial = self.connection.execute("SELECT serial FROM days WHERE start_ms=?", (start,)).fetchone()[0]
            zone, date, _ = stamp(start)
            for stream, prefix in STREAMS.items():
                path = f"ACTIVE_{prefix}_{zone}_{date}_{serial:04X}.db"
                self.connection.execute("INSERT OR IGNORE INTO files(day_ms,stream,path) VALUES(?,?,?)", (start, stream, path))
        if start not in self.initialized_days:
            for stream in STREAMS:
                self._create_file(start, end, serial, stream)
            self.initialized_days.add(start)
        return start

    def _create_file(self, start, end, serial, stream):
        path, sealed, first = self.connection.execute("SELECT path,sealed,first_ms FROM files WHERE day_ms=? AND stream=?", (start, stream)).fetchone()
        full_path = self.directory / path
        if (sealed or first is not None) and not full_path.exists():
            raise FileNotFoundError(f"Archived database is missing: {full_path}")
        connection = self._connect(full_path)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, VERSION):
                raise RuntimeError(f"Unsupported daily database version: {version}")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS file_info (
                    id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER NOT NULL, stream TEXT NOT NULL,
                    window_from_ms INTEGER NOT NULL, window_to_ms INTEGER NOT NULL, timezone TEXT NOT NULL,
                    serial_hex TEXT NOT NULL, tcas_status TEXT NOT NULL DEFAULT 'CLEAN',
                    first_ts_utc_ms INTEGER, last_ts_utc_ms INTEGER, sealed INTEGER NOT NULL DEFAULT 0);
                PRAGMA user_version=1;
            """)
            if stream == "telemetry":
                connection.executescript(f"""
                    CREATE TABLE IF NOT EXISTS observations (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, icao TEXT NOT NULL, {OBSERVATION_SQL});
                    CREATE INDEX IF NOT EXISTS observations_icao_ts ON observations(icao,ts_utc_ms);
                    CREATE INDEX IF NOT EXISTS observations_ts ON observations(ts_utc_ms);
                    CREATE TABLE IF NOT EXISTS aircraft (
                        icao TEXT PRIMARY KEY, callsign TEXT, airline TEXT, emitter_category TEXT,
                        first_seen_utc_ms INTEGER NOT NULL, last_seen_utc_ms INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS capabilities (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, icao TEXT NOT NULL,
                        supported_bds TEXT NOT NULL, capability_summary TEXT);
                    CREATE TABLE IF NOT EXISTS sightings (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, event TEXT NOT NULL,
                        icao TEXT NOT NULL, callsign TEXT, airline TEXT, lat REAL, lon REAL);
                    CREATE TABLE IF NOT EXISTS waypoint_scores (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, point_name TEXT,
                        perimeter TEXT, total_points REAL, icao TEXT, callsign TEXT,
                        altitude_ft REAL, heading_deg_mag REAL, tas_kt REAL, waypoint_key TEXT);
                    CREATE TABLE IF NOT EXISTS tcas_events (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, icao TEXT NOT NULL, tcas_ra TEXT);
                """)
            elif stream == "audit":
                connection.executescript(f"""
                    CREATE TABLE IF NOT EXISTS crossings (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL, point_name TEXT NOT NULL,
                        perimeter TEXT NOT NULL, icao TEXT NOT NULL, {OBSERVATION_SQL});
                    CREATE INDEX IF NOT EXISTS crossings_icao_ts ON crossings(icao,ts_utc_ms);
                    CREATE TABLE IF NOT EXISTS points (
                        event_id TEXT PRIMARY KEY, point_name TEXT NOT NULL,
                        lat REAL, lon REAL, outer_radius_nm REAL, inner_radius_nm REAL,
                        colour_r INTEGER, colour_g INTEGER, colour_b INTEGER);
                """)
            else:
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS entries (
                        event_id TEXT PRIMARY KEY, ts_utc_ms INTEGER NOT NULL,
                        level TEXT NOT NULL, category TEXT NOT NULL, icao TEXT, message TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS entries_ts ON entries(ts_utc_ms);
                """)
            with connection:
                connection.execute("INSERT OR IGNORE INTO file_info(id,schema_version,stream,window_from_ms,window_to_ms,timezone,serial_hex) VALUES(1,?,?,?,?,?,?)",
                                   (VERSION, stream, start, end, "Australia/Sydney", f"{serial:04X}"))
        finally:
            connection.close()

    def _recover_renames(self):
        for day, stream, source, target in self.connection.execute(
                "SELECT day_ms,stream,path,pending_path FROM files WHERE pending_path IS NOT NULL").fetchall():
            old, new = self.directory / source, self.directory / target
            if old.exists() and new.exists():
                raise FileExistsError(f"Both database rename paths exist: {old}, {new}")
            if old.exists():
                os.replace(old, new)
                if os.name == "posix":
                    descriptor = os.open(self.directory, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
            elif not new.exists():
                raise FileNotFoundError(f"Neither database rename path exists: {old}, {new}")
            with self.connection:
                self.connection.execute("UPDATE files SET path=?,pending_path=NULL WHERE day_ms=? AND stream=?", (target, day, stream))

    def _write(self, event):
        event_id, kind, ts_ms, encoded = event
        payload = json.loads(encoded)
        if kind == "registry":
            self.connection.execute("INSERT INTO aircraft_history VALUES(?,?,?,?,?,?) ON CONFLICT(icao) DO UPDATE SET "
                                    "latest_callsign=excluded.latest_callsign,airline=excluded.airline,last_lat=excluded.last_lat,"
                                    "last_lon=excluded.last_lon,total_spots=excluded.total_spots",
                                    (payload["icao"], payload["callsign"], payload["airline"], payload["lat"], payload["lon"], payload["total_spots"]))
            return
        day = self._ensure_day(ts_ms)
        stream = "logs" if kind == "log" else ("audit" if kind == "audit" else "telemetry")
        ra = text(payload.get("tcas_ra"))
        if ra is not None and ra.upper() != "CLEAN":
            self.connection.execute("UPDATE days SET alert=1,dirty=1 WHERE start_ms=? AND alert=0", (day,))
        path = self.connection.execute("SELECT path FROM files WHERE day_ms=? AND stream=?", (day, stream)).fetchone()[0]
        if not (self.directory / path).exists():
            raise FileNotFoundError(f"Daily database is missing: {path}")
        connection = self._connect(self.directory / path)
        try:
            with connection:
                def insert(table, columns, values):
                    names = ("event_id",) + tuple(columns)
                    connection.execute(f"INSERT OR IGNORE INTO {table} ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
                                       (event_id,) + tuple(values))

                if kind in ("observation", "audit"):
                    columns = ("ts_utc_ms", "icao") + OBSERVATION_COLUMNS
                    values = (ts_ms, payload["icao"]) + tuple(payload.get(k) for k in OBSERVATION_COLUMNS)
                    if kind == "audit":
                        columns += ("point_name", "perimeter")
                        values += (payload["point_name"], payload["perimeter"])
                        insert("crossings", columns, values)
                        point = payload["point"]
                        point_columns = ("point_name", "lat", "lon", "outer_radius_nm", "inner_radius_nm", "colour_r", "colour_g", "colour_b")
                        insert("points", point_columns, [payload["point_name"]] + [point.get(k) for k in point_columns[1:]])
                    else:
                        insert("observations", columns, values)
                        connection.execute("INSERT INTO aircraft VALUES(?,?,?,?,?,?) ON CONFLICT(icao) DO UPDATE SET "
                                           "first_seen_utc_ms=MIN(first_seen_utc_ms,excluded.first_seen_utc_ms),"
                                           "callsign=CASE WHEN excluded.last_seen_utc_ms>=last_seen_utc_ms THEN excluded.callsign ELSE callsign END,"
                                           "airline=CASE WHEN excluded.last_seen_utc_ms>=last_seen_utc_ms THEN excluded.airline ELSE airline END,"
                                           "emitter_category=CASE WHEN excluded.last_seen_utc_ms>=last_seen_utc_ms THEN excluded.emitter_category ELSE emitter_category END,"
                                           "last_seen_utc_ms=MAX(last_seen_utc_ms,excluded.last_seen_utc_ms)",
                                           (payload["icao"], payload.get("callsign"), payload.get("airline"), payload.get("emitter_category"), ts_ms, ts_ms))
                elif kind == "capabilities":
                    insert("capabilities", ("ts_utc_ms", "icao", "supported_bds", "capability_summary"),
                           (ts_ms, payload["icao"], json.dumps(payload["supported_bds"], sort_keys=True), payload["capability_summary"]))
                elif kind == "sighting":
                    insert("sightings", ("ts_utc_ms", "event", "icao", "callsign", "airline", "lat", "lon"),
                           (ts_ms,) + tuple(payload[k] for k in ("event", "icao", "callsign", "airline", "lat", "lon")))
                    self.connection.execute("INSERT OR REPLACE INTO settings VALUES('sightings_count',?)",
                                            (json.dumps(self.get_setting("sightings_count", 0) + 1),))
                elif kind == "score":
                    insert("waypoint_scores", ("ts_utc_ms", "point_name", "perimeter", "total_points", "icao", "callsign",
                                             "altitude_ft", "heading_deg_mag", "tas_kt", "waypoint_key"),
                           (ts_ms,) + tuple(payload[k] for k in ("point_name", "perimeter", "total_points", "icao", "callsign",
                                                              "altitude_ft", "heading_deg_mag", "tas_kt", "waypoint_key")))
                elif kind == "tcas":
                    insert("tcas_events", ("ts_utc_ms", "icao", "tcas_ra"), (ts_ms, payload["icao"], ra))
                elif kind == "log":
                    insert("entries", ("ts_utc_ms", "level", "category", "icao", "message"),
                           (ts_ms,) + tuple(payload[k] for k in ("level", "category", "icao", "message")))
                connection.execute("UPDATE file_info SET first_ts_utc_ms=MIN(COALESCE(first_ts_utc_ms,?),?),"
                                   "last_ts_utc_ms=MAX(COALESCE(last_ts_utc_ms,?),?) WHERE id=1", (ts_ms, ts_ms, ts_ms, ts_ms))
                first, last = connection.execute("SELECT first_ts_utc_ms,last_ts_utc_ms FROM file_info").fetchone()
            self.connection.execute("UPDATE files SET first_ms=?,last_ms=? WHERE day_ms=? AND stream=?", (first, last, day, stream))
            self.connection.execute("UPDATE days SET dirty=1 WHERE start_ms=? AND "
                                    "(end_ms<=? OR EXISTS(SELECT 1 FROM files WHERE day_ms=? AND sealed=1))",
                                    (day, self.clock(), day))
        finally:
            connection.close()

    def _seal(self, now_ms):
        for day, end, serial, alert in self.connection.execute(
                "SELECT start_ms,end_ms,serial,alert FROM days WHERE dirty=1 OR "
                "(end_ms<=? AND EXISTS(SELECT 1 FROM files WHERE day_ms=start_ms AND sealed=0))", (now_ms,)).fetchall():
            status = "ALERT" if alert else "CLEAN"
            for stream, path, first, was_sealed in self.connection.execute(
                    "SELECT stream,path,first_ms,sealed FROM files WHERE day_ms=?", (day,)).fetchall():
                sealed = bool(was_sealed) or end <= now_ms
                full_path = self.directory / path
                if not full_path.exists():
                    raise FileNotFoundError(f"Cannot seal missing daily database: {full_path}")
                connection = self._connect(full_path)
                try:
                    with connection:
                        connection.execute("UPDATE file_info SET tcas_status=?,sealed=? WHERE id=1", (status, int(sealed)))
                    if sealed:
                        busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        if busy:
                            raise sqlite3.OperationalError(f"Cannot seal database while WAL checkpoint is busy: {path}")
                finally:
                    connection.close()
                if sealed:
                    zone, date, first_time = stamp(first if first is not None else day)
                    if first is None:
                        first_time = "0000"
                    target = f"{STREAMS[stream]}_{zone}_{date}_{first_time}_{status}_{serial:04X}.db"
                    if path != target:
                        if (self.directory / target).exists():
                            raise FileExistsError(f"Refusing to overwrite archived database: {target}")
                        with self.connection:
                            self.connection.execute("UPDATE files SET pending_path=? WHERE day_ms=? AND stream=?", (target, day, stream))
                        self._recover_renames()
                    with self.connection:
                        self.connection.execute("UPDATE files SET sealed=1 WHERE day_ms=? AND stream=?", (day, stream))
            with self.connection:
                self.connection.execute("UPDATE days SET dirty=0 WHERE start_ms=?", (day,))

    def flush(self):
        with self.lock:
            try:
                self.pending_count = self.connection.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
                self._recover_renames()
                with self.queue_lock:
                    self.staging.extend(self.events)
                    self.events.clear()
                if self.staging:
                    with self.connection:
                        self.connection.executemany("INSERT OR IGNORE INTO inbox VALUES(?,?,?,?)", self.staging)
                    self.staging.clear()
                    self.pending_count = self.connection.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
                while True:
                    event = self.connection.execute("SELECT event_id,kind,ts_ms,payload FROM inbox ORDER BY rowid LIMIT 1").fetchone()
                    if event is None:
                        break
                    # The daily file commits first; deleting the inbox event commits second.
                    # Replaying after a crash cannot duplicate the daily row.
                    with self.connection:
                        self._write(event)
                        self.connection.execute("DELETE FROM inbox WHERE event_id=?", (event[0],))
                    self.pending_count -= 1
                now_ms = self.clock()
                day = self._ensure_day(now_ms)
                self._seal(now_ms)
                self.last_error = None
                self._status = {
                    "pending": 0, "last_error": None, "sightings": self.get_setting("sightings_count", 0),
                    "files": [row[0] for row in self.connection.execute("SELECT path FROM files WHERE day_ms=?", (day,))],
                    "window_from_ms": day,
                }
            except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
                self.connection.rollback()
                self.last_error = str(exc)
                self._status["last_error"] = self.last_error
                self._status["pending"] = self.pending_count + len(self.staging)
                raise

    def status(self):
        with self.queue_lock:
            return {**self._status, "pending": self._status["pending"] + len(self.events)}

    def get_setting(self, key, default=None):
        with self.lock:
            row = self.connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.lock, self.connection:
            self.connection.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value, allow_nan=False)))

    def historical_state(self):
        with self.lock:
            return {row[0]: {"latest_callsign": row[1] or "----", "airline": row[2] or "----",
                             "last_lat": row[3] if row[3] is not None else "----",
                             "last_lon": row[4] if row[4] is not None else "----", "total_spots": row[5]}
                    for row in self.connection.execute("SELECT * FROM aircraft_history")}

    def audit_config(self):
        keys = ("outer_radius_nm", "inner_radius_nm", "colour_r", "colour_g", "colour_b")
        with self.lock:
            return {row[0]: dict(zip(keys, row[1:])) for row in self.connection.execute("SELECT * FROM audit_config")}

    def save_audit_config(self, name, outer, inner, r, g, b):
        with self.lock, self.connection:
            self.connection.execute("INSERT OR REPLACE INTO audit_config VALUES(?,?,?,?,?,?)", (name, outer, inner, r, g, b))

    def close(self):
        with self.lock:
            self.flush()
            with self.queue_lock:
                if self.events:
                    raise RuntimeError("Producers are still writing during storage shutdown")
                self.closed = True
            self.connection.close()


class ConsoleRecorder:
    """Keep console output unchanged while recording complete, ANSI-free lines."""

    def __init__(self, stream, store, level="INFO"):
        self.stream, self.store, self.level = stream, store, level
        self.lock = threading.RLock()
        self.buffer = ""

    def write(self, value):
        with self.lock:
            written = self.stream.write(value)
            self.buffer += value
            while "\n" in self.buffer:
                line, self.buffer = self.buffer.split("\n", 1)
                self._record(line)
            return written

    def _record(self, line):
        message = ANSI_ESCAPE.sub("", line).rstrip("\r")
        if not message:
            return
        upper = message.upper()
        level = "ERROR" if re.search(r"\b(ERROR|FAILED|FAILURE|EXCEPTION)\b", upper) else (
            "WARNING" if re.search(r"\b(WARNING|WARN)\b", upper) else self.level)
        icao = re.search(r"\b[0-9A-F]{6}\b", message)
        self.store.submit("log", self.store.clock(), {
            "level": level, "category": "console", "icao": icao.group(0) if icao else None, "message": message,
        })

    def flush(self):
        self.stream.flush()

    def finish(self):
        with self.lock:
            if self.buffer:
                self._record(self.buffer)
                self.buffer = ""
            self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)
