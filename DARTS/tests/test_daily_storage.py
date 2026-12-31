import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from DARTS.daily_storage import ConsoleRecorder, DailyStore, SYDNEY, daily_window, observation, prepare_iso_directory


def timestamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=SYDNEY).timestamp() * 1000)


class DailyStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = timestamp("2026-12-31T06:54:00")
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.addCleanup(self.close_store)

    def close_store(self):
        if not self.store.closed:
            self.store.close()

    def path(self, stream, day=None):
        day = daily_window(self.now)[0] if day is None else day
        name = self.store.connection.execute("SELECT path FROM files WHERE day_ms=? AND stream=?", (day, stream)).fetchone()[0]
        return Path(self.temp.name) / name

    def rows(self, stream, table, day=None):
        with closing(sqlite3.connect(self.path(stream, day))) as conn:
            return conn.execute(f"SELECT * FROM {table}").fetchall()

    def plane(self, **changes):
        return {"icao": "ABC123", "callsign": "TEST01", "lat": -33.9, "lon": 151.1,
                "alt": 12000, "track": 0, "heading": 4, "tcas_ra": "CLEAN",
                "emitter_category": "HEAVY", **changes}

    def test_start_creates_three_empty_files_and_restart_appends(self):
        self.assertEqual(len(self.store.status()["files"]), 3)
        self.assertTrue(all(name.startswith("ACTIVE_") for name in self.store.status()["files"]))
        self.store.sample([self.plane()], self.now)
        self.store.flush()
        original = self.store.status()["files"]
        self.store.close()
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.assertEqual(self.store.status()["files"], original)
        self.store.sample([self.plane(alt=12100)], self.now + 1000)
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "observations")), 2)
        self.assertEqual(self.store.get_setting("next_daily_serial"), 1)

    def test_sample_only_changes_and_approved_schema(self):
        plane = self.plane(alt="----", baro="1013.2 hPa", supported_bds=["4,0"],
                           capability_summary="EHS", intent_next_wp="DO NOT SAVE",
                           turbulence_level=3, vhf1_freq_mhz=123.45, last_bds_hit="DEBUG")
        self.store.sample([plane], self.now)
        self.store.sample([plane], self.now + 1000)
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "observations")), 1)
        self.assertEqual(len(self.rows("telemetry", "capabilities")), 1)
        with closing(sqlite3.connect(self.path("telemetry"))) as conn:
            self.assertEqual(conn.execute("SELECT altitude_ft,baro_hpa,track_deg_true,heading_deg_mag FROM observations").fetchone(),
                             (None, 1013.2, 0, 4))
            columns = [row[1] for row in conn.execute("PRAGMA table_info(observations)")]
            self.assertFalse(any("intent" in c or "turbulence" in c or "vhf" in c for c in columns))
            self.assertEqual(conn.execute("SELECT emitter_category FROM aircraft").fetchone()[0], "HEAVY")
        self.assertIsNone(observation(self.plane(lat=100, lon=float("nan")))["lat"])
        self.assertIsNone(observation(self.plane(lat=100, lon=float("nan")))["lon"])

    def test_daily_timestamps_are_utc_iso_text_with_millisecond_precision(self):
        self.store.sample([self.plane()], self.now + 123)
        self.store.submit("log", self.now + 456, {
            "level": "INFO", "category": "console", "icao": None, "message": "test",
        })
        self.store.flush()
        with closing(sqlite3.connect(self.path("telemetry"))) as conn:
            row = conn.execute("SELECT ts_utc, typeof(ts_utc) FROM observations").fetchone()
            self.assertRegex(row[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.123Z$")
            self.assertEqual(row[1], "text")
            first, last = conn.execute("SELECT first_seen_utc,last_seen_utc FROM aircraft").fetchone()
            self.assertEqual((first, last), (row[0], row[0]))
            self.assertEqual(conn.execute("SELECT first_ts_utc FROM file_info").fetchone()[0], row[0])
        with closing(sqlite3.connect(self.path("logs"))) as conn:
            self.assertRegex(conn.execute("SELECT ts_utc FROM entries").fetchone()[0], r"\.456Z$")

    def test_fresh_iso_storage_preserves_previous_files_and_settings(self):
        self.store.set_setting("auto_export_from_ms", 1234)
        with self.store.connection:
            self.store.connection.execute("CREATE TABLE export_serial(id INTEGER PRIMARY KEY, next_serial INTEGER)")
            self.store.connection.execute("INSERT INTO export_serial VALUES(1,42)")
        old_files = self.store.status()["files"]
        target = Path(self.temp.name) / "new"
        prepare_iso_directory(self.temp.name, target)
        new = DailyStore(target, clock=lambda: self.now)
        try:
            self.assertEqual(new.get_setting("auto_export_from_ms"), 1234)
            self.assertEqual(new.connection.execute("SELECT next_serial FROM export_serial WHERE id=1").fetchone()[0], 42)
            self.assertEqual(self.store.status()["files"], old_files)
            self.assertEqual(new.get_setting("next_daily_serial"), 2)
            self.assertTrue(all((Path(self.temp.name) / name).exists() for name in old_files))
        finally:
            new.close()

    def test_fresh_iso_storage_refuses_unflushed_previous_inbox(self):
        with self.store.connection:
            self.store.connection.execute("INSERT INTO inbox VALUES('pending','log',?,?)", (self.now, "{}"))
        with self.assertRaisesRegex(RuntimeError, "inbox is not empty"):
            prepare_iso_directory(self.temp.name, Path(self.temp.name) / "new")
        self.assertFalse((Path(self.temp.name) / "new" / "state.db").exists())
        with self.store.connection:
            self.store.connection.execute("DELETE FROM inbox")

    def test_rollover_routes_by_timestamp_and_sticky_alert_renames_all_files(self):
        old_day = daily_window(self.now)[0]
        self.store.sample([self.plane()], self.now)
        self.store.submit("tcas", self.now + 1, {"icao": "ABC123", "tcas_ra": "RA ALERT"})
        self.store.submit("tcas", self.now + 2, {"icao": "ABC123", "tcas_ra": "CLEAN"})
        boundary = daily_window(self.now)[1]
        self.now = boundary
        self.store.sample([self.plane(alt=12500)], boundary)
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "observations", old_day)), 1)
        self.assertEqual(len(self.rows("telemetry", "observations")), 1)
        name = self.path("telemetry", old_day).name
        self.assertEqual(name, "AUTO_TELEMETRY_AEDT_31DEC26_0654_ALERT_0000.db")
        for stream in ("telemetry", "audit", "logs"):
            self.assertIn("_ALERT_0000.db", self.path(stream, old_day).name)
            self.assertFalse(Path(str(self.path(stream, old_day)) + "-wal").exists())
            with closing(sqlite3.connect(self.path(stream, old_day))) as conn:
                self.assertEqual(conn.execute("SELECT tcas_status,sealed FROM file_info").fetchone(), ("ALERT", 1))
        self.assertEqual(self.store.get_setting("next_daily_serial"), 2)

    def test_failed_delivery_is_durable_and_replayed_exactly_once_after_crash(self):
        self.store.submit("sighting", self.now, {
            "event": "ACQUIRED", "icao": "ABC123", "callsign": None,
            "airline": None, "lat": None, "lon": None,
        })
        original = self.store._write
        def fail_after_daily_commit(event):
            original(event)
            raise sqlite3.OperationalError("simulated interrupted commit")
        with patch.object(self.store, "_write", side_effect=fail_after_daily_commit):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "sightings")), 1)
        self.assertEqual(self.store.status()["pending"], 1)
        self.assertIn("interrupted", self.store.status()["last_error"])
        self.store.connection.close()
        self.store.closed = True
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.assertEqual(len(self.rows("telemetry", "sightings")), 1)
        self.assertEqual(self.store.status()["pending"], 0)
        self.assertEqual(self.store.status()["sightings"], 1)

    def test_field_change_replay_and_late_rollover_preserve_event_once(self):
        old_day = daily_window(self.now)[0]
        old_time = self.now
        self.store.submit("field_change", old_time + 123, {"icao": "ABC123", "field": "track", "value": 42.5})
        original = self.store._write_field_changes
        def fail_after_daily_commit(events):
            original(events)
            raise sqlite3.OperationalError("simulated interrupted commit")
        with patch.object(self.store, "_write_field_changes", side_effect=fail_after_daily_commit):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.flush()
        self.store.connection.close()
        self.store.closed = True
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.now = daily_window(old_time)[1]
        self.store.submit("field_change", self.now, {"icao": "ABC123", "field": "track", "value": 43})
        self.store.flush()
        self.store.submit("field_change", old_time + 456, {"icao": "ABC123", "field": "track", "value": 44})
        self.store.flush()
        with closing(sqlite3.connect(self.path("telemetry", old_day))) as conn:
            rows = conn.execute("SELECT ts_utc,field,value_json FROM field_changes ORDER BY sequence").fetchall()
            self.assertEqual([(field, value) for _, field, value in rows], [("track", "42.5"), ("track", "44")])
            self.assertTrue(rows[0][0].endswith(".123Z"))
        with closing(sqlite3.connect(self.path("telemetry"))) as conn:
            self.assertEqual(conn.execute("SELECT field,value_json FROM field_changes").fetchall(), [("track", "43")])

    def test_field_change_batch_recovers_after_failure_in_second_day(self):
        first_day = daily_window(self.now)[0]
        boundary = daily_window(self.now)[1]
        second_day = self.store._ensure_day(boundary)
        with closing(sqlite3.connect(self.path("telemetry", second_day))) as conn:
            conn.execute("CREATE TRIGGER fail_changes BEFORE INSERT ON field_changes BEGIN SELECT RAISE(FAIL,'disk full'); END")
            conn.commit()
        for ts, value in ((self.now, 1), (boundary, 2), (self.now + 1, 3)):
            self.store.submit("field_change", ts, {"icao": "ABC123", "field": "track", "value": value})
        with self.assertRaisesRegex(sqlite3.IntegrityError, "disk full"):
            self.store.flush()
        self.assertEqual(self.store.status()["pending"], 3)
        self.assertEqual(len(self.rows("telemetry", "field_changes", first_day)), 2)
        with closing(sqlite3.connect(self.path("telemetry", second_day))) as conn:
            conn.execute("DROP TRIGGER fail_changes")
            conn.commit()
        self.store.connection.close()
        self.store.closed = True
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        with closing(sqlite3.connect(self.path("telemetry", first_day))) as conn:
            self.assertEqual(conn.execute("SELECT value_json FROM field_changes ORDER BY sequence").fetchall(),
                             [("1",), ("3",)])
        self.assertEqual(len(self.rows("telemetry", "field_changes", second_day)), 1)
        self.assertEqual(self.store.status()["pending"], 0)

    def test_field_change_batches_keep_order_across_batch_limit_and_other_events(self):
        for value in range(260):
            self.store.submit("field_change", self.now, {"icao": "ABC123", "field": "track", "value": value})
        self.store.submit("tcas", self.now, {"icao": "ABC123", "tcas_ra": "CLEAN"})
        self.store.submit("field_change", self.now, {"icao": "ABC123", "field": "track", "value": 260})
        self.store.flush()
        with closing(sqlite3.connect(self.path("telemetry"))) as conn:
            values = [int(row[0]) for row in conn.execute("SELECT value_json FROM field_changes ORDER BY sequence")]
            self.assertEqual(values, list(range(261)))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tcas_events").fetchone()[0], 1)

    def test_existing_daily_file_gains_journal_without_rewriting_snapshots(self):
        self.store.sample([self.plane()], self.now)
        self.store.flush()
        path = self.path("telemetry")
        self.store.close()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("DROP TABLE field_changes")
            conn.commit()
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.assertEqual(len(self.rows("telemetry", "observations")), 1)
        self.assertEqual(self.rows("telemetry", "field_changes"), [])
        self.store.submit("field_change", self.now, {"icao": "ABC123", "field": "track", "value": 10})
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "field_changes")), 1)

    def test_failed_inbox_commit_retains_staging(self):
        self.store.submit("tcas", self.now, {"icao": "ABC123", "tcas_ra": "UNKNOWN"})
        with self.store.connection:
            self.store.connection.execute("CREATE TRIGGER fail_inbox BEFORE INSERT ON inbox BEGIN SELECT RAISE(FAIL,'disk full'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.flush()
        self.assertEqual(self.store.status()["pending"], 1)
        self.store.connection.execute("DROP TRIGGER fail_inbox")
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "tcas_events")), 1)
        self.assertEqual(self.store.connection.execute("SELECT alert FROM days").fetchone()[0], 1)

    def test_late_alert_reopens_sealed_day_without_losing_records(self):
        old_day = daily_window(self.now)[0]
        old_time = self.now
        self.store.sample([self.plane()], old_time)
        self.store.flush()
        self.now = daily_window(old_time)[1]
        self.store.flush()
        clean_path = self.path("telemetry", old_day)
        self.assertIn("_CLEAN_", clean_path.name)
        self.store.submit("tcas", old_time + 500, {"icao": "ABC123", "tcas_ra": "RA ALERT"})
        self.store.flush()
        self.assertFalse(clean_path.exists())
        self.assertEqual(len(self.rows("telemetry", "observations", old_day)), 1)
        self.assertIn("_ALERT_", self.path("telemetry", old_day).name)

    def test_restart_recovers_rename_after_filesystem_move(self):
        self.store.sample([self.plane()], self.now)
        self.store.flush()
        day = daily_window(self.now)[0]
        old = self.path("telemetry")
        new = old.with_name("recovered.db")
        with self.store.connection:
            self.store.connection.execute("UPDATE files SET pending_path=? WHERE day_ms=? AND stream='telemetry'", (new.name, day))
        old.rename(new)
        self.store.connection.close()
        self.store.closed = True
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.assertEqual(len(self.rows("telemetry", "observations")), 1)
        self.assertIsNone(self.store.connection.execute("SELECT pending_path FROM files WHERE stream='telemetry'").fetchone()[0])

    def test_failed_seal_rename_retries_without_overwriting_data(self):
        self.store.sample([self.plane()], self.now)
        self.store.flush()
        day = daily_window(self.now)[0]
        self.now = daily_window(self.now)[1]
        with patch("DARTS.daily_storage.os.replace", side_effect=OSError("file is locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                self.store.flush()
        self.assertIn("locked", self.store.status()["last_error"])
        self.store.flush()
        self.assertEqual(len(self.rows("telemetry", "observations", day)), 1)
        self.assertFalse(self.path("telemetry", day).name.startswith("ACTIVE_"))

    def test_missing_recorded_file_fails_instead_of_recreating_an_empty_archive(self):
        self.store.sample([self.plane()], self.now)
        self.store.flush()
        self.path("telemetry").unlink()
        self.store.connection.close()
        self.store.closed = True
        with self.assertRaises(FileNotFoundError):
            DailyStore(self.temp.name, clock=lambda: self.now)

    def test_rollover_does_not_recreate_a_missing_daily_file(self):
        missing = self.path("telemetry")
        missing.unlink()
        self.now = daily_window(self.now)[1]
        with self.assertRaises(FileNotFoundError):
            self.store.flush()
        self.assertFalse(missing.exists())
        self.store.connection.close()
        self.store.closed = True

    def test_settings_registry_and_audit_points_survive_restart(self):
        self.store.save_audit_config("TEST", 0.6, 0.2, 1, 2, 3)
        self.store.set_setting("auto_export_from_ms", 1234)
        self.store.submit("registry", self.now, {
            "icao": "ABC123", "callsign": "TEST", "airline": "Test Air",
            "lat": -33.9, "lon": 151.1, "total_spots": 3,
        })
        payload = observation(self.plane())
        payload.update(point_name="TEST", perimeter="INNER", point={
            "lat": -33.91, "lon": 151.1, **self.store.audit_config()["TEST"],
        })
        self.store.submit("audit", self.now, payload)
        self.store.close()
        self.store = DailyStore(self.temp.name, clock=lambda: self.now)
        self.assertEqual(self.store.historical_state()["ABC123"]["total_spots"], 3)
        self.assertEqual(self.store.audit_config()["TEST"]["outer_radius_nm"], 0.6)
        self.assertEqual(self.store.get_setting("auto_export_from_ms"), 1234)
        self.assertEqual(len(self.rows("audit", "crossings")), 1)
        self.assertEqual(len(self.rows("audit", "points")), 1)
        with closing(sqlite3.connect(self.path("audit"))) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='observations'").fetchone())

    def test_console_keeps_output_and_records_plain_complete_lines(self):
        output = io.StringIO()
        recorder = ConsoleRecorder(output, self.store)
        recorder.write("\x1b[31mERROR ABC123")
        recorder.write(" failure\x1b[0m\n")
        recorder.write("partial")
        recorder.finish()
        self.store.flush()
        rows = self.rows("logs", "entries")
        self.assertEqual([row[-1] for row in rows], ["ERROR ABC123 failure", "partial"])
        self.assertEqual(rows[0][2:5], ("ERROR", "console", "ABC123"))
        self.assertIn("\x1b[31m", output.getvalue())

    def test_dst_windows_and_first_record_filename(self):
        for date, hours in (("2026-04-04T06:00:00", 25), ("2026-10-03T06:00:00", 23)):
            start, end = daily_window(timestamp(date))
            self.assertEqual(end - start, hours * 3600000)
        self.now = timestamp("2027-01-01T00:02:00")
        self.store.sample([self.plane()], self.now)
        day = daily_window(self.now)[0]
        self.now = timestamp("2027-01-01T03:00:00")
        self.store.flush()
        self.assertEqual(self.path("telemetry", day).name, "AUTO_TELEMETRY_AEDT_01JAN27_0002_CLEAN_0000.db")

    def test_rollover_time_can_change_without_splitting_an_existing_window(self):
        original_day, original_end = daily_window(self.now)
        self.store.close()
        self.store = DailyStore(self.temp.name, clock=lambda: self.now, daily_time="0400")
        self.assertEqual(self.store.status()["window_from_ms"], original_day)
        self.now = original_end
        self.store.flush()
        new_day = self.store.status()["window_from_ms"]
        self.assertEqual(new_day, original_end)
        self.assertEqual(self.store.connection.execute(
            "SELECT end_ms FROM days WHERE start_ms=?", (new_day,)).fetchone()[0],
            timestamp("2027-01-01T04:00:00"))
        with self.assertRaises(ValueError):
            DailyStore(Path(self.temp.name) / "bad", daily_time="2460")


if __name__ == "__main__":
    unittest.main()
