"""POST /api/settings never sends the saved Jellyfin API key to a different server address.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from kikitori import jellyfin, server


class FakeJellyfin(BaseHTTPRequestHandler):
    """Answers like Jellyfin and remembers the Authorization header of every request."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen.append(self.headers.get("Authorization") or "")
        body = {"/System/Info": {"ServerName": "test", "Version": "1.0"},
                "/Users": [{"Id": "u1", "Name": "admin", "Policy": {"IsAdministrator": True}}]}.get(self.path)
        data = json.dumps(body).encode()
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


TOKEN = "test-token-for-this-run"


def serve(handler):
    httpd = server.make_server(0, TOKEN) if handler is server.Handler else ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.seen = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class SettingsTest(unittest.TestCase):
    KEY = "saved-key-0123456789"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._config = jellyfin.CONFIG
        jellyfin.CONFIG = Path(self.tmp.name) / "jellyfin.json"
        self.addCleanup(self._restore)
        self.real, self.real_url = serve(FakeJellyfin)
        self.other, self.other_url = serve(FakeJellyfin)
        self.app, self.app_url = serve(server.Handler)
        for s in (self.real, self.other, self.app):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        jellyfin.save_config({"url": self.real_url, "api_key": self.KEY, "user": ""})

    def _restore(self):
        jellyfin.CONFIG = self._config
        jellyfin._client.cache_clear()

    def post(self, body, headers=None):
        req = urllib.request.Request(self.app_url + "/api/settings", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Kikitori-Token": TOKEN,
                                              **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw.startswith(b"{") else {}

    def saved(self):
        return json.loads(jellyfin.CONFIG.read_text())

    def test_new_address_without_key_is_refused_and_key_stays_home(self):
        code, data = self.post({"url": self.other_url})
        self.assertEqual(code, 400)
        self.assertTrue(data.get("need_key"))
        self.assertEqual(self.other.seen, [])           # nothing was sent there at all
        self.assertEqual(self.saved()["url"], self.real_url)
        self.assertEqual(self.saved()["api_key"], self.KEY)

    def test_blank_key_counts_as_no_key(self):
        for key in ("", "   ", None, 5):
            code, _ = self.post({"url": self.other_url, "api_key": key})
            self.assertEqual(code, 400, key)
        self.assertEqual(self.other.seen, [])

    def test_new_address_with_its_own_key_is_saved(self):
        code, data = self.post({"url": self.other_url + "/", "api_key": " new-key "})
        self.assertEqual((code, data.get("ok")), (200, True))
        self.assertEqual(self.saved()["url"], self.other_url)
        self.assertEqual(self.saved()["api_key"], "new-key")
        self.assertTrue(self.other.seen)
        self.assertFalse([h for h in self.other.seen + self.real.seen if self.KEY in h])

    def test_same_address_keeps_the_saved_key(self):
        for url in (self.real_url, self.real_url + "/", "", None):
            code, data = self.post({"url": url, "user": "admin"})
            self.assertEqual((code, data.get("ok")), (200, True), url)
        self.assertEqual(self.saved(), {"url": self.real_url, "api_key": self.KEY, "user": "admin"})
        self.assertTrue(all(self.KEY in h for h in self.real.seen))
        self.assertEqual(self.other.seen, [])

    def test_saved_key_without_address_belongs_to_the_default_address(self):
        saved = {"api_key": self.KEY}
        with self.assertRaises(ValueError):
            server.settings_update(saved, {"url": self.other_url})
        self.assertEqual(server.settings_update(saved, {"url": server.DEFAULT_JELLYFIN + "/"})["api_key"], self.KEY)
        self.assertEqual(server.settings_update(saved, {})["url"], server.DEFAULT_JELLYFIN)

    def test_first_setup_needs_no_saved_key(self):
        cfg = server.settings_update({}, {"url": self.other_url, "api_key": "k", "user": " me "})
        self.assertEqual(cfg, {"url": self.other_url, "api_key": "k", "user": "me"})
        self.assertEqual(server.settings_update({}, {"url": self.other_url}).get("api_key"), None)

    def test_settings_page_never_returns_the_key(self):
        req = urllib.request.Request(self.app_url + "/api/settings", headers={"X-Kikitori-Token": TOKEN})
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read().decode()
        self.assertNotIn(self.KEY, body)
        self.assertTrue(json.loads(body)["has_key"])

    def test_other_sites_are_refused(self):
        code, _ = self.post({"url": self.other_url, "api_key": "x"}, {"Origin": "http://example.com"})
        self.assertEqual(code, 403)
        self.assertEqual(self.other.seen, [])


if __name__ == "__main__":
    unittest.main()
