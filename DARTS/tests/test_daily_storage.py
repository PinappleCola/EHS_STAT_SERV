import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from DARTS.daily_storage import ConsoleRecorder, DailyStore, SYDNEY, daily_window, observation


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


if __name__ == "__main__":
    unittest.main()
