"""A small web app on the standard library: a home page and a greeting API."""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HEADING = "Hello, world"


def greet(name: str) -> dict[str, str]:
    return {"greeting": f"Hello, {name}"}


def render_home() -> str:
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<title>Greeter</title></head>"
        "<body style=\"font-family: sans-serif; background: #f5f7fa; margin: 0; padding: 2rem;\">"
        "<div style=\"max-width: 28rem; margin: 0 auto; background: #fff; border-radius: 12px; "
        "padding: 1.5rem; box-shadow: 0 2px 8px rgba(0,0,0,.12);\">"
        f"<h1>{HEADING}</h1>"
        "<p>Try <code>/api/greet?name=Ana</code>.</p>"
        "</div></body></html>"
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        if parts.path == "/":
            return self._send(200, render_home().encode(), "text/html; charset=utf-8")
        if parts.path == "/api/greet":
            name = parse_qs(parts.query).get("name", ["world"])[0] or "world"
            return self._send(200, json.dumps(greet(name)).encode(), "application/json")
        return self._send(404, b"not found", "text/plain")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = ap.parse_args(argv)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
