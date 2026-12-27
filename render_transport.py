"""Single-use random names in a dedicated tmpfs. Never use a returned path."""

import base64
import json
import os
import re
import secrets
import stat
import struct
import time
from pathlib import Path

FORMATS = {"pdf", "xls", "xlsx", "doc", "docx", "ppt", "pptx"}
MAX_INPUT = 4 * 1024**2
MAX_WIRE = 48 * 1024**2
MAX_PAGES = 20
SPOOL = Path("/run/mail-render")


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


def geometry(p):
    if not isinstance(p["region"], list) or not isinstance(p["canvas"], list):
        raise TypeError("coordinates")
    n, z = p["page"], p["zoom"]
    x, y, r, b = p["region"]
    w, h = p["canvas"]
    if any(type(v) != int for v in (n, z, x, y, r, b, w, h)) or not (
        1 <= n <= 80
        and z in (1, 2)
        and 0 <= x < r <= w <= 65536
        and 0 <= y < b <= h <= 65536
        and x % 1920 == y % 1920 == 0
        and r == min(w, x + 2048)
        and b == min(h, y + 2048)
    ):
        raise ValueError("geometry")
    if p["id"] != f"p{n:03d}-r{y // 1920 + 1:02d}-c{x // 1920 + 1:02d}":
        raise ValueError("tile")
    if "sheet" in p and (
        not isinstance(p["sheet"], str)
        or not p["sheet"].isprintable()
        or len(p["sheet"]) > 64
        or p["header_id"] != f"p{n:03d}-r01-c{x // 1920 + 1:02d}"
        or p["left_id"] != f"p{n:03d}-r{y // 1920 + 1:02d}-c01"
    ):
        raise ValueError("sheet")
    if "slide" in p and (type(p["slide"]) != int or p["slide"] != n):
        raise ValueError("slide")
    return (r - x, b - y)


def validate(packet, ext, selected=0):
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
    canvases = {}
    labels = {}
    meta = {}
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
        size = geometry(page)
        n = page["page"]
        label = page.get("sheet"), page.get("slide")
        if (
            "sheet" in page
            and ext not in ("xls", "xlsx")
            or "slide" in page
            and ext not in ("ppt", "pptx")
            or "sheet" not in page
            and ("header_id" in page or "left_id" in page)
            or labels.setdefault(n, label) != label
        ):
            raise ValueError("position")
        canvas = page["canvas"]
        if (
            (selected and selected != n)
            or page["zoom"] != (2 if selected else 1)
            or canvases.setdefault(n, canvas) != canvas
        ):
            raise ValueError("page")
        raw = base64.b64decode(page["normal"], validate=True)
        if (
            len(raw) > MAX_INPUT
            or len(raw) < 33
            or not raw.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
            or struct.unpack(">II", raw[16:24]) != size
        ):
            raise ValueError("image")
        meta[key] = {
            k: page[k]
            for k in (
                "page",
                "zoom",
                "region",
                "canvas",
                "sheet",
                "slide",
                "header_id",
                "left_id",
            )
            if k in page
        }
        pages.append((key, [raw]))
    if not selected and sorted(canvases) != list(range(1, len(canvases) + 1)):
        issues.append("page_gap")
    for n, (w, h) in canvases.items():
        if any(
            f"p{n:03d}-r{y:02d}-c{x:02d}" not in seen
            for y in range(1, (max(0, h - 2048) + 1919) // 1920 + 2)
            for x in range(1, (max(0, w - 2048) + 1919) // 1920 + 2)
        ):
            issues.append("tile_gap")
    notes = packet["annotations"]
    validate_notes(notes, ext, selected)
    if (
        type(packet.get("has_formulas")) is not bool
        or ext == "pdf"
        and (notes or packet["has_formulas"])
    ):
        raise ValueError("supplement")
    if not packet["complete"] or not pages:
        issues.append("render_incomplete")
    return pages, notes, packet["has_formulas"], issues, meta


def validate_notes(notes, ext, selected=0):
    seen = set()
    if (
        not isinstance(notes, list)
        or len(notes) > 64
        or len(json.dumps(notes, ensure_ascii=False).encode()) > 48000
    ):
        raise ValueError("annotations")
    for note in notes:
        if (
            ext not in ("docx", "xlsx")
            or selected
            or set(note) != {"id", "location", "text"}
        ):
            raise ValueError("note source")
        for k, n in [("id", 64), ("location", 200), ("text", 8000)]:
            s = note[k]
            if not isinstance(s, str) or not s.strip() or len(s) > n or "\0" in s:
                raise ValueError("annotation")
        if (
            not re.fullmatch(
                r"(?:comment|threadedComment|revision):[1-9][0-9]{0,3}", note["id"]
            )
            or note["id"] in seen
        ):
            raise ValueError("duplicate id")
        seen.add(note["id"])


def readfile(path, limit):
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not 0 < info.st_size <= limit
        ):
            raise ValueError("spool")
        raw = f.read(limit + 1)
        if len(raw) != info.st_size:
            raise ValueError("changed")
        return raw


def publish(tmp, path, raw):
    with tmp.open("xb") as f:
        f.write(raw)
        os.fchmod(f.fileno(), 0o640)
    tmp.rename(path)


def check_spool():
    if not os.path.ismount(SPOOL) or SPOOL.is_symlink() or SPOOL.stat().st_mode & 7:
        raise ValueError("private mount")
    for record in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = record.split(" - ", 1)
        fields = left.split()
        if (
            fields[4] == str(SPOOL)
            and right.startswith("tmpfs ")
            and {"noexec", "nodev", "nosuid"} <= set(fields[5].split(","))
        ):
            fs = os.statvfs(SPOOL)
            if fs.f_blocks * fs.f_frsize <= 256 * 1024**2:
                return
    raise ValueError("tmpfs required")


def render(raw, ext, selected=0):
    check_spool()
    if (
        ext not in FORMATS
        or not 0 < len(raw) <= MAX_INPUT
        or type(selected) != int
        or not 0 <= selected <= 80
    ):
        raise ValueError("input")
    token = secrets.token_hex(24)
    req = SPOOL / (token + ".in")
    res = SPOOL / (token + ".out")
    tmp = req.with_suffix(".writing")
    try:
        publish(tmp, req, f"{ext}:{selected}\n".encode() + raw)
        until = time.monotonic() + 150
        while time.monotonic() < until:
            if res.exists():
                return validate(json.loads(readfile(res, MAX_WIRE)), ext, selected)
            time.sleep(0.1)
        raise TimeoutError
    finally:
        for f in [tmp, req, res]:
            f.unlink(missing_ok=True)
