"""Recoverable daily copies of dumpvdl2's unchanged text and JSON output."""

import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

try:
    from daily_storage import daily_window, stamp
except ImportError:
    from DARTS.daily_storage import daily_window, stamp


HEADER = re.compile(rb"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.(\d+))?(?:\s+(GMT|UTC|AEST|AEDT))?\s*\]")
OFFSETS = {"GMT": 0, "UTC": 0, "AEST": 10, "AEDT": 11}


def text_timestamp(line):
    match = HEADER.match(line)
    if not match:
        return None
    value = datetime.datetime.strptime(match[1].decode("ascii"), "%Y-%m-%d %H:%M:%S")
    zone = match[3].decode("ascii") if match[3] else "UTC"
    offset = datetime.timezone(datetime.timedelta(hours=OFFSETS[zone]))
    milliseconds = int(((match[2] or b"") + b"000")[:3])
    return int(value.replace(tzinfo=offset).timestamp()) * 1000 + milliseconds


def json_timestamp(line):
    record = json.loads(line)
    try:
        timestamp = record["vdl2"]["t"]
        seconds, microseconds = timestamp["sec"], timestamp.get("usec", 0)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("dumpvdl2 JSON record is missing its timestamp") from exc
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (seconds, microseconds)):
        raise ValueError("Invalid dumpvdl2 JSON timestamp")
    return int(seconds * 1000 + microseconds / 1000)


