"""Local server for the Kikitori app: library (via Jellyfin), processing queue, study tracks, video.

HTTP Range support so video seeking works.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import hmac
import json
import mimetypes
import os
import re
import socket
import socketserver
import stat
import struct
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import jellyfin, session
from .jobs import Queue

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
LIBRARY = ROOT / "library"
IMG_CACHE = ROOT / "data" / "cache" / "images"

QUEUE: Queue | None = None
LOCAL_HOSTS = ("localhost", "127.0.0.1")
CONFIG = Path.home() / ".config" / "kikitori" / "config.json"


def remote_hosts() -> tuple[str, ...]:
    """Names this server also answers to, from "remote_hosts" in ~/.config/kikitori/config.json: an HTTPS address
    that a proxy you run on this Mac (Tailscale Serve, for example) hands to localhost:<port>, so the app on
    another Mac can open it. Requests through it still need this run's secret."""
    try:
        names = json.loads(CONFIG.read_text()).get("remote_hosts") or []
    except (OSError, ValueError, AttributeError):
        return ()
    return tuple(n.strip().lower() for n in names
                 if isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z0-9-]+", n.strip()))


def tailnet_logins() -> frozenset[str]:
    """Tailscale logins that may open Kikitori without the secret, from "tailnet_logins" in config.json. With any
    listed (and a remote_hosts name), the server also listens on a unix socket in its private folder for Tailscale
    Serve to hand requests to (`tailscale serve --service=svc:<name> --https=443 unix:<socket>`), so phones, which
    can't fetch the secret over SSH, are signed in by their Tailscale login. See TailnetServer."""
    try:
        names = json.loads(CONFIG.read_text()).get("tailnet_logins") or []
    except (OSError, ValueError, AttributeError):
        return frozenset()
    return frozenset(n.strip().lower() for n in names if isinstance(n, str) and re.fullmatch(r"[^\s@]+@[^\s@]+", n.strip()))


def tailnet_socket(port: int, folder: Path = session.DIR) -> Path:
    return folder / f"tailnet-{port}.sock"


PROGRESS = ROOT / "data" / "progress.json"
_progress_lock = threading.Lock()


def load_progress() -> dict:
    try:
        return json.load(open(PROGRESS))
    except Exception:
        return {}


def save_progress(sid: str, t: float, d: float):
    with _progress_lock:
        allp = load_progress()
        allp[sid] = {"t": round(t, 1), "d": round(d, 1), "at": round(time.time())}
        PROGRESS.write_text(json.dumps(allp))


# ------------------------------------------------------------------ event log
# Player and app events (play/pause, full screen, stalls, freezes, errors) are appended to
# logs/server.log, so flaky behaviour can be traced afterwards.
EVENT_LOG = ROOT / "logs" / "server.log"
_event_lock = threading.Lock()


def log_event(e: dict):
    clean = lambda v: re.sub(r"\s+", " ", str(v)).strip()[:300]
    try:
        at = float(e.get("at") or time.time() * 1000) / 1000
    except (TypeError, ValueError):
        at = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)) + f".{int(at * 1000) % 1000:03d}"
    msg = " ".join(clean(e[k]) for k in ("ev", "detail") if e.get(k))
    where = []
    if e.get("ep"):
        t = e.get("t")
        where.append(clean(e["ep"]) + (f" @{int(t) // 60}:{t % 60:04.1f}" if isinstance(t, (int, float)) else ""))
    if e.get("fs"):
        where.append("full screen")
    line = f"{stamp} [{'app' if e.get('src') == 'app' else 'player'}] {msg}{' (' + ', '.join(where) + ')' if where else ''}\n"
    EVENT_LOG.parent.mkdir(exist_ok=True)
    with _event_lock, open(EVENT_LOG, "a") as f:
        f.write(line)


# ------------------------------------------------------------------ study tracks on disk

_study = {"stamp": None, "items": []}
_study_lock = threading.Lock()


