import datetime
import json
import tempfile
import unittest
from pathlib import Path

from DARTS.daily_storage import SYDNEY
from DARTS.vdl2_archive import Vdl2DailyArchive, text_timestamp


def millis(value):
    return int(datetime.datetime.fromisoformat(value).replace(tzinfo=SYDNEY).timestamp() * 1000)


def json_line(ts):
    return (json.dumps({"vdl2": {"t": {"sec": ts // 1000, "usec": (ts % 1000) * 1000}, "avlc": {}}}) + "\n").encode()


class Vdl2ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.text = self.root / "text.spool"
        self.json = self.root / "json.spool"
        self.text.touch()
        self.json.touch()
        self.archive = Vdl2DailyArchive(self.root / "daily")
        self.archive.register(self.text, "text")
        self.archive.register(self.json, "json")

    def tearDown(self):
        self.archive.close()

    def test_rollover_restart_and_append_preserve_dumpvdl2_bytes(self):
        first = millis("2026-12-31T23:59:00")
        second = millis("2027-01-01T00:31:00")
        text1 = b"[2026-12-31 12:59:00 GMT] [136.975]\nFirst\n\n"
        text2 = b"[2026-12-31 13:31:00 GMT] [136.975]\nSecond\n\n"
        self.text.write_bytes(text1 + text2)
        self.json.write_bytes(json_line(first) + json_line(second))
        self.archive.flush()
        names = sorted(path.name for path in (self.root / "daily").glob("VDL2_*.txt"))
        self.assertEqual(len(names), 4)
        self.assertIn("VDL2_RAW_AEDT_31DEC26_2359_0000.txt", names)
        self.assertIn("VDL2_RAW_AEDT_01JAN27_0031_0001.txt", names)
        self.assertEqual((self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_2359_0000.txt").read_bytes(), text1)
        self.archive.close()
        self.archive = Vdl2DailyArchive(self.root / "daily")
        more = b"[2026-12-31 13:32:00 GMT] [136.975]\nThird\n"
        with self.text.open("ab") as stream:
            stream.write(more)
        with self.json.open("ab") as stream:
            stream.write(json_line(second + 60000))
        self.archive.flush()
        self.assertEqual((self.root / "daily" / "VDL2_RAW_AEDT_01JAN27_0031_0001.txt").read_bytes(),
                         text2 + more)
        self.assertEqual(len(list((self.root / "daily").glob("VDL2_RAW_*.txt"))), 2)

    def test_partial_append_recovers_exactly_once(self):
        message = b"[2026-12-31 12:59:00 GMT] [136.975]\nTest\n"
        self.text.write_bytes(message)
        path = self.archive._archive("text", millis("2026-12-31T23:59:00"))
        with self.archive.connection:
            self.archive.connection.execute("INSERT INTO pending VALUES(?,?,?,?,?,?)",
                (str(self.text), str(path), 0, len(message), 0, millis("2026-12-31T23:59:00")))
        path.write_bytes(message[:7])
        self.archive.connection.close()
        self.archive = Vdl2DailyArchive(self.root / "daily")
        self.archive.flush()
        self.assertEqual(path.read_bytes(), message)
        self.archive.flush()
        self.assertEqual(path.read_bytes(), message)
        self.assertEqual(self.archive.connection.execute("SELECT COUNT(*) FROM pending").fetchone()[0], 0)

    def test_leading_blank_line_is_preserved(self):
        message = b"\n[2026-12-31 12:59:00 GMT] [136.975]\nTest\n"
        self.text.write_bytes(message)
        json_message = b"\n" + json_line(millis("2026-12-31T23:59:00")) + b"\n"
        self.json.write_bytes(json_message)
        self.archive.flush()
        path = self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_2359_0000.txt"
        self.assertEqual(path.read_bytes(), message)
        self.assertEqual((self.root / "daily" / "VDL2_JSON_AEDT_31DEC26_2359_0000.txt").read_bytes(),
                         json_message)

    def test_empty_files_rename_on_first_message_and_continue_after_restart(self):
        now = millis("2026-12-31T23:59:00")
        self.archive.clock = lambda: now
        self.archive.flush()
        active = sorted((self.root / "daily").glob("ACTIVE_VDL2_*.txt"))
        self.assertEqual(len(active), 2)
        self.assertTrue(all(path.stat().st_size == 0 for path in active))
        self.text.write_bytes(b"[2026-12-31 12:59:00 GMT] [136.975]\nFirst\n")
        self.json.write_bytes(json_line(now))
        self.archive.flush()
        self.assertTrue(all(not path.exists() for path in active))
        self.archive.close()
        self.archive = Vdl2DailyArchive(self.root / "daily", clock=lambda: now)
        self.archive.flush()
        self.assertEqual(len(list((self.root / "daily").glob("VDL2_*.txt"))), 2)
        self.assertEqual(len(list((self.root / "daily").glob("ACTIVE_VDL2_*.txt"))), 0)

    def test_empty_window_seals_and_can_accept_a_late_message(self):
        now = millis("2026-12-31T23:59:00")
        self.archive.clock = lambda: now
        self.archive.flush()
        now = millis("2027-01-01T00:31:00")
        self.archive.flush()
        old = self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_0000_0000.txt"
        self.assertTrue(old.exists())
        self.assertEqual(old.read_bytes(), b"")
        self.assertEqual(len(list((self.root / "daily").glob("ACTIVE_VDL2_*.txt"))), 2)
        message = b"[2026-12-31 12:59:00 GMT] [136.975]\nLate\n"
        self.text.write_bytes(message)
        self.archive.flush()
        self.assertFalse(old.exists())
        self.assertEqual((self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_2359_0000.txt").read_bytes(), message)

    def test_failed_write_preserves_spool_and_exposes_error(self):
        self.text.write_bytes(b"bad header\n")
        with self.assertRaises(ValueError):
            self.archive.flush()
        self.assertIn("no timestamped header", self.archive.status()["error"])
        self.assertEqual(self.text.read_bytes(), b"bad header\n")
        self.text.write_bytes(b"[2026-12-31 12:59:00 GMT] [136.975]\nOK\n")
        self.archive.flush()
        self.assertIsNone(self.archive.status()["error"])

    def test_partial_line_stays_in_spool_until_completed(self):
        prefix = b"[2026-12-31 12:59:00 GMT] [136.975]\nPartial"
        self.text.write_bytes(prefix)
        self.archive.flush()
        self.assertEqual(self.archive.status()["pending_bytes"], len(b"Partial"))
        with self.text.open("ab") as stream:
            stream.write(b" message\n")
        self.archive.flush()
        self.assertEqual(self.archive.status()["pending_bytes"], 0)
        path = self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_2359_0000.txt"
        self.assertEqual(path.read_bytes(), prefix + b" message\n")

    def test_discovers_date_suffixed_dumpvdl2_text_after_restart(self):
        session = self.root / "session"
        session.mkdir()
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "vdl2_20261231.txt").write_bytes(b"Unrelated\n")
        self.archive.register_session(session)
        first = b"[2026-12-31 12:59:00 GMT] [136.975]\nFirst\n"
        (session / "vdl2_20261231.txt").write_bytes(first)
        self.archive.clock = lambda: millis("2026-12-31T23:59:00")
        self.archive.flush()
        self.archive.close()
        self.archive = Vdl2DailyArchive(self.root / "daily", clock=lambda: millis("2027-01-01T00:31:00"))
        second = b"[2026-12-31 13:31:00 GMT] [136.975]\nSecond\n"
        (session / "vdl2_20270101.txt").write_bytes(second)
        self.archive.flush()
        self.archive.flush()
        self.assertEqual((self.root / "daily" / "VDL2_RAW_AEDT_31DEC26_2359_0000.txt").read_bytes(), first)
        self.assertEqual((self.root / "daily" / "VDL2_RAW_AEDT_01JAN27_0031_0001.txt").read_bytes(), second)

    def test_windows_utc_header_without_timezone_is_still_utc(self):
        explicit = b"[2026-12-31 12:59:00.123 GMT] [136.975]\n"
        self.assertEqual(text_timestamp(b"[2026-12-31 12:59:00.123 ] [136.975]\n"),
                         text_timestamp(explicit))


if __name__ == "__main__":
    unittest.main()
