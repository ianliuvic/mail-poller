"""Offline, one disposable container per attachment. See RENDER.md."""

import argparse
import contextlib
import ctypes
import errno
import io
import json
import math
import os
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import olefile
import pypdfium2 as pdfium
from defusedxml import ElementTree

MIB = 1024**2
INPUT_LIMIT = 8 * MIB
UNPACK_LIMIT = 64 * MIB
FILE_LIMIT = 48 * MIB
OUTPUT_LIMIT = 64 * MIB
MAX_PAGES = 80
MAX_IMAGES = 120
MAX_PIXELS = 120_000_000
EDGE = 2048
OVERLAP = 128
TIMEOUT = 80
OFFICE = {"doc": "writer", "ppt": "impress", "xls": "calc"}
OOXML = {
    "docx": "word/document.xml",
    "pptx": "ppt/presentation.xml",
    "xlsx": "xl/workbook.xml",
}


class Stop(Exception):
    """Fixed diagnostic code only, never attacker-controlled text."""


def _limit_resources():
    for kind, maximum in (
        (resource.RLIMIT_CPU, 55),
        (resource.RLIMIT_FSIZE, FILE_LIMIT),
        (resource.RLIMIT_NOFILE, 256),
        (resource.RLIMIT_CORE, 0),
    ):
        hard = resource.getrlimit(kind)[1]
        bound = maximum if hard == resource.RLIM_INFINITY else min(hard, maximum)
        resource.setrlimit(kind, (bound, bound))
    if sys.platform != "linux":  # synthetic tests only; production is Linux
        return
    # Allow local Unix pipes for UNO; deny network sockets even if a container
    # was accidentally launched with networking. Inherited by soffice children.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7FFF0000))  # SCMP_ACT_ALLOW
    if not ctx:
        raise Stop("sandbox_failed")
    try:

        class Comparison(ctypes.Structure):
            _fields_ = [
                ("arg", ctypes.c_uint),
                ("op", ctypes.c_int),
                ("a", ctypes.c_uint64),
                ("b", ctypes.c_uint64),
            ]

        non_unix = Comparison(0, 1, 1, 0)  # arg0 != AF_UNIX
        for name in (b"socket", b"io_uring_setup"):
            nr = lib.seccomp_syscall_resolve_name(name)
            if nr < 0 or lib.seccomp_rule_add_array(
                ctx,
                0x50000 | errno.EPERM,
                nr,
                int(name == b"socket"),
                ctypes.byref(non_unix),
            ):
                raise Stop("sandbox_failed")
        if lib.seccomp_load(ctx):
            raise Stop("sandbox_failed")
    finally:
        lib.seccomp_release(ctx)


