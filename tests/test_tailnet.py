"""Phones open Kikitori through Tailscale Serve, signed in by their Tailscale login instead of the secret.

The server listens on a unix socket in its private folder; Serve (tailscaled, root) hands it each request with
Tailscale-User-Login set. Here this test's own account stands in for tailscaled (tailscale_uid), and every test
also checks the door stays shut for everyone else.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""
import json
import os
import socket
import stat
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from kikitori import jellyfin, server, session

TOKEN = "this-runs-secret-0123456789"
NAME = "kikitori.example.ts.net"
LOGIN = "someone@example.com"
# what Tailscale Serve sends a unix socket (ipn/ipnlocal/serve.go): Host is "localhost", the name asked for is in
# X-Forwarded-Host, and the login of the person whose device asked is in Tailscale-User-Login
OWN = {"Host": "localhost", "X-Forwarded-Host": NAME, "Tailscale-User-Login": LOGIN}


class UnixConnection(HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(self.unix_path)


class TailnetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")  # a short path: unix socket paths are limited to 104 bytes
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dir = self.tmp / "kikitori"
        for mod, name, path in ((jellyfin, "CONFIG", "jellyfin.json"), (server, "PROGRESS", "progress.json"),
                                (server, "EVENT_LOG", "server.log"), (server, "CONFIG", "config.json")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, self.tmp / path)
        self.httpd = server.open_tailnet(0, TOKEN, (NAME,), frozenset({LOGIN}), self.dir)
        self.httpd.tailscale_uid = os.getuid()  # this test plays tailscaled
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, headers=None, body=None):
        c = UnixConnection(str(server.tailnet_socket(0, self.dir)))
        c.request(method, path, body=body, headers=headers if headers is not None else dict(OWN))
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, r.getheader("Set-Cookie"), data

    def test_a_listed_login_gets_in_without_the_secret_or_a_cookie(self):
        for path in ("/", "/app.js", "/api/episodes", "/api/progress", "/api/settings"):  # (no queue in tests)
            code, cookie, _ = self.request("GET", path)
            self.assertEqual(code, 200, path)
            self.assertIsNone(cookie, path)  # the login comes with every request; no cookie to steal
        code, _, _ = self.request("POST", "/api/log", {**OWN, "Origin": f"https://{NAME}"}, b"{}")
        self.assertEqual(code, 200)
        code, _, _ = self.request("GET", "/", {**OWN, "X-Forwarded-Host": f"{NAME}:443", "Tailscale-User-Login": LOGIN.upper()})
        self.assertEqual(code, 200)
        code, _, _ = self.request("GET", "/", {"Host": NAME, "Tailscale-User-Login": LOGIN})  # a proxy that keeps Host
        self.assertEqual(code, 200)

    def test_other_logins_and_none_are_refused(self):
        for login in (None, "", "other@example.com", LOGIN + "x", "x" + LOGIN):
            headers = {"Host": "localhost", "X-Forwarded-Host": NAME}
            if login is not None:
                headers["Tailscale-User-Login"] = login
            code, _, body = self.request("GET", "/api/episodes", headers)
            self.assertEqual(code, 401, login)
            code, _, body = self.request("GET", "/", headers)
            self.assertEqual(code, 401, login)
            self.assertIn(b"Tailscale", body)

    def test_only_tailscaled_vouches_for_a_login(self):
        self.httpd.tailscale_uid = 0  # the real setting: root's connections only, and this test isn't root
        code, _, _ = self.request("GET", "/api/episodes")
        self.assertEqual(code, 401)
        code, cookie, _ = self.request("GET", "/api/episodes", {**OWN, session.HEADER: TOKEN})
        self.assertEqual(code, 200)  # the secret still works here: that's the Kikitori app on another Mac
        self.assertIn("; Secure", cookie)

    def test_a_login_header_over_tcp_counts_for_nothing(self):
        httpd = server.make_server(0, TOKEN, remote=(NAME,))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]
        for headers in ({"Host": NAME, "Tailscale-User-Login": LOGIN},
                        {"Host": f"localhost:{port}", "X-Forwarded-Host": NAME, "Tailscale-User-Login": LOGIN}):
            c = HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", "/api/episodes", headers=headers)
            self.assertEqual(c.getresponse().status, 401, headers)
            c.close()

    def test_only_the_tailnet_name_is_answered(self):
        for host in ("localhost", "127.0.0.1:8097", f"{NAME}:8097", "evil.example", f"{NAME}.evil.example", ""):
            code, _, _ = self.request("GET", "/api/episodes", {**OWN, "X-Forwarded-Host": host})
            self.assertEqual(code, 403, host)
        code, _, _ = self.request("GET", "/api/episodes", {"Host": "localhost", "Tailscale-User-Login": LOGIN})
        self.assertEqual(code, 403)  # no name at all

    def test_other_websites_cant_use_the_login(self):
        # changes: only from this page (its Origin); a POST with no Origin isn't from a browser page either
        for origin in ("https://example.com", f"http://{NAME}", "null", f"https://{NAME}.example.com"):
            code, _, _ = self.request("POST", "/api/log", {**OWN, "Origin": origin}, b"{}")
            self.assertEqual(code, 403, origin)
        code, _, _ = self.request("POST", "/api/log", dict(OWN), b"{}")
        self.assertEqual(code, 401)
        code, _, _ = self.request("DELETE", "/api/queue/abc", dict(OWN))
        self.assertEqual(code, 401)
        # reads embedded in another site (pictures, video, scripts) are refused; a plain link to the app is fine
        for dest in ("image", "video", "script", "empty"):
            code, _, _ = self.request("GET", "/api/episodes", {**OWN, "Sec-Fetch-Site": "cross-site",
                                                               "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": dest})
            self.assertEqual(code, 401, dest)
        code, _, _ = self.request("GET", "/", {**OWN, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                               "Sec-Fetch-Dest": "document"})
        self.assertEqual(code, 200)
        for site in ("same-origin", "none"):
            code, _, _ = self.request("GET", "/api/episodes", {**OWN, "Sec-Fetch-Site": site, "Sec-Fetch-Mode": "cors",
                                                               "Sec-Fetch-Dest": "empty"})
            self.assertEqual(code, 200, site)

    def test_browser_sign_in_form_isnt_taken_here(self):
        code, _, _ = self.request("POST", "/session", {"Host": "localhost", "X-Forwarded-Host": NAME, "Origin": "null",
                                                       "Content-Type": "application/x-www-form-urlencoded"},
                                  f"token={TOKEN}".encode())
        self.assertEqual(code, 403)

    def test_socket_is_private(self):
        path = server.tailnet_socket(0, self.dir)
        self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)


class TailnetStartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dir = self.tmp / "k"
        self.addCleanup(setattr, server, "CONFIG", server.CONFIG)
        server.CONFIG = self.tmp / "config.json"

    def start(self):
        servers = server.start(0, self.dir)
        for httpd in servers:
            self.addCleanup(httpd.server_close)
        return servers

    def test_socket_opens_only_with_a_name_and_a_login(self):
        for cfg, want in (({}, False), ({"remote_hosts": [NAME]}, False), ({"tailnet_logins": [LOGIN]}, False),
                          ({"remote_hosts": [NAME], "tailnet_logins": ["not a login", 3]}, False),
                          ({"remote_hosts": [NAME], "tailnet_logins": [LOGIN]}, True)):
            server.CONFIG.write_text(json.dumps(cfg))
            servers = self.start()
            tail = [h for h in servers if getattr(h, "via_tailnet", False)]
            self.assertEqual(bool(tail), want, cfg)
            if tail:
                port = servers[0].server_address[1]
                self.assertEqual(tail[0].server_address, str(server.tailnet_socket(port, self.dir)))
                self.assertEqual(tail[0].token, servers[0].token)
                self.assertEqual(tail[0].tailnet_logins, frozenset({LOGIN}))
            for h in servers:
                h.server_close()

    def test_a_leftover_socket_is_replaced_but_nothing_else(self):
        server.CONFIG.write_text(json.dumps({"remote_hosts": [NAME], "tailnet_logins": [LOGIN]}))
        session.private_dir(self.dir)
        left = server.tailnet_socket(8097, self.dir)
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(left))
        s.close()  # a stopped server's socket: nobody answers
        httpd = server.open_tailnet(8097, TOKEN, (NAME,), frozenset({LOGIN}), self.dir)
        httpd.server_close()
        # something still answering there is left alone
        live = server.open_tailnet(8097, TOKEN, (NAME,), frozenset({LOGIN}), self.dir)
        self.addCleanup(live.server_close)
        with self.assertRaises(OSError):
            server.open_tailnet(8097, TOKEN, (NAME,), frozenset({LOGIN}), self.dir)
        live.server_close()
        os.unlink(left)
        # a file that isn't a socket is in the way: the server starts without the tailnet door
        left.write_text("keep")
        with self.assertRaises(OSError):
            server.open_tailnet(8097, TOKEN, (NAME,), frozenset({LOGIN}), self.dir)
        self.assertEqual(left.read_text(), "keep")

    def test_logins_setting(self):
        self.assertEqual(server.tailnet_logins(), frozenset())
        server.CONFIG.write_text(json.dumps({"tailnet_logins": [" Someone@Example.com ", "a b@c", "nobody", 4, ""]}))
        self.assertEqual(server.tailnet_logins(), frozenset({"someone@example.com"}))
        server.CONFIG.write_text("{")
        self.assertEqual(server.tailnet_logins(), frozenset())


if __name__ == "__main__":
    unittest.main()
