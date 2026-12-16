import importlib.util
import unittest
from pathlib import Path
from unittest import mock


spec = importlib.util.spec_from_file_location("darts_ultra_status", Path(__file__).resolve().parents[1] / "darts.py")
DARTS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DARTS)


class UltraReceiverStatusTests(unittest.TestCase):
    def test_only_complete_adsb_extended_squitter_frames_update_activity(self):
        state = {"A": {}, "B": {}}
        with mock.patch.object(DARTS, "receiver_status", state), mock.patch.object(DARTS.time, "time", return_value=123.0):
            for frame in (bytearray(), bytearray([0x33] + [0] * 20),
                          bytearray([0x32] + [0] * 7 + [17 << 3] + [0] * 13),
                          bytearray([0x33] + [0] * 7 + [20 << 3] + [0] * 13)):
                DARTS.record_adsb_frame_status("A", frame)
            self.assertEqual(state["A"], {})
            DARTS.record_adsb_frame_status("A", bytearray([0x33] + [0] * 7 + [17 << 3] + [0] * 13))
            DARTS.record_adsb_frame_status("B", bytearray([0x33] + [0] * 7 + [18 << 3] + [0] * 13))
            self.assertEqual(state, {"A": {"last_adsb_frame_time": 123.0}, "B": {"last_adsb_frame_time": 123.0}})


if __name__ == "__main__":
    unittest.main()