def _check_zip(path, ext, issues):
    # Inspect packaging only. Never extract paths, interpret cells or parse text.
    with zipfile.ZipFile(path) as z:
        entries = z.infolist()
        if len(entries) > 1500 or sum(e.file_size for e in entries) > UNPACK_LIMIT:
            raise Stop("unpack_limit")
        seen = set()
        for entry in entries:
            name = entry.filename.lower()
            if (
                name in seen
                or name.startswith("/")
                or "\\" in name
                or ".." in name.split("/")
                or stat.S_ISLNK(entry.external_attr >> 16)
                or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                raise Stop("unsafe_package")
            seen.add(name)
            if entry.file_size > 16 * MIB or entry.file_size > 250 * max(
                entry.compress_size, 1
            ):
                raise Stop("unpack_limit")
            if any(
                t in name
                for t in (
                    "vbaproject",
                    "/activex/",
                    "/embeddings/",
                    "/externallinks/",
                    "/macrosheets/",
                    "/connections.xml",
                    "/querytables/",
                )
            ):
                raise Stop("active_content")
            raw = z.read(entry)  # verify CRC and declared size before handing to LO
            if len(raw) != entry.file_size:
                raise Stop("unsafe_package")
            if not name.endswith((".rels", ".xml")):
                continue
            for _, elem in ElementTree.iterparse(io.BytesIO(raw), forbid_dtd=True):
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "Relationship":
                    target = elem.get("Target", "")
                    if (
                        elem.get("TargetMode", "").lower() == "external"
                        or ":" in target
                        or target.startswith(("//", "\\"))
                    ):
                        raise Stop("external_link")
                if "macroenabled" in elem.get("ContentType", "").lower():
                    raise Stop("active_content")
                if tag in ("ins", "del", "moveFrom", "moveTo") or tag.endswith(
                    "Change"
                ):
                    issues.add("revisions_present")
                if elem.get("hidden") in ("true", "1") or elem.get("state") in (
                    "hidden",
                    "veryHidden",
                ):
                    issues.add("hidden_content")
                elem.clear()
        if OOXML[ext] not in seen or "[content_types].xml" not in seen:
            raise Stop("wrong_format")


def _check_legacy(path, ext, issues):
    with olefile.OleFileIO(str(path), raise_defects=olefile.DEFECT_INCORRECT) as ole:
        streams = ole.listdir()
        if len(streams) > 1500 or sum(ole.get_size(s) for s in streams) > UNPACK_LIMIT:
            raise Stop("unpack_limit")
        expected = {
            "doc": {"worddocument"},
            "xls": {"book", "workbook"},
            "ppt": {"powerpoint document"},
        }
        if not expected[ext].intersection(s[0].lower() for s in streams):
            raise Stop("wrong_format")
        if any(
            part.lower()
            in ("vba", "macros", "_vba_project_cur", "objectpool", "encryptedpackage")
            for stream in streams
            for part in stream
        ):
            raise Stop("active_content")
    issues.add("legacy_layout_unverified")


@contextlib.contextmanager
def office(root):
    import uno

    profile = root / "profile"
    (profile / "user").mkdir(parents=True)
    settings = {
        "MacroSecurityLevel": "3",
        "DisableMacrosExecution": "true",
        "BlockUntrustedRefererLinks": "true",
        "DisableActiveContent": "true",
    }
    config = "".join(
        f'<prop oor:name="{k}" oor:op="fuse"><value>{v}</value></prop>'
        for k, v in settings.items()
    )
    (profile / "user/registrymodifications.xcu").write_text(
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        + config
        + "</item></oor:items>"
    )
    pipe = (
        "pipe,name=render_" + os.urandom(16).hex() + ";urp;StarOffice.ComponentContext"
    )
    proc = subprocess.Popen(
        [
            "/usr/bin/soffice",
            "-env:UserInstallation=" + profile.as_uri(),
            "--headless",
            "--nologo",
            "--nodefault",
            "--norestore",
            "--nofirststartwizard",
            "--accept=" + pipe,
        ],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            "HOME": str(root),
            "TMPDIR": str(root),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "SAL_USE_VCLPLUGIN": "svp",
        },
    )
    desktop = None
    try:
        local = uno.getComponentContext()
        resolver = local.ServiceManager.createInstanceWithContext(
            "com.sun.star.bridge.UnoUrlResolver", local
        )
        deadline = time.monotonic() + 12
        while True:
            try:
                ctx = resolver.resolve("uno:" + pipe)
                break
            except Exception:  # noqa: BLE001 - UNO exceptions may contain document content
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise Stop("office_start_failed") from None
                time.sleep(0.1)
        desktop = ctx.ServiceManager.createInstanceWithContext(
            "com.sun.star.frame.Desktop", ctx
        )
        yield desktop
    finally:
        with contextlib.suppress(Exception):
            if desktop:
                desktop.terminate()
            proc.wait(timeout=3)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def props(**values):
    import uno

    pairs = []
    for name, value in values.items():
        pair = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        pair.Name, pair.Value = name, value
        pairs.append(pair)
    return tuple(pairs)


