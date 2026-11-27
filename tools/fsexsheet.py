#!/usr/bin/env python3
"""Edit Fixedsys Excelsior glyphs as a PNG sheet.

    python tools/fsexsheet.py export [FSEX.ttx] [-o sheet.png] [--range 0020-007F ...]
    python tools/fsexsheet.py import [FSEX.ttx] [-i sheet.png] [--dry-run]

`export` draws every glyph (or the requested code point ranges) at 1 image
pixel per font pixel and writes the PNG plus a layout file (sheet.png.json).
Edit the PNG in any pixel editor, then `import` it: every glyph whose pixels
changed gets its outline re-traced and written back into the .ttx. Glyphs you
didn't touch are left byte-for-byte alone.

Sheet colours:
    black            ink (any dark pixel inside a cell counts as ink)
    white            inside the advance width, between descent and ascent
    light grey       outside the advance width / below the descent line
    pale yellow      glyph is not pure pixel art (curves or off-grid points);
                     editing it replaces it with a pixel version
    blue             separators and labels (never read back)

Rows hold 32 code points each, labelled with the first code point in hex; an
empty code point is a hatched 8px slot so the columns can be counted. Glyphs
with no code point (alternates, ligature parts) follow, labelled #<glyph id>.

Only the Python standard library is needed.
"""

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import zlib

UNIT = 10          # font units per pixel
TOP = 130          # ascent: top edge of the top row
BOTTOM = -40       # one row below the descent, used by a few glyphs
DESCENT = -30
ROWS = (TOP - BOTTOM) // UNIT
PER_ROW = 32
LABEL_W = 26

# palette indices
INK, PAPER, OUTSIDE, CURVED, SEP, SEP8, LABEL, HATCH = range(8)
PALETTE = [
    (0, 0, 0), (255, 255, 255), (214, 214, 214), (255, 244, 190),
    (200, 216, 240), (140, 170, 220), (30, 60, 160), (232, 238, 248),
]

# ---------------------------------------------------------------- ttx parsing

GLYPH_RE = re.compile(
    r'^    <TTGlyph name="([^"]+)"(?: [^>]*?)?(?:/>[^\n]*|>(?:(?!<TTGlyph ).)*?</TTGlyph>[^\n]*)\n',
    re.M | re.S)
PT_RE = re.compile(r'<pt x="(-?\d+)" y="(-?\d+)" on="([01])"')
MTX_RE = re.compile(r'(<mtx name="([^"]+)" width=")(-?\d+)(" lsb=")(-?\d+)(")')
GLYPHID_RE = re.compile(r'<GlyphID id="(\d+)" name="([^"]+)"/>')
CMAP_RE = re.compile(r'<cmap_format_(?:4|12) platformID="3".*?</cmap_format_(?:4|12)>', re.S)
MAP_RE = re.compile(r'<map code="(0x[0-9a-fA-F]+)" name="([^"]+)"')


