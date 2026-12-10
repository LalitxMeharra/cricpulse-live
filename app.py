from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from urllib.parse import parse_qs, urlparse

from engine import fetch_proxied_asset, get_match_center, get_matches_feed

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATH = os.path.join(BASE_DIR, "templates", "index.html")


def load_html() -> bytes:
    with open(TEMPLATE_PATH, "rb") as f:
        return f.read()


class CricPulseHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send(self, code: int, body, content_type: str = "text/html; charset=utf-8", cache_hdr: str = "no-cache"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_hdr)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path == "/" or path == "/index.html":
                self._send(200, load_html(), "text/html; charset=utf-8")

            elif path == "/health":
                self._send(200, json.dumps({"ok": True}), "application/json")

            elif path == "/api/v1/matches":
                tab = qs.get("type", ["live"])[0]
                data = get_matches_feed(tab)
                self._send(200, json.dumps(data), "application/json")

            elif path.startswith("/api/v1/match/"):
                match_id = path.split("/")[-1]
                slug = qs.get("slug", ["match"])[0]
                data = get_match_center(match_id, slug)
                self._send(200, json.dumps(data), "application/json")

            elif path.startswith("/api/v1/asset/"):
                parts = path.split("/")
                if len(parts) >= 6:
                    kind = parts[4]
                    image_id = parts[5]
                    asset = fetch_proxied_asset(kind, image_id)
                    if asset:
                        img_bytes, ctype = asset
                        self._send(200, img_bytes, ctype, cache_hdr="public, max-age=86400")
                        return
                self._send(404, b"", "image/jpeg")

            else:
                self._send(404, json.dumps({"error": "Endpoint not found"}), "application/json")

        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._send(500, json.dumps({"error": str(e)}), "application/json")
            except Exception:
                pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8090))
    host = "0.0.0.0"
    server = ThreadingHTTPServer((host, port), CricPulseHandler)
    print(f"CricPulse Spatial Server live at http://127.0.0.1:{port}")
    server.serve_forever()
