import hashlib
import json
import os
import unittest
from unittest.mock import Mock, patch

import clean_mail as cm
import deep
import hongxiu_rag
import vault
from tests.test_vault import RESULT, fake


def reply(segments=None, basis=None, needs=False):
    data = {
        **RESULT,
        "attachment_instructions": [],
        "context_ids": [],
        "segments": segments if segments is not None else [[1, 1, "new", "sender", 0]],
        "basis": [1] if basis is None else basis,
        "needs_parent": needs,
    }
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data)}}]
    }


class Validation(unittest.TestCase):
    def test_html_literal_offsets(self):
        raw = "<div>A &amp; B</div>\r\n<blockquote>Q?</blockquote><div>Y</div>"
        self.assertEqual(
            cm.lines({"html_body": raw}),
            [("html_body", raw.index(t), t) for t in ("A &amp; B", "Q?", "Y")],
        )

    def test_downstream_separates_original_and_clean(self):
        import main

        a, im = fake("a")
        _, item = vault.src.project(im, a, "INBOX", 42, 1)
        item.update(
            body="Now 72\nOLD 96\nSignature",
            html_body="",
            contact=False,
            reply=False,
            direction="received",
        )
        with patch.object(
            deep,
            "call",
            return_value=reply(
                [
                    [1, 1, "new", "sender", 0],
                    [2, 2, "history", "other", 0],
                    [3, 3, "signature", "sender", 0],
                ]
            ),
        ):
            _, item["clean"] = cm.classify(item, lambda: None)
        with (
            patch.object(main, "ACCOUNT_ID", "a"),
            patch.object(main, "ADAPTER", a),
            patch.object(main, "cache_mail") as cache,
            patch.object(main.notify_ledger, "claim", return_value=True),
            patch.object(main, "log_stats"),
            patch.object(
                main.inquiry, "notify_if_new_inquiry", return_value=True
            ) as group,
        ):
            main.vault_notify(item, RESULT, "archive")
        self.assertEqual(cache.call_args.args[5], item["body"])
        self.assertEqual(cache.call_args.kwargs["analysis_body"], "Now 72")
        self.assertTrue(group.call_args.kwargs["prepared"])
        self.assertEqual(group.call_args.kwargs["body"], "Now 72")

    def test_history_is_not_deep_evidence(self):
        from tests.test_deep import item, response

        msg = item()
        msg["clean"].update(
            context_ids=[2],
            segments=[
                {"id": 1, "role": "new", "link": 0, "text": "Cancel it."},
                {
                    "id": 2,
                    "role": "history",
                    "speaker": "other",
                    "link": 0,
                    "text": "K14",
                },
            ],
        )
        with patch.object(deep, "call", return_value=response()) as api:
            report = deep.analyze(msg, [], lambda _: None)
        self.assertIn(b"background_only", api.call_args.args[1])
        self.assertEqual(
            (report["state"], report["facts"], report["rejected_facts"]),
            ("review", [], 1),
        )

    def test_coverage(self):
        for parts in [
            [],
            [[1, 1, "new", "sender", 0, "Y"]],
            [[1, 1, "new", "sender", 0, "No"]],
            [[1, 1, "new", "sender", 0]] * 2,
            [[1, 1, "answer", "sender", 99]],
            [[1, 1, "history", "other", 0]],
            [[1, 1, "new", "other", 0]],
        ]:
            with (
                self.subTest(parts=parts),
                patch.object(deep, "call", return_value=reply(parts)),
            ):
                _,report=cm.classify({"body": "Yes"}, lambda: None)
                self.assertEqual(report['state'],'review')
                self.assertEqual(''.join(s['text'] for s in report['segments']),'Yes')

    def test_no_rules_and_no_truncation(self):
        raw = "> " + ("old " * 1700) + "\r\n--\r\nY"
        html = "<blockquote>old</blockquote><div>Y</div>"
        with patch.object(
            deep,
            "call",
            return_value=reply(
                [
                    [1, 2, "history", "other", 0],
                    [3, 3, "answer", "sender", 1],
                    [4, 5, "mirror", "unknown", 0],
                ],
                [3],
            ),
        ) as api:
            _, r = cm.classify(
                {
                    "body": raw,
                    "html_body": html,
                    "direction": "received",
                    "from": "x@example.invalid",
                },
                lambda: None,
            )
        req = json.loads(api.call_args.args[1])
        data = json.loads(req["messages"][1]["content"])
        self.assertEqual(
            (
                req["model"],
                len(req["messages"]),
                data["html_body"],
                data["lines"][0][2],
            ),
            ("deepseek-flash", 2, html, raw.splitlines()[0]),
        )
        self.assertEqual(cm.view(r)["current"], [[3, 1, "Y"]])
        for s in r["segments"]:
            original = raw if s["source"] == "body" else html
            self.assertEqual(
                original[s["start"] : s["start"] + len(s["text"])], s["text"]
            )
        self.assertIn("LAST", hongxiu_rag.build_query("s", "x" * 7000 + "LAST"))

    def test_limits_and_missing_parent(self):
        with patch.object(deep, "call", return_value=reply(needs=True)) as api:
            _, r = cm.classify({"body": "Yes"}, lambda: None)
            self.assertEqual(r["state"], "review")
            with self.assertRaises(cm.Review):
                cm.view(r)
            api.assert_called_once()

    def test_full_window_coverage_and_known_contact(self):
        def answer(_, payload):
            req = json.loads(payload)
            assert "Skip inquiry classification" in req["messages"][0]["content"]
            rows = json.loads(req["messages"][1]["content"])["lines"]
            return reply([[1, len(rows), "new", "sender", 0]])

        raw = "a" * 97000 + "尾\n" + ("客户回复\n" * 1500)
        with patch.object(deep, "call", side_effect=answer) as api:
            vote, report = cm.classify(dict(body=raw, contact=True), lambda: None)
        self.assertGreater(api.call_count, 5)
        self.assertFalse(vote["inquiry"])
        self.assertEqual(report["state"], "complete")
        self.assertEqual(
            "".join(s["text"] for s in report["segments"]), raw.replace("\n", "")
        )
        for s in report["segments"]:
            self.assertTrue(raw.startswith(s["text"], s["start"]))

    def test_inline_and_context(self):
        with patch.object(
            deep,
            "call",
            return_value=reply(
                [
                    [1, 1, "history", "other", 0, "Size? "],
                    [1, 1, "answer", "sender", 1, "M"],
                ]
            ),
        ):
            _, r = cm.classify({"body": "Size? M"}, lambda: None)
        self.assertEqual(cm.view(r)["current"], [[1, 1, "M"]])
        self.assertIn("Size?", cm.render(r))
        self.assertEqual(cm.view(r)["background_only"], [[1, "other", "Size? "]])

    def test_independent_file_validation(self):
        for row in [
            None,
            {},
            {"count": 2, "complete": True, "units": [[1, "p1", "X"]]},
            {"count": 1, "complete": False, "units": [[1, "p1", "X"]]},
            {"count": 1, "complete": True, "units": [[1, "p1", ""]]},
        ]:
            self.assertFalse(deep.check_reading(row))
        with self.assertRaises(cm.Review):
            deep.reading(Mock(), "b", {"key": "a/quarantine/test"}, b"test", "txt", [])


