"""Boot release probes with a loopback Agent fixture inside --network none.

Mounted from a frozen release batch, never used as a production entrypoint.
The real readiness check stays enabled and must reach this fixture.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import runpy
import threading


class AgentFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply()

    def do_HEAD(self):
        self._reply()

    def _reply(self):
        accepted = self.path in ("/", "/ui/api/session")
        body = b'{"authenticated":false}' if accepted else b'{"detail":"not found"}'
        self.send_response(200 if accepted else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, *_):
        pass


def main():
    if os.environ.get("AUTOMEDIA_DISABLE_WORKER") != "true":
        raise RuntimeError("Offline playback fixture requires disabled workers")
    os.environ["AUTOMEDIA_ADMIN_USERNAME"] = os.environ.get("AUTOMEDIA_ADMIN_USERNAME") or "automedia"
    os.environ["AUTOMEDIA_AGENT_PLAYBACK_ENABLED"] = "true"
    os.environ["AUTOMEDIA_AGENT_UPSTREAM_URL"] = "http://127.0.0.1:18097"
    server = ThreadingHTTPServer(("127.0.0.1", 18097), AgentFixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runpy.run_module("app.main", run_name="__main__")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
