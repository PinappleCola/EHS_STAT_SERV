import http.client
import http.server
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from DARTS.hosting_manager import HostingManager


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("darts_hosting_test", ROOT / "darts.py")
DARTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DARTS)


class FakeProcess:
    def __init__(self, ready=b"DARTS_HOSTING_READY\r\n"):
        self.stdout = io.BytesIO(ready) if ready is not None else None
        self.returncode = None
        self.done = threading.Event()
        process = self

        class Input(io.BytesIO):
            def close(self):
                super().close()
                if process.returncode is None:
                    process.exit(0)

        self.stdin = Input()

    def exit(self, code):
        self.returncode = code
        self.done.set()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.exit(0)

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode

    def kill(self):
        self.exit(-1)


class HostingManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.credentials = self.root / "tunnel.json"
        self.credentials.write_text("{}")
        self.manager = HostingManager(self.root, 8766, 8765)
        self.addCleanup(self.manager.stop)
        self.config = {
            "hostname": "live.example.com",
            "tunnel_id": "12345678-1234-4234-8234-123456789abc",
            "credentials_file": str(self.credentials),
            "cloudflared": "cloudflared",
            "access_team": "https://example.cloudflareaccess.com",
            "access_audience": "a" * 64,
        }

    def test_default_off_save_validation_and_no_autostart(self):
        self.assertFalse(self.manager.status()["gateway_running"])
        self.manager.save(self.config)
        self.assertEqual(self.manager.config(), self.config)
        restarted = HostingManager(self.root, 8766, 8765)
        self.assertFalse(restarted.status()["tunnel_process_running"])
        with self.assertRaises(ValueError):
            self.manager.save({**self.config, "hostname": "https://example.com/path"})
        with self.assertRaises(ValueError):
            self.manager.save({**self.config, "access_team": "https://attacker.example"})
        with self.assertRaises(ValueError):
            self.manager.save({**self.config, "access_audience": ""})
        self.assertEqual(self.manager.config(), self.config)

    def test_start_uses_fixed_read_only_ingress_and_stop_cleans_up(self):
        self.manager.save(self.config)
        supervisor = FakeProcess()
        with mock.patch("DARTS.hosting_manager.subprocess.Popen", return_value=supervisor) as popen:
            status = self.manager.start()
            self.assertTrue(status["gateway_running"])
            self.assertTrue(status["tunnel_process_running"])
            config_path = Path(self.manager.runtime_config)
            tunnel_config = json.loads(config_path.read_text())
            self.assertEqual(tunnel_config["ingress"], [
                {"hostname": "live.example.com", "service": "http://127.0.0.1:8767"},
                {"service": "http_status:404"},
            ])
            self.assertIn("--tunnel-config", popen.call_args_list[0].args[0])
            with self.assertRaises(RuntimeError):
                self.manager.save(self.config)
            self.manager.stop()
            self.assertIsNotNone(supervisor.returncode)
            self.assertFalse(config_path.exists())

    def test_gateway_failure_never_starts_tunnel(self):
        self.manager.save(self.config)
        process = FakeProcess(b"DARTS_HOSTING_ERROR Visitor gateway failed to start\n")
        with mock.patch("DARTS.hosting_manager.subprocess.Popen", return_value=process) as popen:
            with self.assertRaisesRegex(RuntimeError, "gateway failed"):
                self.manager.start()
            self.assertEqual(popen.call_count, 1)
            self.assertIsNone(self.manager.runtime_config)

    def test_tunnel_exit_stops_gateway(self):
        self.manager.save(self.config)
        supervisor = FakeProcess()
        with mock.patch("DARTS.hosting_manager.subprocess.Popen", return_value=supervisor):
            self.manager.start()
            supervisor.exit(1)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not self.manager.status()["error"]:
                time.sleep(0.05)
            status = self.manager.status()
            self.assertFalse(status["gateway_running"])
            self.assertIn("stopped unexpectedly", status["error"])

    @unittest.skipIf(os.name == "nt", "fake executable uses a Unix script")
    def test_real_gateway_and_supervisor_start_and_stop(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            gateway_port = sock.getsockname()[1]
        self.manager.base_dir = ROOT
        self.manager.gateway_port = gateway_port
        self.manager.config_path = self.root / "hosting.local.json"
        executable = self.root / "cloudflared"
        executable.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
        executable.chmod(0o700)
        self.config["cloudflared"] = str(executable)
        self.manager.save(self.config)
        self.manager.start()
        self.assertTrue(self.manager.status()["gateway_running"])
        conn = http.client.HTTPConnection("127.0.0.1", gateway_port, timeout=5)
        try:
            conn.request("GET", "/map")
            response = conn.getresponse()
            self.assertEqual(response.status, 403)
            self.assertIn(b"Cloudflare Access authorization required", response.read())
        finally:
            conn.close()
        self.manager.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", gateway_port), timeout=1)

    @unittest.skipIf(os.name == "nt", "fake executable uses a Unix script")
    def test_parent_exit_stops_gateway_and_tunnel(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            gateway_port = sock.getsockname()[1]
        pid_file = self.root / "tunnel.pid"
        executable = self.root / "cloudflared"
        executable.write_text(
            "#!/usr/bin/env python3\nimport os, time\n"
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
            "time.sleep(60)\n"
        )
        executable.chmod(0o700)
        config = {**self.config, "cloudflared": str(executable)}
        (self.root / "hosting.local.json").write_text(json.dumps(config))
        script = (
            "import sys,time; from pathlib import Path; from DARTS.hosting_manager import HostingManager; "
            "m=HostingManager(sys.argv[1],8766,8765,int(sys.argv[3])); "
            "m.config_path=Path(sys.argv[2]); m.start(); print('READY',flush=True); time.sleep(60)"
        )
        parent = subprocess.Popen(
            [sys.executable, "-u", "-c", script, str(ROOT),
             str(self.root / "hosting.local.json"), str(gateway_port)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(parent.stdout.readline(), b"READY\n")
            tunnel_pid = int(pid_file.read_text())
            parent.terminate()
            parent.wait(timeout=5)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(tunnel_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail("Tunnel survived after its DARTS parent exited")
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", gateway_port), timeout=1)
        finally:
            if parent.poll() is None:
                parent.terminate()
                parent.wait(timeout=5)
            parent.stdout.close()
            parent.stderr.close()

    @unittest.skipIf(os.name == "nt", "fake executable uses a Unix script")
    def test_tunnel_process_exit_shuts_down_real_gateway(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            gateway_port = sock.getsockname()[1]
        executable = self.root / "cloudflared"
        executable.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(1.2)\n")
        executable.chmod(0o700)
        self.manager.base_dir = ROOT
        self.manager.config_path = self.root / "hosting.local.json"
        self.manager.gateway_port = gateway_port
        self.manager.save({**self.config, "cloudflared": str(executable)})
        self.manager.start()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not self.manager.status()["error"]:
            time.sleep(0.05)
        self.assertIn("stopped unexpectedly", self.manager.status()["error"])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", gateway_port), timeout=1)


class HostingAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.manager = HostingManager(self.temp.name, 8766, 8765)
        self.patch = mock.patch.object(DARTS, "HOSTING_MANAGER", self.manager)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DARTS.DARTSAPIHandler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method="GET", origin=None, site=None, host=None, data=None, marker=True):
        port = self.server.server_port
        headers = {"Host": host or f"localhost:{port}"}
        if marker:
            headers["X-DARTS-Hosting"] = "1"
        if origin is not None:
            headers["Origin"] = origin
        if site is not None:
            headers["Sec-Fetch-Site"] = site
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, "/api/hosting", json.dumps(data) if data is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_only_local_same_origin_map_can_manage_hosting(self):
        origin = f"http://localhost:{self.server.server_port}"
        self.assertEqual(self.request(site="same-origin")[0], 200)
        self.assertEqual(self.request(origin="https://attacker.example", site="cross-site")[0], 403)
        self.assertEqual(self.request(origin="null")[0], 403)
        self.assertEqual(self.request(site="same-origin", host="attacker.example")[0], 403)
        self.assertEqual(self.request(site="same-origin", marker=False)[0], 403)
        self.assertEqual(self.request("POST", data={"action": "stop"})[0], 403)
        self.assertEqual(self.request("POST", origin=origin, data={"action": "stop"})[0], 200)
        self.assertEqual(self.request("POST", origin=origin, data={"action": "start"})[0], 400)


if __name__ == "__main__":
    unittest.main()
