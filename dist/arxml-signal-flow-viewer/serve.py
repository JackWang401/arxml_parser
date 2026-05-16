#!/usr/bin/env python3
"""Serve the AUTOSAR Signal Flow Viewer locally."""

from __future__ import annotations

import http.server
import socketserver
import webbrowser
from pathlib import Path


PORT = 8765


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def main() -> int:
    root = Path(__file__).resolve().parent
    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(
        *args,
        directory=str(root),
        **kwargs,
    )

    with ReusableTCPServer(("127.0.0.1", PORT), handler) as server:
        url = f"http://127.0.0.1:{PORT}/"
        print(f"Serving AUTOSAR Signal Flow Viewer at {url}")
        print("Press Ctrl+C to stop.")
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
