"""A small QR code encoder (ISO/IEC 18004, model 2): byte mode, error correction level M, versions 1 to 20.
Standard library only. For the pairing code `ampi-phone pair` shows (docs/COMPANION.md).

    matrix(b"text")   -> rows of booleans (True = dark), without the quiet zone
    terminal(rows)    -> lines to print (two rows per line, dark on light, with the quiet zone)
    pgm(rows)         -> a P5 image (tests)
"""

from __future__ import annotations

# Level M, per version: (EC codewords per block, [(blocks, data codewords per block), ...]).
_BLOCKS = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
    6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]), 11: (30, [(1, 50), (4, 51)]), 12: (22, [(6, 36), (2, 37)]),
    13: (22, [(8, 37), (1, 38)]), 14: (24, [(4, 40), (5, 41)]), 15: (24, [(5, 41), (5, 42)]),
    16: (28, [(7, 45), (3, 46)]), 17: (28, [(10, 46), (1, 47)]), 18: (26, [(9, 43), (4, 44)]),
    19: (26, [(3, 44), (11, 45)]), 20: (26, [(3, 41), (13, 42)]),
}
_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46],
    10: [6, 28, 50], 11: [6, 30, 54], 12: [6, 32, 58], 13: [6, 34, 62], 14: [6, 26, 46, 66], 15: [6, 26, 48, 70],
    16: [6, 26, 50, 74], 17: [6, 30, 54, 78], 18: [6, 30, 56, 82], 19: [6, 30, 58, 86], 20: [6, 34, 62, 90],
}
_FORMAT_M = 0  # the two error correction bits of level M (L = 1, M = 0, Q = 3, H = 2)

# GF(256), primitive polynomial x^8 + x^4 + x^3 + x^2 + 1.
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _generator(n: int) -> list[int]:
    """(x - a^0)(x - a^1)...(x - a^(n-1)), highest power first."""
    g = [1]
    for i in range(n):
        nxt = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            nxt[j] ^= c
            nxt[j + 1] ^= _mul(c, _EXP[i])
        g = nxt
    return g


def ec_codewords(data: list[int], n: int) -> list[int]:
    """The Reed-Solomon remainder of data * x^n."""
    g = _generator(n)
    rem = [0] * n
    for d in data:
        f = d ^ rem[0]
        rem = rem[1:] + [0]
        if f:
            for j in range(n):
                rem[j] ^= _mul(g[j + 1], f)
    return rem


def _data_capacity(version: int) -> int:
    return sum(b * d for b, d in _BLOCKS[version][1])


def _codewords(text: bytes) -> tuple[int, list[int]]:
    for version in _BLOCKS:
        count_bits = 8 if version < 10 else 16
        cap = _data_capacity(version)
        if 4 + count_bits + 8 * len(text) <= cap * 8:
            break
    else:
        raise ValueError("too long for a QR code here")
    bits: list[int] = []

    def put(v: int, n: int) -> None:
        bits.extend((v >> i) & 1 for i in range(n - 1, -1, -1))

    put(0b0100, 4)
    put(len(text), count_bits)
    for b in text:
        put(b, 8)
    put(0, min(4, cap * 8 - len(bits)))
    put(0, (-len(bits)) % 8)
    data = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(data) < cap:
        data.append(pad)
        pad ^= 0xEC ^ 0x11
    # Split into blocks, add each block's error correction, interleave.
    ecn, groups = _BLOCKS[version]
    blocks, at = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(data[at:at + size])
            at += size
    ecs = [ec_codewords(b, ecn) for b in blocks]
    out = [b[i] for i in range(max(map(len, blocks))) for b in blocks if i < len(b)]
    out += [e[i] for i in range(ecn) for e in ecs]
    return version, out


