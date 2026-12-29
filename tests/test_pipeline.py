import hashlib
import json
import os
import unittest
from unittest.mock import Mock, patch

import attachment_review
import clean_mail
import deep
import mail_pipeline as pipeline
import mail_synthesis
import vault
from tests.test_attachment_review import READING, response
from tests.test_deep import item
from tests.test_mail_synthesis import NOW, claim, context, model
from tests.test_vault import fake


def file_info(n):
    return {
        "filename": f"pack{n}.txt",
        "content_type": "text/plain",
        "section": str(n + 1),
        "size": 4,
    }


def obj(raw=b"file"):
    sha = hashlib.sha256(raw).hexdigest()
    return {"sha256": sha, "size": len(raw), "key": "a/quarantine/" + sha}


class Adapter(unittest.TestCase):
    def test_partial_file_preserved_on_reread_failure(self):
        msg = item()
        msg["attachments"] = [file_info(1)]
        ctx = pipeline.context(msg, [{}, obj()])
        with (
            patch.object(
                deep, "reading", side_effect=[(READING, False, None), TimeoutError()]
            ),
            patch.object(
                deep, "call", return_value=response(usage_quote="K14", conflict=True)
            ),
            patch.object(deep, "invalidate") as invalidate,
        ):
            report = pipeline.inspect_one(
                Mock(), ctx, ctx["attachments"][0], obj(), lambda _: b"file"
            )
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["facts"][0]["value"], "K14")
        self.assertIn("review_failed", report["uncertainties"])
        self.assertTrue(invalidate.called)

    def test_foreign_parent_rejected(self):
        msg = item()
        msg["in_reply_to"] = "<p@test.invalid>"
        msg["clean"]["parent"] = {
            "message_id": msg["in_reply_to"],
            "key": '["b","Sent",1,1]',
            "lines": {"-1": "foreign"},
        }
        with self.assertRaises(vault.src.Review):
            pipeline.context(msg, [])

    def test_transcript_pointer(self):
        ctx = {"clean_body": "Quote", "inline_replies": []}
        for line, accepted in [(2, True), (0, False), (3, False), (False, False)]:
            result = {
                "source_id": "a1",
                "complete": True,
                "conflict": False,
                "covered": [1],
                "usage": "报价",
                "usage_quote": "Quote",
                "uncertainties": [],
                "facts": [{"source_id": "a1", "unit": 1, "line": line}],
            }
            out = attachment_review._validate(
                result, "a1", [[1, "sheet 1", "Size,Bust\nM,92"]], ctx
            )
            self.assertEqual(bool(out["facts"]), accepted)
            if accepted:
                self.assertEqual(out["facts"][0]["quote"], "M,92")

    def test_archive_sibling_failure(self):
        from email.message import EmailMessage

        msg = EmailMessage()
        msg.set_content("example")
        for raw in (b"first", b"second"):
            msg.add_attachment(
                raw, maintype="application", subtype="pdf", filename="pkg.pdf"
            )
        eml = msg.as_bytes()
        a, _ = fake("a")
        data = item()
        data.update(
            size=len(eml),
            uidvalidity=42,
            key=a.key("INBOX", 42, 2),
            attachments=[{"section": "2"}, {"section": "3"}],
        )
        with (
            patch.object(vault.providers, "fetch", return_value=eml),
            patch.object(
                vault.src,
                "store",
                side_effect=[{"key": "eml"}, TimeoutError(), {"key": "ok"}],
            ) as store,
        ):
            objects = vault.src.archive(a, {}, data)
        self.assertEqual(objects[1]["error"], "archive_failure")
        self.assertEqual(objects[2]["key"], "ok")
        self.assertEqual(store.call_args.args[2], b"second")

    def test_original_only_one_file_and_no_prior_context(self):
        msg = item()
        msg["attachments"] = [file_info(1), file_info(2)]
        ctx = pipeline.context(msg, [{}, obj(), obj(b"two")])
        with (
            patch.object(
                deep,
                "reading",
                return_value=(
                    READING,
                    True,
                    {"type": "file", "file_id": "file-api-test"},
                ),
            ),
            patch.object(deep, "call", return_value=response(usage_quote="K14")) as api,
        ):
            out = pipeline.inspect_one(
                Mock(), ctx, ctx["attachments"][0], obj(), lambda _: b"file"
            )
        self.assertEqual(out["status"], "complete")
        messages = json.loads(api.call_args.args[1])["messages"]
        self.assertEqual(len(messages), 2)
        content = messages[-1]["content"]
        self.assertEqual(content[1]["file_id"], "file-api-test")
        self.assertIn("pack2.txt", content[0]["text"])
        self.assertNotIn("quarantine", content[0]["text"])

    def test_conflicts_and_cleanup(self):
        msg = item()
        msg["attachments"] = [file_info(1)]
        ctx = pipeline.context(msg, [{}, obj()])

        def read(*args, **kwargs):
            args[5].append("file-api-test")
            return READING, not kwargs["force"], None

        with (
            patch.object(deep, "reading", side_effect=read) as reader,
            patch.object(deep, "invalidate") as invalidate,
            patch.object(
                deep,
                "call",
                side_effect=[
                    response(usage_quote="K14", conflict=True),
                    response(usage_quote="K14"),
                    {"deleted": True},
                    TimeoutError(),
                ],
            ),
        ):
            row = pipeline.inspect_one(
                Mock(), ctx, ctx["attachments"][0], obj(), lambda _: b"file"
            )
        self.assertEqual(row["status"], "partial")
        self.assertIn("conflict_on_first_pass", row["uncertainties"])
        self.assertFalse(row["cleanup_confirmed"])
        self.assertTrue(reader.call_args.kwargs["force"])
        self.assertTrue(invalidate.called)

    def test_source_isolation(self):
        msg = item()
        msg["attachments"] = [file_info(1)]
        ctx = pipeline.context(msg, [{}, obj()])
        load = Mock()
        for bad in (
            None,
            {"error": "archive_failure"},
            {**obj(), "key": "b/quarantine/x"},
            {**obj(), "size": deep.MAX_FILE + 1},
        ):
            row = pipeline.inspect_one(Mock(), ctx, ctx["attachments"][0], bad, load)
            self.assertNotEqual(row["status"], "complete")
        load.assert_not_called()

    def test_exact_pointer_resolution(self):
        good = {"id": "a1", "ref": 1, "use": "reference"}
        fact = claim(NOW)
        fact["evidence"].append({"id": "a1", "ref": 1})
        for ref, expected in [
            (good, "complete"),
            (dict(good, ref=2), "partial"),
            (dict(good, quote="made up"), "partial"),
        ]:
            report = mail_synthesis.synthesize(
                context(1), model([fact], [ref]), expected_attachment_ids=["a1"]
            )
            self.assertEqual(report["state"], expected)
            if expected == "complete":
                self.assertEqual(
                    report["facts"][0]["evidence"][1]["quote"], "old back 1"
                )

    def test_instruction_must_come_from_current_text(self):
        rows = clean_mail.lines({"body": "New\nOld"})
        data = {
            "segments": [[1, 1, "new", "sender", 0], [2, 2, "history", "other", 0]],
            "basis": [1],
            "needs_parent": False,
            "context_ids": [2],
            "attachment_instructions": [
                {"attachment_id": "a1", "quote": "Old", "line": 2}
            ],
        }
        clean_mail.validate(data, rows, None)
        self.assertEqual(data['attachment_instructions'],[])
        self.assertEqual(data['basis'],[1])


