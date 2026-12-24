"""Minimal QR Code generator (byte mode, EC level M), standard library only.

Supports versions 1..10 (up to ~213 bytes), enough for the QQ connect URL.
Produces a boolean matrix; also renders to terminal ASCII or SVG.
"""

# EC level M: (total codewords, [ec per block, data per block] * num blocks)
# For versions 1..10 with byte mode and EC level M (ISO/IEC 18004 Table 9).
_SPEC = {
    1: (26, [(10, 16)]),
    2: (44, [(16, 28)]),
    3: (70, [(26, 44)]),
    4: (100, [(18, 32)] * 2),
    5: (134, [(24, 43)] * 2),
    6: (172, [(16, 27)] * 4),
    7: (196, [(18, 31)] * 4),
    8: (242, [(22, 38)] * 2 + [(22, 39)] * 2),
    9: (292, [(22, 36)] * 3 + [(22, 37)] * 2),
    10: (346, [(26, 43)] * 4 + [(26, 44)]),
}

_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}

# GF(256) tables for Reed-Solomon (primitive polynomial 0x11D)
_EXP = [0] * 512
_LOG = [0] * 256
_v = 1
for _i in range(255):
    _EXP[_i] = _v
    _LOG[_v] = _i
    _v <<= 1
    if _v & 0x100:
        _v ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a, b):
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_poly(degree):
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        root = _EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data, ec_len):
    poly = _rs_poly(ec_len)
    res = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = res[i]
        if factor:
            for j in range(1, len(poly)):
                res[i + j] ^= _gf_mul(poly[j], factor)
    return res[len(data):]


def _format_bits(version, ec_level=0):
    """EC level M = 0b00; format info (15 bits) with BCH and mask 0x5412."""
    data = (ec_level << 3)  # mask pattern 0
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ (0x537 if (rem >> 9) & 1 else 0)
    bits = ((data << 10) | rem) ^ 0x5412
    return [(bits >> i) & 1 for i in range(14, -1, -1)]


def _version_bits(version):
    if version < 7:
        return None
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ (0x1F25 if (rem >> 11) & 1 else 0)
    return ((version << 12) | rem)


def encode(text):
    """Return a version/byte-mode QR matrix for `text` (bytes or str)."""
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    version = None
    for v in range(1, 11):
        total, blocks = _SPEC[v]
        char_count_bits = 8 if v <= 9 else 16
        capacity = sum(d for _, d in blocks)
        if 4 + char_count_bits + len(data) * 8 <= capacity * 8:
            version = v
            break
    if version is None:
        raise ValueError("QR payload too long (max ~213 bytes)")

    total, blocks = _SPEC[version]
    char_count_bits = 8 if version <= 9 else 16
    bits = [(0b0100 >> i) & 1 for i in range(3, -1, -1)]  # byte mode
    bits += [(len(data) >> i) & 1 for i in range(char_count_bits - 1, -1, -1)]
    for byte in data:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]
    capacity = sum(d for _, d in blocks) * 8
    bits += [0] * min(4, capacity - len(bits))
    while len(bits) % 8:
        bits.append(0)
    codewords = [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    while len(codewords) < capacity // 8:
        codewords.append(pad[(len(codewords) - len(data) - 2) % 2])

    # Split into blocks, compute EC, interleave
    data_blocks, ec_blocks, pos = [], [], 0
    for ec_len, data_len in blocks:
        blk = codewords[pos:pos + data_len]
        pos += data_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_len))
    final = []
    max_data = max(len(b) for b in data_blocks)
    for i in range(max_data):
        for blk in data_blocks:
            if i < len(blk):
                final.append(blk[i])
    max_ec = max(len(b) for b in ec_blocks)
    for i in range(max_ec):
        for blk in ec_blocks:
            if i < len(blk):
                final.append(blk[i])
    assert len(final) == total

    # Build matrix
    size = version * 4 + 17
    matrix = [[None] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_fn(r, c, val):
        if 0 <= r < size and 0 <= c < size:
            matrix[r][c] = val
            reserved[r][c] = True

    def finder(top, left):
        for r in range(-1, 8):
            for c in range(-1, 8):
                val = 0 <= r <= 6 and 0 <= c <= 6 and (
                    r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)
                )
                set_fn(top + r, left + c, val)

    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)
    # Timing patterns
    for i in range(8, size - 8):
        set_fn(6, i, i % 2 == 0)
        set_fn(i, 6, i % 2 == 0)
    # Alignment patterns
    for r in _ALIGN[version]:
        for c in _ALIGN[version]:
            if (r <= 8 and c <= 8) or (r <= 8 and c >= size - 9) or (r >= size - 9 and c <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_fn(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
    # Reserve format info areas
    for i in range(9):
        set_fn(8, i, False)
        set_fn(i, 8, False)
    for i in range(8):
        set_fn(8, size - 1 - i, False)
        set_fn(size - 1 - i, 8, False)
    set_fn(8, 8, True)
    # Dark module
    set_fn(size - 8, 8, True)
    # Version info
    vbits = _version_bits(version)
    if vbits is not None:
        for i in range(18):
            bit = (vbits >> i) & 1
            a = size - 11 + i % 3
            b = i // 3
            set_fn(a, b, bit)
            set_fn(b, a, bit)

    # Place data bits (zigzag, mask 0: (r+c)%2 == 0)
    bit_stream = []
    for byte in final:
        bit_stream += [(byte >> i) & 1 for i in range(7, -1, -1)]
    idx = 0
    col = size - 1
    while col >= 1:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if ((size - 1 - col) // 2) % 2 == 0 else range(size)
        for r in rows:
            for c in (col, col - 1):
                if not reserved[r][c]:
                    bit = bit_stream[idx] if idx < len(bit_stream) else 0
                    idx += 1
                    if (r + c) % 2 == 0:
                        bit ^= 1
                    matrix[r][c] = bool(bit)
        col -= 2

    # Format info
    fmt = _format_bits(version)
    for i in range(6):
        matrix[8][i] = bool(fmt[i])
    matrix[8][7] = bool(fmt[6])
    matrix[8][8] = bool(fmt[7])
    matrix[7][8] = bool(fmt[8])
    for i in range(9, 15):
        matrix[14 - i][8] = bool(fmt[i])
    for i in range(8):
        matrix[size - 1 - i][8] = bool(fmt[i])
    for i in range(7, 15):
        matrix[8][size - 15 + i] = bool(fmt[i])
    return matrix


def to_ascii(matrix, invert=True):
    """Render to terminal as half-block characters."""
    size = len(matrix)
    lines = []
    for r in range(0, size, 2):
        row = []
        for c in range(size):
            top = matrix[r][c]
            bot = matrix[r + 1][c] if r + 1 < size else False
            if invert:
                top, bot = not top, not bot
            row.append(" " if top and bot else "▀" if top else "▄" if bot else "█")
        lines.append("".join(row))
    return "\n".join(lines)


def to_svg(matrix, scale=6, margin=4):
    """Render to a standalone SVG string."""
    size = len(matrix)
    dim = (size + margin * 2) * scale
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="{0}" height="{0}" '
             'viewBox="0 0 {0} {0}">'.format(dim),
             '<rect width="100%" height="100%" fill="#fff"/>']
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                parts.append('<rect x="{}" y="{}" width="{}" height="{}" fill="#000"/>'.format(
                    (c + margin) * scale, (r + margin) * scale, scale, scale))
    parts.append("</svg>")
    return "".join(parts)