def _bch_format(mask: int) -> int:
    data = (_FORMAT_M << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


_MASKS = [
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
]


class _Grid:
    def __init__(self, version: int):
        self.version = version
        self.size = 17 + 4 * version
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.fixed = [[False] * self.size for _ in range(self.size)]

    def set(self, x: int, y: int, dark: bool) -> None:
        self.dark[y][x] = dark
        self.fixed[y][x] = True

    def functions(self) -> None:
        n = self.size
        for i in range(n):
            self.set(6, i, i % 2 == 0)
            self.set(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        d = max(abs(dx), abs(dy))
                        self.set(x, y, d not in (2, 4))
        pos = _ALIGN[self.version]
        for i, ax in enumerate(pos):
            for j, ay in enumerate(pos):
                if (i, j) in ((0, 0), (0, len(pos) - 1), (len(pos) - 1, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.set(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
        self.format_bits(0)  # reserves the area; drawn for real once the mask is chosen
        if self.version >= 7:
            bits = _bch_version(self.version)
            for i in range(18):
                b = (bits >> i) & 1 == 1
                a, c = n - 11 + i % 3, i // 3
                self.set(a, c, b)
                self.set(c, a, b)

    def format_bits(self, mask: int) -> None:
        n, bits = self.size, _bch_format(mask)

        def bit(i: int) -> bool:
            return (bits >> i) & 1 == 1

        for i in range(6):
            self.set(8, i, bit(i))
        self.set(8, 7, bit(6))
        self.set(8, 8, bit(7))
        self.set(7, 8, bit(8))
        for i in range(9, 15):
            self.set(14 - i, 8, bit(i))
        for i in range(8):
            self.set(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.set(8, n - 15 + i, bit(i))
        self.set(8, n - 8, True)  # always dark

    def place(self, codewords: list[int]) -> None:
        n, i, total = self.size, 0, len(codewords) * 8
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = n - 1 - vert if upward else vert
                    if not self.fixed[y][x] and i < total:
                        self.dark[y][x] = (codewords[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1
            right -= 2

    def masked(self, mask: int) -> list[list[bool]]:
        f = _MASKS[mask]
        return [[d != (not self.fixed[y][x] and f(x, y)) for x, d in enumerate(row)] for y, row in enumerate(self.dark)]


def _penalty(m: list[list[bool]]) -> int:
    n, score = len(m), 0
    lines = m + [list(c) for c in zip(*m)]
    for line in lines:  # runs of 5 or more
        run, last = 0, None
        for v in line:
            if v == last:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run, last = 1, v
        if run >= 5:
            score += run - 2
    for y in range(n - 1):  # 2x2 blocks
        for x in range(n - 1):
            if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                score += 3
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = pat1[::-1]
    for line in lines:  # finder-like patterns
        for i in range(len(line) - 10):
            if line[i:i + 11] in (pat1, pat2):
                score += 40
    dark = sum(map(sum, m))
    score += abs(dark * 20 - n * n * 10) // (n * n) * 10
    return score


def matrix(text: bytes) -> list[list[bool]]:
    version, codewords = _codewords(text)
    g = _Grid(version)
    g.functions()
    g.place(codewords)
    best = None
    for mask in range(8):
        g.format_bits(mask)
        m = g.masked(mask)
        p = _penalty(m)
        if best is None or p < best[0]:
            best = (p, m)
    return best[1]


def terminal(m: list[list[bool]], quiet: int = 4) -> list[str]:
    """Dark on light whatever the terminal's colours: ANSI black on white, two rows of modules per character."""
    n = len(m) + 2 * quiet

    def dark(x: int, y: int) -> bool:
        x, y = x - quiet, y - quiet
        return 0 <= x < len(m) and 0 <= y < len(m) and m[y][x]

    lines = []
    for y in range(0, n, 2):
        row = "".join({(False, False): " ", (True, False): "▀", (False, True): "▄", (True, True): "█"}[
            (dark(x, y), dark(x, y + 1) if y + 1 < n else False)] for x in range(n))
        lines.append("\x1b[30;107m" + row + "\x1b[0m")
    return lines


def pgm(m: list[list[bool]], scale: int = 4, quiet: int = 4) -> bytes:
    n = (len(m) + 2 * quiet) * scale
    px = bytearray(b"\xff" * n * n)
    for y, row in enumerate(m):
        for x, d in enumerate(row):
            if d:
                for dy in range(scale):
                    start = ((y + quiet) * scale + dy) * n + (x + quiet) * scale
                    px[start:start + scale] = b"\x00" * scale
    return f"P5 {n} {n} 255\n".encode() + bytes(px)