def _convert(path, ext, issues):
    import uno

    kind = OFFICE[ext[:3]]
    dest = path.with_suffix(".pdf")
    labels = []
    with office(path.parent) as desktop:
        options = props(
            Hidden=True,
            ReadOnly=True,
            Silent=True,
            AsTemplate=False,
            MacroExecutionMode=uno.getConstantByName(
                "com.sun.star.document.MacroExecMode.NEVER_EXECUTE"
            ),
            UpdateDocMode=uno.getConstantByName(
                "com.sun.star.document.UpdateDocMode.NO_UPDATE"
            ),
        )
        doc = desktop.loadComponentFromURL(path.as_uri(), "_blank", 0, options)
        if doc is None:
            raise Stop("conversion_failed")
        try:
            service = {
                "writer": "text.TextDocument",
                "impress": "presentation.PresentationDocument",
                "calc": "sheet.SpreadsheetDocument",
            }[kind]
            if not doc.supportsService("com.sun.star." + service):
                raise Stop("wrong_format")
            if kind == "writer":
                if doc.getRedlines().getCount():
                    issues.add("revisions_present")
                    doc.setPropertyValue("ShowChanges", True)
                # Word pagination and floating resources cannot be proved from the export.
                issues.add("writer_layout_unverified")
            elif kind == "calc":
                sheets = doc.getSheets()
                if sheets.getCount() > MAX_PAGES:
                    raise Stop("page_limit")
                for i in range(sheets.getCount()):
                    sheet = sheets.getByIndex(i)
                    labels.append(sheet.getName())
                    if not sheet.IsVisible:
                        issues.add("hidden_content")
                issues.add("sheet_layout_unverified")
            else:
                labels = list(range(1, doc.getDrawPages().getCount() + 1))
                if len(labels) > MAX_PAGES:
                    raise Stop("page_limit")
            filters = props(
                SinglePageSheets=kind == "calc",
                ExportHiddenSlides=True,
                UseLosslessCompression=True,
                ReduceImageResolution=False,
                ExportNotesInMargin=kind == "writer",
                ExportFormFields=False,
                PDFViewSelection=3,
                IsSkipEmptyPages=False,
            )
            doc.storeToURL(
                dest.as_uri(),
                props(
                    FilterName=kind + "_pdf_Export",
                    FilterData=uno.Any("[]com.sun.star.beans.PropertyValue", filters),
                ),
            )
        finally:
            doc.dispose()
    if (
        not dest.is_file()
        or dest.is_symlink()
        or not 0 < dest.stat().st_size <= FILE_LIMIT
    ):
        raise Stop("conversion_failed")
    return dest, labels


def _starts(length):
    offsets = [0]
    while offsets[-1] + EDGE < length:
        offsets.append(offsets[-1] + EDGE - OVERLAP)
    return offsets


def _raster(path, out, pages, issues, labels, zoom, selected):
    pixels = size = 0
    with pdfium.PdfDocument(path) as doc:
        if not len(doc):
            raise Stop("no_pages")
        if doc.get_formtype() or doc.count_attachments():
            issues.add("interactive_content")
        if labels and len(labels) != len(doc):
            labels = []  # avoid assigning a shifted sheet name after a skipped sheet
            issues.add("page_count_mismatch")
        if len(doc) > MAX_PAGES:
            issues.add("page_limit")
        if selected is not None:
            if not 1 <= selected <= min(len(doc), MAX_PAGES):
                raise Stop("invalid_page")
            issues.add("selected_page_only")
        numbers = [selected] if selected else range(1, min(len(doc), MAX_PAGES) + 1)
        for n in numbers:
            page = doc[n - 1]
            try:
                scale = 2 * zoom
                w, h = (math.ceil(v * scale) for v in page.get_size())
                if not (0 < w <= 65536 and 0 < h <= 65536):
                    raise Stop("dimension_limit")
                if page.get_cropbox() != page.get_mediabox():
                    issues.add("cropped_page")
                for row, y in enumerate(_starts(h), 1):
                    for col, x in enumerate(_starts(w), 1):
                        right, bottom = min(x + EDGE, w), min(y + EDGE, h)
                        pixels += (right - x) * (bottom - y)
                        if pixels > MAX_PIXELS or len(pages) >= MAX_IMAGES:
                            raise Stop("raster_limit")
                        ident = f"p{n:03d}-r{row:02d}-c{col:02d}"
                        img = out / (ident + ".png")
                        crop = tuple(v / scale for v in (x, h - bottom, w - right, y))
                        bitmap = page.render(
                            scale=scale,
                            crop=crop,
                            draw_annots=True,
                            may_draw_forms=False,
                            limit_image_cache=True,
                        )
                        try:
                            with bitmap.to_pil() as image, img.open("xb") as f:
                                image.save(f, format="PNG", compress_level=3)
                        finally:
                            bitmap.close()
                        size += img.stat().st_size
                        if size > OUTPUT_LIMIT:
                            img.unlink()
                            raise Stop("output_limit")
                        item = {
                            "id": ident,
                            "path": img.name,
                            "page": n,
                            "zoom": zoom,
                            "region": [x, y, right, bottom],
                            "canvas": [w, h],
                        }
                        if labels:
                            label = labels[n - 1]
                            if isinstance(label, str):
                                item.update(
                                    sheet=label,
                                    header_id=f"p{n:03d}-r01-c{col:02d}",
                                    left_id=f"p{n:03d}-r{row:02d}-c01",
                                )
                            else:
                                item["slide"] = label
                        pages.append(item)
            finally:
                page.close()


