#!/usr/bin/env python3
"""Confirmed /shutoff powers the Pi off. Confirmed /reboot restarts it."""

import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 8765


def command_for(path: str, body: str) -> list[str] | None:
    """Confirmed shutoff powers off. Confirmed reboot restarts the Pi."""
    route = path.split("?", 1)[0]
    if "confirm=ja" not in body:
        return None
    if route == "/shutoff":
        return ["shutdown", "-h", "now"]
    if route == "/reboot":
        return ["shutdown", "-r", "now"]
    return None


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace")
        command = command_for(self.path, body)
        if self.path.split("?", 1)[0] not in ("/shutoff", "/reboot"):
            self.send_error(404)
            return
        if command is None:
            self.send_error(400)
            return
        heading = "Son-of-Ping startet neu." if command[1] == "-r" else "Son-of-Ping fährt herunter."
        page = f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8"><title>Son-of-Ping</title></head>
<body style="font-family:sans-serif;background:#111;color:#eee;margin:3rem">
<h1>{heading}</h1>
</body></html>
"""
        data = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()
        subprocess.Popen(command)

    def do_GET(self):
        self.send_error(405)

    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
