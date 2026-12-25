"""Loopback-only, read-only gateway for the Cloudflare-protected visitor site."""

import argparse
import asyncio
import http
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import websockets
import jwt
from websockets.legacy.client import connect
from websockets.legacy.server import serve

try:
    from hosting_manager import validate_access_settings
except ImportError:
    from DARTS.hosting_manager import validate_access_settings


LOG = logging.getLogger("darts.visitor")
BASE_DIR = Path(__file__).resolve().parent
READ_ONLY_PATHS = frozenset({
    "/api/ultra-style", "/api/map-data", "/api/altitude-colours",
    "/api/rx-status", "/api/rx-config", "/api/vdl2-config",
    "/api/vdl2-observer", "/api/vdl2-history", "/api/data-tag-style",
    "/api/night-config", "/api/trails",
})
DISABLED_BUTTONS = (
    "btn-rx-config", "btn-audit", "btn-export-geojson-3d",
    "btn-export-geojson", "btn-clean-snap", "btn-elem-refresh", "btn-db",
    "btn-rx-a", "btn-rx-b", "btn-rx-dual",
)
LOCAL_AIRCRAFT_FIELDS = frozenset({"latest_sys_log", "latest_db_log"})


def _replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Visitor page is incompatible with {old!r}")
    return text.replace(old, new, 1)


def visitor_pages():
    map_html = (BASE_DIR / "live_map.html").read_text(encoding="utf-8")
    grid_html = (BASE_DIR / "live_grid.html").read_text(encoding="utf-8")
    map_html = _replace_once(
        map_html, "const HTTP_API = 'http://localhost:8766';", "const HTTP_API = location.origin;",
    )
    for button_id in DISABLED_BUTTONS:
        map_html = _replace_once(map_html, f'<button id="{button_id}"', f'<button disabled id="{button_id}"')
    map_html = _replace_once(
        map_html, '<button class="btn-action" onclick="openTagConfig()">',
        '<button disabled class="btn-action" onclick="openTagConfig()">',
    )
    map_html = _replace_once(
        map_html, "</head>",
        "<style>button:disabled { opacity: .4 !important; filter: grayscale(1); "
        "cursor: not-allowed !important; } #btn-ifr-toggle { display: none !important; } "
        "#btn-hosting, #hosting-modal { display: none !important; }</style></head>",
    )
    map_html = _replace_once(
        map_html, "const hiddenMapSources = Object.create(null);",
        "const hiddenMapSources = Object.create(null); hiddenMapSources.ifr_waypoints = true;",
    )
    map_html = _replace_once(
        map_html, "let vdl2PollInFlight = false;",
        "let visitorVdl2Cursor = null; let visitorVdl2Stream = null; let vdl2PollInFlight = false;",
    )
    map_html = _replace_once(
        map_html,
        "const response = await fetch(`${HTTP_API}/api/vdl2-feed`, { cache: 'no-store' });",
        "const params = new URLSearchParams(); "
        "if (visitorVdl2Cursor !== null && visitorVdl2Stream) { "
        "params.set('cursor', visitorVdl2Cursor); params.set('stream_id', visitorVdl2Stream); } "
        "const response = await fetch(`${HTTP_API}/api/vdl2-observer?${params}`, { cache: 'no-store' });",
    )
    map_html = _replace_once(
        map_html, "const feed = await response.json();",
        "const feed = await response.json(); "
        "if (!feed.error && Number.isInteger(feed.observer_cursor) && typeof feed.stream_id === 'string') { "
        "visitorVdl2Cursor = feed.observer_cursor; visitorVdl2Stream = feed.stream_id; }",
    )
    ws_url = "new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws`)"
    old_ws = "new WebSocket('ws://localhost:8765')"
    map_html = _replace_once(map_html, old_ws, ws_url)
    grid_html = _replace_once(grid_html, old_ws, ws_url)
    return {"/": map_html.encode("utf-8"), "/map": map_html.encode("utf-8"),
            "/grid": grid_html.encode("utf-8")}


def _response(status, body, content_type="text/plain; charset=utf-8"):
    return status, [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy", "frame-ancestors 'none'"),
        ("X-Frame-Options", "DENY"),
    ], body


