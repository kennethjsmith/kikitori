"""Screenshot the player at given times (real Chrome, so HEVC plays). For checking karaoke timing.

usage: uv run python tools/shoot.py <episode-id> <out-dir> <t1> [t2 ...] [--hover WORD_INDEX] [--opts json]
Sends the running server's secret (~/.config/kikitori/token-8097) with every request, once the server has
proved it knows it.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kikitori import session  # noqa: E402

from playwright.sync_api import sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument("ep")
ap.add_argument("out", type=Path)
ap.add_argument("times", nargs="+", type=float)
ap.add_argument("--hover", type=int, default=None, help="pause and hover word #N of the line")
ap.add_argument("--opts", default="{}")
ap.add_argument("--size", default="1600x900")
a = ap.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
W, H = map(int, a.size.split("x"))
if session.main(["check", "8097"]) != 0:  # it says what's wrong
    sys.exit(1)
TOKEN = session.token_file(8097).read_text().strip()

with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome", headless=True, args=["--autoplay-policy=no-user-gesture-required"])
    pg = b.new_page(viewport={"width": W, "height": H}, extra_http_headers={"X-Kikitori-Token": TOKEN})
    pg.add_init_script(f"localStorage.setItem('opts', JSON.stringify(Object.assign({{english:'always'}}, {a.opts})))")
    pg.goto(f"http://localhost:8097/#{a.ep}")
    pg.wait_for_function("document.querySelector('#video').readyState >= 2", timeout=30000)
    info = pg.evaluate("({w: video.videoWidth, h: video.videoHeight, err: video.error && video.error.code})")
    print("video", info)
    for t in a.times:
        pg.evaluate(f"""() => new Promise(r => {{ video.pause(); video.currentTime = {t};
            video.addEventListener('seeked', () => setTimeout(r, 250), {{once: true}}); }})""")
        pg.mouse.move(W - 5, H // 2)
        if a.hover is not None:
            pg.evaluate("document.querySelector('#stage').classList.remove('idle')")
            el = pg.locator(f"#jp .w[data-j='{a.hover}']")
            el.hover()
            pg.wait_for_timeout(200)
        else:
            pg.evaluate("document.querySelector('#stage').classList.add('idle')")
            pg.wait_for_timeout(120)
        state = pg.evaluate("""() => [...document.querySelectorAll('#jp .w')].map(e =>
            (e.classList.contains('now') ? '[' : '') + e.textContent.replace(/\\s/g,'') + (e.classList.contains('now') ? ']' : '') +
            (e.classList.contains('said') ? '✓' : '')).join(' ')""")
        f = a.out / f"t{t:08.2f}.png"
        pg.screenshot(path=str(f))
        print(f"{t:8.2f} {state} -> {f}")
    b.close()
