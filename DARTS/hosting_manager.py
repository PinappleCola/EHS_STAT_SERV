"""Local, opt-in lifecycle management for the visitor gateway and tunnel."""

import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path


DEFAULT_CONFIG = {
    "hostname": "",
    "tunnel_id": "",
    "credentials_file": "",
    "cloudflared": "cloudflared",
    "access_team": "",
    "access_audience": "",
}


def validate_access_settings(team, audience):
    if not isinstance(team, str) or not isinstance(audience, str):
        raise ValueError("Cloudflare Access settings must be text")
    team = team.strip().lower()
    audience = audience.strip().lower()
    if not re.fullmatch(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com", team):
        raise ValueError("Enter the Cloudflare Access team domain as https://NAME.cloudflareaccess.com")
    if not re.fullmatch(r"[a-f0-9]{64}", audience):
        raise ValueError("Enter the 64-character Cloudflare Access application audience tag")
    return team, audience


def validate_config(data):
    if not isinstance(data, dict) or set(data) != set(DEFAULT_CONFIG):
        raise ValueError("Provide all hosting and Cloudflare Access settings")
    if not all(isinstance(value, str) and len(value) <= 1024 for value in data.values()):
        raise ValueError("Hosting settings must be text of at most 1024 characters")
    result = {key: value.strip() for key, value in data.items()}
    hostname = result["hostname"].lower()
    if (len(hostname) > 253 or "." not in hostname or
            not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in hostname.split("."))):
        raise ValueError("Enter a valid public hostname, without https:// or a path")
    result["hostname"] = hostname
    try:
        result["tunnel_id"] = str(uuid.UUID(result["tunnel_id"]))
    except ValueError as exc:
        raise ValueError("Enter the Cloudflare tunnel ID (UUID)") from exc
    if not result["credentials_file"] or not result["cloudflared"]:
        raise ValueError("Enter the credential file and cloudflared executable")
    result["access_team"], result["access_audience"] = validate_access_settings(
        result["access_team"], result["access_audience"])
    return result


class HostingManager:
    def __init__(self, base_dir, http_port, ws_port, gateway_port=8767):
        self.base_dir = Path(base_dir)
        self.config_path = self.base_dir / "hosting.local.json"
        self.http_port = http_port
        self.ws_port = ws_port
        self.gateway_port = gateway_port
        self.lock = threading.RLock()
        self.supervisor = None
        self.runtime_config = None
        self.error = None

    def config(self):
        try:
            with self.config_path.open(encoding="utf-8") as handle:
                stored = json.load(handle)
            if not isinstance(stored, dict):
                raise ValueError("Hosting settings must be an object")
            merged = {**DEFAULT_CONFIG, **stored}
            if not merged["access_team"] and not merged["access_audience"]:
                return merged
            return validate_config(merged)
        except FileNotFoundError:
            return dict(DEFAULT_CONFIG)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid saved hosting settings: {exc}") from exc

    def save(self, data):
        config = validate_config(data)
        with self.lock:
            if self.supervisor:
                raise RuntimeError("Stop hosting before changing settings")
            fd, name = tempfile.mkstemp(prefix=".hosting-", suffix=".tmp", dir=self.base_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(config, handle, indent=2)
                    handle.write("\n")
                os.replace(name, self.config_path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            self.error = None
            return config

    def status(self):
        with self.lock:
            running = self.supervisor is not None and self.supervisor.poll() is None
            return {
                "gateway_running": running,
                "tunnel_process_running": running,
                "error": self.error,
                "config": self.config(),
            }

    def _stop_locked(self):
        if self.supervisor is not None:
            if self.supervisor.stdin is not None:
                self.supervisor.stdin.close()
            try:
                self.supervisor.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.supervisor.kill()
                self.supervisor.wait(timeout=5)
                raise RuntimeError("Hosting supervisor did not stop; check for remaining processes")
            if self.supervisor.stdout is not None:
                self.supervisor.stdout.close()
        self.supervisor = None
        if self.runtime_config:
            try:
                os.unlink(self.runtime_config)
            except FileNotFoundError:
                pass
            self.runtime_config = None

    def stop(self):
        with self.lock:
            self._stop_locked()
            self.error = None
            return self.status()

    def _watch(self, supervisor):
        supervisor.wait()
        with self.lock:
            if self.supervisor is supervisor:
                self._stop_locked()
                self.error = "A hosting process stopped unexpectedly; hosting was stopped."

    def start(self):
        with self.lock:
            if self.supervisor:
                raise RuntimeError("Hosting is already running")
            if sys.version_info < (3, 9, 2):
                raise RuntimeError("Web hosting requires Python 3.9.2 or later")
            config = validate_config(self.config())
            if not Path(config["credentials_file"]).is_file():
                raise ValueError("Cloudflare credential file was not found on this PC")
            fd, self.runtime_config = tempfile.mkstemp(prefix="darts-tunnel-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    # JSON is a YAML subset; use a fixed ingress to avoid exposing control ports.
                    json.dump({
                        "tunnel": config["tunnel_id"],
                        "credentials-file": config["credentials_file"],
                        "ingress": [
                            {"hostname": config["hostname"],
                             "service": f"http://127.0.0.1:{self.gateway_port}"},
                            {"service": "http_status:404"},
                        ],
                    }, handle)
                options = {"stdin": subprocess.PIPE, "stderr": subprocess.DEVNULL}
                if os.name == "nt":
                    options["creationflags"] = subprocess.CREATE_NO_WINDOW
                self.supervisor = subprocess.Popen([
                    sys.executable, str(self.base_dir / "hosting_supervisor.py"),
                    "--gateway-port", str(self.gateway_port), "--http-port", str(self.http_port),
                    "--ws-port", str(self.ws_port), f"--cloudflared={config['cloudflared']}",
                    "--tunnel-config", self.runtime_config, "--tunnel-id", config["tunnel_id"],
                    "--access-team", config["access_team"],
                    "--access-audience", config["access_audience"],
                ], stdout=subprocess.PIPE, **options)
                ready = queue.Queue(maxsize=1)
                supervisor = self.supervisor
                threading.Thread(target=lambda: ready.put(supervisor.stdout.readline()),
                                 daemon=True).start()
                try:
                    ready_line = ready.get(timeout=15).rstrip(b"\r\n")
                except queue.Empty:
                    ready_line = b""
                if ready_line != b"DARTS_HOSTING_READY" or supervisor.poll() is not None:
                    prefix = b"DARTS_HOSTING_ERROR "
                    message = ready_line[len(prefix):].decode("utf-8", errors="replace") if ready_line.startswith(prefix) else "Hosting failed to start; check port 8767 and tunnel settings"
                    raise RuntimeError(message)
                self.error = None
                threading.Thread(target=self._watch, args=(supervisor,), daemon=True).start()
                return self.status()
            except (OSError, RuntimeError):
                self._stop_locked()
                raise
