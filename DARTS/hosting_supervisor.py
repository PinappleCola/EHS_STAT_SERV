"""Own the visitor gateway and tunnel until the DARTS parent closes stdin."""

import argparse
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path


def stop_process(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway-port", required=True)
    parser.add_argument("--http-port", required=True)
    parser.add_argument("--ws-port", required=True)
    parser.add_argument("--cloudflared", required=True)
    parser.add_argument("--tunnel-config", required=True)
    parser.add_argument("--tunnel-id", required=True)
    parser.add_argument("--access-team", required=True)
    parser.add_argument("--access-audience", required=True)
    args = parser.parse_args()
    gateway = tunnel = None
    parent_closed = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.buffer.read(), parent_closed.set()), daemon=True).start()
    try:
        options = {"stdin": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        gateway = subprocess.Popen([
            sys.executable, str(Path(__file__).with_name("visitor_gateway.py")),
            "--port", args.gateway_port, "--http-port", args.http_port,
            "--ws-port", args.ws_port, "--access-team", args.access_team,
            "--access-audience", args.access_audience, "--managed",
        ], stdout=subprocess.PIPE, **options)
        ready = queue.Queue(maxsize=1)
        threading.Thread(target=lambda: ready.put(gateway.stdout.readline()), daemon=True).start()
        try:
            ready_line = ready.get(timeout=10)
        except queue.Empty:
            ready_line = b""
        if ready_line.rstrip(b"\r\n") != b"DARTS_VISITOR_READY" or gateway.poll() is not None:
            raise RuntimeError("Visitor gateway failed to start; check port 8767 and DARTS dependencies")
        if parent_closed.is_set():
            return
        tunnel = subprocess.Popen([
            args.cloudflared, "tunnel", "--config", args.tunnel_config, "run", args.tunnel_id,
        ], stdout=subprocess.DEVNULL, **options)
        time.sleep(0.5)
        if parent_closed.is_set():
            return
        if gateway.poll() is not None or tunnel.poll() is not None:
            raise RuntimeError("Hosting failed to start; check the tunnel settings and cloudflared")
        print("DARTS_HOSTING_READY", flush=True)
        while not parent_closed.wait(0.5):
            if gateway.poll() is not None or tunnel.poll() is not None:
                raise RuntimeError("A hosting process stopped unexpectedly")
    except (OSError, RuntimeError) as exc:
        print(f"DARTS_HOSTING_ERROR {exc}", flush=True)
        sys.exit(1)
    finally:
        try:
            stop_process(tunnel)
        finally:
            try:
                stop_process(gateway)
            finally:
                if gateway is not None and gateway.stdout is not None:
                    gateway.stdout.close()
                try:
                    os.unlink(args.tunnel_config)
                except FileNotFoundError:
                    pass


if __name__ == "__main__":
    main()