def _same_origin(headers):
    origin = headers.get("Origin")
    host = headers.get("Host")
    if not origin or not host:
        return False
    parsed = urlsplit(origin)
    return (parsed.scheme in ("http", "https") and parsed.netloc.lower() == host.lower()
            and parsed.username is None and not parsed.path and not parsed.query and not parsed.fragment)


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def filter_backend_data(path, data):
    if path == "/api/map-data":
        data["sources"]["ifr_waypoints"] = {"type": "FeatureCollection", "features": []}
    elif path == "/api/rx-config":
        data = {"rx_mode": data["rx_mode"]}
    elif path == "/api/rx-status":
        for receiver in data.values():
            for key in ("port", "module_id", "module_name"):
                receiver.pop(key, None)
    elif path == "/api/vdl2-config":
        data.pop("json_path", None)
    elif path in ("/api/vdl2-observer", "/api/vdl2-history"):
        if "path" in data:
            data["path"] = "VDL-M2 feed" if data["path"] else None
        for key in ("error", "airport_lookup_error", "ifr_waypoint_lookup_error"):
            if data.get(key) and data[key] != "stream_id mismatch":
                data[key] = "VDL-M2 data unavailable"
    elif path == "/api/trails":
        for row in data["rows"]:
            if len(row) > 8:
                row[8] = None
    return data


class AccessVerifier:
    def __init__(self, team, audience):
        self.team, self.audience = validate_access_settings(team, audience)
        self.keys = jwt.PyJWKClient(
            f"{self.team}/cdn-cgi/access/certs", cache_jwk_set=True, lifespan=300, timeout=5,
        )
        self.lock = threading.Lock()
        self.retry_after = 0.0

    def verify(self, headers):
        tokens = headers.get_all("Cf-Access-Jwt-Assertion")
        if len(tokens) != 1 or len(tokens[0]) > 8192:
            return None
        token = tokens[0]
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                return None
            with self.lock:
                if time.monotonic() < self.retry_after:
                    return None
                try:
                    # The cache refreshes on expiry, not for each unknown key ID.
                    keys = self.keys.get_signing_keys()
                except (jwt.PyJWTError, OSError):
                    self.retry_after = time.monotonic() + 5
                    raise
            signing_key = next((key for key in keys if key.key_id == header["kid"]), None)
            if signing_key is None:
                return None
            claims = jwt.decode(
                token, signing_key, algorithms=["RS256"], audience=self.audience,
                issuer=self.team, options={"require": ["exp", "iat", "iss", "aud"]},
            )
            if isinstance(claims["exp"], bool) or not isinstance(claims["exp"], (int, float)):
                return None
            return claims
        except (jwt.PyJWTError, OSError, ValueError, TypeError, RecursionError) as exc:
            LOG.warning("Cloudflare Access token validation failed: %s", type(exc).__name__)
            return None


