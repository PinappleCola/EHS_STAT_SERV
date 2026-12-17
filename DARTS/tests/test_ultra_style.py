import http.client
import http.server
import importlib.util
import json
import threading
import unittest
from pathlib import Path
from unittest import mock


spec = importlib.util.spec_from_file_location("darts_ultra_style", Path(__file__).resolve().parents[1] / "darts.py")
DARTS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DARTS)


class UltraStyleTests(unittest.TestCase):
    def test_normalization_accepts_safe_styles_and_rejects_invalid_values(self):
        custom = {
            "TIME_FONT": " Courier New ",
            "TOGGLE_BUTTON_FONT": "Arial",
            "NO_SERVER_COLOUR": "#abc",
            "ON_TOGGLE_FILL_COLOUR": "#A1b2c3",
        }
        result = DARTS.normalize_ultra_style(custom)
        self.assertEqual(result["TIME_FONT"], "Courier New")
        self.assertEqual(result["TOGGLE_BUTTON_FONT"], "Arial")
        self.assertEqual(result["NO_SERVER_COLOUR"], "#abc")
        self.assertEqual(result["ON_TOGGLE_FILL_COLOUR"], "#A1b2c3")
        self.assertEqual(result["SERVER_NO_DATA_COLOUR"], DARTS.DEFAULT_ULTRA_STYLE["SERVER_NO_DATA_COLOUR"])
        with mock.patch("builtins.print") as warning:
            result = DARTS.normalize_ultra_style({"TIME_FONT": 'x"; color:red', "ON_TOGGLE_FONT_COLOUR": "red"})
        self.assertEqual(result["TIME_FONT"], "Hornet Display")
        self.assertEqual(result["ON_TOGGLE_FONT_COLOUR"], DARTS.DEFAULT_ULTRA_STYLE["ON_TOGGLE_FONT_COLOUR"])
        self.assertEqual(warning.call_count, 2)

    def test_style_api_exposes_current_runtime_values(self):
        with mock.patch.object(DARTS, "RUNTIME_CONFIG", {"NO_SERVER_COLOUR": "#abcdef", "TIME_FONT": "Courier New"}):
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DARTS.DARTSAPIHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("GET", "/api/ultra-style")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                style = json.loads(response.read())
                self.assertEqual(style["NO_SERVER_COLOUR"], "#abcdef")
                self.assertEqual(style["TIME_FONT"], "Courier New")
                self.assertEqual(style["ON_TOGGLE_FILL_COLOUR"], DARTS.DEFAULT_ULTRA_STYLE["ON_TOGGLE_FILL_COLOUR"])
            finally:
                connection.close()
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