@unittest.skipUnless(os.getenv("PIPELINE_TRIAL"), "temporary PG only")
class Durable(unittest.TestCase):
    def test_resume_after_one_slot_then_synthesis_timeout(self):
        cfg = json.loads(os.environ["PIPELINE_TRIAL"])
        a, _ = fake("a")
        v = vault.Vault(a, cfg)
        msg = item()
        msg["attachments"] = [file_info(n) for n in range(1, 19)]
        objects = [{}] + [obj()] * 17  # last missing; slots 17-18 over budget
        objects[4] = {"error": "archive_failure"}
        with v.db() as c:
            self.assertEqual(c.info.dbname, "pipeline_trial")
            mid = c.execute(
                "INSERT INTO messages(owner_id,folder,epoch,uid,live,direction,item,disposition,objects) VALUES ('a','INBOX',10,2,true,'received',%s,'archive',%s) RETURNING id",
                (vault.Jsonb(msg), vault.Jsonb(objects)),
            ).fetchone()["id"]
            v.enqueue(c, mid, "deep")
        with (
            patch.object(deep, "read_object", return_value=b"file"),
            patch.object(deep, "reading", return_value=(READING, True, None)) as read,
            patch.object(deep, "call", side_effect=TimeoutError),
        ):
            for n in range(16):
                v = vault.Vault(a, cfg)
                self.assertTrue(v.work("deep"))
            with v.db() as c:
                self.assertEqual(
                    c.execute("select count(*) n from attachment_results").fetchone()[
                        "n"
                    ],
                    18,
                )
            self.assertTrue(v.work("deep"))
            with v.db() as c:
                self.assertEqual(
                    c.execute("select error from jobs").fetchone()["error"],
                    "TimeoutError",
                )
                c.execute("update jobs set due=now()")
            with patch.object(deep, "call", model([claim(("body", "K14"))])):
                self.assertTrue(v.work("deep"))
            self.assertEqual(read.call_count, 30)
        with v.db() as c:
            r = c.execute("select report from deep_results").fetchone()["report"]
            self.assertEqual(len(r["sources"]), 18)
            self.assertEqual(r["state"], "partial")
            self.assertEqual(r["attachments"][3]["uncertainties"], ["archive_failure"])
            self.assertEqual(r["attachments"][16]["uncertainties"], ["request_limit"])
