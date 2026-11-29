"""Make the program's logo and icons from the logo picture, without any image library.

    .venv\\Scripts\\python.exe tools\\make_icon.py [--preview DIR]

Source: ``assets/logo_source.png`` (the program's logo: clapperboard, screen with a play button,
the family and a swoosh; teal and white on a white background).
Output (familyfilter/web/static):
    logo.png   512 px, transparent background (the page header / favicon: /logo.png)
    icon.ico   FamilyFilm.exe and its window: 256, 64, 48, 40, 32, 24, 20, 16 px (PNG entries)
--preview DIR also writes the sizes over a light and a dark background (preview_light.png, preview_dark.png).

The white page around the logo is removed by a flood fill from the picture's edges over near-white
pixels, so the white INSIDE the logo (play button, family) stays white; the anti-aliased rim gets a
soft alpha ("colour to alpha" against white). Resizing is an exact area average in premultiplied alpha.
"""
from __future__ import annotations

import struct
import sys
import zlib
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "assets" / "logo_source.png"
OUT_DIR = ROOT / "familyfilter" / "web" / "static"
ICO_SIZES = (256, 64, 48, 40, 32, 24, 20, 16)
MARGIN = 0.03                       # free border around the logo, fraction of the side
WHITE_MIN = 232                     # a background pixel: every channel >= this ...
WHITE_SPREAD = 18                   # ... and nearly grey (max - min <= this)
RIM = 2                             # pixels next to the background whose white part becomes transparent


# ----------------------------------------------------------------------------- PNG read / write

