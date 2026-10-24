"""STRM signature calculation without loading or creating runtime secrets."""

import base64
import hashlib
import hmac


def redirect_signature(cloud_path: str, pickcode: str, drive_id: str, key: bytes) -> str:
    message = "\n".join([cloud_path, pickcode, drive_id]).encode("utf-8")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def verify_redirect_signature(
    cloud_path: str, pickcode: str, drive_id: str, signature: str, key: bytes,
) -> bool:
    return bool(signature) and hmac.compare_digest(
        redirect_signature(cloud_path, pickcode, drive_id, key), signature,
    )