def study_items() -> list[dict]:
    """Head info of every processed study track (cached by file mtimes)."""
    files = sorted(LIBRARY.glob("*.json"))
    stamp = tuple((p.name, p.stat().st_mtime) for p in files)
    with _study_lock:
        if _study["stamp"] == stamp:
            return _study["items"]
        out = []
        for p in files:
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
            except Exception:
                continue
            out.append({k: d.get(k) for k in ("id", "show", "title", "season", "episode", "kind", "year",
                                                "generated", "jellyfin_id", "source")}
                       | {"lines": len(d.get("lines", [])), "available": Path(d.get("video", "")).exists()})
        out.sort(key=lambda e: (e["show"] or "", e["season"] or 0, e["episode"] or 0))
        _study.update(stamp=stamp, items=out)
        return out


def study_by_path() -> dict:
    return {s["source"]: s for s in study_items() if s.get("source")}


def study_by_jf() -> dict:
    return {s["jellyfin_id"]: s for s in study_items() if s.get("jellyfin_id")}


def link_study(item_id: str, path: str):
    """Remember which Jellyfin item a study track belongs to (for artwork + watched sync)."""
    s = study_by_path().get(path)
    if not s or s.get("jellyfin_id") == item_id:
        return
    p = LIBRARY / f"{s['id']}.json"
    d = json.load(open(p, encoding="utf-8"))
    d["jellyfin_id"] = item_id
    json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------ library views

def _img(item, kind):
    tags = item.get("ImageTags", {})
    if kind in tags:
        return f"/img/{item['Id']}/{kind}?t={tags[kind][:8]}"
    if kind == "Backdrop" and item.get("BackdropImageTags"):
        return f"/img/{item['Id']}/Backdrop?t={item['BackdropImageTags'][0][:8]}"
    if kind == "Thumb" and item.get("ParentThumbItemId"):
        return f"/img/{item['ParentThumbItemId']}/Thumb"
    return None


def _jp(streams):
    return jellyfin._japanese_audio(streams or [])


def show_key(name: str) -> str:
    """'Steel Ball Run: JoJo's…' (Jellyfin) and 'Steel Ball Run - JoJo's…' (file name) -> same key."""
    name = re.sub(r"\s*\(\d{4}\)$", "", name or "")
    return re.sub(r"[^0-9a-z]+", "", name.lower())


def with_played(items: list[dict]) -> list[dict]:
    """Add Jellyfin's watched flag to study tracks that are linked to Jellyfin items."""
    ids = [s["jellyfin_id"] for s in items if s.get("jellyfin_id")]
    if not ids:
        return items
    try:
        res = jellyfin.client().items(ttl=20, Ids=",".join(ids), EnableUserData="true")["Items"]
    except Exception:
        return items
    played = {r["Id"]: r.get("UserData", {}).get("Played", False) for r in res}
    return [s | {"played": played.get(s.get("jellyfin_id"), False)} for s in items]


def library() -> dict:
    c = jellyfin.client()
    items = c.shows_and_movies()
    with ThreadPoolExecutor(8) as ex:
        flags = list(ex.map(c.has_japanese, items))
    ready_by_show = {}
    for s in study_items():
        k = show_key(s["show"])
        ready_by_show[k] = ready_by_show.get(k, 0) + 1
    # link already-processed tracks to their Jellyfin episodes (artwork, watched sync)
    unlinked = {s["show"] for s in study_items() if not s.get("jellyfin_id") and s.get("source")}
    for it in items:
        if it["Type"] == "Series" and show_key(it["Name"]) in {show_key(u) for u in unlinked}:
            by_path = study_by_path()
            for e in c.episodes(it["Id"]):
                if e.get("Path") in by_path:
                    link_study(e["Id"], e["Path"])
        elif it["Type"] == "Movie" and it.get("Path") in study_by_path():
            link_study(it["Id"], it["Path"])
    out = []
    for it, jp in zip(items, flags):
        if not jp:
            continue
        name = show_key(it["Name"])
        out.append({"id": it["Id"], "type": it["Type"], "name": it["Name"], "year": it.get("ProductionYear"),
                    "overview": it.get("Overview", ""), "poster": _img(it, "Primary"),
                    "backdrop": _img(it, "Backdrop"), "library": it.get("_library"),
                    "ready": ready_by_show.get(name, 0),
                    "played": it.get("UserData", {}).get("Played", False),
                    "added": it.get("DateCreated")})
    return {"items": out}


