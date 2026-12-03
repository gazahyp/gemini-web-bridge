"""Generate extension icons: rounded gradient tile, cat ears, 4-point Gemini sparkle, small bridge arc."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

OUT = Path(__file__).resolve().parent.parent / "extension" / "icons"
OUT.mkdir(parents=True, exist_ok=True)
S = 512  # master size


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient(size, c1, c2):
    g = Image.new("RGB", (size, size))
    px = g.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * size - 2)
            px[x, y] = lerp(c1, c2, t)
    return g


def sparkle(draw, cx, cy, r, fill):
    # 4-point star with concave sides (Gemini-like)
    import math
    pts = []
    for i in range(64):
        a = i / 64 * 2 * math.pi
        # superellipse-ish astroid: |x|^(2/3)+|y|^(2/3)=r^(2/3)
        x = r * (math.cos(a) ** 3)
        y = r * (math.sin(a) ** 3)
        pts.append((cx + x, cy + y))
    draw.polygon(pts, fill=fill)


def make():
    base = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # cat ears (behind tile, peeking above)
    ears = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ed = ImageDraw.Draw(ears)
    ear_col = (66, 133, 244, 255)
    ed.polygon([(70, 150), (120, 18), (215, 110)], fill=ear_col)
    ed.polygon([(442, 150), (392, 18), (297, 110)], fill=(155, 114, 203, 255))
    ed.polygon([(105, 120), (127, 60), (170, 105)], fill=(255, 205, 225, 255))
    ed.polygon([(407, 120), (385, 60), (342, 105)], fill=(255, 205, 225, 255))
    base.alpha_composite(ears)

    # rounded tile with gradient
    tile = gradient(S, (66, 133, 244), (155, 114, 203)).convert("RGBA")
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((40, 80, S - 40, S - 20), radius=110, fill=255)
    base.paste(tile, (0, 0), mask)

    d = ImageDraw.Draw(base)
    # glow under sparkle
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sparkle(ImageDraw.Draw(glow), S / 2, 250, 128, (255, 255, 255, 140))
    glow = glow.filter(ImageFilter.GaussianBlur(18))
    base.alpha_composite(glow)
    sparkle(d, S / 2, 250, 118, (255, 255, 255, 255))
    # small bridge arc + pillars at the bottom
    d.arc((130, 380, 382, 560), start=200, end=340, fill=(255, 255, 255, 230), width=18)
    d.line((150, 430, 150, 462), fill=(255, 255, 255, 230), width=16)
    d.line((362, 430, 362, 462), fill=(255, 255, 255, 230), width=16)
    d.line((120, 462, 392, 462), fill=(255, 255, 255, 230), width=16)

    for size in (16, 32, 48, 128):
        base.resize((size, size), Image.LANCZOS).save(OUT / f"icon-{size}.png")
    base.save(OUT / "icon-512.png")
    print("ok", OUT)


if __name__ == "__main__":
    make()
