import datetime
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import uuid

try:
    from vdl2_archive import Vdl2DailyArchive
except ImportError:
    from DARTS.vdl2_archive import Vdl2DailyArchive


DEFAULT_DECODER_CONFIG = {
    "executable": "",
    "archive_dir": "auto_archive/VDL2",
    "device": "0",
    "gain": 50,
    "bias": True,
    "correction_ppm": 0,
    "frequencies_mhz": [136.975, 136.925, 136.875],
    "msg_filter": "all,-avlc_s,-acars_nodata",
}


def validate_decoder_config(raw):
    if not isinstance(raw, dict):
        raise ValueError("decoder configuration must be an object")
    unknown = raw.keys() - DEFAULT_DECODER_CONFIG.keys()
    if unknown:
        raise ValueError(f"Unknown decoder setting: {', '.join(sorted(unknown))}")
    config = {**DEFAULT_DECODER_CONFIG, **raw}
    for key in ("executable", "archive_dir", "device", "msg_filter"):
        value = config[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 2048 or "\0" in value:
            raise ValueError(f"{key} must be a nonempty string of at most 2048 characters")
        config[key] = value.strip()
    executable = Path(config["executable"])
    if not executable.is_absolute() or executable.name.lower() not in ("dumpvdl2", "dumpvdl2.exe"):
        raise ValueError("executable must be the full path to dumpvdl2 or dumpvdl2.exe")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", config["device"]):
        raise ValueError("device must be an RTL-SDR index or serial number")
    if not re.fullmatch(r"-?[a-z0-9_]+(?:,-?[a-z0-9_]+)*", config["msg_filter"]):
        raise ValueError("msg_filter must be comma-separated dumpvdl2 filter names")
    if not isinstance(config["bias"], bool):
        raise ValueError("bias must be true or false")
    for key, low, high in (("gain", -10, 60), ("correction_ppm", -1000, 1000)):
        value = config[key]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not low <= value <= high):
            raise ValueError(f"{key} must be a finite number from {low} to {high}")
    frequencies = config["frequencies_mhz"]
    if not isinstance(frequencies, list) or not 1 <= len(frequencies) <= 16:
        raise ValueError("frequencies_mhz must contain 1-16 frequencies")
    for value in frequencies:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 118 <= value <= 137):
            raise ValueError("each frequency must be a number from 118 to 137 MHz")
    if len(set(frequencies)) != len(frequencies):
        raise ValueError("frequencies_mhz must not contain duplicates")
    if max(frequencies) - min(frequencies) >= 2:
        raise ValueError("RTL-SDR frequencies must fit within a span smaller than 2 MHz")
    config["frequencies_mhz"] = list(frequencies)
    return config


