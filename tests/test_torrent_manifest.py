"""Synthetic, offline fixtures only; no peer or provider contact."""
import base64
from hashlib import sha1, sha256

import pytest

from app.contracts.torrent_manifest import MAX_TORRENT_BYTES, verify_torrent_manifest


def _encode(value):
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(map(_encode, value)) + b"e"
    return b"d" + b"".join(_encode(k) + _encode(value[k]) for k in sorted(value)) + b"e"


def _info(files=None):
    name = b"Example.Show.S01E06"
    info = {b"name": name, b"piece length": 64 * 1024}
    if files is None:
        info[b"name"] += b".avi"
        info[b"length"] = 500_000
        total = info[b"length"]
    else:
        info[b"files"] = [
            {b"path": path.encode().split(b"/"), b"length": size}
            for path, size in files
        ]
        total = sum(size for _, size in files)
    info[b"pieces"] = b"p" * (20 * ((total + 65535) // 65536))
    return info


def _args(info):
    raw = _encode(info)
    digest = sha1(raw, usedforsecurity=False).hexdigest()
    url = "magnet:?xt=urn:btih:" + digest
    return url, base64.b64encode(b"d4:info" + raw + b"e").decode()


def test_offline_exact_info_binding_and_disclosed_scope():
    info = _info([
        ("Example.Show.S01E06.Xvid-VODO.avi", 346630728),
        ("Sample/Example.Show.S01E06.Xvid.Sample-VODO.avi", 8097330),
        ("Support.Example!.URL", 65), ("distributor.nfo", 5842),
    ])
    url, encoded = _args(info)
    evidence = verify_torrent_manifest(url + "&dn=arbitrary-display", encoded)
    assert evidence.name == "Example.Show.S01E06"
    assert evidence.main_path == "Example.Show.S01E06/Example.Show.S01E06.Xvid-VODO.avi"
    assert evidence.main_size == 346630728
    assert evidence.total_bytes == 354733965 and evidence.file_count == 4
    assert evidence.fingerprint == sha256(_encode(info)).hexdigest()
    assert evidence.info_hash == url.split(":")[-1]
    base32 = base64.b32encode(bytes.fromhex(evidence.info_hash)).decode().lower()
    assert verify_torrent_manifest("magnet:?xt=urn:btih:" + base32, encoded) == evidence


def test_single_file_manifest_and_transport_fields():
    info = _info()
    url, encoded = _args(info)
    evidence = verify_torrent_manifest(url + "&tr=https%3A%2F%2Fexample.invalid", encoded)
    assert evidence.main_path == "Example.Show.S01E06.avi"
    assert evidence.file_count == 1 and evidence.main_size == evidence.total_bytes
    # Tracker/comment outside the info dictionary cannot become evidence.
    other = base64.b64encode(_encode({b"comment": b"demo", b"info": info})).decode()
    assert verify_torrent_manifest(url, other) == evidence
    info[b"name"] = b"A different title.avi"
    with pytest.raises(ValueError, match="不是同一份"):
        verify_torrent_manifest(url, _args(info)[1])


@pytest.mark.parametrize("suffix", ["&xt=urn:btih:duplicate", "&so=1", "&as=elsewhere", "&xs=elsewhere", "&x.pe=elsewhere"])
def test_refuses_ambiguous_or_selective_magnets(suffix):
    url, encoded = _args(_info())
    with pytest.raises(ValueError, match="一个 BTIH"):
        verify_torrent_manifest(url + suffix, encoded)


@pytest.mark.parametrize("files", [
    [("Example.Show.S01E06.avi", 500), ("Example.Show.S01E07.avi", 501)],
    [("v1/Example.Show.S01E06.avi", 500), ("v2/Example.Show.S01E06.mkv", 501)],
    [("Example.Show.S01E06.Sample-VODO.avi", 500)],
    [("Sample/Example.Show.S01E06.avi", 500)],
    [("Example.Show.S01E06.avi", 500), ("Sample/clip.avi", 200)],
    [("Example.Show.S01E06.avi", 500), ("unknown.bin", 40)],
])
def test_scope_requires_exactly_one_main_and_bounded_explicit_extras(files):
    with pytest.raises(ValueError, match="一部正片"):
        verify_torrent_manifest(*_args(_info(files)))


@pytest.mark.parametrize("file", [
    "Sample/Example.Show.S01E07.avi",
    "Other.Show.S01E06.Sample.avi",
    "Sample/clip.avi",
])
def test_sample_must_name_the_same_release_even_when_small(file):
    url, encoded = _args(_info([("Example.Show.S01E06.avi", 5000), (file, 80)]))
    with pytest.raises(ValueError, match="一部正片"):
        verify_torrent_manifest(url, encoded)


def test_sample_directory_can_identify_the_same_release_without_a_filename_token():
    url, encoded = _args(_info([("Example.Show.S01E06.avi", 5000), ("Samples/example-show S01E06.avi", 80)]))
    assert verify_torrent_manifest(url, encoded).main_size == 5000


@pytest.mark.parametrize("files", [
    [("Example.Show.S01E06.avi", 500), ("Notes.txt", 5), ("notes.txt", 7)],
    [("Example.Show.S01E06.avi", 500), ("notes.txt/note.txt", 5), ("NOTES.txt", 7)],
    [("Example.Show.S01E06.avi", 500), ("notes.txt", 7), ("NOTES.txt/note.txt", 5)],
    [("Example.Show.S01E06.avi", 500), ("/not-relative.txt", 5)],
    [("Example.Show.S01E06.avi", 500), ("../note.txt", 5)],
])
def test_unsafe_or_colliding_paths_do_not_establish_a_file(files):
    with pytest.raises(ValueError, match="路径"):
        verify_torrent_manifest(*_args(_info(files)))


def test_alternate_names_and_shapes_must_agree():
    info = _info([("Example.Show.S01E06.avi", 500)])
    info[b"files"][0][b"path.utf-8"] = [b"Another episode.avi"]
    with pytest.raises(ValueError, match="路径"):
        verify_torrent_manifest(*_args(info))
    info = _info()
    info[b"attr"] = b"l"
    with pytest.raises(ValueError, match="路径"):
        verify_torrent_manifest(*_args(info))
    info = _info()
    info[b"pieces"] = b""
    with pytest.raises(ValueError, match="格式无效"):
        verify_torrent_manifest(*_args(info))
    info = _info([("Example.Show.S01E06.avi", 500)])
    info[b"files"][0][b"length"] = -1
    with pytest.raises(ValueError, match="格式无效"):
        verify_torrent_manifest(*_args(info))


def test_bounds_strict_encoding_and_no_duplicate_keys():
    url, encoded = _args(_info())
    raw_info = _encode(_info())
    for raw in (b"d4:info" + raw_info + b"4:info" + raw_info + b"e",
                b"d4:info" + raw_info + b"e.extra",
                b"d4:info" + b"l" * 24 + b"e" * 25,
                b"x" * (MAX_TORRENT_BYTES + 1)):
        with pytest.raises(ValueError):
            verify_torrent_manifest(url, base64.b64encode(raw).decode())
    with pytest.raises(ValueError, match="格式无效"):
        verify_torrent_manifest(url, encoded + "!")
    with pytest.raises(ValueError):
        verify_torrent_manifest(*_args(_info([("Example.Show.S01E06.avi", 1)] * 129)))


def test_original_magnet_length_hint_must_agree_with_complete_scope():
    url, encoded = _args(_info())
    assert verify_torrent_manifest(url + "&xl=500000", encoded).total_bytes == 500000
    for suffix in ("&xl=500001", "&xl=0", "&xl=500000&XL=500000"):
        with pytest.raises(ValueError, match="大小"):
            verify_torrent_manifest(url + suffix, encoded)


def test_zero_length_companion_cannot_be_authorized_without_receiptable_size():
    with pytest.raises(ValueError):
        verify_torrent_manifest(*_args(_info([("Example.Show.S01E06.avi", 1000), ("note.txt", 0)])))