class Font:
    def __init__(self, path):
        self.path = path
        with open(path, encoding='utf-8', newline='') as f:
            self.text = f.read()
        glyf = self.text.index('<glyf>')
        self.order = [n for _, n in sorted(
            (int(i), n) for i, n in GLYPHID_RE.findall(self.text))]
        self.gid = {n: i for i, n in enumerate(self.order)}
        self.adv = {m.group(2): int(m.group(3)) for m in MTX_RE.finditer(self.text)}
        self.cmap = {}
        for block in CMAP_RE.findall(self.text):
            for code, name in MAP_RE.findall(block):
                self.cmap.setdefault(int(code, 16), name)
        self.spans = {}
        self.contours = {}
        for m in GLYPH_RE.finditer(self.text, glyf):
            name = m.group(1)
            self.spans[name] = (m.start(), m.end())
            self.contours[name] = [
                [(int(x), int(y), on == '1') for x, y, on in PT_RE.findall(c)]
                for c in re.findall(r'<contour>(.*?)</contour>', m.group(0), re.S)]

    def is_pixel(self, name):
        return all(on and x % UNIT == 0 and y % UNIT == 0
                   for c in self.contours[name] for x, y, on in c)

    def extent(self, name):
        """Left pixel column and width in pixels of a glyph's cell."""
        xs = [x for c in self.contours[name] for x, _, _ in c]
        adv = self.adv.get(name, 0)
        lo = min([0] + xs) // UNIT
        hi = -(-max([adv] + xs) // UNIT)
        return lo, max(hi - lo, 1)


# ------------------------------------------------------------- rasterising

def flatten(contour):
    """Turn a TrueType contour into a polygon (quadratic curves -> segments)."""
    pts = contour
    n = len(pts)
    if not any(on for _, _, on in pts):
        # all off-curve: add implied on-curve midpoints
        pts = [p for i in range(n) for p in (
            ((pts[i][0] + pts[(i + 1) % n][0]) / 2, (pts[i][1] + pts[(i + 1) % n][1]) / 2, True),
            pts[(i + 1) % n])]
        n = len(pts)
    start = next(i for i, p in enumerate(pts) if p[2])
    pts = pts[start:] + pts[:start]
    out = [(pts[0][0], pts[0][1])]
    i = 1
    while i <= n:
        x, y, on = pts[i % n]
        if on:
            out.append((x, y))
            i += 1
            continue
        nx, ny, non = pts[(i + 1) % n]
        if not non:
            nx, ny = (x + nx) / 2, (y + ny) / 2
            step = 1
        else:
            step = 2
        x0, y0 = out[-1]
        for k in range(1, 9):
            t = k / 8
            out.append(((1 - t) ** 2 * x0 + 2 * (1 - t) * t * x + t * t * nx,
                        (1 - t) ** 2 * y0 + 2 * (1 - t) * t * y + t * t * ny))
        i += step
    return out


def rasterize(contours, lo, w):
    """Return a set of (col, row) ink pixels; col 0 = x 0, row 0 = y 0..10."""
    polys = [flatten(c) for c in contours if c]
    ink = set()
    for row in range(BOTTOM // UNIT, TOP // UNIT):
        cy = row * UNIT + UNIT / 2
        xings = []
        for poly in polys:
            for (x0, y0), (x1, y1) in zip(poly, poly[1:] + poly[:1]):
                if (y0 <= cy) != (y1 <= cy):
                    xings.append((x0 + (cy - y0) * (x1 - x0) / (y1 - y0),
                                  1 if y1 > y0 else -1))
        xings.sort()
        wind = 0
        for (xa, d), (xb, _) in zip(xings, xings[1:] + [(None, 0)]):
            wind += d
            if wind and xb is not None:
                for col in range(lo, lo + w):
                    if xa <= col * UNIT + UNIT / 2 < xb:
                        ink.add((col, row))
    return ink


# ------------------------------------------------------------------ tracing

def trace(ink):
    """Outline a pixel set as clockwise (y-up) TrueType contours."""
    edges = set()
    for px, py in ink:
        for e in (((px, py), (px, py + 1)), ((px, py + 1), (px + 1, py + 1)),
                  ((px + 1, py + 1), (px + 1, py)), ((px + 1, py), (px, py))):
            rev = (e[1], e[0])
            if rev in edges:
                edges.remove(rev)
            else:
                edges.add(e)
    out = {}
    for a, b in edges:
        out.setdefault(a, []).append(b)
    contours = []
    while out:
        start = min(out, key=lambda p: (p[1], -p[0]))
        loop = [start]
        prev, cur = None, start
        while True:
            nxt = out[cur]
            if len(nxt) > 1 and prev is not None:
                dx, dy = cur[0] - prev[0], cur[1] - prev[1]
                right = (dy, -dx)
                nxt.sort(key=lambda p: (p[0] - cur[0], p[1] - cur[1]) != right)
            b = nxt.pop(0)
            if not nxt:
                del out[cur]
            prev, cur = cur, b
            if cur == start:
                break
            loop.append(cur)
        # drop points in the middle of straight runs
        simple = []
        for i, p in enumerate(loop):
            a, b = loop[i - 1], loop[(i + 1) % len(loop)]
            if not (a[0] == p[0] == b[0] or a[1] == p[1] == b[1]):
                simple.append(p)
        # start at the lowest, then right-most point (like the hand-made glyphs)
        k = simple.index(min(simple, key=lambda p: (p[1], -p[0])))
        contours.append([(x * UNIT, y * UNIT) for x, y in simple[k:] + simple[:k]])
    contours.sort(key=lambda c: (c[0][1], -c[0][0]))
    return contours


def glyph_xml(name, contours, instructions):
    if not contours:
        return f'    <TTGlyph name="{name}"/><!-- contains no outline data -->\n'
    xs = [x for c in contours for x, _ in c]
    ys = [y for c in contours for _, y in c]
    s = [f'    <TTGlyph name="{name}" xMin="{min(xs)}" yMin="{min(ys)}" '
         f'xMax="{max(xs)}" yMax="{max(ys)}">\n']
    for c in contours:
        s.append('      <contour>\n')
        s += [f'        <pt x="{x}" y="{y}" on="1"/>\n' for x, y in c]
        s.append('      </contour>\n')
    s.append(instructions or '      <instructions><assembly>\n        </assembly></instructions>\n')
    s.append('    </TTGlyph>\n')
    return ''.join(s)


# ---------------------------------------------------------------------- PNG

def write_png(path, w, h, rows):
    raw = b''.join(b'\0' + bytes(r) for r in rows)

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))
    with open(path, 'wb') as f:
        f.write(b'\x89PNG\r\n\x1a\n')
        f.write(chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 3, 0, 0, 0)))
        f.write(chunk(b'PLTE', b''.join(bytes(c) for c in PALETTE)))
        f.write(chunk(b'IDAT', zlib.compress(raw, 9)))
        f.write(chunk(b'IEND', b''))