def episode_view(ep, studies_path, studies_jf):
    path = ep.get("Path") or ""
    st = studies_jf.get(ep["Id"]) or studies_path.get(path)
    if st and not st.get("jellyfin_id"):
        threading.Thread(target=link_study, args=(ep["Id"], path), daemon=True).start()
    job = QUEUE.status_for(path) if QUEUE else None
    return {"id": ep["Id"], "index": ep.get("IndexNumber"), "season": ep.get("ParentIndexNumber"),
            "name": ep.get("Name"), "overview": ep.get("Overview", ""),
            "runtime": round((ep.get("RunTimeTicks") or 0) / 1e7), "thumb": _img(ep, "Primary"),
            "played": ep.get("UserData", {}).get("Played", False), "jp": _jp(ep.get("MediaStreams")),
            "path": path, "study": st["id"] if st and st.get("available") else None,
            "job": job if job and job["status"] in ("queued", "running", "failed") else None}


def show(item_id) -> dict:
    c = jellyfin.client()
    it = c.item(item_id)
    sp, sj = study_by_path(), study_by_jf()
    base = {"id": it["Id"], "type": it["Type"], "name": it["Name"], "year": it.get("ProductionYear"),
            "overview": it.get("Overview", ""), "poster": _img(it, "Primary"), "backdrop": _img(it, "Backdrop")}
    if it["Type"] == "Movie":
        base["episodes"] = [episode_view(it, sp, sj)]
        return base
    eps = c.episodes(item_id)
    seasons = {}
    for e in eps:
        key = e.get("SeasonId") or e.get("ParentIndexNumber")
        s = seasons.setdefault(key, {"id": e.get("SeasonId"), "index": e.get("ParentIndexNumber") or 0,
                                     "name": e.get("SeasonName") or f"Season {e.get('ParentIndexNumber')}",
                                     "episodes": []})
        s["episodes"].append(episode_view(e, sp, sj))
    base["seasons"] = sorted(seasons.values(), key=lambda s: s["index"])
    return base


def image(item_id: str, kind: str, width: int):
    IMG_CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f"{item_id}/{kind}/{width}".encode()).hexdigest()
    p = IMG_CACHE / key
    if p.exists():
        return p.read_bytes(), "image/jpeg"
    data, ctype = jellyfin.client().image(item_id, kind, width)
    p.write_bytes(data)
    return data, ctype


# ------------------------------------------------------------------ settings

DEFAULT_JELLYFIN = "http://localhost:8096"


def _server_url(v) -> str:
    return (v if isinstance(v, str) else "").strip().rstrip("/")


def settings_update(saved: dict, body: dict) -> dict:
    """The settings to test and save for a POST /api/settings.

    The saved API key is only ever sent to the server address it was saved with: a request that
    changes the address has to bring the key along. Otherwise anything able to reach this port
    could have the saved key sent to a server of its choosing. Raises ValueError when it doesn't.
    """
    cfg = dict(saved)
    saved_url = _server_url(saved.get("url")) or DEFAULT_JELLYFIN
    cfg["url"] = _server_url(body.get("url")) or saved_url
    key = body.get("api_key")
    key = key.strip() if isinstance(key, str) else ""
    if key:
        cfg["api_key"] = key
    elif cfg["url"] != saved_url and saved.get("api_key"):
        raise ValueError("Paste the API key again to change the server address")
    if isinstance(body.get("user"), str):
        cfg["user"] = body["user"].strip()
    return cfg