class Vdl2Decoder:
    """Own only the decoder launched by this HYPER process."""

    def __init__(self, base_dir):
        self.base_dir = Path(base_dir)
        self.lock = threading.RLock()
        self.process = None
        self.session = None
        self.stopped = False
        self._feed_path = None
        self.archive = None
        self.archive_thread = None
        self.archive_stop = None
        self.archive_status = None

    @property
    def feed_path(self):
        if self.archive is not None:
            return self.archive.status()["json_path"] or self._feed_path
        return self._feed_path

    def status(self):
        with self.lock:
            if self.process is None:
                return {"state": "not_started", "running": False}
            exit_code = self.process.poll()
            error = ""
            diagnostics = ""
            try:
                with open(self.session["diagnostics_path"], "rb") as log:
                    log.seek(0, os.SEEK_END)
                    size = log.tell()
                    log.seek(max(0, size - 4096))
                    diagnostics = log.read().decode("utf-8", errors="replace").strip()
            except OSError as exc:
                error = f"Unable to read decoder diagnostics: {exc}"
            if exit_code is not None and not self.stopped:
                error = f"dumpvdl2 exited with code {exit_code}. Check decoder diagnostics." + (
                    f" {error}" if error else "")
            archive = self.archive.status() if self.archive else self.archive_status
            return {
                **self.session, "json_path": self.feed_path,
                "text_path": archive.get("text_path") if archive else self.session["text_path"],
                "pid": self.process.pid, "exit_code": exit_code,
                "running": exit_code is None,
                "state": "running" if exit_code is None else ("stopped" if self.stopped else "exited"),
                "error": error, "diagnostics": diagnostics,
                "archive": archive,
            }

    def select_external_feed(self):
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError("Stop HYPER's dumpvdl2 before selecting an external JSON feed")
            if self.archive is not None:
                self.stop()
            self._feed_path = None

    def start(self, raw_config, prepare_feed, daily_time="0030"):
        config = validate_decoder_config(raw_config)
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError("HYPER's dumpvdl2 is already running; stop it before starting again")
            if self.process is not None:
                self.stop()
            executable = Path(config["executable"])
            if not executable.is_file():
                raise ValueError(f"dumpvdl2 executable not found: {executable}")
            archive = Path(config["archive_dir"])
            if not archive.is_absolute():
                archive = self.base_dir / archive
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            directory = archive.resolve() / "dumpvdl2_text_logs" / f"{stamp}_{uuid.uuid4().hex[:8]}"
            directory.mkdir(parents=True)
            json_path = directory / "vdl2.json"
            text_path = directory / "vdl2.txt"
            diagnostics_path = directory / "decoder.log"
            # Create an empty feed before launching so the reader can start at offset zero.
            json_path.touch(exist_ok=False)
            text_path.touch(exist_ok=False)
            daily_archive = Vdl2DailyArchive(archive.resolve(), daily_time)
            try:
                daily_archive.register_session(directory)
                daily_archive.register(json_path, "json")
                daily_archive.register(text_path, "text")
                daily_archive.flush()
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RuntimeError):
                daily_archive.connection.close()
                raise
            command = [
                str(executable), "--rtlsdr", config["device"],
                "--bias", str(int(config["bias"])), "--gain", str(config["gain"]),
                "--correction", str(config["correction_ppm"]),
                "--msg-filter", config["msg_filter"], "--utc",
                "--output", "decoded:text:file:path=vdl2.txt",
                "--output", "decoded:json:file:path=-",
                *(str(round(value * 1_000_000)) for value in config["frequencies_mhz"]),
            ]
            self.session = {
                "spool_json_path": str(json_path), "spool_text_path": str(text_path),
                "json_path": daily_archive.status()["json_path"], "text_path": daily_archive.status()["text_path"],
                "diagnostics_path": str(diagnostics_path), "command": command,
            }
            self.stopped = False
            self.process = None
            try:
                prepare_feed(self.session["json_path"])
                with open(json_path, "ab") as json_output, open(diagnostics_path, "xb") as diagnostics:
                    self.process = subprocess.Popen(
                        command, cwd=directory, stdin=subprocess.DEVNULL,
                        stdout=json_output, stderr=diagnostics, shell=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                daily_archive.close()
                if isinstance(exc, OSError):
                    raise OSError(f"Could not launch dumpvdl2; session files are in {directory}: {exc}") from exc
                raise
            self._feed_path = self.session["json_path"]
            self.archive = daily_archive
            self.archive_stop = threading.Event()
            self.archive_thread = threading.Thread(target=self._archive_loop, args=(daily_archive, self.archive_stop), daemon=True)
            self.archive_thread.start()
            return self.status()

    @staticmethod
    def _archive_loop(archive, stop):
        last_error = None
        while not stop.wait(1):
            try:
                archive.flush()
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as exc:
                message = str(exc)
                if message != last_error:
                    print(f"ERROR: VDL2 archive failed; spool retained for retry: {message}", file=sys.__stderr__ or sys.stderr)
                last_error = message
            else:
                if last_error is not None:
                    print("VDL2 archive recovered; spool replay resumed.", file=sys.__stderr__ or sys.stderr)
                last_error = None

    def stop(self):
        with self.lock:
            if self.process is None:
                return self.status()
            if self.process.poll() is None:
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass  # The decoder can exit between poll() and terminate().
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            if self.archive is not None:
                self.archive_stop.set()
                self.archive_thread.join()
                self.archive.flush()
                self.archive_status = self.archive.status()
                if self.archive_status["pending_bytes"]:
                    print(f"WARNING: VDL2 spool retains {self.archive_status['pending_bytes']} bytes of incomplete lines.",
                          file=sys.__stderr__ or sys.stderr)
                self._feed_path = self.archive_status["json_path"]
                self.archive.close()
                self.archive = None
            self.stopped = True
            return self.status()
