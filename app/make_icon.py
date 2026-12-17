"""Draw the app icon: 語 over a half-filled karaoke bar, in Jellyfin's purple-to-blue gradient on its navy squircle.

usage: uv run --with pillow python app/make_icon.py app/AppIcon.png
(then copy it to web/icon.png, which the web page uses as its favicon and header logo)
"""
import math
import sys

from PIL import Image, ImageDraw, ImageFont

S = 1024
W8 = "/System/Library/Fonts/ヒラギノ角ゴシック W8.ttc"

# Jellyfin's colours, measured from its app icon: navy ground, gradient running 30° below horizontal
NAVY = (0x00, 0x0B, 0x25)
PURPLE, BLUE = (0xAA, 0x5C, 0xC3), (0x00, 0xA4, 0xDC)
ANGLE = math.radians(30)

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

# macOS icon grid: 824px body centred, flat like Jellyfin's (no shadow or highlight)
ImageDraw.Draw(img).rounded_rectangle((100, 100, 924, 924), 185, fill=NAVY + (255,))

# 語 and the bar's filled part go into one mask, so the gradient runs across both
mask = Image.new("L", (S, S), 0)
md = ImageDraw.Draw(mask)
font = ImageFont.truetype(W8, 440)
bb = md.textbbox((0, 0), "語", font=font)
kw, kh = bb[2] - bb[0], bb[3] - bb[1]
bar_h, gap = 30, 48
x0 = (S - kw) / 2
y0 = (S - (kh + gap + bar_h)) / 2  # centre the character and bar together
md.text((x0 - bb[0], y0 - bb[1]), "語", font=font, fill=255)

# karaoke bar: a dim track the width of the character, filled partway
by = y0 + kh + gap
track = Image.new("RGBA", (S, S), (0, 0, 0, 0))  # separate layer so the translucent track blends instead of punching a hole
ImageDraw.Draw(track).rounded_rectangle((x0, by, x0 + kw, by + bar_h), bar_h // 2, fill=(255, 255, 255, 40))
img.alpha_composite(track)
md.rounded_rectangle((x0, by, x0 + kw * 0.62, by + bar_h), bar_h // 2, fill=255)

# gradient pinned to the drawing: pure purple at its top-left extreme, pure blue at its bottom-right
ux, uy = math.cos(ANGLE), math.sin(ANGLE)
ends = [x * ux + y * uy for x in (x0, x0 + kw) for y in (y0, by + bar_h)]
lo, hi = min(ends), max(ends)
grad = Image.new("RGB", (S, S))
px = grad.load()
for y in range(S):
    for x in range(S):
        t = min(1.0, max(0.0, (x * ux + y * uy - lo) / (hi - lo)))
        px[x, y] = tuple(round(PURPLE[i] + (BLUE[i] - PURPLE[i]) * t) for i in range(3))
img.paste(grad, (0, 0), mask)

img.save(sys.argv[1] if len(sys.argv) > 1 else "AppIcon.png")
