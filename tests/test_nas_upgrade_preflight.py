from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from tools.nas_upgrade_preflight import preflight


@pytest.mark.parametrize(("status", "content_range", "expected"), [
    (206, "bytes 0-0/100", True),
    (206, "bytes 1-1/100", False),
    (200, "", False),
])
def test_upgrade_preflight_checks_persisted_config_and_playback_range(tmp_path, status, content_range, expected):
    requests = []

    class Playback(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.headers.get("Range"))
            if self.path.startswith("/f/"):
                self.send_response(302)
                self.send_header("Location", "/video")
                self.end_headers()
                return
            self.send_response(status)
            if content_range:
                self.send_header("Content-Range", content_range)
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, *args):
            pass

    config = tmp_path / "agent.json"
    playback = tmp_path / "url"
    config.write_text(json.dumps({"drivembyUrl": "https://drivemby.com", "token": "secret-fixture"}))
    with ThreadingHTTPServer(("127.0.0.1", 0), Playback) as server:
        playback.write_text(f"http://127.0.0.1:{server.server_port}/f/signed-fixture")
        task = Thread(target=server.serve_forever)
        task.start()
        try:
            report = preflight(config, [playback])
        finally:
            server.shutdown()
            task.join(timeout=5)
    assert report == {"agentUsesOfficialUpstream": True, "playback": [{"sample": 1, "rangeVerified": expected}], "ready": expected}
    assert requests == ["bytes=0-0", "bytes=0-0"]


def test_upgrade_preflight_rejects_a_persisted_relay_address_without_disclosing_it(tmp_path):
    config = tmp_path / "agent.json"
    config.write_text('{"drivembyUrl":"http://old-relay:9999","token":"secret-fixture"}')
    result = preflight(config, [tmp_path / "missing"])
    assert result == {"agentUsesOfficialUpstream": False, "playback": [{"sample": 1, "rangeVerified": False}], "ready": False}
