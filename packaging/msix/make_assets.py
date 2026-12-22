#!/usr/bin/env python3
"""Generate the package logos in Assets/ from icon-1024.png (needs Pillow).

Re-run only when the icon changes; the results are committed:
    python packaging/msix/make_assets.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
OUT = HERE / "Assets"
SCALES = (100, 125, 150, 200, 400)
TARGETS = (16, 20, 24, 30, 32, 36, 40, 48, 60, 64, 72, 80, 96, 256)
# name: (width, height, share of the height the icon fills)
TILES = {
    "StoreLogo": (50, 50, 1.0),
    "Square44x44Logo": (44, 44, 1.0),
    "Square71x71Logo": (71, 71, 0.7),
    "Square150x150Logo": (150, 150, 0.6),
    "Wide310x150Logo": (310, 150, 0.6),
    "Square310x310Logo": (310, 310, 0.55),
}


def rounded_icon() -> Image.Image:
    icon = Image.open(HERE / "icon-1024.png").convert("RGBA")
    mask = Image.new("L", icon.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, icon.width - 1, icon.height - 1), 210, fill=255)
    icon.putalpha(mask)
    return icon


def main() -> None:
    OUT.mkdir(exist_ok=True)
    icon = rounded_icon()
    for name, (w, h, share) in TILES.items():
        for scale in SCALES:
            cw, ch = round(w * scale / 100), round(h * scale / 100)
            side = round(ch * share)
            canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            canvas.alpha_composite(icon.resize((side, side), Image.LANCZOS),
                                   ((cw - side) // 2, (ch - side) // 2))
            canvas.save(OUT / f"{name}.scale-{scale}.png", optimize=True)
    for size in TARGETS:
        small = icon.resize((size, size), Image.LANCZOS)
        for form in ("", "_altform-unplated", "_altform-lightunplated"):
            small.save(OUT / f"Square44x44Logo.targetsize-{size}{form}.png", optimize=True)


if __name__ == "__main__":
    main()
