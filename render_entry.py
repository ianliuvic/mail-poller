"""One job, inside a disposable networkless Linux renderer. No application imports."""

import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from render_transport import FORMATS, MAX_INPUT, MAX_PAGES, MAX_WIRE


def isolation():
    status = dict(
        s.split(":", 1)
        for s in Path("/proc/self/status").read_text().splitlines()
        if ":" in s
    )
    if (
        os.getuid() != 65532
        or int(status["CapEff"], 16)
        or int(status["CapBnd"], 16)
        or int(status["NoNewPrivs"]) != 1
        or int(status["Seccomp"]) != 2
        or not os.statvfs("/").f_flag & os.ST_RDONLY
        or set(os.listdir("/sys/class/net")) - {"lo"}
        or any(
            os.path.exists(p)
            for p in (
                "/run/docker.sock",
                "/run/podman/podman.sock",
                "/data",
                "/run/mail-render",
            )
        )
    ):
        raise RuntimeError("sandbox")
    for key in ("memory.max", "pids.max"):
        limit = int((Path("/sys/fs/cgroup") / key).read_text())
        if limit > {"memory.max": 1024**3, "pids.max": 96}[key]:
            raise RuntimeError("limit")
    quota, period = (Path("/sys/fs/cgroup") / "cpu.max").read_text().split()
    if int(quota) > 1.5 * int(period):
        raise RuntimeError("cpu")


def bounded(folder, relative, limit):
    target = folder / relative
    if (
        Path(relative).is_absolute()
        or ".." in Path(relative).parts
        or not target.resolve().is_relative_to(folder.resolve())
    ):
        raise ValueError("path")
    with os.fdopen(
        os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as src:
        st = os.fstat(src.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or not 0 < st.st_size <= limit
        ):
            raise ValueError("output")
        data = src.read(limit + 1)
        if len(data) != st.st_size:
            raise ValueError("changed")
        return data


def run(base, ext, raw, selected):
    source = base / ("input." + ext)
    source.write_bytes(raw)
    source.chmod(0o400)
    out = base / ("zoom" if selected else "out")
    notes = {"annotations": [], "has_formulas": False, "issues": []}
    if ext in ("docx", "xlsx") and not selected:
        from office_evidence import office_supplement

        notes = office_supplement(source)
    result = subprocess.run(
        [sys.executable, "-B", "/app/render_pages.py", str(source), str(out)]
        + (["--page", str(selected), "--zoom", "2"] if selected else []),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        timeout=95,
        check=False,
    )
    manifest = json.loads(bounded(out, "manifest.json", 128 * 1024))
    issues = manifest["issues"] + notes["issues"]
    if result.returncode:
        issues.append("renderer_exit")
    pages = []
    total = 0
    for p in manifest["pages"][:MAX_PAGES]:
        page = {k: v for k, v in p.items() if k != "path"}
        try:
            data = bounded(out, p["path"], MAX_INPUT)
        except (OSError, ValueError):
            issues.append("invalid_image")
            continue
        if total + len(data) > 34 * 1024**2:
            issues.append("output_budget")
            break
        page["normal"] = base64.b64encode(data).decode("ascii")
        total += len(data)
        pages.append(page)
    if len(pages) != len(manifest["pages"]):
        issues.append("page_limit")
    return {
        "pages": pages,
        "complete": manifest["complete"],
        "issues": issues,
        "annotations": notes["annotations"],
        "has_formulas": notes["has_formulas"] or ext == "xls",
    }


def main():
    isolation()
    os.umask(0o077)
    kind, raw = sys.stdin.buffer.read(MAX_INPUT + 9).split(b"\n", 1)
    ext, number = kind.decode("ascii").split(":")
    selected = int(number)
    if not 0 <= selected <= 80:
        raise ValueError("page")
    if ext not in FORMATS or not 0 < len(raw) <= MAX_INPUT:
        raise ValueError("input")
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        encoded = json.dumps(
            run(Path(td), ext, raw, selected), ensure_ascii=False
        ).encode()
        if len(encoded) > MAX_WIRE:
            raise ValueError("output")
    sys.stdout.buffer.write(encoded)


if __name__ == "__main__":
    main()
