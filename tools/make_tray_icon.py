#!/usr/bin/env python3
"""Generate ui/tray-icon.png for PulseWin — stdlib-only (zlib + struct), deterministic.

Design: full-bleed rounded square in the app's dark navy (#0f1420) with a
subtle slate border (#334155) and a bright teal (#2dd4bf) ECG/pulse polyline
across the middle — readable at 16-20 px tray sizes on dark or light taskbars.
Re-run after changing geometry/colors:  python tools/make_tray_icon.py
"""
import math
import struct
import zlib

W = H = 64
HALF = 32.0
RADIUS = 13.0
BG = (15, 20, 32)       # #0f1420 — app window background
BORDER = (51, 65, 85)   # #334155 — subtle outline
TEAL = (45, 212, 191)   # #2dd4bf — brand accent (stat-card accent color)
CORE_R = 3.0            # ECG line half-width at 64 px (thick for 16 px downscale)
GLOW_R = 5.0            # soft glow extent
GLOW_A = 0.30           # glow peak alpha

# ECG waveform (baseline y=36): flat, small dip, QRS spike, flat.
PTS = [(7, 36), (19, 36), (23, 30), (27, 44), (31, 14), (35, 50), (39, 28), (43, 36), (57, 36)]
SEGS = list(zip(PTS, PTS[1:]))


def chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def sd_roundrect(px: float, py: float) -> float:
    """Signed distance to a rounded rectangle centered at origin."""
    qx = abs(px) - (HALF - RADIUS)
    qy = abs(py) - (HALF - RADIUS)
    ax, ay = max(qx, 0.0), max(qy, 0.0)
    outside = math.hypot(ax, ay)
    inside = min(max(qx, qy), 0.0)
    return outside + inside - RADIUS


def dist_polyline(px: float, py: float) -> float:
    best = 1e9
    for (x1, y1), (x2, y2) in SEGS:
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
        d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
        if d < best:
            best = d
    return best


def main() -> None:
    rows = []
    for y in range(H):
        row = bytearray()
        for x in range(W):
            px, py = x + 0.5 - HALF, y + 0.5 - HALF
            sd = sd_roundrect(px, py)
            a = max(0.0, min(1.0, 0.5 - sd))  # anti-aliased shape edge
            cr, cg, cb = BG
            if a > 0.0:
                # border ring near the rounded edge
                if abs(sd) < 1.2:
                    ba = min(1.0, 1.2 - abs(sd))
                    cr = cr + (BORDER[0] - cr) * ba
                    cg = cg + (BORDER[1] - cg) * ba
                    cb = cb + (BORDER[2] - cb) * ba
                # ECG line: soft glow + bright core. PTS are in 0..64 pixel
                # space; px/py are centered (-32..32) — shift before measuring.
                d = dist_polyline(px + HALF, py + HALF)
                if d < GLOW_R:
                    if d <= CORE_R:
                        ta = max(0.0, min(1.0, CORE_R - d + 0.5))
                    else:
                        ta = GLOW_A * (1.0 - (d - CORE_R) / (GLOW_R - CORE_R))
                    cr = cr + (TEAL[0] - cr) * ta
                    cg = cg + (TEAL[1] - cg) * ta
                    cb = cb + (TEAL[2] - cb) * ta
            row += bytes((int(cr), int(cg), int(cb), int(a * 255)))
        rows.append(bytes(row))
    raw = b"".join(b"\x00" + r for r in rows)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    out = str(__import__("pathlib").Path(__file__).resolve().parent.parent / "ui" / "tray-icon.png")
    with open(out, "wb") as f:
        f.write(png)
    print(f"wrote {out} ({len(png)} bytes)")


if __name__ == "__main__":
    main()