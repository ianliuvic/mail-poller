import base64
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import clean_mail
import deep
import mail_pipeline
import page_review as pr
import render_broker
import render_transport as rt
from tests.test_deep import item
from tests.test_pipeline import obj

RAW = b"%PDF-1.7"
IMG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 10, 10) + bytes(10)
META = {"page": 1, "canvas": [10, 10], "region": [0, 0, 10, 10], "zoom": 1}


def context():
    m = item()
    m["attachments"] = [{"filename": "doc.pdf", "content_type": "application/pdf"}]
    return mail_pipeline.context(m, [{}, obj(RAW)])


def answer(refs):
    return {
        "refs": refs,
        "usage": "报价",
        "usage_quote": "K14",
        "conflict": False,
        "complete": True,
        "rows": [],
        "uncertainties": [],
    }


class Pages(unittest.TestCase):
    def test_manifest(self):
        page = {**META, "id": "p001-r01-c01", "normal": base64.b64encode(IMG).decode()}
        m = {
            "pages": [page],
            "annotations": [],
            "complete": True,
            "issues": [],
            "has_formulas": False,
        }
        self.assertEqual(rt.validate(m, "pdf")[0], [("p001-r01-c01", [IMG])])
        for change in [
            {"pages": [page, page]},
            {"pages": [dict(page, normal="bad")]},
            {"complete": 1},
            {"annotations": [{"text": "extra"}]},
            {"has_formulas": True},
        ]:
            with self.assertRaises((ValueError, KeyError)):
                rt.validate({**m, **change}, "pdf")

    def test_container_policy(self):
        with self.assertRaises(ValueError):
            render_broker.command("latest", "test")
        args = render_broker.command("sha256:" + "b" * 64, "test")
        for flag in [
            "--network=none",
            "--read-only",
            "--user=65532:65532",
            "--unsetenv-all",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--log-driver=none",
            "--pull=never",
        ]:
            self.assertIn(flag, args)
        self.assertFalse(
            any("socket" in a or "docker.sock" in a or "volume" in a for a in args)
        )

    def test_revision_direction_and_note_scope(self):
        notes = [
            {
                "id": f"revision:{n}",
                "location": f"word/document.xml p3 {tag} id={n}",
                "text": text,
            }
            for n, (tag, text) in enumerate([("del", "21"), ("ins", "23")], 1)
        ]
        m = {
            "complete": True,
            "issues": [],
            "pages": [
                {**META, "id": "p001-r01-c01", "normal": base64.b64encode(IMG).decode()}
            ],
            "annotations": notes,
            "has_formulas": False,
        }
        self.assertEqual(rt.validate(m, "docx")[1], notes)
        for ext, change in [
            ("pptx", {}),
            ("docx", {"kind": "ins"}),
            ("docx", {"id": "invalid:1"}),
        ]:
            with self.assertRaises(ValueError):
                rt.validate({**m, "annotations": [{**notes[0], **change}]}, ext)

    def test_numeric_source_and_no_upload_on_failure(self):
        reply = answer([1])
        reply["rows"] = [
            {
                "source_id": 1,
                "qty": 3,
                "unit_price": "0.10",
                "amount": "0.31",
                "sizes": {"S": 3},
            }
        ]
        with patch.object(pr, "ask", return_value=reply):
            report = pr.review(
                context(),
                "a1",
                {
                    "units": [["p1", ["3 x 0.10 = 0.31"]]],
                    "expected": ["p1"],
                    "issues": [],
                },
            )
        issue = report["numeric_discrepancies"][0]
        self.assertEqual(
            (issue["source_id"], issue["expected"], issue["actual"]),
            ("a1:1", "0.30", "0.31"),
        )
        with (
            patch.object(
                rt,
                "render",
                return_value=([("p1", [IMG])], [], True, ["renderer_exit"], {}),
            ),
            patch.object(deep, "native") as native,
        ):
            self.assertIn("renderer_exit", pr.objective(RAW, "xls", 48)["issues"])
            native.assert_not_called()

    def test_spool_and_output_paths(self):
        import render_entry

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(rt, "SPOOL", root), self.assertRaises(ValueError):
                rt.check_spool()
            (root / "link").symlink_to(root / "file")
            (root / "file").write_bytes(b"ab")
            for path in ["../file", "link", str(root / "file"), "file"]:
                with self.assertRaises((ValueError, OSError)):
                    render_entry.bounded(root, path, 1)
            with self.assertRaises(OSError):
                rt.readfile(root / "link", 4)

    def test_closed_without_isolation(self):
        ctx = context()
        with (
            patch.object(rt, "render", side_effect=FileNotFoundError) as render,
            patch.object(deep, "call") as call,
        ):
            for pages in (False, True):
                report = mail_pipeline.inspect_one(
                    Mock(),
                    ctx,
                    ctx["attachments"][0],
                    obj(RAW),
                    lambda _: RAW,
                    pages=pages,
                    remaining=48,
                )
                self.assertIn(
                    report["uncertainties"][0],
                    ("page_disabled", "isolated_render_unavailable"),
                )
            render.assert_called_once()
            call.assert_not_called()

    def test_changed_read_keeps_both(self):
        with (
            patch.object(
                rt,
                "render",
                return_value=([("p1", [IMG])], [], False, [], {"p1": META.copy()}),
            ),
            patch.object(pr, "enlarged", return_value=([IMG + b"2"], [])),
            patch.object(
                pr, "read_lines", side_effect=[(["OB-1"], False), (["OP-1"], True)]
            ),
        ):
            data = pr.objective(RAW, "pdf", 48)
        self.assertEqual(data["units"], [["p1", ["OB-1"]], ["retry:p1", ["OP-1"]]])
        self.assertFalse(pr.valid(data))
        self.assertIn("reading_disagreement", data["issues"])

    def test_budget_and_partial(self):
        def read(_, content):
            url = content[1]["image_url"]["url"]
            self.assertNotIn("K14", json.dumps(content))
            if base64.b64decode(url.split(",")[1]) == IMG:
                raise TimeoutError
            return ["row"], True

        with (
            patch.object(
                rt,
                "render",
                return_value=(
                    [("p1", [IMG]), ("p2", [IMG + b"b"]), ("p3", [IMG])],
                    [],
                    False,
                    [],
                    {"p1": META.copy(), "p2": META.copy()},
                ),
            ),
            patch.object(pr, "enlarged", return_value=([IMG], [])),
            patch.object(pr, "read_lines", read),
        ):
            data = pr.objective(RAW, "pdf", 4)
        self.assertEqual(data["units"], [["p2", ["row"]]])
        self.assertEqual(data["cost"], 3)
        self.assertEqual(data["expected"], ["p1", "p2", "p3"])
        self.assertIn("page_budget", data["issues"])
        self.assertIn("page_incomplete", data["issues"])

    def test_reuse_account_and_format_scope(self):
        ctx = context()
        slot = ctx["attachments"][0]
        db = Mock()
        data = {
            "units": [["p1", ["number"]]],
            "expected": ["p1"],
            "history": {"p1": [True]},
            "cleanup": True,
            "issues": [],
            "cost": 1,
        }
        key = ("a", slot["sha256"], "pdf", deep.MODEL, pr.VERSION)
        with (
            patch.object(pr, "ask", return_value=answer([1])),
            patch.object(rt, "render", side_effect=FileNotFoundError) as render,
        ):
            for owner, ext, version in [
                ("a", "pdf", pr.VERSION),
                ("b", "pdf", pr.VERSION),
                ("a", "docx", pr.VERSION),
                ("a", "pdf", "old"),
            ]:
                db.execute.return_value.fetchone.return_value = {
                    "reading": data,
                    "checksum": clean_mail.digest(
                        [(owner, key[1], ext, key[3], version), data]
                    ),
                }
                row = pr.inspect(db, ctx, slot, obj(RAW), RAW, "pdf", 4)
                self.assertEqual(
                    row["reused"], (owner, ext, version) == ("a", "pdf", pr.VERSION)
                )
            self.assertEqual(render.call_count, 3)

    def test_reject_out_of_range_and_missing_coverage(self):
        data = {
            "units": [["p1", ["alpha"]], ["p2", ["beta"]]],
            "expected": ["p1", "p2"],
            "issues": [],
        }
        for refs in [[True], [3], [1], [1, 1]]:
            with patch.object(pr, "ask", return_value=answer(refs)):
                row = pr.review(context(), "a1", data)
                self.assertNotEqual(row["status"], "complete")

    def test_cleanup_and_notes(self):
        notes = [{"id": "n1", "location": "Main!B5", "text": "change?"}]

        def fake_native(_, ext, ids):
            if ext == "xlsx":
                ids.append("file-api-test")
            return {}

        with (
            patch.object(
                rt,
                "render",
                return_value=(
                    [("Main p1", [IMG])],
                    notes,
                    True,
                    [],
                    {"Main p1": META.copy()},
                ),
            ),
            patch.object(deep, "native", fake_native),
            patch.object(deep, "call", return_value={"deleted": False}) as delete,
            patch.object(
                pr,
                "read_lines",
                side_effect=[
                    (["table"], True),
                    (["n1 change?"], True),
                    (["Main!A5 =1+2"], True),
                ],
            ),
        ):
            data = pr.objective(b"x", "xlsx", 48)
        self.assertFalse(data["cleanup"])
        self.assertIn("cleanup_unconfirmed", data["issues"])
        self.assertEqual(data["units"][1], ["note:n1 Main!B5", ["change?"]])
        delete.assert_called_once()

    def test_real_zoom_retiles_selected_page(self):
        import render_entry
        import render_pages
        from tests.test_render_pages import make_pdf

        seen = []

        def convert(cmd, **kwargs):
            source, out = map(Path, cmd[3:5])
            zoom = 2 if "--zoom" in cmd else 1
            rc = render_pages.run(source, out, zoom, 1 if zoom == 2 else None)
            return Mock(returncode=rc)

        def send(raw, ext, selected=0):
            with (
                tempfile.TemporaryDirectory() as td,
                patch.object(render_entry.subprocess, "run", convert),
            ):
                return rt.validate(
                    render_entry.run(Path(td), ext, raw, selected), ext, selected
                )

        def read(_, parts):
            seen.append(
                [
                    base64.b64decode(p["image_url"]["url"].split(",")[1])
                    for p in parts[1:]
                ]
            )
            return ["A"], len(seen) > 1

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(rt, "render", send),
            patch.object(pr, "read_lines", read),
        ):
            f = Path(td) / "a.pdf"
            make_pdf(f, 600, 800)
            data = pr.objective(f.read_bytes(), "pdf", 48)
        self.assertEqual([len(x) for x in seen], [1, 4])
        self.assertNotIn(seen[0][0], seen[1])
        self.assertEqual(
            data["positions"]["p001-r01-c01"]["retry_tiles"][0]["canvas"], [2400, 3200]
        )

    def test_zoom_nonfirst_sheet_tile_requires_whole_region(self):
        base = {
            "page": 2,
            "sheet": "Main",
            "canvas": [2950, 500],
            "region": [1920, 0, 2950, 500],
        }
        tiles = [(f"k{n}", [bytes([n])]) for n in range(4)]
        positions = {
            k: dict(
                base,
                zoom=2,
                canvas=[5900, 1000],
                region=[n * 1920, 0, min(5900, n * 1920 + 2048), 1000],
            )
            for n, (k, _) in enumerate(tiles)
        }

        def zoom(entries):
            with patch.object(
                rt,
                "render",
                return_value=(
                    entries,
                    [],
                    False,
                    ["selected_page_only", "render_incomplete"],
                    positions,
                ),
            ) as render:
                images, _ = pr.enlarged(RAW, "xlsx", base)
                render.assert_called_once_with(RAW, "xlsx", 2)
                return images

        self.assertEqual(zoom(tiles), [bytes([n]) for n in (1, 2, 3)])
        with self.assertRaises(ValueError):
            zoom(tiles[:-1])
        positions["k3"]["sheet"] = "Other"
        with self.assertRaises(ValueError):
            zoom(tiles)
