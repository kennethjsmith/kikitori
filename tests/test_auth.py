"""Every request needs this run's secret, so other accounts on the Mac can't use the server.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""
import json
import os
import socket
import stat
import tempfile
import threading
import unittest
import urllib.parse
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

    def test_a_remote_address_works_only_when_configured_and_still_needs_the_secret(self):
        name = "kikitori.example.ts.net"
        remote = {"Host": name, "Origin": f"https://{name}"}
        code, _, _ = self.request("GET", "/api/ping", {"Host": name})
        self.assertEqual(code, 403)  # not configured: refused like any other name
        self.httpd.remote_hosts = (name,)
        for host in (name, f"{name}:443", name.upper()):
            code, _, _ = self.request("GET", "/api/ping", {"Host": host})
            self.assertEqual(code, 200, host)
        code, _, _ = self.request("GET", "/api/ping", {"Host": f"{name}:8097"})
        self.assertEqual(code, 403)
        code, _, _ = self.request("GET", "/api/episodes", {"Host": name})
        self.assertEqual(code, 401)
        code, cookie, _ = self.request("GET", "/", {**remote, "X-Kikitori-Token": TOKEN})
        self.assertEqual(code, 200)
        self.assertIn("; Secure", cookie)  # it only ever goes back over HTTPS
        code, _, _ = self.request("POST", "/api/log", {**remote, "X-Kikitori-Token": TOKEN}, b"{}")
        self.assertEqual(code, 200)
        # other sites still can't send requests through it, and the local address keeps a plain cookie
        for origin in ("https://example.com", f"http://{name}", f"https://{name}.example.com", "null"):
            code, _, _ = self.request("POST", "/api/log", {"Host": name, "Origin": origin, "X-Kikitori-Token": TOKEN},
                                      b"{}")
            self.assertEqual(code, 403, origin)
        code, cookie, _ = self.request("GET", "/", {"X-Kikitori-Token": TOKEN})
        self.assertNotIn("Secure", cookie)

    def test_remote_hosts_setting_takes_only_plain_names(self):
        config = self.tmp / "config.json"
        self.addCleanup(setattr, server, "CONFIG", server.CONFIG)
        server.CONFIG = config
        self.assertEqual(server.remote_hosts(), ())
        config.write_text(json.dumps({"remote_hosts": ["Kikitori.Example.ts.net", "bad host", "x/y.z", 3, "local"]}))
        self.assertEqual(server.remote_hosts(), ("kikitori.example.ts.net",))
        config.write_text("not json")
        self.assertEqual(server.remote_hosts(), ())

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
        self.addCleanup(setattr, server, "CONFIG", server.CONFIG)
        server.CONFIG = Path(tmp.name) / "config.json"  # not this Mac's real settings (remote_hosts, tailnet_logins)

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
        servers = server.start(0, self.dir)
        for httpd in servers:
            self.addCleanup(httpd.server_close)
        port = servers[0].server_address[1]
        path = session.token_file(port, self.dir)
        self.assertEqual(path.read_text(), servers[0].token)
        # a second copy on the same port fails and leaves the running server's secret alone
        with self.assertRaises(OSError):
            server.start(port, self.dir)
        self.assertEqual(path.read_text(), servers[0].token)

    def test_server_holds_both_loopback_addresses(self):
        servers = server.start(0, self.dir)
        for httpd in servers:
            self.addCleanup(httpd.server_close)
        self.assertEqual(sorted(h.server_address[0] for h in servers), ["127.0.0.1", "::1"])
        self.assertEqual(len({h.server_address[1] for h in servers}), 1)
        self.assertEqual(len({h.token for h in servers}), 1)
        # with the server up, nobody else can take ::1 on its port
        other = socket.socket(socket.AF_INET6)
        self.addCleanup(other.close)
        with self.assertRaises(OSError):
            other.bind(("::1", servers[0].server_address[1]))

    def test_server_wont_start_beside_someone_on_ipv6_loopback(self):
        squatter = socket.socket(socket.AF_INET6)
        self.addCleanup(squatter.close)
        squatter.bind(("::1", 0))
        squatter.listen()
        port = squatter.getsockname()[1]
        with self.assertRaises(OSError):
            server.start(port, self.dir)
        self.assertFalse(session.token_file(port, self.dir).exists())  # and wrote no secret for it
        free = socket.socket()  # its 127.0.0.1 half was let go again
        self.addCleanup(free.close)
        free.bind(("127.0.0.1", port))

    def test_settings_folder_is_private(self):
        saved = jellyfin.CONFIG
        self.addCleanup(setattr, jellyfin, "CONFIG", saved)
        self.addCleanup(jellyfin._client.cache_clear)
        jellyfin.CONFIG = self.dir / "jellyfin.json"
        jellyfin.save_config({"url": "http://localhost:8096", "api_key": "k"})
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(jellyfin.CONFIG.stat().st_mode), 0o600)


class Impostor(BaseHTTPRequestHandler):
    """Another program on the port: answers /api/ping its own way and remembers every header it was sent."""
    reply = {"ok": True}
    code = 200

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen.append(dict(self.headers))
        data = self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()
        self.send_response(self.code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ProofTest(unittest.TestCase):
    """Clients send the secret only to a server that has just proved it knows it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.addCleanup(setattr, server, "CONFIG", server.CONFIG)
        server.CONFIG = self.dir / "config.json"

    def serve(self, servers):
        for httpd in servers:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
        return servers[0].server_address[1]

    def impostor(self, host="127.0.0.1", port=0, **kw):
        cls = type("I", (Impostor,), kw)
        httpd = (server.V6Server if ":" in host else ThreadingHTTPServer)((host, port), cls)
        httpd.seen = []
        self.serve([httpd])
        return httpd

    def free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def ping(self, port, challenge=None):
        c = HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/api/ping", headers={"Host": f"localhost:{port}",
                                                **({session.CHALLENGE: challenge} if challenge else {})})
        data = json.loads(c.getresponse().read())
        c.close()
        return data

    def test_server_proves_it_knows_the_secret_without_giving_it_away(self):
        servers = server.start(0, self.dir)
        port, token = self.serve(servers), servers[0].token
        a, b = self.ping(port, "a" * 64), self.ping(port, "b" * 64)
        self.assertEqual(a["proof"], session.proof(token, "a" * 64))
        self.assertNotEqual(a["proof"], b["proof"])
        self.assertNotIn(token, json.dumps(a))
        self.assertEqual(self.ping(port), {"ok": True})              # no challenge, no proof
        self.assertEqual(self.ping(port, "x" * 129), {"ok": True})   # nor for an oversized one

    def test_check_trusts_our_server(self):
        port = self.serve(server.start(0, self.dir))
        self.assertEqual(session.check(port, self.dir), "mine")

    def test_check_finds_nothing_on_a_free_port(self):
        self.assertEqual(session.check(self.free_port(), self.dir), "none")

    def test_check_never_trusts_another_program(self):
        replies = [{"ok": True}, {"ok": True, "proof": "0" * 64}, {"proof": None}, [], b"not json", b""]
        for host in ("127.0.0.1", "::1"):
            for reply in replies:
                port = self.free_port()
                session.write_token(session.token_file(port, self.dir))  # a secret from an earlier run
                imp = self.impostor(host, port, reply=reply)
                self.assertEqual(session.check(port, self.dir), "other", (host, reply))
                self.assertTrue(imp.seen)
                self.assertFalse([h for h in imp.seen if session.HEADER in h or "Cookie" in h])
        imp = self.impostor(code=404)
        self.assertEqual(session.check(imp.server_address[1], self.dir), "other")

    def test_check_doesnt_trust_a_server_holding_another_runs_secret(self):
        servers = server.start(0, self.dir)
        port = self.serve(servers)
        session.write_token(session.token_file(port, self.dir))  # the file now holds a different secret
        self.assertEqual(session.check(port, self.dir), "other")

    def test_command_line_exit_codes(self):
        self.assertEqual(session.main(["nope"]), 64)
        self.assertEqual(session.main(["check", "x"]), 64)
        self.assertEqual(session.main(["check", str(self.free_port())]), 1)
        imp = self.impostor()
        self.assertEqual(session.main(["check", str(imp.server_address[1])]), 2)


if __name__ == "__main__":
    unittest.main()
