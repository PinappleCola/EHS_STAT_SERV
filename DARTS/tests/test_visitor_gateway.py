import asyncio
import http.client
import http.server
import importlib.util
import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import jwt
import websockets
from cryptography.hazmat.primitives.asymmetric import rsa
from websockets.legacy.client import connect
from websockets.legacy.server import serve


path = Path(__file__).resolve().parents[1] / "visitor_gateway.py"
spec = importlib.util.spec_from_file_location("visitor_gateway", path)
gateway_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway_module)

TEAM = "https://example.cloudflareaccess.com"
AUDIENCE = "a" * 64


class BackendHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if self.path == "/api/vdl2-history?stream_id=other":
            body = b'{"error":"stream_id mismatch","path":"C:/private/feed.json"}'
            self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        payloads = {
            "/api/visitor-map-data": {"revision": 1, "sources": {
                "ifr_waypoints": {"type": "FeatureCollection", "features": [{"id": "secret-ifr"}]},
                "vfr_waypoints": {"type": "FeatureCollection", "features": [{"id": "vfr"}]},
            }},
            "/api/rx-config": {"rx_mode": "DUAL", "receiver_a": {"port": "COM5"}},
            "/api/rx-status": {"A": {"connected": True, "port": "COM5", "module_id": "id", "module_name": "secret"}},
            "/api/vdl2-config": {"json_path": "private", "position_label_scale": 1},
            "/api/vdl2-observer": {"path": "C:/private/feed.json", "error": "failed: C:/private/feed.json",
                                   "airport_lookup_error": "C:/private/airports.json",
                                   "frames": [{"vdl2": {"message": "keep"}}]},
            "/api/vdl2-history": {"path": "C:/private/feed.json", "frame": {"vdl2": {"message": "keep"}}},
            "/api/trails": {"rows": [[1, 2, 3, 4, 5, 6, 7, "A", "PRIVATE-RX", None]]},
        }
        body = json.dumps(payloads.get(path, {"ok": True})).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class VisitorGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []
        self.upstream_closed = asyncio.Event()
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_data = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.private_key.public_key()))
        key_data.update({"kid": "test-key", "alg": "RS256"})
        self.public_key = jwt.PyJWK.from_dict(key_data)
        self.token = self.make_token()

        async def upstream(socket, _path=None):
            try:
                await socket.send(json.dumps({"type": "ui_command", "command": "export_3d"}))
                await socket.send(json.dumps({
                    "airframes": [{"icao": "ABC123", "vhf1_freq_mhz": 123.45,
                                   "intent_next_wp": "EXAMPLE", "latest_sys_log": {"text": "private"},
                                   "latest_db_log": {"text": "private"}, "_private": "private",
                                   "_latency": {"state_age": 2, "last_update": 123}}],
                    "map_data_revision": 9,
                    "meta": {"ledger_count": 4, "waypoint_scoring_metrics": {"secret": 1}},
                    "audit_config": {"private": True}, "audit_alerts": [{"name": "private"}],
                    "waypoint_scoring_updates": [{"name": "private"}], "unknown_field": "private",
                    "sound_events": [{"event_id": "1", "sound_id": "01", "url": "/sounds/01",
                                      "secret": "private"}],
                }))
                async for message in socket:
                    self.received.append(message)
            finally:
                self.upstream_closed.set()

        self.backend = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BackendHandler)
        self.backend_thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        self.backend_thread.start()
        self.ws_backend = await serve(upstream, "127.0.0.1", 0)
        self.gateway = gateway_module.VisitorGateway(
            self.backend.server_port, self.ws_backend.sockets[0].getsockname()[1],
            access_team=TEAM, access_audience=AUDIENCE,
        )
        self.gateway.access.keys.get_signing_keys = mock.Mock(return_value=[self.public_key])
        self.server = await serve(
            self.gateway.websocket, "127.0.0.1", 0,
            process_request=self.gateway.process_request, max_size=8192,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        self.ws_backend.close()
        await self.ws_backend.wait_closed()
        await asyncio.get_running_loop().run_in_executor(None, self.backend.shutdown)
        self.backend.server_close()
        self.backend_thread.join()

    def make_token(self, **overrides):
        now = int(time.time())
        claims = {"iss": TEAM, "aud": AUDIENCE, "iat": now, "exp": now + 60}
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "test-key"})

    async def request(self, method, path, token=True):
        def send():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                headers = {"Cf-Access-Jwt-Assertion": self.token if token is True else token} if token else {}
                conn.request(method, path, headers=headers)
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()
        return await asyncio.get_running_loop().run_in_executor(None, send)

    async def test_pages_disable_only_requested_controls_and_use_same_origin(self):
        status, body = await self.request("GET", "/map")
        self.assertEqual(status, 200)
        page = body.decode()
        for button in gateway_module.DISABLED_BUTTONS:
            self.assertIn(f'<button disabled id="{button}"', page)
        self.assertIn('<button disabled class="btn-action" onclick="openTagConfig()">', page)
        self.assertIn("#btn-ifr-toggle { display: none !important; }", page)
        self.assertIn("hiddenMapSources.ifr_waypoints = true", page)
        self.assertIn("location.host}/ws", page)
        self.assertIn("/api/vdl2-observer?", page)
        self.assertNotIn("${HTTP_API}/api/vdl2-feed`", page)
        self.assertIn("visitorVdl2Cursor = feed.observer_cursor", page)
        self.assertIn('<button id="btn-vfr-toggle"', page)
        self.assertNotIn('<button disabled id="btn-vfr-toggle"', page)
        status, grid = await self.request("GET", "/grid")
        self.assertEqual(status, 200)
        self.assertIn(b"location.host}/ws", grid)
        local_map = (path.parent / "live_map.html").read_text(encoding="utf-8")
        self.assertIn('<button id="btn-rx-config"', local_map)
        self.assertNotIn('<button disabled id="btn-rx-config"', local_map)

    async def test_access_token_required_for_pages_api_and_websocket(self):
        forged = jwt.encode(
            {"iss": TEAM, "aud": AUDIENCE, "iat": int(time.time()), "exp": int(time.time()) + 60},
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            algorithm="RS256", headers={"kid": "test-key"},
        )
        for token in (None, "invalid", forged, self.make_token(exp=int(time.time()) - 1),
                      self.make_token(aud="b" * 64),
                      self.make_token(iss="https://other.cloudflareaccess.com")):
            for route in ("/map", "/api/trails"):
                status, _ = await self.request("GET", route, token=token)
                self.assertEqual(status, 403)
            url = f"ws://127.0.0.1:{self.port}/ws"
            headers = {"Cf-Access-Jwt-Assertion": token} if token else {}
            with self.assertRaises(websockets.exceptions.InvalidStatusCode) as failure:
                async with connect(url, origin=f"http://127.0.0.1:{self.port}", extra_headers=headers):
                    pass
            self.assertEqual(failure.exception.status_code, 403)

    async def test_access_key_service_failure_denies_without_repeated_fetches(self):
        self.gateway.access.keys.get_signing_keys.side_effect = jwt.PyJWKClientConnectionError("offline")
        for _ in range(2):
            status, _ = await self.request("GET", "/map")
            self.assertEqual(status, 403)
        self.assertEqual(self.gateway.access.keys.get_signing_keys.call_count, 1)

    async def test_websocket_closes_after_access_token_expiration(self):
        token = self.make_token(exp=int(time.time()) + 2)
        url = f"ws://127.0.0.1:{self.port}/ws"
        async with connect(url, origin=f"http://127.0.0.1:{self.port}",
                           extra_headers={"Cf-Access-Jwt-Assertion": token}) as visitor:
            await visitor.recv()
            await asyncio.wait_for(visitor.wait_closed(), 4)
            self.assertEqual(visitor.close_code, 1008)

    async def test_allowed_data_is_filtered_and_other_routes_fail_closed(self):
        status, body = await self.request("GET", "/api/map-data")
        self.assertEqual(status, 200)
        sources = json.loads(body)["sources"]
        self.assertEqual(sources["ifr_waypoints"]["features"], [])
        self.assertEqual(sources["vfr_waypoints"]["features"][0]["id"], "vfr")
        for route, expected in (
            ("/api/rx-config", {"rx_mode": "DUAL"}),
            ("/api/rx-status", {"A": {"connected": True}}),
            ("/api/vdl2-config", {"position_label_scale": 1}),
            ("/api/vdl2-observer", {"path": "VDL-M2 feed", "error": "VDL-M2 data unavailable",
                                    "airport_lookup_error": "VDL-M2 data unavailable",
                                    "frames": [{"vdl2": {"message": "keep"}}]}),
            ("/api/vdl2-history", {"path": "VDL-M2 feed", "frame": {"vdl2": {"message": "keep"}}}),
            ("/api/trails?from=1&to=2", {"rows": [[1, 2, 3, 4, 5, 6, 7, "A", None, None]]}),
        ):
            status, body = await self.request("GET", route)
            self.assertEqual((status, json.loads(body)), (200, expected))
        for route in ("/api/trails/export3d.geojson", "/api/vdl2-decoder", "/api/vdl2-feed",
                      "/api/rx-console", "/api/ui-command", "/api/hosting", "/%61pi/rx-config"):
            status, _ = await self.request("GET", route)
            self.assertEqual(status, 404, route)
        status, _ = await self.request("POST", "/api/rx-config")
        self.assertNotEqual(status, 200)
        status, body = await self.request("GET", "/api/vdl2-history?stream_id=other")
        self.assertEqual((status, json.loads(body)["error"]), (409, "stream_id mismatch"))
        self.assertEqual(json.loads(body)["path"], "VDL-M2 feed")

    async def test_websocket_is_same_origin_receive_only_and_filters_commands(self):
        url = f"ws://127.0.0.1:{self.port}/ws"
        origin = f"http://127.0.0.1:{self.port}"
        async with connect(url, origin=origin, extra_headers={"Cf-Access-Jwt-Assertion": self.token}) as visitor:
            snapshot = json.loads(await asyncio.wait_for(visitor.recv(), 3))
            self.assertEqual(snapshot["airframes"][0]["icao"], "ABC123")
            self.assertEqual(snapshot["airframes"][0], {
                "icao": "ABC123", "vhf1_freq_mhz": 123.45, "intent_next_wp": "EXAMPLE",
                "_latency": {"state_age": 2},
            })
            self.assertEqual(snapshot["map_data_revision"], 9)
            self.assertEqual(snapshot["meta"], {"ledger_count": 4})
            self.assertEqual(snapshot["sound_events"], [{"event_id": "1", "sound_id": "01", "url": "/sounds/01"}])
            self.assertEqual(set(snapshot), {"airframes", "map_data_revision", "meta", "sound_events"})
            await visitor.send(json.dumps({"action": "reload_map_data"}))
            await visitor.send(json.dumps({"action": "ui_state", "state": {}}))
            await asyncio.sleep(0.1)
            self.assertEqual(self.received, [])
        await asyncio.wait_for(self.upstream_closed.wait(), 3)
        for bad_origin in ("https://attacker.example", None):
            with self.assertRaises(websockets.exceptions.InvalidStatusCode) as failure:
                async with connect(url, origin=bad_origin, extra_headers={"Cf-Access-Jwt-Assertion": self.token}):
                    pass
            self.assertEqual(failure.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