def read_png(path: Path) -> tuple[int, int, list[list[int]]]:
    """8-bit RGB / RGBA, non-interlaced PNG -> (w, h, rows of RGBA ints)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, w, h, bpp = 8, [], 0, 0, 3
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        if kind == b"IHDR":
            w, h, depth, ctype, _c, _f, inter = struct.unpack(">IIBBBBB", body)
            if depth != 8 or ctype not in (2, 6) or inter:
                raise ValueError(f"unsupported PNG (depth {depth}, colour type {ctype}, interlace {inter})")
            bpp = 3 if ctype == 2 else 4
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        pos += 12 + ln
    raw = zlib.decompress(b"".join(idat))
    stride = w * bpp
    rows, prev = [], bytearray(stride)
    i = 0
    for _y in range(h):
        ft = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        if ft == 1:
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif ft == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif ft == 3:
            for x in range(stride):
                left = line[x - bpp] if x >= bpp else 0
                line[x] = (line[x] + ((left + prev[x]) >> 1)) & 255
        elif ft == 4:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pred) & 255
        rows.append(line)
        prev = line
    out = []
    for line in rows:
        if bpp == 3:
            px = []
            for x in range(0, stride, 3):
                px += (line[x], line[x + 1], line[x + 2], 255)
            out.append(px)
        else:
            out.append(list(line))
    return w, h, out


def write_png(size_w: int, size_h: int, rows: list[list[int]]) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size_w, size_h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(images: list[tuple[int, bytes]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(images))
    entries, blobs = b"", b""
    offset = 6 + 16 * len(images)
    for size, data in images:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return header + entries + blobs


# ----------------------------------------------------------------------------- background removal

def _is_bg(r, g, b) -> bool:
    return min(r, g, b) >= WHITE_MIN and max(r, g, b) - min(r, g, b) <= WHITE_SPREAD


def remove_background(w: int, h: int, px: list[list[int]]) -> None:
    """Make the white page around the logo transparent, in place (rows of RGBA)."""
    bg = [bytearray(w) for _ in range(h)]
    q = deque()
    for x in range(w):
        q.append((x, 0))
        q.append((x, h - 1))
    for y in range(h):
        q.append((0, y))
        q.append((w - 1, y))
    while q:
        x, y = q.popleft()
        if bg[y][x]:
            continue
        row = px[y]
        if not _is_bg(row[4 * x], row[4 * x + 1], row[4 * x + 2]):
            continue
        bg[y][x] = 1
        if x > 0:
            q.append((x - 1, y))
        if x < w - 1:
            q.append((x + 1, y))
        if y > 0:
            q.append((x, y - 1))
        if y < h - 1:
            q.append((x, y + 1))
    near = [bytearray(w) for _ in range(h)]           # distance to the background, up to RIM
    frontier = [(x, y) for y in range(h) for x in range(w) if bg[y][x]]
    for step in range(1, RIM + 1):
        nxt = []
        for x, y in frontier:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and not bg[ny][nx] and not near[ny][nx]:
                    near[ny][nx] = step
                    nxt.append((nx, ny))
        frontier = nxt
    for y in range(h):
        row, b_row, n_row = px[y], bg[y], near[y]
        for x in range(w):
            i = 4 * x
            if b_row[x]:
                row[i:i + 4] = (0, 0, 0, 0)
            elif n_row[x]:
                r, g, b = row[i], row[i + 1], row[i + 2]
                a = max(255 - r, 255 - g, 255 - b) / 255.0       # colour to alpha against white
                if a <= 0.0:
                    row[i:i + 4] = (0, 0, 0, 0)
                elif a < 1.0:
                    row[i] = max(0, min(255, round(255 - (255 - r) / a)))
                    row[i + 1] = max(0, min(255, round(255 - (255 - g) / a)))
                    row[i + 2] = max(0, min(255, round(255 - (255 - b) / a)))
                    row[i + 3] = round(255 * a)


def crop_square(w: int, h: int, px: list[list[int]]) -> tuple[int, list[list[int]]]:
    """Crop to the visible logo plus MARGIN, centred in a square (transparent padding)."""
    xs0, ys0, xs1, ys1 = w, h, -1, -1
    for y in range(h):
        row = px[y]
        for x in range(w):
            if row[4 * x + 3] > 8:
                xs0, xs1 = min(xs0, x), max(xs1, x)
                ys0, ys1 = min(ys0, y), max(ys1, y)
    cw, ch = xs1 - xs0 + 1, ys1 - ys0 + 1
    side = round(max(cw, ch) * (1 + 2 * MARGIN))
    ox, oy = (side - cw) // 2, (side - ch) // 2
    out = [[0] * (4 * side) for _ in range(side)]
    for y in range(ch):
        src = px[ys0 + y]
        out[oy + y][4 * ox:4 * (ox + cw)] = src[4 * xs0:4 * (xs0 + cw)]
    return side, out


# ----------------------------------------------------------------------------- resize (area average)

def _weights(src: int, dst: int) -> list[list[tuple[int, float]]]:
    scale = src / dst
    res = []
    for d in range(dst):
        a, b = d * scale, (d + 1) * scale
        ws = []
        for s in range(int(a), min(src, int(b) + 1)):
            ov = min(b, s + 1) - max(a, s)
            if ov > 0:
                ws.append((s, ov / scale))
        res.append(ws)
    return res


def resize(side: int, px: list[list[int]], dst: int) -> list[list[int]]:
    """Square RGBA -> dst x dst, exact area average in premultiplied alpha."""
    wts = _weights(side, dst)
    tmp = []
    for row in px:                                   # premultiply + horizontal pass
        pre = []
        for x in range(0, len(row), 4):
            a = row[x + 3] / 255.0
            pre += (row[x] * a, row[x + 1] * a, row[x + 2] * a, row[x + 3])
        line = []
        for ws in wts:
            r = g = b = al = 0.0
            for s, wgt in ws:
                j = 4 * s
                r += pre[j] * wgt
                g += pre[j + 1] * wgt
                b += pre[j + 2] * wgt
                al += pre[j + 3] * wgt
            line += (r, g, b, al)
        tmp.append(line)
    out = []
    n = 4 * dst
    for ws in wts:                                   # vertical pass
        acc = [0.0] * n
        for s, wgt in ws:
            src = tmp[s]
            for k in range(n):
                acc[k] += src[k] * wgt
        row = []
        for x in range(0, n, 4):
            a = acc[x + 3]
            if a <= 0.5:
                row += (0, 0, 0, 0)
            else:
                f = 255.0 / a
                row += (min(255, round(acc[x] * f)), min(255, round(acc[x + 1] * f)), min(255, round(acc[x + 2] * f)),
                        min(255, round(a)))
        out.append(row)
    return out


def over(rows: list[list[int]], bg: tuple[int, int, int]) -> list[list[int]]:
    out = []
    for row in rows:
        r = []
        for x in range(0, len(row), 4):
            a = row[x + 3] / 255.0
            r += (round(row[x] * a + bg[0] * (1 - a)), round(row[x + 1] * a + bg[1] * (1 - a)),
                  round(row[x + 2] * a + bg[2] * (1 - a)), 255)
        out.append(r)
    return out


def preview(sizes: dict, bg: tuple[int, int, int]) -> tuple[int, int, list[list[int]]]:
    """All sizes side by side over ``bg`` (small ones enlarged 4x / 2x with nearest neighbour)."""
    items = []
    for s, rows in sizes.items():
        f = 4 if s <= 32 else 2 if s <= 64 else 1
        big = []
        for row in over(rows, bg):
            line = []
            for x in range(0, len(row), 4):
                line += row[x:x + 4] * f
            big += [list(line) for _ in range(f)]
        items.append((s * f, big))
    h = max(s for s, _ in items) + 20
    w = sum(s for s, _ in items) + 20 * (len(items) + 1)
    canvas = [[*bg, 255] * w for _ in range(h)]
    x0 = 20
    for s, rows in items:
        y0 = (h - s) // 2
        for y in range(s):
            canvas[y0 + y][4 * x0:4 * (x0 + s)] = rows[y]
        x0 += s + 20
    return w, h, canvas


def main(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    pdir = Path(argv[argv.index("--preview") + 1]) if "--preview" in argv else None
    w, h, px = read_png(SRC)
    remove_background(w, h, px)
    side, sq = crop_square(w, h, px)
    big = resize(side, sq, 512)
    sizes = {512: big}
    for s in (256,) + tuple(x for x in ICO_SIZES if x != 256):
        sizes[s] = resize(512, big, s)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "logo.png").write_bytes(write_png(512, 512, big))
    (OUT_DIR / "icon.ico").write_bytes(ico([(s, write_png(s, s, sizes[s])) for s in ICO_SIZES]))
    if pdir:
        pdir.mkdir(parents=True, exist_ok=True)
        show = {s: sizes[s] for s in (256, 64, 48, 32, 24, 16)}
        for name, bg in (("preview_light.png", (243, 244, 246)), ("preview_dark.png", (32, 33, 36))):
            pw, ph, canvas = preview(show, bg)
            (pdir / name).write_bytes(write_png(pw, ph, canvas))
    print(f"wrote logo.png (512) and icon.ico ({len(ICO_SIZES)} sizes) in {OUT_DIR}")


if __name__ == "__main__":
    main()
