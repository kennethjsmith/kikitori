"""This run's secret: the server answers only requests that carry it.

Any account on the Mac can connect to 127.0.0.1, so reaching the port proves nothing. Each time the server
starts it makes a new random secret and saves it in ~/.config/kikitori/token-<port>, which only your account
can read (folder 0700, file 0600). The Mac app reads it and sends it with the page load; the server answers
with a cookie that carries it on every later request (pages, API, video, artwork). Scripts send it in the
X-Kikitori-Token header; bin/kikitori hands it to a browser through a page in the same private folder.

Nothing sends the secret before the server on the port has proved it knows it: another account could have
taken the port while Kikitori's server wasn't running. The client sends a random challenge to /api/ping and
the server answers with an HMAC of it under the secret (check() below; the app does the same in Swift).

  python -m kikitori.session check [port]    # exit 0: our server; 1: nothing there; 2: something else
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

DIR = Path.home() / ".config" / "kikitori"
HEADER = "X-Kikitori-Token"
COOKIE = "kikitori_token"
CHALLENGE = "X-Kikitori-Challenge"


def token_file(port: int, folder: Path = DIR) -> Path:
    return folder / f"token-{port}"


def private_dir(folder: Path) -> Path:
    """Create the folder if needed and make sure only this account can open it."""
    folder.mkdir(parents=True, exist_ok=True)
    st = folder.stat()
    if st.st_uid != os.getuid():
        raise PermissionError(f"{folder} belongs to another account")
    if st.st_mode & 0o077:
        folder.chmod(0o700)
    return folder


def write_token(path: Path) -> str:
    """Make a new secret, save it where only this account can read it, and return it."""
    private_dir(path.parent)
    token = secrets.token_urlsafe(32)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, token.encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)  # swaps in the new file; never writes through a link left at that name
    return token


def proof(token: str, challenge: str) -> str:
    """The server's answer to a challenge: shows it knows the secret without giving it away."""
    return hmac.new(token.encode(), b"kikitori-proof:" + challenge.encode(), hashlib.sha256).hexdigest()


def check(port: int = 8097, folder: Path = DIR, timeout: float = 2) -> str:
    """Who answers on localhost:port: "mine" (a server that knows this account's secret), "none" (nothing),
    or "other" (something that doesn't, which must not be sent the secret)."""
    challenge = secrets.token_hex(32)
    req = urllib.request.Request(f"http://localhost:{port}/api/ping", headers={CHALLENGE: challenge})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            got = json.loads(r.read(4096)).get("proof")
    except urllib.error.HTTPError:
        return "other"
    except urllib.error.URLError as e:
        return "none" if isinstance(e.reason, ConnectionRefusedError) else "other"
    except (OSError, ValueError, AttributeError):
        return "other"
    try:
        token = token_file(port, folder).read_text().strip()
    except OSError:
        return "other"
    ok = bool(token) and isinstance(got, str) and hmac.compare_digest(got.encode(), proof(token, challenge).encode())
    return "mine" if ok else "other"


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "check" or len(argv) > 2 or (len(argv) == 2 and not argv[1].isdigit()):
        print("usage: python -m kikitori.session check [port]", file=sys.stderr)
        return 64
    port = int(argv[1]) if len(argv) == 2 else 8097
    who = check(port)
    if who == "none":
        print(f"Nothing is answering on port {port}: Kikitori's server isn't running.", file=sys.stderr)
    elif who == "other":
        print(f"Something other than your Kikitori server is answering on port {port}; not sending it the secret.",
              file=sys.stderr)
    return {"mine": 0, "none": 1, "other": 2}[who]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
