"""Synthetic Collector API for MCP staging health checks."""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import urlsplit


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        now = datetime.now(timezone.utc).isoformat()
        path = urlsplit(self.path).path
        if path == "/health":
            payload = {"status": "ok", "poll_seconds": 30}
        elif path == "/bars":
            payload = {"bars": [{
                "timestamp": now, "updated_at": now, "open": 1, "high": 1,
                "low": 1, "close": 1, "volume": 1,
            }]}
        else:
            self.send_error(404)
            return
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Fixture).serve_forever()
