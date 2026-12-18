"""Local metainfo proof and explicit acquisition scope for pasted TV magnets."""
from collections.abc import Sequence

from app.contracts.torrent_manifest import TorrentEvidence, verify_torrent_manifest
from app.domain import extract_resource_references, normalize_share_url


def read_attachment(text: str, encoded: str | None) -> TorrentEvidence | None:
    if encoded is None:
        return None
    links = extract_resource_references(text)
    if len(links) != 1 or links[0].transfer_type != "magnet":
        raise ValueError("请一次核对一条磁力链接及其对应的种子文件")
    return verify_torrent_manifest(links[0].url, encoded)


def require_scope(text: str, selections: Sequence[dict], evidence: TorrentEvidence | None) -> None:
    if evidence is None:
        if any("torrentFingerprint" in s for s in selections):
            raise ValueError("请重新提供核对过的种子文件")
        return
    links = extract_resource_references(text)
    if len(links) != 1 or len(selections) != 1:
        raise ValueError("请单独确认一个种子和一集正片")
    item = selections[0]
    if (item.get("torrentFingerprint") != evidence.fingerprint
        or normalize_share_url(str(item.get("url") or "")) != normalize_share_url(links[0].url)
        or item.get("action") != "offline_download" or len(item.get("taskIds") or []) != 1):
        raise ValueError("下载范围或种子证据不一致，请重新预览后确认")


def preview_scope(evidence: TorrentEvidence) -> dict:
    return {"torrentScope": {"infoHash": evidence.info_hash, "fingerprint": evidence.fingerprint,
            "mainPath": evidence.main_path, "mainSize": evidence.main_size,
            "fileCount": evidence.file_count, "totalBytes": evidence.total_bytes}}
