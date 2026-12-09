"""This run's secret: the server answers only requests that carry it.

Any account on the Mac can connect to 127.0.0.1, so reaching the port proves nothing. Each time the server
starts it makes a new random secret and saves it in ~/.config/kikitori/token-<port>, which only your account
can read (folder 0700, file 0600). The Mac app reads it and sends it with the page load; the server answers
with a cookie that carries it on every later request (pages, API, video, artwork). Scripts send it in the
X-Kikitori-Token header; bin/kikitori hands it to a browser through a page in the same private folder.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

DIR = Path.home() / ".config" / "kikitori"
HEADER = "X-Kikitori-Token"
COOKIE = "kikitori_token"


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