@unittest.skipUnless(os.getenv("CLEAN_TRIAL"), "isolated PostgreSQL only")
class Database(unittest.TestCase):
    def setUp(self):
        self.v = vault.Vault(fake("a")[0], json.loads(os.environ["CLEAN_TRIAL"]))
        with self.v.db() as c:
            self.assertEqual(c.info.dbname, "clean_trial")

    def insert(self, n, body, folder="INBOX", **extra):
        v = self.v
        item = {
            "account_id": "a",
            "key": v.adapter.key(folder, 7, n),
            "folder": folder,
            "uidvalidity": 7,
            "uid": n,
            "direction": "received" if folder == "INBOX" else "sent",
            "body": body,
            "html_body": "",
            "contact": False,
            "reply": True,
            "message_id": f"<{n}@test.invalid>",
            "subject": "same",
            "attachments": [],
            **extra,
        }
        with v.db() as c:
            mid = c.execute(
                "INSERT INTO messages(owner_id,folder,epoch,uid,live,direction,item) VALUES ('a',%s,7,%s,true,%s,%s) RETURNING id",
                (folder, n, item["direction"], vault.Jsonb(item)),
            ).fetchone()["id"]
            v.enqueue(c, mid, "screen")
        return mid

    def test_parent_and_isolation(self):
        v = self.v
        self.insert(
            1,
            "Approve 700?",
            "Sent",
            **{"from": "us@test.invalid", "to": "buyer@test.invalid"},
        )
        child = {
            "from": "buyer@test.invalid",
            "to": "us@test.invalid",
            "in_reply_to": "<1@test.invalid>",
        }
        self.insert(2, "Yes", **child)
        self.insert(3, "Yes", **{**child, "references": "<wrong@test.invalid>"})
        self.insert(4, "Yes", **{**child, "from": "stranger@test.invalid"})
        with patch.object(
            deep,
            "call",
            side_effect=[
                reply(),
                reply(needs=True),
                reply([[1, 1, "answer", "sender", -1]]),
                reply(needs=True),
                reply(needs=True),
            ],
        ) as api:
            for _ in range(4):
                self.assertTrue(v.work("screen"))
            self.assertEqual(api.call_count, 5)
            self.assertIn(b"Approve 700?", api.call_args_list[2].args[1])
            self.assertNotIn(b"Approve 700?", api.call_args_list[3].args[1])
        with v.db() as c:
            rows = c.execute(
                "SELECT item,disposition FROM messages WHERE uid BETWEEN 1 AND 4 ORDER BY uid"
            ).fetchall()
            self.assertEqual(
                [x["disposition"] for x in rows],
                ["archive", "archive", "review", "review"],
            )
            self.assertIn("Approve 700?", cm.render(rows[1]["item"]["clean"]))
            self.assertIsNone(
                cm.parent_context(c, {**rows[1]["item"], "account_id": "b"})
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) n FROM clean_results JOIN messages ON message=id WHERE uid BETWEEN 1 AND 4"
                ).fetchone()["n"],
                4,
            )

    def test_long_body(self):
        mid = self.insert(99, "x" * 98000)
        with patch.object(deep, "call", return_value=reply()) as api:
            self.v.work("screen")
            self.assertGreater(api.call_count, 1)
        with self.v.db() as c:
            row = c.execute("SELECT * FROM messages WHERE id=%s", (mid,)).fetchone()
            self.assertEqual(
                (len(row["item"]["body"]), row["disposition"]), (98000, "archive")
            )
            self.assertTrue(
                c.execute(
                    "SELECT 1 FROM jobs WHERE message=%s AND stage in ('deep','followup')",
                    (mid,),
                ).fetchone()
            )

    def test_original_before_ai(self):
        mid = self.insert(101, "Please quote")
        with self.v.db() as c:
            c.execute(
                "CREATE TABLE original_ready(owner_id text,message bigint primary key,known boolean)"
            )
        try:
            with patch.object(deep, "call", return_value=reply()) as api:
                self.assertFalse(self.v.work("screen"))
                api.assert_not_called()
                with self.v.db() as c:
                    c.execute("insert into original_ready values('a',%s,true)", (mid,))
                self.assertTrue(self.v.work("screen"))
                api.assert_called_once()
            with self.v.db() as c:
                row = c.execute(
                    "select item,result from messages where id=%s", (mid,)
                ).fetchone()
                self.assertTrue(row["item"]["contact"])
                self.assertFalse(row["result"]["inquiry"])
        finally:
            with self.v.db() as c:
                c.execute("drop table original_ready")

    def test_file_cache(self):
        def parse(c, raw=b"file"):
            sha = hashlib.sha256(raw).hexdigest()
            return deep.reading(
                c,
                "a",
                {"size": len(raw), "sha256": sha, "key": "a/quarantine/" + sha},
                raw,
                "txt",
                [],
            )[1]

        ok = {"complete": True, "count": 1, "units": [[1, "page 1", "ABC"]]}

        def response(data):
            return {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps(data)}}
                ]
            }

        with (
            self.v.db() as c,
            patch.object(deep, "native", return_value={"type": "file"}),
            patch.object(
                deep,
                "call",
                side_effect=[
                    response(ok),
                    response(ok),
                    response(ok),
                    response({}),
                    response(ok),
                ],
            ) as api,
        ):
            self.assertFalse(parse(c))
            self.assertTrue(parse(c))
            self.assertFalse(parse(c, b"new"))
            with patch.object(deep, "FILE_VERSION", "changed"):
                self.assertFalse(parse(c))
            self.assertFalse(parse(c, b"partial"))
            self.assertFalse(parse(c, b"partial"))
            self.assertEqual(api.call_count, 5)

    def test_retry_review_archive_without_replaying_delivery(self):
        mid = self.insert(120, "Yes")
        with patch.object(deep, "call", return_value=reply(needs=True)):
            self.v.work("screen")
        with self.v.db() as c:
            c.execute(
                "UPDATE jobs SET state='done' WHERE message=%s AND stage in ('archive','notify')",
                (mid,),
            )
            c.execute(
                "UPDATE jobs SET state='pending',due=now() WHERE stage='screen' AND message=%s",
                (mid,),
            )
        with patch.object(deep, "call", return_value=reply()):
            self.v.work("screen")
        with self.v.db() as c:
            states = {
                r["stage"]: r["state"]
                for r in c.execute(
                    "SELECT stage,state FROM jobs WHERE message=%s", (mid,)
                ).fetchall()
            }
            self.assertEqual(
                (states["deep"], states["notify"], states["archive"]),
                ("pending", "done", "done"),
            )
