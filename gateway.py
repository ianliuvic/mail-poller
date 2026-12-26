"""One exec'd, independently configured poller per account. No global config switching."""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import accounts


class Local(http.client.HTTPConnection):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __init__(self, path, timeout=10):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


LEGACY_API = {"/api/tracking/register", "/api/templates", "/api/templates/save", "/api/templates/delete"}


def legacy_owner(entries):
    owners = [
        aid
        for aid, a in entries.items()
        if a.get("legacy") and a.get("enabled") and not a.get("removed")
    ]
    return owners[0] if len(owners) == 1 else None


def route(path, data, legacy=None):
    if path == "/feishu/callback":
        event = json.loads(data)
        value = event["event"]["action"]["value"]
        if legacy and "account_id" not in value and "sig" not in value:
            return legacy, path
        return value["account_id"], path
    if legacy and (path.startswith("/t/") or path.rstrip("/") in LEGACY_API):
        return legacy, path
    parts = path.split("/", 3)
    if len(parts) != 4 or parts[1] != "a" or parts[3].startswith("/"):
        raise ValueError("missing account")
    if not (parts[3].startswith(("api/", "t/", "tracking/")) or parts[3] == "tracking"):
        raise ValueError("unknown route")
    return parts[2], "/" + parts[3]


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def serve(self):
        try:
            self.connection.settimeout(15)
            url = urllib.parse.urlsplit(self.path)
            length = int(self.headers.get("content-length", "0"))
            if not 0 <= length <= 2**20 or self.headers.get("transfer-encoding"):
                return self.send_error(400)
            data = self.rfile.read(length)
            routes = self.server.routes
            if url.path in ("", "/", "/health"):
                ok = self.server.valid
                for path in routes.values():
                    with Local(path, 2) as conn:
                        conn.request("GET", "/health")
                        resp = conn.getresponse()
                        resp.read()
                        ok = ok and resp.status == 200
                self.send_response(200 if ok else 503)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(
                        json.dumps({"status": "ok" if ok else "error", "active": len(routes)}).encode()
                    )
                return
            if url.path == "/feishu/callback" and self.command == "POST":
                payload = json.loads(data)
                if payload.get("type") == "url_verification":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"challenge": payload["challenge"]}).encode())
                    return
            legacy = getattr(self.server, "legacy", None)
            aid, inner = route(url.path, data, legacy)
            target = routes[aid]
            if url.path.rstrip("/") in LEGACY_API or url.path.startswith("/t/"):
                if aid != legacy:
                    raise ValueError("unbound legacy request")
                legacy_request = True
            else:
                legacy_request = False
            if url.query:
                inner += "?" + url.query
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower()
                in (
                    "cookie",
                    "origin",
                    "content-type",
                    "x-tracking-key",
                    "user-agent",
                    "referer",
                    "sec-fetch-dest",
                    "x-forwarded-for",
                )
            }
            with Local(target, 90) as conn:
                if legacy_request:
                    headers["X-Legacy-Owner"] = aid
                conn.request(self.command, inner, data, headers)
                res = conn.getresponse()
                self.send_response(res.status)
                for k, v in res.getheaders():
                    if k.lower() not in ("server", "date", "connection", "transfer-encoding"):
                        self.send_header(k, v)
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(res.read())
        except (KeyError, TypeError, ValueError, AttributeError):
            self.send_error(404)
        except (OSError, http.client.HTTPException):
            self.send_error(503)

    do_GET = do_POST = do_OPTIONS = do_HEAD = serve


def stop(process):
    process.terminate()
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run():
    os.umask(0o077)
    if not (accounts.ROOT / "accounts-v1.json").exists():
        with accounts.registry(True, "init"):
            pass
    children = {}
    shutdown = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("", int(os.getenv("PORT", "8000"))), Gateway) as server,
    ):
        server.valid, server.routes = False, {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            while not shutdown.is_set():
                try:
                    with accounts.registry() as db:
                        desired = {i: a for i, a in db["accounts"].items() if a.get("enabled")}
                    server.valid = True
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    desired, server.valid = {}, False
                server.legacy = legacy_owner(desired)
                for aid, (p, config, path) in list(children.items()):
                    if desired.get(aid) != config or p.poll() is not None:
                        server.routes = {i: v for i, v in server.routes.items() if i != aid}
                        stop(p)
                        del children[aid]
                for aid, a in desired.items():
                    if aid in children:
                        continue
                    env = accounts.environment(a)
                    path = tmp + "/" + os.urandom(6).hex()
                    env["WORKER_SOCKET"] = path
                    p = subprocess.Popen(
                        [sys.executable, str(Path(__file__).with_name("main.py"))], env=env
                    )
                    children[aid] = (p, a, path)
                server.routes = {i: path for i, (_, _, path) in children.items()}
                shutdown.wait(2)
        finally:
            server.routes = {}
            for p, _, _ in children.values():
                stop(p)
            server.shutdown()


if __name__ == "__main__":
    try:
        run()
    except Exception as e:  # noqa: BLE001 - registry errors can contain credentials
        sys.exit("Registry unavailable; check offline migration: " + type(e).__name__)
