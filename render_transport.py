"""Bounded, single-job Unix connection. Never interpret a returned filesystem path."""

import base64
import json
import re
import socket
import time

FORMATS = {"pdf", "xls", "xlsx", "doc", "docx", "ppt", "pptx"}
MAX_INPUT = 4 * 1024**2
MAX_WIRE = 48 * 1024**2
MAX_PAGES = 20
SOCKET = "/run/mail-render/worker.sock"


def receive(conn, limit, seconds):
    until = time.monotonic() + seconds
    data = bytearray()
    while len(data) <= limit:
        conn.settimeout(max(0.01, until - time.monotonic()))
        block = conn.recv(65536)
        if not block:
            return bytes(data)
        data.extend(block)
        if time.monotonic() >= until:
            raise TimeoutError
    raise ValueError("wire limit")


def validate(packet, ext):
    if (
        type(packet.get("complete")) is not bool
        or not isinstance(packet.get("pages"), list)
        or len(packet["pages"]) > MAX_PAGES
    ):
        raise ValueError("manifest")
    if not isinstance(packet.get("issues"), list) or len(packet["issues"]) > 100:
        raise ValueError("issues")
    issues = [
        x
        if isinstance(x, str) and re.fullmatch("[a-z0-9_:-]{1,72}", x)
        else "render_issue"
        for x in packet["issues"]
    ]
    pages = []
    seen = set()
    for page in packet["pages"]:
        key = page["id"]
        if (
            not isinstance(key, str)
            or not key.strip()
            or len(key) > 145
            or key in seen
            or not key.isprintable()
        ):
            raise ValueError("page id")
        seen.add(key)
        images = []
        for field in ("normal", "large"):
            if field == "large" and not page.get(field):
                continue
            raw = base64.b64decode(page[field], validate=True)
            if not 0 < len(raw) <= MAX_INPUT or not raw.startswith(
                (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")
            ):
                raise ValueError("image")
            images.append(raw)
        pages.append((key, images))
    notes = packet["annotations"]
    if (
        not isinstance(notes, list)
        or len(notes) > 64
        or len(json.dumps(notes, ensure_ascii=False).encode()) > 48000
    ):
        raise ValueError("annotations")
    for note in notes:
        for k, n in [("id", 64), ("location", 120), ("text", 8000)]:
            s = note[k]
            if not isinstance(s, str) or not s.strip() or len(s) > n or "\0" in s:
                raise ValueError("annotation")
        if note["id"] in seen:
            raise ValueError("duplicate id")
        seen.add(note["id"])
    if (
        type(packet.get("has_formulas")) is not bool
        or ext == "pdf"
        and (notes or packet["has_formulas"])
    ):
        raise ValueError("supplement")
    if not packet["complete"] or not pages:
        issues.append("render_incomplete")
    return pages, notes, packet["has_formulas"], issues


def render(raw, ext):
    if ext not in FORMATS or not 0 < len(raw) <= MAX_INPUT:
        raise ValueError("input")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(12)
        conn.connect(SOCKET)
        conn.sendall(ext.encode() + b"\n" + raw)
        conn.shutdown(socket.SHUT_WR)
        reply = receive(conn, MAX_WIRE, 150)
    return validate(json.loads(reply), ext)
