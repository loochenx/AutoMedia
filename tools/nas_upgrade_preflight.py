"""Check the persisted Agent upstream and signed playback using read-only requests."""

import argparse
from http.client import HTTPException
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

OFFICIAL_UPSTREAM = "https://drivemby.com"


def read_bounded(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input_too_large")
    return data.decode("utf-8")


def check_agent(config: Path) -> bool:
    value = json.loads(read_bounded(config, 1024 * 1024))
    upstream = value.get("drivembyUrl") if isinstance(value, dict) else None
    return upstream in (OFFICIAL_UPSTREAM, OFFICIAL_UPSTREAM + "/")


def validate_playback_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment):
        raise ValueError("invalid_playback_url")


class PlaybackRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_playback_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_playback(url_file: Path) -> bool:
    url = read_bounded(url_file, 16384).strip()
    validate_playback_url(url)
    request = Request(url, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity",
                                    "User-Agent": "AutoMedia NAS upgrade preflight"})
    with build_opener(ProxyHandler({}), PlaybackRedirects()).open(request, timeout=15) as response:
        return (response.status == 206
                and re.fullmatch(r"bytes 0-0/[1-9][0-9]*", response.headers.get("Content-Range", "")) is not None
                and len(response.read(2)) == 1)



def preflight(agent_config: Path, playback_files: list[Path]) -> dict:
    try:
        upstream_ok = check_agent(agent_config)
    except (OSError, ValueError):
        upstream_ok = False
    results = []
    for index, path in enumerate(playback_files, 1):
        try:
            passed = check_playback(path)
        except (OSError, ValueError, HTTPException):
            passed = False
        results.append({"sample": index, "rangeVerified": passed})
    return {"agentUsesOfficialUpstream": upstream_ok, "playback": results,
            "ready": upstream_ok and all(item["rangeVerified"] for item in results)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-config", type=Path, required=True)
    parser.add_argument("--playback-url-file", type=Path, action="append", required=True)
    args = parser.parse_args()
    result = preflight(args.agent_config, args.playback_url_file)
    print(json.dumps(result))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
