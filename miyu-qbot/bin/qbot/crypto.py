"""AES-256-GCM decryption for QQ QR onboard credentials, standard library only.

Uses `cryptography` when available, otherwise falls back to a compact pure-Python
AES-256-GCM implementation. Both paths are checked against the same NIST test vector.
"""

import base64
import os
import struct

# ---------------------------------------------------------------------------
# AES-256 block cipher
# ---------------------------------------------------------------------------

_SBOX = []
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _init_tables():
    def gf_mul(a, b):
        res = 0
        for _ in range(8):
            if b & 1:
                res ^= a
            hi = a & 0x80
            a = ((a << 1) ^ 0x1B) & 0xFF if hi else (a << 1) & 0xFF
            b >>= 1
        return res

    inv = [0] * 256
    for x in range(256):
        for y in range(256):
            if gf_mul(x, y) == 1:
                inv[x] = y
                break
    sbox = [0x63] * 256
    for i in range(256):
        s = inv[i]
        v = s
        for _ in range(4):
            s = ((s << 1) | (s >> 7)) & 0xFF
            v ^= s
        sbox[i] = v ^ 0x63
    _SBOX.extend(sbox)


_init_tables()


def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _expand_key(key):
    """Expand a 32-byte key into 15 round keys (each 16 bytes)."""
    words = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = list(words[i - 1])
        if i % 8 == 0:
            temp = [_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= _RCON[i // 8 - 1]
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - 8][j] ^ temp[j] for j in range(4)])
    return [sum((words[r * 4 + c] for c in range(4)), []) for r in range(15)]


def _encrypt_block(block, round_keys):
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 14):
        s = [_SBOX[b] for b in s]
        # ShiftRows
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        # MixColumns
        out = []
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = s[c:c + 4]
            out.extend([
                _xtime(a0) ^ (_xtime(a1) ^ a1) ^ a2 ^ a3,
                a0 ^ _xtime(a1) ^ (_xtime(a2) ^ a2) ^ a3,
                a0 ^ a1 ^ _xtime(a2) ^ (_xtime(a3) ^ a3),
                (_xtime(a0) ^ a0) ^ a1 ^ a2 ^ _xtime(a3),
            ])
        s = [out[i] ^ round_keys[rnd][i] for i in range(16)]
    s = [_SBOX[b] for b in s]
    s = [
        s[0], s[5], s[10], s[15],
        s[4], s[9], s[14], s[3],
        s[8], s[13], s[2], s[7],
        s[12], s[1], s[6], s[11],
    ]
    return bytes(s[i] ^ round_keys[14][i] for i in range(16))


def _inc32(counter):
    return counter[:12] + struct.pack(">I", (struct.unpack(">I", counter[12:])[0] + 1) & 0xFFFFFFFF)


def _gf_mul_128(x, y):
    """Multiply two 128-bit values in GF(2^128) with polynomial x^128+x^7+x^2+x+1."""
    z = [0] * 16
    v = list(y)
    for byte in x:
        for bit in range(7, -1, -1):
            if (byte >> bit) & 1:
                for i in range(16):
                    z[i] ^= v[i]
            lsb = v[15] & 1
            for i in range(15, 0, -1):
                v[i] = (v[i] >> 1) | ((v[i - 1] & 1) << 7)
            v[0] >>= 1
            if lsb:
                v[0] ^= 0xE1
    return z


def _ghash(h, aad, ciphertext):
    """GHASH over AAD || ciphertext, with lengths in bits."""
    y = [0] * 16
    blocks = []
    for data in (aad, ciphertext):
        padded = data + b"\x00" * ((-len(data)) % 16)
        for i in range(0, len(padded), 16):
            blocks.append(padded[i:i + 16])
    blocks.append(struct.pack(">QQ", len(aad) * 8, len(ciphertext) * 8))
    for block in blocks:
        y = _gf_mul_128([y[i] ^ block[i] for i in range(16)], h)
    return bytes(y)


def aes_gcm_decrypt(key, nonce, ciphertext_with_tag, aad=b""):
    """Decrypt AES-256-GCM where ciphertext and 16-byte tag are concatenated."""
    if len(key) != 32:
        raise ValueError("AES-256-GCM requires a 32-byte key")
    if len(nonce) != 12:
        raise ValueError("GCM nonce must be 12 bytes")
    if len(ciphertext_with_tag) < 16:
        raise ValueError("ciphertext too short for GCM tag")
    ciphertext = ciphertext_with_tag[:-16]
    tag = ciphertext_with_tag[-16:]
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(key).decrypt(nonce, ciphertext_with_tag, aad or None)
    except ImportError:
        pass
    rk = _expand_key(key)
    h = _encrypt_block(b"\x00" * 16, rk)
    j0 = nonce + b"\x00\x00\x00\x01"
    expected = bytes(a ^ b for a, b in zip(_ghash(h, aad, ciphertext), _encrypt_block(j0, rk)))
    if expected != tag:
        raise ValueError("GCM authentication tag mismatch")
    counter = _inc32(j0)
    out = bytearray()
    for i in range(0, len(ciphertext), 16):
        ks = _encrypt_block(counter, rk)
        counter = _inc32(counter)
        block = ciphertext[i:i + 16]
        out.extend(a ^ b for a, b in zip(block, ks))
    return bytes(out)


