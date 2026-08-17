"""115 下载直链接口的请求/响应编码（俗称 m115）。

115 的直链接口不接受明文参数：请求体是一段用随机 16 字节会话密钥做 XOR、
再用固定公钥做 PKCS#1 v1.5 加密的 base64，响应同样要用这把会话密钥还原。
明文调用只会得到「参数错误」。这里是该编码的直译实现，除了本模块，
其它地方不需要知道它的存在。
"""

import base64
import os

# 预计算的 XOR 密钥材料，取值来自 115 客户端，不能改动。
_XOR_KEY_SEED = bytes([
    0xF0, 0xE5, 0x69, 0xAE, 0xBF, 0xDC, 0xBF, 0x8A,
    0x1A, 0x45, 0xE8, 0xBE, 0x7D, 0xA6, 0x73, 0xB8,
    0xDE, 0x8F, 0xE7, 0xC4, 0x45, 0xDA, 0x86, 0xC4,
    0x9B, 0x64, 0x8B, 0x14, 0x6A, 0xB4, 0xF1, 0xAA,
    0x38, 0x01, 0x35, 0x9E, 0x26, 0x69, 0x2C, 0x86,
    0x00, 0x6B, 0x4F, 0xA5, 0x36, 0x34, 0x62, 0xA6,
    0x2A, 0x96, 0x68, 0x18, 0xF2, 0x4A, 0xFD, 0xBD,
    0x6B, 0x97, 0x8F, 0x4D, 0x8F, 0x89, 0x13, 0xB7,
    0x6C, 0x8E, 0x93, 0xED, 0x0E, 0x0D, 0x48, 0x3E,
    0xD7, 0x2F, 0x88, 0xD8, 0xFE, 0xFE, 0x7E, 0x86,
    0x50, 0x95, 0x4F, 0xD1, 0xEB, 0x83, 0x26, 0x34,
    0xDB, 0x66, 0x7B, 0x9C, 0x7E, 0x9D, 0x7A, 0x81,
    0x32, 0xEA, 0xB6, 0x33, 0xDE, 0x3A, 0xA9, 0x59,
    0x34, 0x66, 0x3B, 0xAA, 0xBA, 0x81, 0x60, 0x48,
    0xB9, 0xD5, 0x81, 0x9C, 0xF8, 0x6C, 0x84, 0x77,
    0xFF, 0x54, 0x78, 0x26, 0x5F, 0xBE, 0xE8, 0x1E,
    0x36, 0x9F, 0x34, 0x80, 0x5C, 0x45, 0x2C, 0x9B,
    0x76, 0xD5, 0x1B, 0x8F, 0xCC, 0xC3, 0xB8, 0xF5,
])

_XOR_CLIENT_KEY = bytes([
    0x78, 0x06, 0xAD, 0x4C, 0x33, 0x86, 0x5D, 0x18,
    0x4C, 0x01, 0x3F, 0x46,
])

_RSA_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"
    "36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"
    "8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
_RSA_E = 0x10001
_KEY_LENGTH = _RSA_N.bit_length() // 8

KEY_SIZE = 16


def generate_key() -> bytes:
    """Return a fresh session key; one per request, never reused."""
    return os.urandom(KEY_SIZE)


def _derive_xor_key(seed: bytes, size: int) -> bytes:
    key = bytearray(size)
    for i in range(size):
        key[i] = (seed[i] + _XOR_KEY_SEED[size * i]) & 0xFF
        key[i] ^= _XOR_KEY_SEED[size * (size - i - 1)]
    return bytes(key)


def _xor_transform(data: bytearray, key: bytes) -> None:
    """XOR ``data`` in place; the first ``len(data) % 4`` bytes restart the key."""
    size = len(data)
    mod = size % 4
    for i in range(mod):
        data[i] ^= key[i % len(key)]
    for i in range(mod, size):
        data[i] ^= key[(i - mod) % len(key)]


def _rsa_encrypt(data: bytes) -> bytes:
    out = bytearray()
    for start in range(0, len(data), _KEY_LENGTH - 11):
        chunk = data[start:start + _KEY_LENGTH - 11]
        pad_size = _KEY_LENGTH - len(chunk) - 3
        padding = bytes((byte % 0xFF) + 0x01 for byte in os.urandom(pad_size))
        block = b"\x00\x02" + padding + b"\x00" + chunk
        cipher = pow(int.from_bytes(block, "big"), _RSA_E, _RSA_N)
        out += cipher.to_bytes(_KEY_LENGTH, "big")
    return bytes(out)


def _rsa_decrypt(data: bytes) -> bytes:
    out = bytearray()
    for start in range(0, len(data), _KEY_LENGTH):
        chunk = data[start:start + _KEY_LENGTH]
        plain = pow(int.from_bytes(chunk, "big"), _RSA_E, _RSA_N)
        # 与参考实现一致：按大整数取字节，前导零自然消失，
        # 因此填充分隔符是第一个不在开头的 0x00。
        raw = plain.to_bytes((plain.bit_length() + 7) // 8, "big")
        separator = raw.find(b"\x00", 1)
        if separator < 0:
            raise ValueError("115 直链响应的填充格式异常")
        out += raw[separator + 1:]
    return bytes(out)


def encode(payload: bytes, key: bytes) -> str:
    """Encode a request body for the 115 direct-link endpoints."""
    body = bytearray(payload)
    _xor_transform(body, _derive_xor_key(key, 4))
    body.reverse()
    _xor_transform(body, _XOR_CLIENT_KEY)
    return base64.b64encode(_rsa_encrypt(bytes(key) + bytes(body))).decode()


def decode(payload: str, key: bytes) -> bytes:
    """Decode a direct-link response produced for ``key``."""
    data = _rsa_decrypt(base64.b64decode(payload))
    if len(data) < KEY_SIZE:
        raise ValueError("115 直链响应长度异常")
    body = bytearray(data[KEY_SIZE:])
    _xor_transform(body, _derive_xor_key(data[:KEY_SIZE], 12))
    body.reverse()
    _xor_transform(body, _derive_xor_key(key, 4))
    return bytes(body)