# ------------------------------------------------------------------ http

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB), **kw)

    def log_message(self, fmt, *args):
        pass

    def address_string(self):
        return "tailnet" if getattr(self.server, "via_tailnet", False) else super().address_string()

    def parse_request(self):
        self._body_read = False  # per request (_drain)
        return super().parse_request()

    def setup(self):
        super().setup()
        self._peer_uid = None
        if getattr(self.server, "via_tailnet", False):
            try:
                self._peer_uid = peer_uid(self.connection)
            except OSError:
                pass

    def end_headers(self):
        if not self.path.startswith("/img/"):
            self.send_header("Cache-Control", "no-cache")
        if getattr(self, "_give_cookie", False):
            self._give_cookie = False
            secure = "; Secure" if getattr(self, "_remote", False) else ""
            self.send_header("Set-Cookie",
                             f"{session.COOKIE}={self.server.token}; Path=/; HttpOnly; SameSite=Strict{secure}")
        super().end_headers()

    def _local_only(self, file_page=False) -> bool:
        """Answer only this app's own pages. Any website can make the browser send requests to localhost:
        checking Host stops DNS rebinding, and checking Origin stops other sites' requests (a POST to
        /api/settings could otherwise point Jellyfin, and the saved API key, at someone else's server).
        file_page: also take a form from a local file (Origin "null"), which is how bin/kikitori signs a browser in.
        A name in remote_hosts (HTTPS through a proxy on this Mac) counts as this app's own address too.
        On the tailnet socket only a remote_hosts name is taken. Tailscale Serve sends a socket "Host: localhost"
        and the name the phone asked for in X-Forwarded-Host, which it sets itself (replacing any a device sent)."""
        if getattr(self.server, "via_tailnet", False):
            sent = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip().lower()
            host, _, hport = sent.rpartition(":")
            name = sent if sent in self.server.remote_hosts else host if hport == "443" else ""
            origin = self.headers.get("Origin")
            self._remote = True
            if name in self.server.remote_hosts and (origin is None or origin == f"https://{name}"):
                return True
            self._drain()
            self.send_error(403)
            return False
        port = str(self.server.server_address[1])
        sent = (self.headers.get("Host") or "").lower()
        host, _, hport = sent.rpartition(":")
        origin = self.headers.get("Origin")
        remote = getattr(self.server, "remote_hosts", ())
        ok_origins = ({f"http://{h}:{port}" for h in LOCAL_HOSTS} | {f"https://{h}" for h in remote}
                      | ({"null"} if file_page else set()))
        self._remote = sent in remote or (host in remote and hport == "443")
        if ((host in LOCAL_HOSTS and hport == port) or self._remote) and (origin is None or origin in ok_origins):
            return True
        self.send_error(403)
        return False

    def _is_token(self, sent) -> bool:
        token = self.server.token
        return bool(token) and isinstance(sent, str) and hmac.compare_digest(sent.encode(), token.encode())

    def _signed_in(self) -> bool:
        """True if the request carries this run's secret (see session.py): in the X-Kikitori-Token header, or in
        the cookie, which the reply to a request with the header hands out. Other accounts on this Mac can reach
        the port but can't read the secret, so everything except /api/ping needs it.
        On the tailnet socket, a request Tailscale passed on for a listed login is signed in too (_tailnet_login)."""
        self._give_cookie = False
        if self._tailnet_login():
            return True
        cookies = [v for k, _, v in (c.strip().partition("=") for c in (self.headers.get("Cookie") or "").split(";"))
                   if k == session.COOKIE]
        if any(self._is_token(v) for v in cookies):
            return True
        if self._is_token(self.headers.get(session.HEADER)):
            self._give_cookie = True
            return True
        return False

    def _tailnet_login(self) -> bool:
        """True for a request on the tailnet socket that tailscaled (root) handed over for a login in
        tailnet_logins. Serve sets Tailscale-User-Login for the person whose device asked and drops one a device
        sent itself; this account's own programs could write any header, so only root's connections count.
        Like a cookie, the login rides along on every request from the phone, so other websites are kept out:
        changes need this page's own Origin, and other sites may only link to it (a top-level page load)."""
        if not getattr(self.server, "via_tailnet", False) or getattr(self, "_peer_uid", None) != self.server.tailscale_uid:
            return False
        login = (self.headers.get("Tailscale-User-Login") or "").strip().lower()
        if not login or login not in self.server.tailnet_logins:
            return False
        if self.command not in ("GET", "HEAD") and self.headers.get("Origin") is None:
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site == "cross-site" and not (self.command == "GET" and self.headers.get("Sec-Fetch-Mode") == "navigate"
                                         and self.headers.get("Sec-Fetch-Dest") in ("document", None)):
            return False
        return True

    def _drain(self):
        """Read a small request body before refusing, so the client (or the proxy in between) gets the answer
        instead of a connection closed while it was still sending."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if 0 < n <= 1 << 16 and not getattr(self, "_body_read", False):
            self._body_read = True
            self.rfile.read(n)

    def _refuse(self):
        self._drain()
        path = urllib.parse.urlparse(self.path).path
        if path.startswith(("/api/", "/video/", "/img/")) or self.command != "GET":
            return self._json({"error": "This request needs the Kikitori server's secret for this run"}, 401)
        page = ("<!DOCTYPE html><meta charset=utf-8><title>Kikitori</title><body style='font:15px -apple-system,"
                "sans-serif;background:#0d0f14;color:#9aa3b5;display:grid;place-items:center;height:90vh'>"
                + ("<p>Open Kikitori from a device signed in to Tailscale with a login Kikitori lets in "
                   "(<code>tailnet_logins</code>).</p>" if getattr(self.server, "via_tailnet", False) else
                   "<p>Open Kikitori from the Kikitori app, or with <code>bin/kikitori</code>.</p>")).encode()
        self.send_response(401)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def _sign_in(self):
        """POST /session from the page bin/kikitori writes: a form with the secret. Answers with the cookie
        and a page that moves on to the app (a navigation from this origin, so the SameSite cookie goes along)."""
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
        except ValueError:
            n = 0
        self._body_read = True
        form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")) if n > 0 else {}
        if not self._is_token((form.get("token") or [None])[0]):
            return self._refuse()
        page = b"<!DOCTYPE html><meta charset=utf-8><title>Kikitori</title><script>location.replace('/' + location.hash)</script>"
        self._give_cookie = True
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def _body(self):
        self._body_read = True
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _api(self, fn, *args):
        try:
            return self._json(fn(*args))
        except jellyfin.NotConfigured:
            return self._json({"error": "jellyfin-not-configured"}, 409)
        except urllib.error.HTTPError as e:
            return self._json({"error": f"Jellyfin said {e.code}"}, 502)
        except urllib.error.URLError as e:
            return self._json({"error": f"Can't reach Jellyfin ({e.reason})"}, 502)

    def do_HEAD(self):
        if not self._local_only():
            return
        if not self._signed_in():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        return super().do_HEAD()

    def do_GET(self):
        if not self._local_only():
            return
        url = urllib.parse.urlparse(self.path)
        path, qs = url.path, urllib.parse.parse_qs(url.query)
        if path == "/api/ping":
            # with a challenge, prove this server knows the secret so a client can trust it with the secret
            challenge, ans = self.headers.get(session.CHALLENGE), {"ok": True}
            if challenge and len(challenge) <= 128 and self.server.token:
                ans["proof"] = session.proof(self.server.token, challenge)
            return self._json(ans)
        if not self._signed_in():
            return self._refuse()
        if path == "/api/episodes":
            return self._json(with_played(study_items()))
        if path == "/api/settings":
            cfg = jellyfin.load_config()
            return self._json({"url": cfg.get("url") or DEFAULT_JELLYFIN, "user": cfg.get("user", ""),
                               "has_key": bool(cfg.get("api_key"))})
        if path == "/api/library":
            return self._api(library)
        m = re.fullmatch(r"/api/show/([0-9a-f]+)", path)
        if m:
            return self._api(show, m[1])
        if path == "/api/queue":
            return self._json(QUEUE.snapshot())
        if path == "/api/progress":
            return self._json(load_progress())
        m = re.fullmatch(r"/img/([0-9a-f]+)/(Primary|Backdrop|Thumb|Logo)", path)
        if m:
            try:
                data, ctype = image(m[1], m[2], int(qs.get("w", ["600"])[0]))
            except Exception:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.wfile.write(data)
            return
        m = re.fullmatch(r"/api/episode/([a-z0-9-]+)", path)
        if m:
            p = LIBRARY / f"{m[1]}.json"
            return self._file(p, "application/json") if p.exists() else self.send_error(404)
        m = re.fullmatch(r"/video/([a-z0-9-]+)", path)
        if m:
            p = LIBRARY / f"{m[1]}.json"
            if not p.exists():
                return self.send_error(404)
            with open(p, encoding="utf-8") as f:
                video = Path(json.load(f)["video"])
            if not video.exists():
                return self.send_error(404, "video drive not connected")
            return self._file(video, "video/mp4")
        if path.startswith("/api/"):
            return self.send_error(404)
        if "." not in path.rsplit("/", 1)[-1]:  # app routes -> index.html
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._local_only(file_page=path == "/session"):
            return
        if path == "/session":
            return self._sign_in()
        if not self._signed_in():
            return self._refuse()
        body = self._body()
        if path == "/api/log":
            log_event(body if isinstance(body, dict) else {})
            return self._json({"ok": True})
        if path == "/api/settings":
            try:
                cfg = settings_update(jellyfin.load_config(), body if isinstance(body, dict) else {})
            except ValueError as e:
                return self._json({"error": str(e), "need_key": True}, 400)
            try:
                info = jellyfin.Client(cfg).check()
            except jellyfin.NotConfigured:
                return self._json({"error": "Paste an API key"}, 400)
            except Exception as e:
                return self._json({"error": f"Couldn't connect: {e}"}, 400)
            jellyfin.save_config(cfg)
            return self._json({"ok": True, **info})
        if path == "/api/queue":
            ids = body.get("item_ids") or ([body["item_id"]] if body.get("item_id") else [])
            added = []
            for iid in ids:
                try:
                    it = jellyfin.client().item(iid)
                except Exception as e:
                    return self._json({"error": str(e)}, 502)
                if not it.get("Path"):
                    continue
                title = it["Name"] if it["Type"] == "Movie" else \
                    f"{it.get('SeriesName', '')} · S{it.get('ParentIndexNumber', 0):02d}E{it.get('IndexNumber', 0):02d} {it['Name']}"
                added.append(QUEUE.add(it["Path"], title, iid, it.get("SeriesName") or it["Name"]))
            return self._json({"added": added})
        m = re.fullmatch(r"/api/progress/([a-z0-9-]+)", path)
        if m:
            save_progress(m[1], float(body.get("t", 0)), float(body.get("d", 0)))
            return self._json({"ok": True})
        if path == "/api/queue/clear":
            QUEUE.clear_finished()
            return self._json({"ok": True})
        m = re.fullmatch(r"/api/played/([a-z0-9-]+)", path)
        if m:
            s = next((s for s in study_items() if s["id"] == m[1]), None)
            if not s or not s.get("jellyfin_id"):
                return self._json({"ok": False})
            return self._api(lambda: (jellyfin.client().mark_played(s["jellyfin_id"]), {"ok": True})[1])
        return self.send_error(404)

    def do_DELETE(self):
        if not self._local_only():
            return
        if not self._signed_in():
            return self._refuse()
        m = re.fullmatch(r"/api/queue/([0-9a-f]+)", urllib.parse.urlparse(self.path).path)
        if m:
            return self._json({"ok": QUEUE.remove(m[1])})
        return self.send_error(404)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _file(self, p: Path, ctype: str):
        size = p.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m[1]:
                    start = int(m[1])
                    end = int(m[2]) if m[2] else size - 1
                else:
                    start = size - int(m[2])
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        length = end - start + 1
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


class V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


SOL_LOCAL, LOCAL_PEERCRED = 0, 0x001  # macOS: who is on the other end of a unix socket


def peer_uid(sock) -> int:
    raw = sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, 76)  # struct xucred: version, uid, ngroups, groups[16]
    return struct.unpack_from("=II", raw)[1]


class TailnetServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The way in for Tailscale Serve: a unix socket in Kikitori's private folder (0700), so the Mac's other
    accounts can't open it, and a hang-up for any peer but root (tailscaled) and this account. Requests here
    answer only to the remote_hosts names, and a listed Tailscale login stands in for the secret
    (Handler._tailnet_login); the secret works too, which is how the Kikitori app on another Mac gets in."""
    daemon_threads = True
    via_tailnet = True
    tailscale_uid = 0  # tailscaled runs as root

    def __init__(self, path: Path, token: str, remote: tuple[str, ...], logins: frozenset[str]):
        self.token, self.remote_hosts, self.tailnet_logins = token, remote, logins
        super().__init__(str(path), Handler)
        os.chmod(path, 0o600)

    def verify_request(self, request, client_address):
        try:
            return peer_uid(request) in (self.tailscale_uid, os.getuid())
        except OSError:
            return False


