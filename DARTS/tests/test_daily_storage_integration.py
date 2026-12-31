import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from DARTS.daily_storage import DailyStore


def load_app():
    path = Path(__file__).resolve().parents[1] / "darts.py"
    spec = importlib.util.spec_from_file_location("ultra_daily_integration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DailyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = int(time.time() * 1000)
        self.store = DailyStore(self.root / "daily", clock=lambda: self.now)
        self.app.DAILY_STORE = self.store
        self.addCleanup(self.close_store)

    def close_store(self):
        if not self.store.closed:
            self.store.close()

    def daily_rows(self, stream, query):
        name = self.store.connection.execute("SELECT path FROM files WHERE stream=?", (stream,)).fetchone()[0]
        with closing(sqlite3.connect(self.store.directory / name)) as connection:
            return connection.execute(query).fetchall()

    def test_receiver_updates_write_typed_daily_snapshots_and_audit(self):
        with patch.object(self.app, "trigger_sound"):
            self.app.handle_entry_gate("ABC123")
            for field, value in [
                ("callsign", "TEST123"), ("lat", -33.9), ("lon", 151.1), ("alt", 12000),
                ("track", 0), ("heading", 8), ("emitter_category", "HEAVY"),
                ("supported_bds", ["4,0"]), ("capability_summary", "EHS"),
                ("intent_next_wp", "NOT SAVED"), ("tcas_ra", "RA ALERT"), ("tcas_ra", "CLEAN"),
            ]:
                self.app.update_aircraft("ABC123", field, value)
        self.app.sample_daily_telemetry()
        self.app.save_audit_point_config("TEST POINT", 0.6, 0.2, 1, 2, 3)
        point = {"name": "TEST POINT", "lat": -33.9, "lon": 151.1, **self.app.audit_config_cache["TEST POINT"]}
        with patch.object(self.app, "get_audit_points", return_value=[point]):
            self.app.log_audit_crossing("TEST POINT", "INNER", self.app.aircraft_state["ABC123"])
        self.store.flush()
        self.assertEqual(self.daily_rows("telemetry", "SELECT altitude_ft,track_deg_true,heading_deg_mag FROM observations"),
                         [(12000, 0, 8)])
        self.assertEqual(self.daily_rows("telemetry", "SELECT emitter_category FROM aircraft"), [("HEAVY",)])
        self.assertEqual(self.daily_rows("telemetry", "SELECT COUNT(*) FROM capabilities"), [(1,)])
        self.assertEqual(self.daily_rows("telemetry", "SELECT COUNT(*) FROM tcas_events"), [(2,)])
        self.assertEqual(self.daily_rows("audit", "SELECT point_name,outer_radius_nm FROM points"), [("TEST POINT", 0.6)])
        self.assertEqual(self.store.status()["sightings"], 1)
        self.assertEqual(self.store.historical_state()["ABC123"]["total_spots"], 1)
        self.assertEqual(self.store.connection.execute("SELECT alert FROM days WHERE start_ms=(SELECT MIN(start_ms) FROM days)").fetchone()[0], 1)

    def test_field_journal_keeps_rapid_changes_and_excludes_unapproved_fields(self):
        with patch.object(self.app.time, "time", return_value=self.now / 1000), \
                patch.object(self.app, "trigger_sound"):
            for field, value in [
                ("track", 12), ("track", 13), ("track", 13), ("heading", 120),
                ("baro", "1013.2 hPa"), ("emitter_category", "HEAVY"),
                ("supported_bds", ["4,0", "5,0"]), ("tcas_ra", "CLEAN"),
                ("tcas_ra", "RA ALERT"), ("tcas_ra", "CLEAN"),
                ("track", "----"), ("track", float("nan")),
                ("intent_next_wp", "EXCLUDED"), ("turbulence_level", 3),
                ("vhf1_freq_mhz", 123.45),
            ]:
                self.app.update_aircraft("ABC123", field, value)
        self.store.flush()
        rows = self.daily_rows("telemetry", "SELECT sequence,ts_utc,field,value_json FROM field_changes ORDER BY sequence")
        self.assertEqual([(field, json.loads(value)) for _, _, field, value in rows], [
            ("track", 12), ("track", 13), ("heading", 120), ("baro", "1013.2 hPa"),
            ("emitter_category", "HEAVY"), ("supported_bds", ["4,0", "5,0"]),
            ("tcas_ra", "CLEAN"), ("tcas_ra", "RA ALERT"), ("tcas_ra", "CLEAN"),
            ("track", None),
        ])
        self.assertTrue(all(ts.endswith("Z") for _, ts, _, _ in rows))
        self.assertEqual([sequence for sequence, _, _, _ in rows], list(range(1, len(rows) + 1)))
        self.assertEqual(self.daily_rows("telemetry", "SELECT COUNT(*) FROM tcas_events"), [(2,)])

    def test_3d_exports_use_permanent_state_db(self):
        with patch.object(self.app, "BASE_DIR", str(self.root)), patch.object(
                self.app, "get_trail_db_path", return_value=str(self.root / "trails.db")):
            self.app.init_trail_store()
        try:
            self.assertEqual(self.store.get_setting("auto_export_from_ms"), self.app.auto_export_pending_from_ms)
            records = [
                ("ABC123", self.now, -33.9, 151.1, "12000", 0, "TEST", "A", "A", None, "first"),
                ("ABC123", self.now + 1000, -33.9001, 151.1001, "12100", 0, "TEST", "A", "A", None, "second"),
            ]
            self.app.persist_trail_records(records)
            path, _ = self.app.export_trails_3d(self.now, self.now + 1000, is_auto=True)
            self.assertEqual(len(json.loads(path.read_text())["features"]), 1)
            self.assertEqual(self.store.connection.execute("SELECT status FROM export_log").fetchone()[0], "ok")
            self.assertIsNone(self.app.trail_db_conn.execute("SELECT name FROM sqlite_master WHERE name='export_log'").fetchone())
        finally:
            self.app.export3d_store.close()
            self.app.trail_db_conn.close()

    def test_auto_export_failure_retries_without_advancing_boundary(self):
        self.app.auto_export_pending_from_ms = self.now - 2000
        saved_start = self.app.auto_export_pending_from_ms
        def scheduler(callback, *args, **kwargs):
            callback(saved_start, self.now)
        with patch.object(self.app, "run_daily_exports", side_effect=scheduler), patch.object(
                self.app, "export_trails_3d", side_effect=[OSError("simulated full disk"), ("path", "file")]) as exporter, patch.object(
                self.app.APP_STOP, "wait", return_value=False):
            self.app.run_auto_export_loop()
        self.assertEqual(exporter.call_count, 2)
        self.assertEqual([call.args[:2] for call in exporter.call_args_list], [(saved_start, self.now)] * 2)
        self.assertEqual(self.store.get_setting("auto_export_from_ms"), self.now)

    def test_application_shutdown_flushes_console_and_telemetry_without_touching_legacy_files(self):
        self.store.close()
        legacy = self.root / "TELEMETRY.db"
        legacy.write_bytes(b"legacy database remains untouched")
        original_stdout = self.app.sys.stdout
        async def main():
            self.app.update_aircraft("ABC123", "callsign", "SHUTDOWN")
            self.app.update_aircraft("ABC123", "alt", 15000)
            print("shutdown integration console line")
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.app, "BASE_DIR", str(self.root)))
            stack.enter_context(patch.object(self.app, "get_trail_db_path", return_value=str(self.root / "trails.db")))
            stack.enter_context(patch.object(self.app, "main", main))
            for name in ("load_altitude_colours", "load_waypoint_scoring_lut", "load_trail_config", "load_airline_db",
                         "load_airspace", "beast_reader_thread", "run_reaper_loop", "run_trail_recorder_loop",
                         "run_auto_export_loop", "run_http_server", "run_audit_monitor", "run_waypoint_scoring_monitor"):
                stack.enter_context(patch.object(self.app, name))
            stack.enter_context(patch.object(self.app.VDL2_DECODER, "stop"))
            stack.enter_context(patch.object(self.app.HOSTING_MANAGER, "stop"))
            self.app.run_application()
        self.assertIs(self.app.sys.stdout, original_stdout)
        self.assertEqual(legacy.read_bytes(), b"legacy database remains untouched")
        for folder in ("DATABASES", "VDL2", "SPAT"):
            self.assertTrue((self.root / "auto_archive" / folder).is_dir())
        directory = self.root / "auto_archive" / "DATABASES"
        with closing(sqlite3.connect(directory / "state.db")) as state:
            self.assertEqual(state.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
            paths = dict(state.execute("SELECT stream,path FROM files").fetchall())
        with closing(sqlite3.connect(directory / paths["telemetry"])) as conn:
            self.assertIn(("SHUTDOWN", 15000), conn.execute("SELECT callsign,altitude_ft FROM observations").fetchall())
        with closing(sqlite3.connect(directory / paths["logs"])) as conn:
            self.assertEqual(conn.execute("SELECT message FROM entries WHERE message LIKE 'shutdown integration%'").fetchone()[0],
                             "shutdown integration console line")

    def test_vdl_archive_failure_does_not_skip_daily_shutdown_flush(self):
        self.store.close()
        async def main():
            self.app.update_aircraft("ABC123", "callsign", "PRESERVED")
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.app, "BASE_DIR", str(self.root)))
            stack.enter_context(patch.object(self.app, "get_trail_db_path", return_value=str(self.root / "trails.db")))
            stack.enter_context(patch.object(self.app, "main", main))
            for name in ("load_altitude_colours", "load_waypoint_scoring_lut", "load_trail_config", "load_airline_db",
                         "load_airspace", "beast_reader_thread", "run_reaper_loop", "run_trail_recorder_loop",
                         "run_auto_export_loop", "run_http_server", "run_audit_monitor", "run_waypoint_scoring_monitor"):
                stack.enter_context(patch.object(self.app, name))
            stack.enter_context(patch.object(self.app.VDL2_DECODER, "stop", side_effect=OSError("VDL2 disk failure")))
            stack.enter_context(patch.object(self.app.HOSTING_MANAGER, "stop"))
            with self.assertRaisesRegex(OSError, "VDL2 disk failure"):
                self.app.run_application()
        directory = self.root / "auto_archive" / "DATABASES"
        with closing(sqlite3.connect(directory / "state.db")) as state:
            name = state.execute("SELECT path FROM files WHERE stream='telemetry'").fetchone()[0]
            self.assertEqual(state.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
        with closing(sqlite3.connect(directory / name)) as conn:
            self.assertEqual(conn.execute("SELECT callsign FROM observations").fetchone()[0], "PRESERVED")


if __name__ == "__main__":
    unittest.main()
