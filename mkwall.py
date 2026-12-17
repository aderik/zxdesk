#!/usr/bin/env python3
"""A PNG into the desktop picture: patterns, colours and a name map.

    ./mkwall.py [picture.png] [out.inc] [preview.png]

defaults art/wall.png, src/wall.inc and build/wall-preview.png.

The MSX side of upstream's mkwall.py (ZX Desk 00ea6ac). The Spectrum
shows a 1-bit band out of a RAM bank; screen 2 here has 256 patterns a
third of the screen and nearly all of them are taken (the font twice,
the frame and icon tiles, the grey EDIT letters), so the picture is a
block of cells made of the patterns that are left: WALLCODES, 28 a
third. In return a pattern row has two colours of its own, so the
picture may use colour.

A cell whose pixels are all transparent (alpha below 128) is no cell
of the picture: the desktop's lattice shows there. Every other cell is
mapped to the TMS9918 palette pixel by pixel (transparent pixels are
white); a row with more than two colours keeps its two most frequent
and the rest goes to the nearer of them, which is reported. Equal cells
share a code, a cell per third: the picture refuses with a message when
a third needs more codes than there are.

The picture is centred on the desktop (rows 1 to 22), as WallPaint and
the oracle in msxtest.py place it. No dependency beyond Python: the PNG
reader and writer are here.
"""
import os
import struct
import sys
import zlib

ROOT = os.path.dirname(os.path.abspath(__file__))
COLS, DESKTOP_TOP, DESKTOP_ROWS = 32, 1, 22
T_LATTICE = 0x80
# The free pattern numbers of a third, in the order they are handed out.
# $00 stays free: a zeroed buffer must not show a piece of the picture.
# $01-$0B are the grey EDIT letters (T_DIM, DimLetters), $20-$7F the
# font, $80-$87 the lattice, rule and frame, $88-$97 the icons, $A0-$FF
# the inverted font.
WALLCODES = list(range(0x0C, 0x20)) + list(range(0x98, 0xA0))

# TMS9918 colours 1-15 (0 is transparent and never chosen).
PALETTE = [None, (0, 0, 0), (33, 200, 66), (94, 220, 120), (84, 85, 237), (125, 118, 252),
           (212, 82, 77), (66, 235, 245), (252, 85, 84), (255, 121, 120), (212, 193, 84),
           (230, 206, 128), (33, 176, 59), (201, 91, 186), (204, 204, 204), (255, 255, 255)]
WHITE, GREY = 15, 14


class WallError(Exception):
    pass