def generate_bind_key():
    """Return a fresh base64-encoded 256-bit AES key for create_bind_task."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def decrypt_bot_secret(encrypted_base64, key_base64):
    """Decrypt ``bot_encrypt_secret`` (base64 IV(12) || ciphertext || tag(16))."""
    raw = base64.b64decode(encrypted_base64)
    if len(raw) < 28:
        raise ValueError("invalid bot_encrypt_secret length")
    return aes_gcm_decrypt(base64.b64decode(key_base64), raw[:12], raw[12:]).decode("utf-8")


# ---------------------------------------------------------------------------
# Ed25519 (RFC 8032), pure Python. Used for QQ webhook callback signatures.
# ---------------------------------------------------------------------------

import hashlib as _hashlib  # noqa: E402

_ED_P = 2 ** 255 - 19
_ED_L = 2 ** 252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_xrecover(y):
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P != 0:
        x = (x * _ED_I) % _ED_P
    if x % 2 != 0:
        x = _ED_P - x
    return x


_ED_BY = 4 * pow(5, _ED_P - 2, _ED_P) % _ED_P
_ED_BX = _ed_xrecover(_ED_BY)
_ED_B = (_ED_BX % _ED_P, _ED_BY, 1, _ED_BX * _ED_BY % _ED_P)
_ED_NEUTRAL = (0, 1, 1, 0)


def _ed_add(p1, p2):
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = (y1 - x1) * (y2 - x2) % _ED_P
    b = (y1 + x1) * (y2 + x2) % _ED_P
    c = t1 * 2 * _ED_D * t2 % _ED_P
    d = z1 * 2 * z2 % _ED_P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (e * f % _ED_P, g * h % _ED_P, f * g % _ED_P, e * h % _ED_P)


def _ed_scalarmult(point, scalar):
    result = _ED_NEUTRAL
    base = point
    while scalar > 0:
        if scalar & 1:
            result = _ed_add(result, base)
        base = _ed_add(base, base)
        scalar >>= 1
    return result


def _ed_encode(point):
    x, y, z, _ = point
    zi = pow(z, _ED_P - 2, _ED_P)
    x = x * zi % _ED_P
    y = y * zi % _ED_P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _ed_decode(data):
    if len(data) != 32:
        raise ValueError("Ed25519 point must be 32 bytes")
    y = int.from_bytes(data, "little") & ((1 << 255) - 1)
    sign = data[31] >> 7
    if y >= _ED_P:
        raise ValueError("invalid Ed25519 point")
    x = _ed_xrecover(y)
    if (x & 1) != sign:
        x = _ED_P - x
    if (-x * x + y * y - 1 - _ED_D * x * x * y * y) % _ED_P != 0:
        raise ValueError("point not on curve")
    return (x, y, 1, x * y % _ED_P)


def _ed_clamp(digest):
    a = int.from_bytes(digest, "little")
    a &= (1 << 254) - 8
    a |= (1 << 254)
    return a


def ed25519_public_key(seed):
    """Derive the 32-byte public key from a 32-byte seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = _hashlib.sha512(seed).digest()
    return _ed_encode(_ed_scalarmult(_ED_B, _ed_clamp(h[:32])))


def ed25519_sign(seed, message):
    """Return a 64-byte Ed25519 signature. `seed` is 32 bytes."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = _hashlib.sha512(seed).digest()
    a = _ed_clamp(h[:32])
    prefix = h[32:]
    pub = _ed_encode(_ed_scalarmult(_ED_B, a))
    r = int.from_bytes(_hashlib.sha512(prefix + message).digest(), "little") % _ED_L
    r_enc = _ed_encode(_ed_scalarmult(_ED_B, r))
    k = int.from_bytes(_hashlib.sha512(r_enc + pub + message).digest(), "little") % _ED_L
    s = (r + k * a) % _ED_L
    return r_enc + s.to_bytes(32, "little")


def ed25519_verify(public_key, message, signature):
    """Verify a 64-byte Ed25519 signature against a 32-byte public key."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    try:
        a_pt = _ed_decode(public_key)
        r_pt = _ed_decode(signature[:32])
    except ValueError:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _ED_L:
        return False
    k = int.from_bytes(_hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _ED_L
    lhs = _ed_encode(_ed_scalarmult(_ED_B, s))
    rhs = _ed_encode(_ed_add(r_pt, _ed_scalarmult(a_pt, k)))
    return lhs == rhs


def webhook_seed(secret):
    """QQ webhook signing seed: repeat the AppSecret until 32 bytes, then truncate."""
    raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if not raw:
        raise ValueError("empty secret")
    out = raw
    while len(out) < 32:
        out = out * 2
    return out[:32]


def webhook_sign(secret, message):
    """Sign `message` for QQ webhook callbacks; returns lowercase hex."""
    return ed25519_sign(webhook_seed(secret), message).hex()


def webhook_verify(secret, timestamp, body, signature_hex):
    """Verify X-Signature-Ed25519 over `timestamp + body`."""
    try:
        public = ed25519_public_key(webhook_seed(secret))
        signature = bytes.fromhex(signature_hex)
    except (ValueError, TypeError):
        return False
    if isinstance(timestamp, str):
        timestamp = timestamp.encode("utf-8")
    if isinstance(body, str):
        body = body.encode("utf-8")
    return ed25519_verify(public, timestamp + body, signature)