def open_tailnet(port: int, token: str, remote: tuple[str, ...], logins: frozenset[str],
                 folder: Path = session.DIR) -> TailnetServer:
    """The tailnet socket for this port, replacing one a stopped server left behind (never anything else)."""
    path = tailnet_socket(port, session.private_dir(folder))
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(st.st_mode):
            raise OSError(errno.EEXIST, f"{path} is in the way (not a socket)")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink(missing_ok=True)
        else:
            raise OSError(errno.EADDRINUSE, f"something is already answering on {path}")
        finally:
            probe.close()
    return TailnetServer(path, token, remote, logins)


def make_server(port: int, token: str, host: str = "127.0.0.1", remote: tuple[str, ...] = ()) -> ThreadingHTTPServer:
    httpd = (V6Server if ":" in host else ThreadingHTTPServer)((host, port), Handler)
    httpd.token = token
    httpd.remote_hosts = remote
    return httpd


def start(port: int, folder: Path = session.DIR) -> list[ThreadingHTTPServer]:
    """Take the port on both loopback addresses, then save a new secret for it.

    "localhost" means ::1 as well as 127.0.0.1 (::1 is tried first), so holding only one would let another
    account answer for localhost:port on the other while this server runs. And the port comes first: a
    second copy started while one is running fails here and leaves the running server's secret alone."""
    servers = [make_server(port, "")]
    try:
        port = servers[0].server_address[1]
        try:
            servers.append(make_server(port, "", "::1"))
        except OSError as e:
            if e.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):  # no IPv6 loopback: nobody can use it
                raise
        token = session.write_token(session.token_file(port, folder))
    except BaseException:
        for httpd in servers:
            httpd.server_close()
        raise
    remote = remote_hosts()
    for httpd in servers:
        httpd.token = token
        httpd.remote_hosts = remote
    logins = tailnet_logins()
    if remote and logins:
        try:
            servers.append(open_tailnet(port, token, remote, logins, folder))
        except OSError as e:  # the Mac and the Air carry on without it
            print(f"Kikitori: no tailnet socket: {e}", flush=True)
    return servers


def main():
    global QUEUE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8097)
    a = ap.parse_args()
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    servers = start(a.port)
    QUEUE = Queue()
    print(f"Kikitori: http://localhost:{a.port} (secret in {session.token_file(a.port)})", flush=True)
    for name in servers[0].remote_hosts:
        print(f"Kikitori: also answering as https://{name} (remote_hosts in {CONFIG})", flush=True)
    for httpd in servers:
        if getattr(httpd, "via_tailnet", False):
            print(f"Kikitori: tailnet socket {httpd.server_address} for {len(httpd.tailnet_logins)} login(s)",
                  flush=True)
    for httpd in servers[1:]:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
