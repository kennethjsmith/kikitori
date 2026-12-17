"""Home-screen icons for phones, from the app icon (web/icon.png, the Mac's squircle with transparent margins).

Phones round the corners themselves, so these are the icon's body cropped to a full square, with the navy
filled into the corners. The artwork sits well inside the middle 80%, so the 512 one is also fine as "maskable".

    uv run --with pillow python tools/make_web_icons.py
"""
from pathlib import Path

from PIL import Image

WEB = Path(__file__).resolve().parent.parent / "web"
src = Image.open(WEB / "icon.png").convert("RGBA")
body = src.crop((100, 100, 924, 924))  # the 824 px squircle on the 1024 macOS grid (app/make_icon.py)
navy = body.getpixel((body.width // 2, 40))
flat = Image.new("RGBA", body.size, navy[:3] + (255,))
flat.alpha_composite(body)
for size, name in ((180, "icon-180.png"), (192, "icon-192.png"), (512, "icon-512.png")):
    flat.convert("RGB").resize((size, size), Image.LANCZOS).save(WEB / name, optimize=True)
    print("wrote", WEB / name)
print("background", "#%02x%02x%02x" % navy[:3])
