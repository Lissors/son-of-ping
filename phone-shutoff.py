#!/usr/bin/env python3
"""Accepts a confirmed Shutoff POST and powers off the Pi."""

import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 8765


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path.split("?", 1)[0] != "/shutoff":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace")
        if "confirm=ja" not in body:
            self.send_error(400)
            return
        page = """<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8"><title>Son-of-Ping</title></head>
<body style="font-family:sans-serif;background:#111;color:#eee;margin:3rem">
<h1>Son-of-Ping fährt herunter.</h1>
</body></html>
"""
        data = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()
        subprocess.Popen(["shutdown", "-h", "now"])

    def do_GET(self):
        self.send_error(405)

    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
