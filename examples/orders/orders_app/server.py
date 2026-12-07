"""A tiny HTTP front end for the sample service (stdlib only), to show the app is real.

    DATABASE_URL=postgresql://... APP_VERSION=v1 python -m orders_app.server --port 8080
    curl localhost:8080/orders/1
"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg

from .repository import Repository


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        parts = self.path.strip("/").split("/")
        try:
            with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
                repo = Repository(conn, os.environ.get("APP_VERSION", "v1"))
                if len(parts) == 2 and parts[0] == "orders" and parts[1].isdigit():
                    o = repo.order(int(parts[1]))
                    return self._send(200 if o else 404, o or {"error": "not found"})
                if len(parts) == 3 and parts[0] == "customers" and parts[1].isdigit() and parts[2] == "orders":
                    return self._send(200, repo.recent_orders(int(parts[1])))
        except psycopg.Error as exc:
            return self._send(500, {"error": str(exc).strip().splitlines()[0]})
        return self._send(404, {"error": "not found"})

    def log_message(self, *a):  # quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
