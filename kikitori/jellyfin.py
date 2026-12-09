"""Read-mostly Jellyfin client: libraries, shows, episodes, artwork, watched state.

Settings live outside the repo in ~/.config/kikitori/jellyfin.json: {"url", "api_key", "user"}.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import session

CONFIG = Path.home() / ".config" / "kikitori" / "jellyfin.json"
CACHE = Path(__file__).resolve().parent.parent / "data" / "cache"
JAPANESE = {"jpn", "ja", "japanese"}


class NotConfigured(Exception):
    pass


def load_config() -> dict:
    try:
        return json.load(open(CONFIG))
    except Exception:
        return {}


def save_config(cfg: dict):
    session.private_dir(CONFIG.parent)
    CONFIG.write_text(json.dumps(cfg, indent=2))
    CONFIG.chmod(0o600)
    _client.cache_clear()


class Client:
    def __init__(self, cfg: dict):
        if not cfg.get("api_key"):
            raise NotConfigured()
        self.url = (cfg.get("url") or "http://localhost:8096").rstrip("/")
        self.key = cfg["api_key"]
        self.user_name = cfg.get("user")
        self._uid = None
        self._lock = threading.Lock()
        self._mem: dict[str, tuple[float, object]] = {}

    # -------------------------------------------------------------- http
    def _req(self, path, params=None, method="GET", raw=False, timeout=20):
        q = "?" + urllib.parse.urlencode(params, doseq=True) if params else ""
        req = urllib.request.Request(self.url + path + q, method=method,
                                     headers={"Authorization": f'MediaBrowser Client="Kikitori", Device="Mac", '
                                                               f'DeviceId="kikitori", Version="1.1", Token="{self.key}"'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            if raw:
                return data, r.headers.get("Content-Type", "application/octet-stream")
            return json.loads(data) if data else None

    def get(self, path, params=None, ttl=60):
        k = path + json.dumps(params, sort_keys=True)
        hit = self._mem.get(k)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        v = self._req(path, params)
        self._mem[k] = (time.time(), v)
        return v

    def forget(self):
        self._mem.clear()

    # -------------------------------------------------------------- user
    @property
    def uid(self):
        if self._uid:
            return self._uid
        users = self._req("/Users")
        pick = next((u for u in users if self.user_name and u["Name"].lower() == self.user_name.lower()), None)
        pick = pick or next((u for u in users if u.get("Policy", {}).get("IsAdministrator")), users[0])
        self._uid = pick["Id"]
        return self._uid

    def check(self) -> dict:
        info = self._req("/System/Info")
        return {"server": info.get("ServerName"), "version": info.get("Version"), "user_id": self.uid}

    # -------------------------------------------------------------- library
    def views(self):
        return self.get("/UserViews", {"userId": self.uid}, ttl=600)["Items"]

    def items(self, ttl=60, **params):
        return self.get("/Items", {"userId": self.uid, **params}, ttl=ttl)

    def shows_and_movies(self):
        out = []
        for v in self.views():
            ctype = v.get("CollectionType")
            if ctype not in ("tvshows", "movies"):
                continue
            kind = "Series" if ctype == "tvshows" else "Movie"
            fields = "Path,ProductionYear,Overview,ChildCount,DateCreated" + (",MediaStreams" if kind == "Movie" else "")
            res = self.items(ParentId=v["Id"], IncludeItemTypes=kind, Recursive="true", Fields=fields,
                             SortBy="SortName", EnableUserData="true", ImageTypeLimit=1,
                             EnableImageTypes="Primary,Backdrop,Thumb")
            for it in res["Items"]:
                it["_library"] = v["Name"]
            out += res["Items"]
        return out

    def episodes(self, series_id, season_id=None):
        p = {"userId": self.uid, "Fields": "Path,MediaStreams,Overview", "EnableUserData": "true"}
        if season_id:
            p["SeasonId"] = season_id
        return self.get(f"/Shows/{series_id}/Episodes", p, ttl=30)["Items"]

    def seasons(self, series_id):
        return self.get(f"/Shows/{series_id}/Seasons", {"userId": self.uid}, ttl=60)["Items"]

    def item(self, item_id):
        return self.items(ttl=30, Ids=item_id, Fields="Path,MediaStreams,Overview,ProductionYear",
                          EnableUserData="true")["Items"][0]

    def image(self, item_id, kind="Primary", width=400):
        return self._req(f"/Items/{item_id}/Images/{kind}", {"maxWidth": width, "quality": 88}, raw=True)

    def mark_played(self, item_id):
        try:
            self._req(f"/UserPlayedItems/{item_id}", {"userId": self.uid}, method="POST")
        except urllib.error.HTTPError:
            self._req(f"/Users/{self.uid}/PlayedItems/{item_id}", method="POST")
        self.forget()

    # -------------------------------------------------------------- japanese audio
    def has_japanese(self, it) -> bool:
        """Movies: from their streams. Series: from one episode's streams (cached on disk)."""
        if it["Type"] == "Movie":
            return _japanese_audio(it.get("MediaStreams", []))
        CACHE.mkdir(parents=True, exist_ok=True)
        p = CACHE / "japanese_series.json"
        with self._lock:
            cache = json.load(open(p)) if p.exists() else {}
        stamp = str(it.get("ChildCount")) + (it.get("DateCreated") or "")
        hit = cache.get(it["Id"])
        if hit and hit["stamp"] == stamp:
            return hit["jp"]
        res = self.get(f"/Shows/{it['Id']}/Episodes", {"userId": self.uid, "Fields": "MediaStreams", "Limit": 3}, ttl=600)
        jp = any(_japanese_audio(e.get("MediaStreams", [])) for e in res.get("Items", []))
        with self._lock:
            cache = json.load(open(p)) if p.exists() else {}
            cache[it["Id"]] = {"stamp": stamp, "jp": jp}
            p.write_text(json.dumps(cache))
        return jp


def _japanese_audio(streams) -> bool:
    return any(s.get("Type") == "Audio" and (s.get("Language") or "").lower() in JAPANESE for s in streams)


_cached = {"cfg": None, "client": None}


def _client():
    cfg = load_config()
    if _cached["cfg"] != cfg:
        _cached["cfg"] = cfg
        _cached["client"] = Client(cfg) if cfg.get("api_key") else None
    return _cached["client"]


_client.cache_clear = lambda: _cached.update(cfg=None, client=None)


def client() -> Client:
    c = _client()
    if c is None:
        raise NotConfigured()
    return c
