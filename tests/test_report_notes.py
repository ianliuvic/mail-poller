import json
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

import clean_mail
import deep
import mail_pipeline
import mail_synthesis
import page_review
import render_transport
import vault
from tests.test_deep import item
from tests.test_mail_synthesis import NOW, claim, context, model
from tests.test_pipeline import obj
from tests.test_vault import fake
from vault_source import Review


def fixture(sid="a1", text="Proposal 17 mm"):
    note = {"id": "comment:1", "location": "paragraph 2", "text": text}
    row = {
        "account_id": "A",
        "message_id": "m1",
        "attachment_id": sid,
        "sha256": "b" * 64,
        "reading_version": page_review.VERSION,
        "status": "partial",
        "filename": "file.docx",
        "content_type": deep.TYPES["docx"],
        "objective_readings": [{"annotations": [note]}],
        "facts": [
            {
                "source_id": sid,
                "location": "note:comment:1 paragraph 2",
                "quote": text,
                "value": text,
            }
        ],
    }
    row["annotation_checksum"] = clean_mail.digest(
        ["A", "m1", sid, row["sha256"], [note]]
    )
    return row


class Sources(unittest.TestCase):
    def test_scope_and_mismatched_values(self):
        ctx = context()
        ctx["attachments"] = [fixture()]
        for key, other in [
            ("account_id", "B"),
            ("message_id", "m2"),
            ("attachment_id", "a2"),
            ("sha256", "c" * 64),
            ("annotation_checksum", "invalid"),
        ]:
            with self.assertRaises(Review):
                mail_pipeline.annotation_sources(ctx, {"a1": {**fixture(), key: other}})
        for key, other in [
            ("quote", "Proposal 19 mm"),
            ("value", "Proposal 19 mm"),
            ("source_id", "a2"),
            ("location", "note:comment:1 elsewhere"),
        ]:
            row = fixture()
            row["facts"][0][key] = other
            with self.assertRaises(Review):
                mail_pipeline.annotation_sources(ctx, {"a1": row})
        row = fixture()
        row["objective_readings"][0]["annotations"][0]["text"] = "modified"
        with self.assertRaises(Review):
            mail_pipeline.annotation_sources(ctx, {"a1": row})

    def test_citation_is_scoped_not_approval(self):
        ctx = context()
        ctx["attachments"] = [fixture(), fixture("a2", "Proposal 19 mm")]
        sources = mail_pipeline.annotation_sources(
            ctx, {r["attachment_id"]: r for r in ctx["attachments"]}
        )
        correct = claim(NOW, value="Proposal 17 mm")
        correct["evidence"].append({"id": "a1", "ref": 1})
        wrong = deepcopy(correct)
        wrong["value"] = "Proposal 19 mm"
        crossed = deepcopy(correct)
        crossed["evidence"][1]["source_id"] = "a2"
        missing = deepcopy(correct)
        missing["evidence"].pop(0)
        report = mail_synthesis.synthesize(
            ctx, model([wrong, crossed, missing, correct])
        )
        self.assertEqual(
            report["rejection_reasons"],
            {
                "unsupported note number": 1,
                "pointer mismatch": 1,
                "no current evidence": 1,
            },
        )
        mail_pipeline.finalize_annotations(report, sources)
        self.assertEqual(
            [s["exact_citation"] for s in report["annotations"]], [True, False]
        )
        self.assertEqual(
            [s["source_id"] for s in report["annotations"]],
            ["a1:comment:1", "a2:comment:1"],
        )
        self.assertTrue(
            all(s["business_status"] == "needs_review" for s in report["annotations"])
        )
        self.assertEqual([f["value"] for f in report["facts"]], ["Proposal 17 mm"])

    def test_original_survives_no_pages_and_context_limit(self):
        notes = fixture(text="one\r\n\n" + "a" * 300)["objective_readings"][0][
            "annotations"
        ]
        with (
            patch.object(
                render_transport,
                "render",
                return_value=([], notes, False, ["renderer_exit"], {}),
            ),
            patch.object(deep, "call") as call,
        ):
            data = page_review.objective(b"bad", "docx", 4)
            self.assertEqual(data["annotations"], notes)
            ctx = context()
            row = fixture(text=notes[0]["text"])
            row["facts"] = []
            row["objective_readings"] = [data]
            ctx["attachments"] = [row]
            report = mail_synthesis.synthesize(ctx, call, max_bytes=1)
            mail_pipeline.finalize_annotations(
                report, mail_pipeline.annotation_sources(ctx, {"a1": row})
            )
            self.assertEqual(report["annotations"][0]["text"], notes[0]["text"])
            self.assertFalse(report["annotations"][0]["exact_citation"])
            call.assert_not_called()


@unittest.skipUnless(os.getenv("ANNOTATION_TRIAL"), "temporary PG only")
class Durable(unittest.TestCase):
    def test_unselected_notes_reach_deep_search(self):
        cfg = json.loads(os.environ["ANNOTATION_TRIAL"])
        cfg["page_enabled"] = True
        adapter, _ = fake("a")
        v = vault.Vault(adapter, cfg)
        msg = item()
        raw = b"PK\x03\x04synthetic"
        msg["attachments"] = [
            {"filename": "doc.docx", "content_type": deep.TYPES["docx"]}
        ]
        notes = [
            {"id": "revision:1", "location": "p14 del", "text": "21"},
            {"id": "revision:2", "location": "p14 ins", "text": "23"},
            {"id": "comment:3", "location": "p24", "text": "CR-76 proposal 60"},
            {
                "id": "comment:4",
                "location": "p25",
                "text": "CR-84 proposal 18\r\n\nsecond line",
            },
        ]
        with v.db() as c:
            self.assertEqual(c.info.dbname, "annotation_trial")
            mid = c.execute(
                "INSERT INTO messages(owner_id,folder,epoch,uid,live,direction,item,disposition,objects) VALUES ('a','INBOX',10,2,true,'received',%s,'archive',%s) RETURNING id",
                (vault.Jsonb(msg), vault.Jsonb([{}, obj(raw)])),
            ).fetchone()["id"]
            v.enqueue(c, mid, "deep")
        with (
            patch.object(deep, "read_object", return_value=raw),
            patch.object(
                render_transport,
                "render",
                return_value=([("p1", [b"x"])], notes, False, [], {"p1": {}}),
            ),
            patch.object(
                page_review,
                "page",
                return_value=("p1", {"ok": True, "lines": ["page only"]}),
            ),
            patch.object(page_review, "ask", side_effect=TimeoutError),
        ):
            self.assertTrue(v.work("deep"))
        with patch.object(
            deep, "call", model([claim(("body", "K14"), field="intent", value="K14")])
        ):
            self.assertTrue(v.work("deep"))
        v = vault.Vault(adapter, cfg)
        with v.db() as c:
            for query in ["cr-84", "CR-76", "a1:revision:1", "p14 ins"]:
                (result,) = v.deep_search(c, query)
                r = result["report"]
                self.assertEqual(result["state"], "partial")
                self.assertEqual(r["attachments"][0]["facts"], [])
                self.assertEqual(
                    [
                        (n["annotation_id"], n["location"], n["text"])
                        for n in r["annotations"]
                    ],
                    [(n["id"], n["location"], n["text"]) for n in notes],
                )
                self.assertFalse(any(n["exact_citation"] for n in r["annotations"]))
            self.assertFalse(v.deep_search(c, "CR-00"))
