"""Every request needs this run's secret, so other accounts on the Mac can't use the server.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""
import os
import socket
import stat
import tempfile
import threading
import unittest
import urllib.parse
from http.client import HTTPConnection
from pathlib import Path

from kikitori import jellyfin, server, session

TOKEN = "this-runs-secret-0123456789"

# every route the server has; with the secret, each of these would read or change something
ROUTES = [
    ("GET", "/"), ("GET", "/index.html"), ("GET", "/app.js"), ("GET", "/show/abc"), ("GET", "/session"),
    ("GET", "/api/episodes"), ("GET", "/api/settings"), ("GET", "/api/library"), ("GET", "/api/show/abc"),
    ("GET", "/api/queue"), ("GET", "/api/progress"), ("GET", "/api/episode/some-ep"), ("GET", "/video/some-ep"),
    ("GET", "/img/abc/Primary"), ("HEAD", "/index.html"),
    ("POST", "/api/settings"), ("POST", "/api/queue"), ("POST", "/api/log"), ("POST", "/api/progress/some-ep"),
    ("POST", "/api/queue/clear"), ("POST", "/api/played/some-ep"), ("DELETE", "/api/queue/abc"),
]


class AuthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # nothing a test does may touch the real settings, progress or log
        for mod, name, path in ((jellyfin, "CONFIG", "jellyfin.json"), (server, "PROGRESS", "progress.json"),
                                (server, "EVENT_LOG", "server.log")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, self.tmp / path)
        self.httpd = server.make_server(0, TOKEN)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, headers=None, body=None):
        c = HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers={"Host": f"localhost:{self.port}", **(headers or {})})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, r.getheader("Set-Cookie"), data

    def test_every_route_refuses_requests_without_the_secret(self):
        wrong = [{}, {"X-Kikitori-Token": ""}, {"X-Kikitori-Token": "wrong"}, {"X-Kikitori-Token": TOKEN[:-1]},
                 {"X-Kikitori-Token": TOKEN + "x"}, {"Cookie": f"{session.COOKIE}=wrong"},
                 {"Cookie": f"other={TOKEN}"}, {"Cookie": f"x{session.COOKIE}={TOKEN}"}, {"X-Kikitori-Token": "é"}]
        for method, path in ROUTES:
            for headers in wrong:
                body = b'{"item_ids": ["abc"]}' if method == "POST" else None
                code, cookie, data = self.request(method, path, headers, body)
                self.assertEqual(code, 401, (method, path, headers))
                self.assertIsNone(cookie, (method, path))
                self.assertNotIn(TOKEN.encode(), data)
        self.assertFalse(server.EVENT_LOG.exists())     # POST /api/log wrote nothing
        self.assertFalse(server.PROGRESS.exists())      # POST /api/progress saved nothing

    def test_api_refusals_are_json_and_pages_say_how_to_get_in(self):
        code, _, data = self.request("GET", "/api/episodes")
        self.assertEqual(code, 401)
        self.assertIn(b'"error"', data)
        code, _, data = self.request("GET", "/")
        self.assertEqual(code, 401)
        self.assertIn(b"bin/kikitori", data)

    def test_ping_needs_no_secret_and_says_nothing(self):
        code, cookie, data = self.request("GET", "/api/ping")
        self.assertEqual((code, cookie, data), (200, None, b'{"ok": true}'))

    def test_header_works_and_hands_out_the_cookie(self):
        code, cookie, data = self.request("GET", "/", {"X-Kikitori-Token": TOKEN})
        self.assertEqual(code, 200)
        self.assertIn(b"<script", data)
        parts = [p.strip() for p in cookie.split(";")]
        self.assertEqual(parts[0], f"{session.COOKIE}={TOKEN}")
        self.assertIn("HttpOnly", parts)
        self.assertIn("SameSite=Strict", parts)
        self.assertIn("Path=/", parts)
        code, _, _ = self.request("GET", "/api/settings", {"x-kikitori-token": TOKEN})
        self.assertEqual(code, 200)

    def test_cookie_works_alone_and_isnt_sent_again(self):
        for cookie in (f"{session.COOKIE}={TOKEN}", f"a=1; {session.COOKIE}=old; {session.COOKIE}={TOKEN}"):
            for method, path in (("GET", "/api/progress"), ("GET", "/app.js"), ("POST", "/api/log"),
                                 ("HEAD", "/index.html")):
                code, set_cookie, _ = self.request(method, path, {"Cookie": cookie}, b"{}" if method == "POST" else None)
                self.assertEqual(code, 200, (method, path, cookie))
                self.assertIsNone(set_cookie)
        # with an old cookie, the header still gets in and replaces it
        code, set_cookie, _ = self.request("GET", "/", {"Cookie": f"{session.COOKIE}=old", "X-Kikitori-Token": TOKEN})
        self.assertEqual(code, 200)
        self.assertIn(TOKEN, set_cookie)

    def test_other_sites_are_still_refused_with_the_secret(self):
        code, _, _ = self.request("POST", "/api/log", {"X-Kikitori-Token": TOKEN, "Origin": "http://example.com"}, b"{}")
        self.assertEqual(code, 403)
        code, _, _ = self.request("GET", "/api/ping", {"Host": "evil.example:%d" % self.port})
        self.assertEqual(code, 403)

    def test_server_without_a_secret_refuses_everything(self):
        self.httpd.token = ""
        for headers in ({}, {"X-Kikitori-Token": ""}, {"Cookie": f"{session.COOKIE}="}):
            code, _, _ = self.request("GET", "/api/episodes", headers)
            self.assertEqual(code, 401, headers)

    # ---- the browser sign-in page bin/kikitori writes
    def sign_in(self, token, origin="null"):
        body = urllib.parse.urlencode({"token": token}).encode()
        return self.request("POST", "/session", {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"},
                            body)

    def test_browser_sign_in_with_the_secret_sets_the_cookie(self):
        code, cookie, data = self.sign_in(TOKEN)
        self.assertEqual(code, 200)
        self.assertTrue(cookie.startswith(f"{session.COOKIE}={TOKEN};"))
        self.assertIn(b"location.replace", data)

    def test_browser_sign_in_with_a_wrong_secret_gets_nothing(self):
        for token in ("", "wrong", TOKEN[:-1]):
            code, cookie, _ = self.sign_in(token)
            self.assertEqual((code, cookie), (401, None), token)
        code, cookie, _ = self.request("POST", "/session", {"Origin": "null"})
        self.assertEqual((code, cookie), (401, None))

    def test_browser_sign_in_only_from_a_local_file_or_this_app(self):
        code, cookie, _ = self.sign_in(TOKEN, origin="http://example.com")
        self.assertEqual((code, cookie), (403, None))
        # a file page's Origin "null" is accepted only for signing in
        code, _, _ = self.request("POST", "/api/log", {"Origin": "null", "X-Kikitori-Token": TOKEN}, b"{}")
        self.assertEqual(code, 403)


class SecretFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "kikitori"

    def test_secret_file_is_private_and_new_each_run(self):
        self.dir.mkdir(mode=0o755)
        os.chmod(self.dir, 0o755)
        (self.dir / "jellyfin.json").write_text("{}")
        path = session.token_file(8097, self.dir)
        first = session.write_token(path)
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)  # an existing open folder is closed up
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text(), first)
        self.assertGreaterEqual(len(first), 40)
        second = session.write_token(path)
        self.assertNotEqual(first, second)
        self.assertEqual(path.read_text(), second)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["jellyfin.json", "token-8097"])

    def test_a_link_at_the_secret_path_is_replaced_not_written_through(self):
        self.dir.mkdir(mode=0o700)
        elsewhere = self.dir.parent / "elsewhere"
        elsewhere.write_text("keep")
        path = session.token_file(8097, self.dir)
        path.symlink_to(elsewhere)
        session.write_token(path)
        self.assertFalse(path.is_symlink())
        self.assertEqual(elsewhere.read_text(), "keep")

    def test_server_takes_the_port_before_writing_a_new_secret(self):
        httpd = server.start(0, self.dir)
        self.addCleanup(httpd.server_close)
        port = httpd.server_address[1]
        path = session.token_file(port, self.dir)
        self.assertEqual(path.read_text(), httpd.token)
        # a second copy on the same port fails and leaves the running server's secret alone
        with self.assertRaises(OSError):
            server.start(port, self.dir)
        self.assertEqual(path.read_text(), httpd.token)

    def test_settings_folder_is_private(self):
        saved = jellyfin.CONFIG
        self.addCleanup(setattr, jellyfin, "CONFIG", saved)
        self.addCleanup(jellyfin._client.cache_clear)
        jellyfin.CONFIG = self.dir / "jellyfin.json"
        jellyfin.save_config({"url": "http://localhost:8096", "api_key": "k"})
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(jellyfin.CONFIG.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