# ---- PNG
def read_png(path):
    """(width, height, rows of (r, g, b, a)). 8-bit greyscale, RGB,
    palette (1-8 bits) and alpha types, not interlaced."""
    data = open(path, "rb").read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise WallError(f"{path}: not a PNG")
    pos, idat, plte, trns = 8, b"", None, None
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            plte = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if interlace:
        raise WallError(f"{path}: interlaced PNGs are not read")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    if ctype != 3 and depth != 8:
        raise WallError(f"{path}: {depth}-bit samples; only 8-bit (or a palette) is read")
    bpp = max(1, channels * depth // 8)
    stride = (w * channels * depth + 7) // 8
    raw = zlib.decompress(idat)
    rows, prev = [], bytearray(stride)
    for y in range(h):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        px = []
        for x in range(w):
            if ctype == 3:
                bit = x * depth
                v = (line[bit // 8] >> (8 - depth - bit % 8)) & ((1 << depth) - 1)
                alpha = trns[v] if trns and v < len(trns) else 255
                px.append(plte[v] + (alpha,))
            elif ctype == 0:
                px.append((line[x],) * 3 + (255,))
            elif ctype == 4:
                px.append((line[2 * x],) * 3 + (line[2 * x + 1],))
            elif ctype == 2:
                px.append(tuple(line[3 * x:3 * x + 3]) + (255,))
            else:
                px.append(tuple(line[4 * x:4 * x + 4]))
        rows.append(px)
    return w, h, rows


def write_png(path, w, h, rows):
    """rows of (r, g, b), 8-bit RGB, or of (r, g, b, a), RGBA."""
    ctype = 6 if len(rows[0][0]) == 4 else 2
    raw = b"".join(b"\0" + bytes(c for px in row for c in px) for row in rows)

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


# ---- the conversion
def nearest(rgb):
    return min(range(1, 16), key=lambda i: sum((a - b) ** 2 for a, b in zip(rgb, PALETTE[i])))


def encode_row(colours, notes, where):
    """Eight palette indices: (pattern byte, colour byte), canonical so
    that equal rows compare equal. One colour is pattern 0 in it; with
    two, the higher index is the ink."""
    count = {}
    for c in colours:
        count[c] = count.get(c, 0) + 1
    keep = sorted(count, key=lambda c: (-count[c], c))[:2]
    if len(count) > 2:
        notes.append(f"{where}: {len(count)} colours in a pattern row, kept {keep}")
        colours = [c if c in keep else min(keep, key=lambda k: sum(
            (a - b) ** 2 for a, b in zip(PALETTE[c], PALETTE[k]))) for c in colours]
    if len(keep) == 1:
        return 0, keep[0] << 4 | keep[0]
    lo, hi = sorted(keep)
    return sum(128 >> i for i, c in enumerate(colours) if c == hi), hi << 4 | lo


def convert(w, h, rows):
    """The picture as the ROM wants it: a dict with x, y, w, h (cells),
    map (w*h codes) and thirds: {third: [(code, patterns 8, colours 8)]}."""
    if w % 8 or h % 8:
        raise WallError(f"the picture is {w}x{h} pixels: both must be multiples of 8")
    cw, ch = w // 8, h // 8
    if cw > COLS or ch > DESKTOP_ROWS:
        raise WallError(f"the picture is {cw}x{ch} cells; the desktop is {COLS}x{DESKTOP_ROWS}")
    x0, y0 = (COLS - cw) // 2, DESKTOP_TOP + (DESKTOP_ROWS - ch) // 2
    notes, cells, thirds, codes = [], [], {}, {}
    for cy in range(ch):
        for cx in range(cw):
            px = [rows[cy * 8 + r][cx * 8:cx * 8 + 8] for r in range(8)]
            if all(p[3] < 128 for line in px for p in line):
                cells.append(T_LATTICE)
                continue
            enc = [encode_row([nearest(p[:3]) if p[3] >= 128 else WHITE for p in line],
                              notes, f"cell ({cx}, {cy}) row {r}") for r, line in enumerate(px)]
            key = (bytes(e[0] for e in enc), bytes(e[1] for e in enc))
            third = (y0 + cy) // 8
            used = codes.setdefault(third, {})
            if key not in used:
                used[key] = len(used)
            cells.append((third, key))
    for third, used in codes.items():
        if len(used) > len(WALLCODES):
            raise WallError(f"too many unique cells: the picture's rows in screen third {third} need "
                            f"{len(used)} patterns and a third has {len(WALLCODES)} free "
                            f"($0C-$1F, $98-$9F); simplify the picture or make it smaller")
        thirds[third] = [(WALLCODES[i], pat, col) for (pat, col), i in sorted(used.items(), key=lambda kv: kv[1])]
    tmap = bytes(c if c == T_LATTICE else WALLCODES[codes[c[0]][c[1]]] for c in cells)
    return {"x": x0, "y": y0, "w": cw, "h": ch, "map": tmap, "thirds": thirds, "notes": notes}


def runs(wall):
    """(third, first code, [(patterns, colours)]) for each block of
    consecutive codes: at most two a third, $0C-$1F and $98-$9F."""
    out = []
    for third in sorted(wall["thirds"]):
        for code, pat, col in wall["thirds"][third]:
            if out and out[-1][0] == third and out[-1][1] + len(out[-1][2]) == code:
                out[-1][2].append((pat, col))
            else:
                out.append((third, code, [(pat, col)]))
    return out


def run_bytes(wall):
    """WallRuns as the ROM holds it: third, code, count, the patterns,
    the colours; $FF ends it."""
    b = bytearray()
    for third, code, cells in runs(wall):
        b += bytes((third, code, len(cells)))
        b += b"".join(p for p, _ in cells) + b"".join(c for _, c in cells)
    return bytes(b) + b"\xff"


def hexrow(data):
    return "                defb    " + ",".join(f"${v:02X}" for v in data)


def inc_text(wall, source):
    lines = [f"; Generated by mkwall.py from {source}: do not edit, run ./mkwall.py.",
             f"; {wall['w']}x{wall['h']} cells at ({wall['x']}, {wall['y']}); codes a third: "
             + ", ".join(f"{t}: {len(c)}" for t, c in sorted(wall["thirds"].items())) + f" of {len(WALLCODES)}.",
             f"WALLX           equ     {wall['x']}",
             f"WALLY           equ     {wall['y']}",
             f"WALLW           equ     {wall['w']}",
             f"WALLH           equ     {wall['h']}",
             "; the name map, a row of WALLW codes a desktop row; $80 is the lattice",
             "WallMap:"]
    m = wall["map"]
    lines += [hexrow(m[r * wall["w"]:(r + 1) * wall["w"]]) for r in range(wall["h"])]
    lines += ["; third, first code, count, count*8 pattern bytes, count*8 colour bytes; $FF ends",
              "WallRuns:"]
    for third, code, cells in runs(wall):
        lines.append(hexrow((third, code, len(cells))))
        lines += [hexrow(p) for p, _ in cells]
        lines += [hexrow(c) for _, c in cells]
    lines += ["                defb    $FF", "WALLRUNSEND:", ""]
    return "\n".join(lines)


def preview(wall):
    """The screen as the MSX shows it with IMAGE chosen: the lattice
    (DOTS, grey on white) everywhere, the picture's cells over it."""
    cells = {}
    for third, entries in wall["thirds"].items():
        for code, pat, col in entries:
            cells[(third, code)] = (pat, col)
    dots = (bytes((0xAA, 0x55) * 4), bytes([GREY << 4 | WHITE] * 8))
    img = []
    for y in range(192):
        cy = y // 8
        line = []
        for cx in range(COLS):
            pat, col = dots
            if wall["y"] <= cy < wall["y"] + wall["h"] and wall["x"] <= cx < wall["x"] + wall["w"]:
                code = wall["map"][(cy - wall["y"]) * wall["w"] + cx - wall["x"]]
                if code != T_LATTICE:
                    pat, col = cells[(cy // 8, code)]
            p, c = pat[y % 8], col[y % 8]
            line += [PALETTE[(c >> 4) if p & (128 >> i) else (c & 15)] or PALETTE[WHITE] for i in range(8)]
        img.append(line)
    return img


def make(src, inc=None, prev=None):
    w, h, rows = read_png(src)
    wall = convert(w, h, rows)
    if inc:
        with open(inc, "w") as f:
            f.write(inc_text(wall, os.path.relpath(src, ROOT)))
    if prev:
        write_png(prev, 256, 192, preview(wall))
    return wall


def main(argv):
    src = argv[1] if len(argv) > 1 else os.path.join(ROOT, "art", "wall.png")
    inc = argv[2] if len(argv) > 2 else os.path.join(ROOT, "src", "wall.inc")
    prev = argv[3] if len(argv) > 3 else os.path.join(ROOT, "build", "wall-preview.png")
    try:
        wall = make(src, inc, prev)
    except WallError as e:
        print(f"mkwall: {e}", file=sys.stderr)
        return 1
    for n in wall["notes"]:
        print(f"mkwall: {n}", file=sys.stderr)
    used = sum(len(c) for c in wall["thirds"].values())
    print(f"mkwall: {wall['w']}x{wall['h']} cells at ({wall['x']}, {wall['y']}), {used} patterns "
          f"({', '.join(f'third {t}: {len(c)}/{len(WALLCODES)}' for t, c in sorted(wall['thirds'].items()))}), "
          f"{len(wall['map']) + len(run_bytes(wall))} ROM bytes of data; {inc}, {prev}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