class Vdl2DailyArchive:
    """Append spool data once, including after interruption during an append."""

    def __init__(self, directory, daily_time="0030", clock=None):
        if not isinstance(daily_time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", daily_time):
            raise ValueError("VDL2 rollover must be a four-digit HHMM time")
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.daily_time = daily_time
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(self.directory / "archive-state.db", timeout=5, check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS days (
                start_ms INTEGER PRIMARY KEY, end_ms INTEGER NOT NULL, serial INTEGER UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS archives (
                day_ms INTEGER NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
                first_ms INTEGER, created INTEGER NOT NULL DEFAULT 0, pending_path TEXT,
                PRIMARY KEY(day_ms, kind));
            CREATE TABLE IF NOT EXISTS sources (
                path TEXT PRIMARY KEY, kind TEXT NOT NULL, offset INTEGER NOT NULL DEFAULT 0,
                last_ms INTEGER);
            CREATE TABLE IF NOT EXISTS sessions (path TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS pending (
                source TEXT PRIMARY KEY, destination TEXT NOT NULL, begin_offset INTEGER NOT NULL,
                end_offset INTEGER NOT NULL, destination_offset INTEGER NOT NULL, last_ms INTEGER);
        """)
        self.error = None
        self.pending_bytes = 0

    def register(self, path, kind):
        if kind not in ("text", "json"):
            raise ValueError("Invalid VDL2 archive stream")
        with self.lock, self.connection:
            self.connection.execute("INSERT OR IGNORE INTO sources(path,kind) VALUES(?,?)", (str(path), kind))

    def register_session(self, path):
        with self.lock, self.connection:
            self.connection.execute("INSERT OR IGNORE INTO sessions(path) VALUES(?)", (str(path),))

    def _discover_text_spools(self):
        for (directory,) in self.connection.execute("SELECT path FROM sessions ORDER BY rowid").fetchall():
            for path in sorted(Path(directory).iterdir()):
                if path.is_file() and re.fullmatch(r"vdl2(?:_\d{8}(?:_?\d{2})?)?\.txt", path.name):
                    self.connection.execute("INSERT OR IGNORE INTO sources(path,kind) VALUES(?,?)", (str(path), "text"))
        self.connection.commit()

    def _day(self, ts_ms):
        row = self.connection.execute(
            "SELECT start_ms,end_ms,serial FROM days WHERE start_ms<=? AND end_ms>? ORDER BY start_ms DESC LIMIT 1",
            (ts_ms, ts_ms)).fetchone()
        if row:
            return row[0], row[2]
        start, end = daily_window(ts_ms, self.daily_time)
        previous = self.connection.execute("SELECT MAX(end_ms) FROM days WHERE end_ms<=?", (ts_ms,)).fetchone()[0]
        following = self.connection.execute("SELECT MIN(start_ms) FROM days WHERE start_ms>?", (ts_ms,)).fetchone()[0]
        if previous is not None:
            start = max(start, previous)
        if following is not None:
            end = min(end, following)
        serial = self.connection.execute("SELECT COALESCE(MAX(serial),-1)+1 FROM days").fetchone()[0]
        self.connection.execute("INSERT INTO days VALUES(?,?,?)", (start, end, serial))
        return start, serial

    def _recover_renames(self):
        for day, kind, source, target in self.connection.execute(
                "SELECT day_ms,kind,path,pending_path FROM archives WHERE pending_path IS NOT NULL").fetchall():
            old, new = self.directory / source, self.directory / target
            if old.exists() and new.exists():
                if not os.path.samefile(old, new):
                    raise FileExistsError(f"Conflicting VDL2 archive paths: {old}, {new}")
                old.unlink()
            elif old.exists():
                os.link(old, new)
                old.unlink()
            elif not new.exists():
                raise FileNotFoundError(f"Both VDL2 archive paths are missing: {old}, {new}")
            self._sync_directory()
            with self.connection:
                self.connection.execute("UPDATE archives SET path=?,pending_path=NULL WHERE day_ms=? AND kind=?",
                                        (target, day, kind))

    def _sync_directory(self):
        if os.name == "posix":
            descriptor = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def _archive(self, kind, ts_ms, empty=False):
        self._recover_renames()
        with self.connection:
            day, serial = self._day(ts_ms)
            row = self.connection.execute(
                "SELECT path,created,first_ms FROM archives WHERE day_ms=? AND kind=?", (day, kind)).fetchone()
            if row is None:
                zone, date, clock = stamp(day if empty else ts_ms)
                prefix = "VDL2_RAW" if kind == "text" else "VDL2_JSON"
                name = f"{'ACTIVE_' if empty else ''}{prefix}_{zone}_{date}_{'0000' if empty else clock}_{serial:04X}.txt"
                path = self.directory / name
                if path.exists():
                    raise FileExistsError(f"Refusing to overwrite an untracked VDL2 archive: {path}")
                first = None if empty else ts_ms
                self.connection.execute("INSERT INTO archives VALUES(?,?,?,?,0,NULL)", (day, kind, name, first))
                row = name, 0, first
        name, created, first = row
        path = self.directory / name
        if not created:
            if path.exists():
                if path.stat().st_size:
                    raise FileExistsError(f"Unfinished VDL2 archive creation has unexpected data: {path}")
            else:
                with path.open("xb"):
                    pass
                self._sync_directory()
            with self.connection:
                self.connection.execute("UPDATE archives SET created=1 WHERE day_ms=? AND kind=?", (day, kind))
        elif not path.exists():
            raise FileNotFoundError(f"VDL2 archive is missing: {path}")
        if first is None and not empty:
            zone, date, clock = stamp(ts_ms)
            prefix = "VDL2_RAW" if kind == "text" else "VDL2_JSON"
            target = f"{prefix}_{zone}_{date}_{clock}_{serial:04X}.txt"
            if target == name:
                with self.connection:
                    self.connection.execute("UPDATE archives SET first_ms=? WHERE day_ms=? AND kind=?",
                                            (ts_ms, day, kind))
                return path
            if (self.directory / target).exists():
                raise FileExistsError(f"Refusing to overwrite an existing VDL2 archive: {target}")
            with self.connection:
                self.connection.execute("UPDATE archives SET first_ms=?,pending_path=? WHERE day_ms=? AND kind=?",
                                        (ts_ms, target, day, kind))
            self._recover_renames()
            path = self.directory / target
        return path

    def _seal_empty(self, now):
        rows = self.connection.execute(
            "SELECT a.day_ms,a.kind,a.path FROM archives a JOIN days d ON d.start_ms=a.day_ms "
            "WHERE d.end_ms<=? AND a.first_ms IS NULL AND a.path GLOB 'ACTIVE_*'", (now,)).fetchall()
        for day, kind, name in rows:
            target = name[len("ACTIVE_"):]
            if (self.directory / target).exists():
                raise FileExistsError(f"Refusing to overwrite an existing VDL2 archive: {target}")
            with self.connection:
                self.connection.execute("UPDATE archives SET pending_path=? WHERE day_ms=? AND kind=?",
                                        (target, day, kind))
            self._recover_renames()

    def _recover_pending(self):
        rows = self.connection.execute(
            "SELECT source,destination,begin_offset,end_offset,destination_offset,last_ms FROM pending").fetchall()
        for source, destination, begin, end, offset, last_ms in rows:
            with open(source, "rb") as stream:
                stream.seek(begin)
                data = stream.read(end - begin)
            if len(data) != end - begin:
                raise OSError(f"VDL2 spool is missing recorded data: {source}")
            with open(destination, "r+b") as output:
                output.seek(0, os.SEEK_END)
                size = output.tell()
                if not offset <= size <= offset + len(data):
                    raise OSError(f"VDL2 archive changed during recovery: {destination}")
                output.seek(offset)
                if output.read(size - offset) != data[:size - offset]:
                    raise OSError(f"VDL2 archive contents conflict with spool: {destination}")
                output.seek(offset)
                output.write(data)
                output.truncate()
                output.flush()
                os.fsync(output.fileno())
            with self.connection:
                self.connection.execute("UPDATE sources SET offset=?,last_ms=? WHERE path=?", (end, last_ms, source))
                self.connection.execute("DELETE FROM pending WHERE source=?", (source,))

    def _copy_source(self, source, kind, offset, last_ms):
        with open(source, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell() < offset:
                raise OSError(f"VDL2 spool was truncated: {source}")
            stream.seek(offset)
            block = stream.read(256 * 1024)
        end_of_lines = block.rfind(b"\n")
        if end_of_lines < 0:
            if len(block) == 256 * 1024:
                raise ValueError(f"VDL2 spool line exceeds 256 KiB: {source}")
            return False
        block = block[:end_of_lines + 1]
        consumed = 0
        selected_day = None
        current_ms = last_ms
        for line in block.splitlines(keepends=True):
            if kind == "json":
                line_ms = json_timestamp(line) if line.strip() else current_ms
                if line_ms is None:
                    consumed += len(line)
                    continue
            else:
                line_ms = text_timestamp(line) or current_ms
                if line_ms is None:
                    if line.strip():
                        raise ValueError(f"VDL2 text spool has no timestamped header: {source}")
                    consumed += len(line)
                    continue
            with self.connection:
                day, _ = self._day(line_ms)
            if selected_day is not None and day != selected_day:
                break
            if selected_day is None:
                destination = self._archive(kind, line_ms)
            selected_day = day
            current_ms = line_ms
            consumed += len(line)
        if selected_day is None:
            return False
        with self.connection:
            self.connection.execute("INSERT INTO pending VALUES(?,?,?,?,?,?)",
                                    (source, str(destination), offset, offset + consumed,
                                     destination.stat().st_size, current_ms))
        self._recover_pending()
        return True

    def flush(self):
        with self.lock:
            try:
                self._recover_renames()
                self._recover_pending()
                self._discover_text_spools()
                for source, kind, offset, last_ms in self.connection.execute(
                        "SELECT path,kind,offset,last_ms FROM sources ORDER BY rowid").fetchall():
                    while self._copy_source(source, kind, offset, last_ms):
                        offset, last_ms = self.connection.execute(
                            "SELECT offset,last_ms FROM sources WHERE path=?", (source,)).fetchone()
                self.pending_bytes = sum(
                    max(0, os.path.getsize(source) - offset) for source, offset in
                    self.connection.execute("SELECT path,offset FROM sources"))
                now = self.clock()
                self._seal_empty(now)
                self._archive("text", now, empty=True)
                self._archive("json", now, empty=True)
                self.error = None
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError) as exc:
                self.error = str(exc)
                raise

    def status(self):
        with self.lock:
            now = self.clock()
            rows = dict(self.connection.execute(
                "SELECT a.kind,a.path FROM archives a JOIN days d ON d.start_ms=a.day_ms "
                "WHERE d.start_ms<=? AND d.end_ms>?", (now, now)))
            return {"error": self.error, "pending_bytes": self.pending_bytes, "files": list(rows.values()),
                    "json_path": str(self.directory / rows["json"]) if "json" in rows else None,
                    "text_path": str(self.directory / rows["text"]) if "text" in rows else None}

    def close(self):
        with self.lock:
            self.flush()
            self.connection.close()