def _render(source, out, root, zoom, selected):
    pages, issues = [], set()
    try:
        _limit_resources()
        ext = source.suffix.lower()[1:]
        if ext not in (*OOXML, *OFFICE, "pdf"):
            raise Stop("unsupported_format")
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= INPUT_LIMIT:
                raise Stop("input_limit")
            raw = stream.read(INPUT_LIMIT + 1)
            if len(raw) != info.st_size:
                raise Stop("input_changed")
        path = root / ("source." + ext)
        path.write_bytes(raw)
        labels = []
        if ext == "pdf":
            if not raw.startswith(b"%PDF-"):
                raise Stop("wrong_format")
        else:
            if ext in OOXML:
                _check_zip(path, ext, issues)
            else:
                _check_legacy(path, ext, issues)
            path, labels = _convert(path, ext, issues)
        _raster(path, out, pages, issues, labels, zoom, selected)
    except Stop as exc:
        issues.add(str(exc))
    except Exception:  # noqa: BLE001 - generic failure only
        issues.add("render_failed")
    return {"pages": pages, "issues": sorted(issues), "complete": bool(pages) and not issues}


def run(source, out, zoom=1, selected=None):
    """Run the native libraries under a killable process group. Require private empty out."""
    out.mkdir(mode=0o700, exist_ok=True)
    if out.is_symlink() or any(out.iterdir()):
        raise ValueError("output_not_empty")
    with tempfile.TemporaryDirectory(prefix="render-") as tmp:
        root = Path(tmp)
        result = root / "result.json"
        pid = os.fork()
        if not pid:
            try:
                os.setsid()
                report = _render(source, out, root, zoom, selected)
                result.write_text(json.dumps(report, allow_nan=False))
                os._exit(0)
            finally:
                os._exit(1)
        error = "worker_failed"
        deadline = time.monotonic() + TIMEOUT
        status = None
        try:
            while True:
                done, code = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = code
                    break
                if time.monotonic() > deadline:
                    error = "timeout"
                    break
                time.sleep(0.05)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            if status is None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
        report = {"pages": [], "issues": [error], "complete": False}
        if (
            status == 0
            and result.is_file()
            and not result.is_symlink()
            and result.stat().st_size <= MIB
        ):
            report = json.loads(result.read_text())
        paths = {p["path"] for p in report["pages"]}
        if len(paths) != len(report["pages"]) or not paths.issubset(
            f.name for f in out.iterdir()
        ):
            raise ValueError("missing_output")
        for f in out.iterdir():
            if f.name not in paths:
                f.unlink()
            elif f.is_symlink() or not f.is_file():
                raise ValueError("unsafe_output")
        temp = out / ".manifest"
        with temp.open("x") as stream:
            json.dump(report, stream, allow_nan=False)
        temp.replace(out / "manifest.json")
        return 0 if report["pages"] else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--zoom", type=int, choices=[1, 2], default=1)
    parser.add_argument("--page", type=int)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        sys.exit(run(args.input, args.output, args.zoom, args.page))
    except Exception:  # noqa: BLE001 - do not expose untrusted paths
        sys.exit(2)
