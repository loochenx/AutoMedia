import base64

import pytest

from app.services import pan115_cipher as cipher


def test_generated_keys_are_unique_session_keys():
    keys = {cipher.generate_key() for _ in range(8)}
    assert len(keys) == 8
    assert all(len(key) == cipher.KEY_SIZE for key in keys)


def test_derived_xor_key_is_deterministic_and_sized():
    seed = bytes(range(16))
    assert cipher._derive_xor_key(seed, 4) == cipher._derive_xor_key(seed, 4)
    assert len(cipher._derive_xor_key(seed, 4)) == 4
    assert len(cipher._derive_xor_key(seed, 12)) == 12
    assert cipher._derive_xor_key(seed, 4) != cipher._derive_xor_key(bytes(16), 4)


@pytest.mark.parametrize("size", [0, 1, 3, 4, 7, 32])
def test_xor_transform_is_its_own_inverse(size):
    key = cipher._derive_xor_key(bytes(range(16)), 4)
    original = bytes(range(size))
    data = bytearray(original)
    cipher._xor_transform(data, key)
    cipher._xor_transform(data, key)
    assert bytes(data) == original


def test_encode_hides_the_payload_in_rsa_sized_blocks():
    key = cipher.generate_key()
    encoded = cipher.encode(b'{"pickcode":"e5cukprz9xi1fzwit"}', key)
    blob = base64.b64decode(encoded)
    assert blob and len(blob) % 128 == 0
    assert b"pickcode" not in blob
    # 每次请求的会话密钥与填充都是随机的，同一份明文不会产生同一段密文。
    assert cipher.encode(b'{"pickcode":"e5cukprz9xi1fzwit"}', key) != encoded


def test_decode_reverses_the_layout_the_provider_sends(monkeypatch):
    # 响应是用 115 的私钥加密的，测试里造不出真密文；这里把 RSA 那一层
    # 换成直通，验证 XOR/翻转链路确实是服务端编码的逆运算。
    key = cipher.generate_key()
    plain = b'{"url":{"url":"https://cdn.invalid/x.mkv"}}'
    session = bytes(range(16, 32))
    body = bytearray(plain)
    cipher._xor_transform(body, cipher._derive_xor_key(key, 4))
    body.reverse()
    cipher._xor_transform(body, cipher._derive_xor_key(session, 12))
    monkeypatch.setattr(cipher, "_rsa_decrypt", lambda _data: session + bytes(body))

    assert cipher.decode(base64.b64encode(b"ignored").decode(), key) == plain


def test_decode_rejects_a_truncated_response(monkeypatch):
    monkeypatch.setattr(cipher, "_rsa_decrypt", lambda _data: b"short")
    with pytest.raises(ValueError):
        cipher.decode(base64.b64encode(b"ignored").decode(), cipher.generate_key())


def test_rsa_decrypt_rejects_a_block_without_padding_separator():
    with pytest.raises(ValueError):
        # 1 的整数次幂仍是 1，展开后没有填充分隔符。
        cipher._rsa_decrypt((1).to_bytes(128, "big"))
