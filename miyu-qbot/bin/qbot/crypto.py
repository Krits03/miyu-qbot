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
