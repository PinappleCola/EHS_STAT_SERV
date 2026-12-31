import copy
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DECODER = load_module("decoder_under_test", "vdl2_decoder.py")
FEED = load_module("decoder_feed_under_test", "vdl2_feed.py")


class DecoderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.executable = self.root / ("dumpvdl2.exe" if os.name == "nt" else "dumpvdl2")
        self.executable.touch()
        self.config = {
            **DECODER.DEFAULT_DECODER_CONFIG,
            "executable": str(self.executable),
            "archive_dir": "logs with spaces,commas",
        }
        self.manager = DECODER.Vdl2Decoder(self.root)

    def tearDown(self):
        self.manager.stop()
        self.temp.cleanup()

    def test_command_preserves_working_settings_and_creates_paired_archives(self):
        process = mock.Mock(pid=123)
        process.poll.return_value = None
        prepared = []

        def launch(command, **kwargs):
            self.assertEqual(len(prepared), 1)
            self.assertIn("VDL2_JSON_", Path(prepared[0]).name)
            self.assertTrue(Path(prepared[0]).exists())
            self.assertEqual(Path(prepared[0]).stat().st_size, 0)
            self.assertFalse(kwargs["shell"])
            return process

        with mock.patch.object(DECODER.subprocess, "Popen", side_effect=launch) as popen:
            status = self.manager.start(self.config, prepared.append)
        command = popen.call_args.args[0]
        self.assertEqual(command[1:], [
            "--rtlsdr", "0", "--bias", "1", "--gain", "50",
            "--correction", "0", "--msg-filter", "all,-avlc_s,-acars_nodata",
            "--utc", "--output", "decoded:text:file:path=vdl2.txt",
            "--output", "decoded:json:file:path=-",
            "136975000", "136925000", "136875000",
        ])
        for key in ("json_path", "diagnostics_path"):
            self.assertTrue(Path(status[key]).exists())
        session = Path(status["spool_text_path"]).parent
        self.assertEqual(session.parent, (self.root / self.config["archive_dir"] / "dumpvdl2_text_logs").resolve())
        self.assertEqual(Path(status["spool_json_path"]).parent, session)
        self.assertEqual(Path(status["diagnostics_path"]).parent, session)
        self.assertTrue(status["running"])
        self.assertEqual(self.manager.feed_path, status["json_path"])
        with self.assertRaises(RuntimeError):
            self.manager.start(self.config, prepared.append)
        with self.assertRaises(RuntimeError):
            self.manager.select_external_feed()
        process.poll.return_value = 0

    def test_validation_rejects_bad_settings_before_launching(self):
        cases = [
            ("executable", "dumpvdl2.exe"), ("executable", str(self.root / "cmd.exe")),
            ("device", "-1"), ("bias", "true"), ("gain", True), ("gain", float("nan")),
            ("correction_ppm", 1001), ("frequencies_mhz", []),
            ("frequencies_mhz", [136.975, 136.975]),
            ("frequencies_mhz", [True]), ("frequencies_mhz", [float("inf")]),
            ("frequencies_mhz", [118, 137]), ("msg_filter", "all --output"),
            ("archive_dir", ""), ("extra_args", "--something"),
        ]
        with mock.patch.object(DECODER.subprocess, "Popen") as popen:
            for key, value in cases:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.manager.start({**self.config, key: value}, lambda path: None)
            popen.assert_not_called()

    def test_exit_diagnostics_and_stop_escalation(self):
        process = mock.Mock(pid=123)
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("dumpvdl2", 5), 0]
        with mock.patch.object(DECODER.subprocess, "Popen", return_value=process):
            status = self.manager.start(self.config, lambda path: None)
        Path(status["diagnostics_path"]).write_text("Receiver unavailable")
        process.poll.return_value = 1
        exited = self.manager.status()
        self.assertEqual(exited["state"], "exited")
        self.assertIn("code 1", exited["error"])
        self.assertIn("Receiver unavailable", exited["diagnostics"])
        process.poll.return_value = None
        self.manager.stop()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        process.poll.return_value = 0
        self.assertEqual(self.manager.status()["state"], "stopped")
        self.manager.select_external_feed()
        self.assertIsNone(self.manager.feed_path)

    def test_launch_failure_is_explicit_and_does_not_select_feed(self):
        with mock.patch.object(DECODER.subprocess, "Popen", side_effect=OSError("bad architecture")):
            with self.assertRaisesRegex(OSError, "bad architecture"):
                self.manager.start(self.config, lambda path: None)
        self.assertIsNone(self.manager.feed_path)
        self.assertFalse(self.manager.status()["running"])

    def test_real_process_feed_initial_message_and_restart_archives(self):
        self.executable.write_text(
            "import json,time,sys,datetime\n"
            "args = sys.argv[1:]\n"
            "outputs = [args[i+1] for i,x in enumerate(args) if x == '--output']\n"
            "json_output = next(x for x in outputs if x.startswith('decoded:json:'))\n"
            "text_output = next(x for x in outputs if x.startswith('decoded:text:'))\n"
            "if text_output.endswith('path=-'):\n"
            " print('Human-readable message',flush=True)\n"
            "else:\n"
            " with open('vdl2_20261217.txt','a') as f: f.write(datetime.datetime.now(datetime.timezone.utc).strftime('[%Y-%m-%d %H:%M:%S GMT] [136.975]\\n') + 'Human-readable message\\n')\n"
            "print('Receiver ready',file=sys.stderr,flush=True)\n"
            "record = json.dumps({'vdl2':{'t':{'sec':int(time.time()),'usec':0},'avlc':{}}})+'\\n'\n"
            "if json_output.endswith('path=-'):\n"
            " print(record, end='', flush=True)\n"
            "else:\n"
            " with open('vdl2_20261217.json','a') as f: f.write(record)\n"
            "time.sleep(30)\n"
        )
        airport = self.root / "airports.JSON"
        airport.write_text("{}")
        feed = FEED.Vdl2JsonFeed(airport)
        real_popen = subprocess.Popen
        def launch_fixture(command, **kwargs):
            return real_popen([sys.executable, str(self.executable), *command[1:]], **kwargs)
        with mock.patch.object(DECODER.subprocess, "Popen", side_effect=launch_fixture):
            first = self.manager.start(self.config, lambda path: feed.snapshot(path, read_existing=True))
            deadline = time.monotonic() + 5
            frames = []
            while time.monotonic() < deadline and not frames:
                frames = feed.snapshot(self.manager.feed_path, read_existing=True)["frames"]
                if not frames:
                    time.sleep(0.01)
            self.assertEqual(len(frames), 1, "initial message must not be skipped")
            self.assertTrue(self.manager.status()["running"])
            stopped = self.manager.stop()
            self.assertIn("Human-readable message", Path(stopped["text_path"]).read_text())
            self.assertIn("Receiver ready", Path(first["diagnostics_path"]).read_text())
            text_archives = list((self.root / self.config["archive_dir"]).glob("VDL2_RAW_*.txt"))
            json_archives = list((self.root / self.config["archive_dir"]).glob("VDL2_JSON_*.txt"))
            self.assertEqual(len(text_archives), 1)
            self.assertEqual(len(json_archives), 1)
            text_spool = Path(first["spool_text_path"]).parent / "vdl2_20261217.txt"
            self.assertEqual(text_archives[0].read_text(), text_spool.read_text())
            self.assertEqual(json_archives[0].read_text(), Path(first["spool_json_path"]).read_text())
            second = self.manager.start(self.config, lambda path: feed.snapshot(path, read_existing=True))
            self.assertEqual(stopped["json_path"], second["json_path"])
            self.assertTrue(Path(first["spool_json_path"]).exists())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                snapshot = feed.snapshot(self.manager.feed_path, read_existing=True)
                if snapshot["history_total"] == 2:
                    break
                time.sleep(0.01)
            self.assertEqual(snapshot["history_total"], 2, "daily history must include both decoder sessions")
            for index in (0, 1):
                entry = feed.history(self.manager.feed_path, index, snapshot["stream_id"], read_existing=True)
                self.assertEqual(entry["total"], 2)
                self.assertIsNotNone(entry["frame"])


class DecoderAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.darts = load_module("darts_decoder_api_under_test", "darts.py")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.manager = DECODER.Vdl2Decoder(self.root)
        self.runtime = {}
        self.patchers = [
            mock.patch.object(self.darts, "VDL2_DECODER", self.manager),
            mock.patch.object(self.darts, "RUNTIME_CONFIG", self.runtime),
            mock.patch.object(self.darts, "CONFIG_PATH", str(self.root / "runtime_config.json")),
        ]
        for patcher in self.patchers:
            patcher.start()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.darts.DARTSAPIHandler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.config = {**DECODER.DEFAULT_DECODER_CONFIG, "executable": str(self.root / "dumpvdl2")}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.manager.stop()
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.temp.cleanup()

    def request(self, data=None, origin=None, path="/api/vdl2-decoder", method=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        try:
            connection.request(method or ("POST" if data is not None else "GET"), path,
                               json.dumps(data) if data is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_history_endpoint_validation_and_stream_guard(self):
        path = self.root / "feed.json"
        path.touch()
        feed = FEED.Vdl2JsonFeed(self.root / "missing-airports", self.root / "missing-waypoints")
        self.runtime["vdl2_json_path"] = str(path)
        with mock.patch.object(self.darts, "VDL2_FEED", feed):
            status, empty = self.request(path="/api/vdl2-history")
            self.assertEqual(status, 200)
            self.assertIsNone(empty["index"])
            with path.open("a") as out:
                out.write('{"vdl2":{"avlc":{}}}\n')
            status, latest = self.request(path="/api/vdl2-history?index=999&stream_id=" + empty["stream_id"])
            self.assertEqual(status, 200)
            self.assertEqual((latest["total"], latest["index"]), (1, 0))
            self.assertEqual(latest["frame"]["record"], {"vdl2": {"avlc": {}}})
            self.assertEqual(self.request(path="/api/vdl2-history?index=" + "9" * 5000)[1]["index"], 0)
            self.assertEqual(self.request(path="/api/vdl2-feed")[1]["history_total"], 1)
            self.assertEqual(self.request(path="/api/vdl2-history?stream_id=other")[0], 409)
            for query in ("index=", "index=1.2", "index=1&index=2", "stream_id="):
                self.assertEqual(self.request(path="/api/vdl2-history?" + query)[0], 400)
            path.unlink()
            self.assertEqual(self.request(path="/api/vdl2-history")[0], 503)

    def test_observer_endpoint_preserves_local_cursor_and_validates_parameters(self):
        path = self.root / "feed.json"
        path.touch()
        feed = FEED.Vdl2JsonFeed(self.root / "missing-airports", self.root / "missing-waypoints")
        self.runtime["vdl2_json_path"] = str(path)
        with mock.patch.object(self.darts, "VDL2_FEED", feed):
            status, initial = self.request(path="/api/vdl2-observer")
            self.assertEqual(status, 200)
            with path.open("a") as out:
                out.write('{"vdl2":{"avlc":{}}}\n')
            query = "?cursor=0&stream_id=" + initial["stream_id"]
            status, observer = self.request(path="/api/vdl2-observer" + query)
            self.assertEqual(status, 200)
            self.assertEqual(len(observer["new_frames"]), 1)
            self.assertEqual(len(self.request(path="/api/vdl2-feed")[1]["new_frames"]), 1)
            self.assertEqual(len(self.request(path="/api/vdl2-observer" + query)[1]["new_frames"]), 1)
            for query in ("cursor=0", "stream_id=" + initial["stream_id"],
                          "cursor=-1&stream_id=" + initial["stream_id"],
                          "cursor=0&stream_id=invalid", "cursor=1&cursor=2&stream_id=" + initial["stream_id"]):
                self.assertEqual(self.request(path="/api/vdl2-observer?" + query)[0], 400)

    def test_settings_persist_and_invalid_input_does_not_replace_them(self):
        code, result = self.request({"action": "save", "config": self.config}, origin="http://localhost:8766")
        self.assertEqual(code, 200, result)
        original = copy.deepcopy(self.runtime)
        self.assertEqual(json.loads((self.root / "runtime_config.json").read_text()), original)
        self.assertEqual(self.request({"action": "save", "config": {"gain": 500}})[0], 400)
        self.assertEqual(self.runtime, original)
        code, result = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(result["config"], self.config)
        self.assertEqual(result["status"]["state"], "not_started")

    def test_old_default_archive_path_updates_without_overriding_custom_paths(self):
        config_path = self.root / "runtime_config.json"
        for original, expected in (("data/vdl2", "auto_archive/VDL2"),
                                   ("data\\vdl2", "auto_archive/VDL2"),
                                   (str(Path(self.darts.BASE_DIR) / "data" / "vdl2"), "auto_archive/VDL2"),
                                   ("my-custom-logs", "my-custom-logs")):
            config_path.write_text(json.dumps({"vdl2_decoder": {"archive_dir": original}}))
            self.assertEqual(self.darts.load_runtime_config()["vdl2_decoder"]["archive_dir"], expected)
            self.assertEqual(json.loads(config_path.read_text())["vdl2_decoder"]["archive_dir"], original)

    def test_remote_browser_origin_is_rejected(self):
        for origin in ("https://untrusted.example", "null", "http://[invalid"):
            for method in ("GET", "POST", "OPTIONS"):
                code, result = self.request({"action": "stop"} if method == "POST" else None,
                                           origin=origin, method=method)
                self.assertEqual(code, 403, result)

    def test_save_failure_does_not_change_runtime_settings(self):
        with mock.patch.object(self.darts.os, "replace", side_effect=OSError("disk full")):
            code, result = self.request({"action": "save", "config": self.config})
        self.assertEqual(code, 500, result)
        self.assertEqual(self.runtime, {})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_start_connects_feed_and_external_selection_requires_stop(self):
        process = mock.Mock(pid=456)
        process.poll.return_value = None
        Path(self.config["executable"]).touch()
        with mock.patch.object(DECODER.subprocess, "Popen", return_value=process), \
                mock.patch.object(self.darts.VDL2_FEED, "snapshot") as snapshot:
            code, result = self.request({"action": "start", "config": self.config})
        self.assertEqual(code, 200, result)
        snapshot.assert_called_once_with(result["status"]["json_path"], read_existing=True)
        self.assertEqual(self.darts.get_vdl2_feed_path(), result["status"]["json_path"])
        self.assertEqual(self.request({"json_path": "external.json"}, path="/api/vdl2-config")[0], 409)
        self.assertEqual(self.request({"action": "start", "config": self.config})[0], 409)
        self.assertEqual(self.request({"action": "stop"})[0], 200)
        process.poll.return_value = 0
        self.assertEqual(self.request({"json_path": "external.json"}, path="/api/vdl2-config")[0], 200)
        self.assertEqual(self.darts.get_vdl2_feed_path(), "external.json")


if __name__ == "__main__":
    unittest.main()