def read_png(path):
    """Decode a non-interlaced PNG into rows of (r, g, b, a) tuples."""
    with open(path, 'rb') as f:
        data = f.read()
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        sys.exit(f'{path}: not a PNG file')
    pos, idat, plte, trns = 8, [], None, None
    while pos < len(data):
        n, tag = struct.unpack('>I4s', data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if tag == b'IHDR':
            w, h, depth, ctype, _, _, interlace = struct.unpack('>IIBBBBB', body)
        elif tag == b'PLTE':
            plte = [tuple(body[i:i + 3]) for i in range(0, n, 3)]
        elif tag == b'tRNS':
            trns = body
        elif tag == b'IDAT':
            idat.append(body)
    if interlace:
        sys.exit(f'{path}: interlaced PNGs are not supported; save without interlacing')
    chans = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    bpp = max(1, chans * depth // 8)
    stride = (w * chans * depth + 7) // 8
    raw = zlib.decompress(b''.join(idat))
    rows, prev = [], bytearray(stride)
    for y in range(h):
        ft = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ft == 1:
                line[i] = (line[i] + a) & 255
            elif ft == 2:
                line[i] = (line[i] + b) & 255
            elif ft == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if depth < 8:
            bits = ''.join(f'{v:08b}' for v in line)
            vals = [int(bits[i * depth:(i + 1) * depth], 2) for i in range(w * chans)]
        elif depth == 16:
            vals = [line[i] for i in range(0, len(line), 2)]   # high byte
        else:
            vals = list(line)
        px = []
        for x in range(w):
            v = vals[x * chans:(x + 1) * chans]
            if ctype == 3:
                r, g, b = plte[v[0]]
                a = trns[v[0]] if trns and v[0] < len(trns) else 255
                px.append((r, g, b, a))
            elif ctype == 0:
                scale = 255 // ((1 << min(depth, 8)) - 1)
                px.append((v[0] * scale,) * 3 + (255,))
            elif ctype == 4:
                px.append((v[0], v[0], v[0], v[1]))
            elif ctype == 2:
                px.append((v[0], v[1], v[2], 255))
            else:
                px.append(tuple(v))
        rows.append(px)
    return rows


def is_ink(p):
    r, g, b, a = p
    return a >= 128 and r < 96 and g < 96 and b < 96


# ------------------------------------------------------------------ labels

DIGITS = {  # 3x5
    '0': '111101101101111', '1': '010110010010111', '2': '111001111100111',
    '3': '111001111001111', '4': '101101111001001', '5': '111100111001111',
    '6': '111100111101111', '7': '111001001001001', '8': '111101111101111',
    '9': '111101111001111', 'A': '010101111101101', 'B': '110101110101110',
    'C': '011100100100011', 'D': '110101101101110', 'E': '111100110100111',
    'F': '111100110100100', '#': '101111101111101',
}


def draw_label(img, x, y, text):
    for ch in text:
        bits = DIGITS[ch]
        for i, bit in enumerate(bits):
            if bit == '1':
                img[y + i // 3][x + i % 3] = LABEL
        x += 4


# ------------------------------------------------------------------- export

def parse_ranges(ranges):
    out = []
    for r in ranges or []:
        a, _, b = r.partition('-')
        out.append((int(a, 16), int(b or a, 16)))
    return out


def export(font, png, ranges):
    want = parse_ranges(ranges)
    rows = {}
    for cp, name in sorted(font.cmap.items()):
        if name in font.spans and (not want or any(a <= cp <= b for a, b in want)):
            rows.setdefault(cp // PER_ROW * PER_ROW, {})[cp % PER_ROW] = name
    lines = [('%X' % base, [rows[base].get(i) for i in range(PER_ROW)]) for base in sorted(rows)]
    if not want:
        mapped = set(font.cmap.values())
        extra = [n for n in font.order if n in font.spans and n not in mapped]
        for i in range(0, len(extra), PER_ROW):
            lines.append(('#%d' % font.gid[extra[i]], extra[i:i + PER_ROW]))

    # size up the image
    width = 0
    for _, slots in lines:
        width = max(width, LABEL_W + sum((font.extent(n)[1] if n else 8) + 1 for n in slots) + 1)
    height = len(lines) * (ROWS + 1) + 1
    img = [[SEP] * width for _ in range(height)]
    cells = []
    for li, (label, slots) in enumerate(lines):
        top = li * (ROWS + 1) + 1
        draw_label(img, 1, top + (ROWS - 5) // 2, label)
        x = LABEL_W
        for si, name in enumerate(slots):
            if si % 8 == 0:
                for yy in range(top - 1, top + ROWS + 1):
                    img[yy][x] = SEP8
            x += 1
            if name is None:
                for yy in range(top, top + ROWS):
                    for xx in range(x, x + 8):
                        img[yy][xx] = HATCH if (xx + yy) % 4 else SEP
                x += 8
                continue
            lo, w = font.extent(name)
            ink = rasterize(font.contours[name], lo, w)
            pixel = font.is_pixel(name)
            adv = font.adv.get(name, 0) // UNIT
            bits = []
            for r in range(ROWS):
                row = TOP // UNIT - 1 - r
                for c in range(lo, lo + w):
                    on = (c, row) in ink
                    bits.append('1' if on else '0')
                    inside = 0 <= c < adv and row >= DESCENT // UNIT
                    img[top + r][x + c - lo] = (INK if on else
                                                (PAPER if pixel else CURVED) if inside else OUTSIDE)
            cells.append({'glyph': name, 'x': x, 'y': top, 'lo': lo, 'w': w,
                          'orig': ''.join(bits)})
            x += w
    write_png(png, width, height, img)
    with open(png + '.json', 'w') as f:
        json.dump({'ttx': os.path.abspath(font.path), 'top': TOP, 'unit': UNIT,
                   'rows': ROWS, 'cells': cells}, f)
    print(f'wrote {png} ({width}x{height}, {len(cells)} glyph cells) and {png}.json')


# ------------------------------------------------------------------- import

def import_(font, png, dry_run):
    with open(png + '.json') as f:
        layout = json.load(f)
    img = read_png(png)
    edits = {}      # glyph -> bits
    for cell in layout['cells']:
        x, y, w = cell['x'], cell['y'], cell['w']
        bits = ''.join('1' if is_ink(img[y + r][x + c]) else '0'
                       for r in range(ROWS) for c in range(w))
        if bits == cell['orig']:
            continue
        name = cell['glyph']
        if name in edits and edits[name][0] != bits:
            sys.exit(f'{name}: appears more than once on the sheet with different edits')
        edits[name] = (bits, cell)

    changed = {}    # glyph -> new lsb
    text = font.text
    # replace from the end of the file backwards so earlier offsets stay valid
    for name, (bits, cell) in sorted(edits.items(), key=lambda kv: -font.spans[kv[0]][0]):
        lo, w = cell['lo'], cell['w']
        now = rasterize(font.contours[name], lo, w)
        now_bits = ''.join('1' if (c, TOP // UNIT - 1 - r) in now else '0'
                           for r in range(ROWS) for c in range(lo, lo + w))
        if now_bits != cell['orig']:
            print(f'warning: {name} changed in the .ttx since export; overwriting it with the sheet')
        ink = {(lo + i % w, TOP // UNIT - 1 - i // w) for i, b in enumerate(bits) if b == '1'}
        contours = trace(ink)
        a, b = font.spans[name]
        old = text[a:b]
        m = re.search(r'      <instructions>.*?</instructions>\n', old, re.S)
        text = text[:a] + glyph_xml(name, contours, m and m.group(0)) + text[b:]
        changed[name] = min([x for c in contours for x, _ in c] or [0])
    # hmtx comes before glyf, so fix the left side bearings afterwards
    text = MTX_RE.sub(lambda m: m.group(0) if m.group(2) not in changed else
                      f'{m.group(1)}{m.group(3)}{m.group(4)}{changed[m.group(2)]}{m.group(6)}', text)
    if not changed:
        print('no glyphs changed')
        return
    print(f'{len(changed)} glyph(s) changed: ' + ', '.join(sorted(changed)))
    if dry_run:
        print('(dry run: nothing written)')
        return
    with open(font.path, 'w', encoding='utf-8', newline='') as f:
        f.write(text)
    print(f'updated {font.path}')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    e = sub.add_parser('export', help='write a PNG sheet of the glyphs')
    e.add_argument('ttx', nargs='?', default='FSEX.ttx')
    e.add_argument('-o', '--out', default='sheet.png')
    e.add_argument('--range', action='append', metavar='START-END',
                   help='hex code point range to include, e.g. 0020-007F (repeatable)')
    i = sub.add_parser('import', help='write edited sheet pixels back into the .ttx')
    i.add_argument('ttx', nargs='?', default='FSEX.ttx')
    i.add_argument('-i', '--in', dest='png', default='sheet.png')
    i.add_argument('--dry-run', action='store_true', help='report changes without writing')
    args = ap.parse_args()
    font = Font(args.ttx)
    if args.cmd == 'export':
        export(font, args.out, args.range)
    else:
        import_(font, args.png, args.dry_run)


if __name__ == '__main__':
    main()
