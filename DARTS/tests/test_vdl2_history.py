import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from DARTS.vdl2_feed import Vdl2JsonFeed


class Vdl2HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "feed.json"
        self.path.write_bytes(b"")
        self.airports = self.root / "airports.json"
        self.airports.write_text(json.dumps({
            "YSSY": {"icao": "YSSY", "name": "Sydney", "lat": -33.9, "lon": 151.1},
            "YPAD": {"icao": "YPAD", "name": "Adelaide", "lat": 99, "lon": 138},
        }))
        self.waypoints = self.root / "waypoints.json"
        self.write_waypoints(["SPLIZ", "SS502"])
        self.feed = Vdl2JsonFeed(self.airports, self.waypoints)
        self.feed.snapshot(str(self.path))

    def tearDown(self):
        self.temp.cleanup()

    def write_waypoints(self, names):
        self.waypoints.write_text(json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"name": name, "flight_rules": "IFR"},
             "geometry": {"type": "Point", "coordinates": [151, -33]}}
            for name in names
        ]}))

    def append(self, text):
        with self.path.open("ab") as output:
            output.write(text)

    @staticmethod
    def record(text):
        return {"vdl2": {"t": {"sec": 1793938360}, "avlc": {
            "src": {"type": "Aircraft", "addr": "7c7a49"},
            "acars": {"label": "H1", "sublabel": "M1", "err": False, "crc_ok": True,
                      "more": False, "msg_text": text}}}}

    def test_history_backfills_without_consuming_snapshot_and_retains_all(self):
        records = [self.record(f"POSS32433E149269,SPLIZ,041237,390, YSSY {i}")
                   for i in range(110)]
        raw = b"".join((json.dumps(item) + "\n").encode() for item in records)
        self.append(raw + b'{"vdl2":')
        first = self.feed.history(str(self.path), 0)
        self.assertEqual((first["total"], first["index"], first["frame"]["record"]), (110, 0, records[0]))
        self.assertEqual(self.feed.history(str(self.path), -5)["index"], 0)
        self.assertEqual(self.feed.history(str(self.path), 9999)["index"], 109)
        self.assertEqual(self.feed.history(str(self.path))["frame"]["record"], records[-1])
        selected = first["frame"]
        self.assertEqual(selected["ifr_waypoints"], ["SPLIZ"])
        self.assertEqual(selected["airport_positions"], [{"code": "YSSY", "lat": -33.9, "lon": 151.1, "name": "Sydney"}])
        self.assertEqual(selected["coordinate_text"], "POSS32433E149269")
        self.assertEqual(selected["position"]["report_time"], 1793938357.0)
        snapshot = self.feed.snapshot(str(self.path))
        self.assertEqual(snapshot["history_total"], 110)
        self.assertEqual(len(snapshot["frames"]), 100)
        self.assertEqual(len(snapshot["new_frames"]), 110)
        self.assertEqual(snapshot["new_frames"][0], selected)
        self.assertEqual(snapshot["frame_ifr_waypoints"], [["SPLIZ"]] * 100)
        self.assertEqual(snapshot["frame_airport_positions"], [selected["airport_positions"]] * 100)
        self.assertEqual(snapshot["stream_id"], first["stream_id"])
        self.assertEqual(self.feed.snapshot(str(self.path))["new_frames"], [])
        self.append(b' {}}\n')
        self.assertEqual(self.feed.history(str(self.path))["total"], 111)

    def test_independent_observers_do_not_consume_local_or_each_others_frames(self):
        first = self.feed.snapshot(str(self.path), observer=(None, None))
        stream_id = first["stream_id"]
        records = [self.record(f"message {i}") for i in range(500)]
        self.append(b"".join((json.dumps(item) + "\n").encode() for item in records))
        one = self.feed.snapshot(str(self.path), observer=(0, stream_id))
        two = self.feed.snapshot(str(self.path), observer=(0, stream_id))
        one_more = self.feed.snapshot(str(self.path), observer=(one["observer_cursor"], stream_id))
        two_more = self.feed.snapshot(str(self.path), observer=(two["observer_cursor"], stream_id))
        local = self.feed.snapshot(str(self.path))
        for first_batch, second_batch in ((one, one_more), (two, two_more)):
            self.assertEqual(first_batch["observer_cursor"], 256)
            self.assertTrue(all(frame_id <= 256 for frame_id in first_batch["frame_ids"]))
            self.assertEqual(second_batch["observer_cursor"], len(records))
            self.assertEqual([frame["record"] for frame in
                              first_batch["new_frames"] + second_batch["new_frames"]], records)
        self.assertEqual([frame["record"] for frame in local["new_frames"]], records)
        self.assertEqual(self.feed.snapshot(str(self.path))["new_frames"], [])
        self.assertEqual(self.feed.snapshot(str(self.path), observer=(500, stream_id))["new_frames"], [])
        self.assertEqual(self.feed.snapshot(str(self.path), observer=(0, "old-stream"))["new_frames"], [])

    def test_observer_archive_failure_does_not_consume_local_frames(self):
        stream_id = self.feed.snapshot(str(self.path), observer=(None, None))["stream_id"]
        record = self.record("message")
        self.append((json.dumps(record) + "\n").encode())
        with mock.patch.object(self.feed, "_read_entry", side_effect=OSError("archive changed")):
            with self.assertRaises(OSError):
                self.feed.snapshot(str(self.path), observer=(0, stream_id))
        local = self.feed.snapshot(str(self.path))
        self.assertEqual([frame["record"] for frame in local["new_frames"]], [record])

    def test_waypoint_matching_schema_reload_and_no_mutation(self):
        record = self.record("SS502 SPLIZ ss502 XSPLIZ SPLIZ9 1SS502 SS502X YSSY YPAD")
        record["vdl2"]["avlc"]["acars"]["SS502"] = "not-a-match"
        record["vdl2"]["avlc"]["acars"]["address"] = "SS502"
        record["vdl2"]["avlc"]["src"]["addr"] = "SPLIZ"
        self.append((json.dumps(record) + "\n").encode())
        frame = self.feed.snapshot(str(self.path))
        self.assertEqual(frame["frame_ifr_waypoints"], [["SPLIZ", "SS502"]])
        self.assertEqual(frame["frame_airports"], [["YPAD", "YSSY"]])
        self.assertEqual(frame["frame_airport_positions"][0][0]["code"], "YSSY")
        self.assertEqual(frame["frames"][0], record)
        address_only = self.record("no waypoint")
        address_only["vdl2"]["avlc"]["acars"]["address"] = "SS502"
        address_only["vdl2"]["avlc"]["xid"] = {"addr": "SPLIZ", "SPLIZ": "none"}
        self.append((json.dumps(address_only) + "\n").encode())
        self.assertEqual(self.feed.snapshot(str(self.path))["frame_ifr_waypoints"][-1], [])
        self.waypoints.write_text('{"type":"FeatureCollection","features":[{}]}')
        invalid = self.feed.snapshot(str(self.path))
        self.assertTrue(invalid["connected"])
        self.assertIn("IFR waypoint lookup unavailable", invalid["ifr_waypoint_lookup_error"])
        self.write_waypoints(["SS502"])
        refreshed = self.feed.history(str(self.path), 0)["frame"]
        self.assertEqual(refreshed["ifr_waypoints"], ["SS502"])
        self.waypoints.unlink()
        self.assertTrue(self.feed.snapshot(str(self.path))["ifr_waypoint_lookup_error"])

    def test_reset_and_partial_lines_and_external_attach(self):
        self.append((json.dumps(self.record("SPLIZ")) + "\n").encode())
        old = self.feed.history(str(self.path))
        self.assertEqual(old["total"], 1)
        self.path.write_bytes(b"")
        reset = self.feed.snapshot(str(self.path))
        self.assertNotEqual(old["stream_id"], reset["stream_id"])
        self.assertEqual(reset["history_total"], 0)
        self.assertEqual(self.feed.history(str(self.path)), {
            "stream_id": reset["stream_id"], "path": str(self.path), "total": 0,
            "index": None, "frame": None})
        replacement = self.root / "replacement"
        replacement.write_text(json.dumps(self.record("SS502")) + "\n")
        os.replace(replacement, self.path)
        fresh = self.feed.history(str(self.path), expected_stream_id=reset["stream_id"])
        self.assertEqual(fresh["error"], "stream_id mismatch")
        self.assertNotEqual(fresh["stream_id"], reset["stream_id"])
        self.assertEqual(self.feed.history(str(self.path))["total"], 1)
        external = self.root / "external"
        external.write_text(json.dumps(self.record("old")) + "\n")
        self.assertEqual(self.feed.history(str(external))["total"], 0)
        with external.open("a") as out:
            out.write(json.dumps(self.record("new")) + "\n")
        self.assertEqual(self.feed.history(str(external))["total"], 1)

    def test_same_size_rewrite_resets_even_when_file_regrows(self):
        self.append((json.dumps(self.record("SPLIZ")) + "\n").encode())
        old = self.feed.snapshot(str(self.path))
        self.path.write_text(json.dumps(self.record("SS502")) + "\n")
        new = self.feed.snapshot(str(self.path))
        self.assertNotEqual(old["stream_id"], new["stream_id"])
        self.assertEqual(new["history_total"], 1)
        self.assertEqual(new["frame_ifr_waypoints"], [["SS502"]])