class VisitorGateway:
    def __init__(self, http_port=8766, ws_port=8765, *, access_team, access_audience):
        self.http_port = http_port
        self.ws_port = ws_port
        self.access = AccessVerifier(access_team, access_audience)
        self.pages = visitor_pages()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())

    def _read_backend(self, target, path):
        if path == "/api/map-data":
            target = "/api/visitor-map-data" + target[len(path):]
        url = f"http://127.0.0.1:{self.http_port}{target}"
        try:
            with self.opener.open(url, timeout=10) as response:
                body = response.read()
                content_type = response.headers.get("Content-Type", "application/octet-stream")
            if path in {"/api/map-data", "/api/rx-config", "/api/rx-status", "/api/vdl2-config",
                        "/api/vdl2-observer", "/api/vdl2-history", "/api/trails"}:
                data = json.loads(body)
                data = filter_backend_data(path, data)
                body = json.dumps(data).encode("utf-8")
            return _response(http.HTTPStatus.OK, body, content_type)
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code <= 599:
                try:
                    status = http.HTTPStatus(exc.code)
                except ValueError:
                    pass
                else:
                    body = exc.read()
                    if path in ("/api/vdl2-observer", "/api/vdl2-history"):
                        try:
                            body = json.dumps(filter_backend_data(path, json.loads(body))).encode("utf-8")
                        except (ValueError, KeyError, TypeError):
                            return _response(http.HTTPStatus.BAD_GATEWAY, b"Visitor data unavailable")
                    return _response(status, body, exc.headers.get("Content-Type", "application/json"))
            LOG.warning("Unexpected backend status %s for %s", exc.code, path)
            return _response(http.HTTPStatus.BAD_GATEWAY, b"Visitor data unavailable")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("Visitor backend request failed for %s: %s", path, exc)
            return _response(http.HTTPStatus.BAD_GATEWAY, b"Visitor data unavailable")

    async def process_request(self, target, headers):
        parsed = urlsplit(target)
        path = parsed.path
        if parsed.scheme or parsed.netloc or parsed.fragment:
            return _response(http.HTTPStatus.BAD_REQUEST, b"Invalid request")
        claims = await asyncio.get_running_loop().run_in_executor(None, self.access.verify, headers)
        if claims is None:
            return _response(http.HTTPStatus.FORBIDDEN, b"Cloudflare Access authorization required")
        if path == "/ws" and not parsed.query:
            if not _same_origin(headers):
                return _response(http.HTTPStatus.FORBIDDEN, b"Invalid WebSocket origin")
            return None
        if path in self.pages and not parsed.query:
            return _response(http.HTTPStatus.OK, self.pages[path], "text/html; charset=utf-8")
        if path in READ_ONLY_PATHS or re.fullmatch(r"/sounds/\d{2}(?:\.wav)?", path, re.IGNORECASE):
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self._read_backend, target, path)
        return _response(http.HTTPStatus.NOT_FOUND, b"Not found")

    async def websocket(self, visitor, path=None):
        claims = await asyncio.get_running_loop().run_in_executor(
            None, self.access.verify, visitor.request_headers)
        if claims is None:
            await visitor.close(code=1008, reason="Cloudflare Access authorization required")
            return

        async def send_snapshots(upstream):
            async for message in upstream:
                try:
                    payload = json.loads(message)
                except (ValueError, TypeError):
                    LOG.warning("Invalid WebSocket data received from DARTS")
                    continue
                if isinstance(payload, dict) and isinstance(payload.get("airframes"), list):
                    aircraft = []
                    for plane in payload["airframes"]:
                        if not isinstance(plane, dict):
                            continue
                        item = {key: value for key, value in plane.items()
                                if key not in LOCAL_AIRCRAFT_FIELDS and not key.startswith("_")}
                        latency = plane.get("_latency")
                        if isinstance(latency, dict) and "state_age" in latency:
                            item["_latency"] = {"state_age": latency["state_age"]}
                        aircraft.append(item)
                    public = {"airframes": aircraft}
                    if isinstance(payload.get("map_data_revision"), int):
                        public["map_data_revision"] = payload["map_data_revision"]
                    meta = payload.get("meta")
                    if isinstance(meta, dict) and isinstance(meta.get("ledger_count"), int):
                        public["meta"] = {"ledger_count": meta["ledger_count"]}
                    events = payload.get("sound_events")
                    if isinstance(events, list):
                        public["sound_events"] = [
                            {key: event[key] for key in ("event_id", "sound_id", "url") if key in event}
                            for event in events if isinstance(event, dict)
                        ]
                    await visitor.send(json.dumps(public))

        async def discard_visitor_messages():
            async for _message in visitor:
                pass

        async def expire_visitor():
            await asyncio.sleep(max(0, claims["exp"] - time.time()))
            await visitor.close(code=1008, reason="Cloudflare Access session expired; reload the page")

        try:
            async with connect(
                f"ws://127.0.0.1:{self.ws_port}", max_size=16 * 1024 * 1024
            ) as upstream:
                tasks = [asyncio.create_task(send_snapshots(upstream)),
                         asyncio.create_task(discard_visitor_messages()),
                         asyncio.create_task(expire_visitor())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                results = await asyncio.gather(*done, *pending, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception) and not isinstance(result, websockets.exceptions.ConnectionClosed):
                        LOG.warning("Visitor stream ended: %s", result)
        except (OSError, websockets.exceptions.WebSocketException) as exc:
            LOG.warning("Visitor stream unavailable: %s", exc)
            await visitor.close(code=1011, reason="DARTS stream unavailable")


def port_number(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Port must be between 1 and 65535")
    return port


async def run(args):
    gateway = VisitorGateway(args.http_port, args.ws_port, access_team=args.access_team,
                             access_audience=args.access_audience)
    async with serve(
        gateway.websocket, "127.0.0.1", args.port,
        process_request=gateway.process_request, max_size=8192,
    ):
        LOG.info("Visitor gateway listening at http://127.0.0.1:%s", args.port)
        if args.managed:
            print("DARTS_VISITOR_READY", flush=True)
        await asyncio.Future()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=port_number, default=8767)
    parser.add_argument("--http-port", type=port_number, default=8766)
    parser.add_argument("--ws-port", type=port_number, default=8765)
    parser.add_argument("--access-team", required=True, help="Cloudflare Access team URL")
    parser.add_argument("--access-audience", required=True, help="Cloudflare Access application audience")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        LOG.info("Visitor gateway stopped")


if __name__ == "__main__":
    main()
