import contextlib
import datetime as dt
import json
import os
import unittest
from unittest.mock import patch

try:
    import psycopg

    import vault
    import vault_source as src
except ImportError:
    vault = None
import providers


class Source:
    def __init__(self):
        self.epoch = 42
        self.high = 2
        self.calls = []

    def select(self, folder, readonly):
        assert readonly
        return "OK", []

    def response(self, k):
        return k, [str(self.epoch).encode()]

    def uid(self, cmd, uid, fields):
        self.calls.append(fields)
        if cmd == "search":
            return "OK", [b" ".join(str(i).encode() for i in range(1, self.high + 1))]
        assert "BODY.PEEK" in fields
        if "BODYSTRUCTURE" in fields:
            header = b"Subject: hello\r\nMessage-ID: <abc>\r\nReferences: <root>\r\nIn-Reply-To: <parent>\r\n\r\n"
            prefix = f'1 (UID {uid} RFC822.SIZE 500 BODYSTRUCTURE (("TEXT" "PLAIN" NIL NIL NIL "7BIT" 4 1)("TEXT" "HTML" NIL NIL NIL "7BIT" 8 1)("APPLICATION" "ZIP" NIL NIL NIL "BASE64" 90 NIL ("ATTACHMENT" ("FILENAME" "../bad.zip"))) "MIXED") BODY[HEADER] {{{len(header)}}}'.encode()
            return "OK", [(prefix, header), b")"]
        assert "[1]" in fields or "[2]" in fields
        return "OK", [(b"", b"test" if "[1]" in fields else b"<b>x</b>")]


def fake(aid):
    adapter = providers.IMAP(
        {"account_id": aid, "folders": ["INBOX", "Spam"], "sent_folder": "Sent"}
    )
    im = Source()
    adapter.session = lambda: contextlib.nullcontext(im)
    return adapter, im


RESULT = {
    "category": "business",
    "confidence": 0.95,
    "reason": "order",
    "action": "archive",
    "inquiry": True,
    "value": "high",
}


@unittest.skipUnless(vault, "install requirements")
class Unit(unittest.TestCase):
    def test_ambiguous_delivery_is_not_replayed(self):
        import main

        a, im = fake("a")
        _, item = src.project(im, a, "INBOX", 42, 1)
        item.update(direction="received", contact=False, reply=False)
        with (
            patch.object(main, "ADAPTER", a),
            patch.object(main, "ACCOUNT_ID", "a"),
            patch.object(main, "cache_mail"),
            patch.object(main, "log_stats"),
            patch.object(main.notify_ledger, "claim", side_effect=[True, False]),
            patch.object(
                main.inquiry, "notify_if_new_inquiry", side_effect=TimeoutError
            ) as group,
            patch.object(main, "feishu_send_inquiry_card_v2") as direct,
        ):
            for _ in range(2):
                with self.assertRaises(src.Review):
                    main.vault_notify(item, RESULT, "archive")
            group.assert_called_once()
            direct.assert_not_called()

    def test_large_text_partial_fetch(self):
        a, im = fake("a")
        text = b"x" * (5 * 1024**2) + b"END"
        meta = dict(size=len(text), encoding="7bit", charset="utf8")

        def fetch(client, uid, fields):
            offset, size = map(int, fields.split("<")[1][:-1].split("."))
            self.assertLessEqual(size, src.TEXT_BLOCK)
            return text[offset : offset + size]

        with patch.object(
            src, "sections", return_value=[("1", "text/plain", True, meta)]
        ):
            with patch.object(providers, "fetch", side_effect=fetch) as api:
                _, item = src.project(im, a, "INBOX", 42, 1)
                self.assertEqual(item["body"].encode(), text)
                self.assertEqual(api.call_count, 6)
            with patch.object(providers, "fetch", return_value=b""):
                with self.assertRaisesRegex(ValueError, "incomplete text"):
                    src.project(im, a, "INBOX", 42, 1)

    def test_sections(self):
        a, im = fake("a")
        _h, item = src.project(im, a, "Spam", 42, 1)
        self.assertEqual((item["body"], item["html_body"]), ("test", "<b>x</b>"))
        self.assertEqual(item["thread"], ["<root>", "<parent>", "<abc>"])
        self.assertEqual(item["attachments"][0]["section"], "3")
        self.assertEqual(len(im.calls), 3)
        item.update(contact=True, reply=True, direction="received")
        self.assertEqual(src.assess(dict(RESULT, confidence=0.5), item), "review")
        self.assertEqual(
            src.assess(
                dict(
                    RESULT,
                    category="spam",
                    action="metadata",
                    value="none",
                    inquiry=False,
                ),
                item,
            ),
            "review",
        )
        self.assertRaises(src.Review, src.archive, fake("b")[0], {}, item)

    def test_minimal_and_spam(self):
        a, im = fake("a")
        _, item = src.project(im, a, "Spam", 42, 1)
        item.update(contact=False, reply=False, direction="received", body="x" * 1500)
        self.assertEqual(len(src.prompt(item)["body"]), 1000)
        self.assertNotIn("from", src.prompt(item))
        self.assertEqual(
            src.assess(
                dict(
                    RESULT,
                    category="spam",
                    action="metadata",
                    value="none",
                    inquiry=False,
                ),
                item,
            ),
            "metadata",
        )
        with self.assertRaises(ValueError):
            src.assess(dict(RESULT, confidence=True), item)
        with self.assertRaises(PermissionError):
            vault.Vault(a, {"owner": "a", "r2": {"owner": "b"}})


@unittest.skipUnless(vault and os.getenv("VAULT_TRIAL"), "isolated PostgreSQL required")
class Database(unittest.TestCase):
    def test_pipeline(self):
        cfg = json.loads(os.environ["VAULT_TRIAL"])
        a, im = fake("a")
        b, _ = fake("b")
        va = vault.Vault(a, cfg["a"])
        vb = vault.Vault(b, cfg["b"])
        with self.assertRaises(PermissionError):
            vault.Vault(a, cfg["b"])
        with self.assertRaises(psycopg.OperationalError):
            psycopg.connect(**dict(cfg["a"]["pg"], dbname=cfg["b"]["pg"]["dbname"]))
        for v in (va, vb):
            with v.db() as c:
                self.assertEqual(
                    c.execute("SELECT count(*) n FROM messages").fetchone()["n"], 0
                )
            self.assertEqual(v.scan("INBOX", {"epoch": 42, "uid": 1}), 1)
            self.assertEqual(v.scan("INBOX"), 0)

        def context(item):
            return True, True

        with patch.object(src, "project", side_effect=TimeoutError):
            self.assertTrue(va.work("fetch", context))
        va = vault.Vault(a, cfg["a"])

        def reset():
            with va.db() as c:
                c.execute("UPDATE jobs SET due=now() WHERE state='pending'")

        reset()
        self.assertTrue(va.work("fetch", context))
        self.assertTrue(
            va.work(
                "followup",
                followup=lambda item: self.assertEqual(item["account_id"], "a"),
            )
        )
        with patch.object(src, "classify", side_effect=TimeoutError):
            self.assertTrue(va.work("screen"))
        im.high = 3
        self.assertEqual(va.scan("INBOX"), 1)
        self.assertTrue(va.work("fetch", context))
        reset()
        with patch.object(src, "classify", return_value=RESULT) as model:
            self.assertTrue(va.work("screen"))
            self.assertTrue(va.work("screen"))
            self.assertEqual(model.call_count, 1)
        self.assertEqual(vb.status()["stored"], 0)

        def bad(*args):
            raise src.Review("uncertain")

        self.assertTrue(va.work("notify", notify=bad))
        self.assertTrue(va.work("notify", notify=lambda *args: None))
        self.assertFalse(va.work("notify"))
        dates = (dt.date(2026, 1, 1), dt.date(2026, 1, 2))
        self.assertEqual(va.scan("INBOX", dates=dates), 1)
        self.assertEqual(va.scan("INBOX", dates=dates), 0)
        self.assertTrue(va.work("fetch", context))
        self.assertFalse(va.work("screen"))
        self.assertFalse(va.work("notify"))
        with patch.object(src, "archive", side_effect=TimeoutError):
            self.assertTrue(va.work("archive"))
        reset()
        with patch.object(src, "archive", return_value=[{"key": "a/test"}]):
            self.assertTrue(va.work("archive"))
            self.assertTrue(va.work("archive"))
        im.epoch = 43
        self.assertEqual(va.scan("INBOX"), 0)
        self.assertEqual(va.status()["incidents"], 1)
        self.assertEqual(va.scan("Sent", {"epoch": 43, "uid": 2}), 1)
        va.work("fetch", context)
        with patch.object(src, "classify", return_value=RESULT):
            va.work("screen")
        self.assertFalse(va.work("notify"))
        self.assertEqual(va.status()["stored"], 4)
        self.assertEqual(va.scan("Spam", {"epoch": 43, "uid": 2}), 1)
        va.work("fetch", lambda i: (False, False))
        spam = dict(
            RESULT, category="spam", action="metadata", value="none", inquiry=False
        )
        with patch.object(src, "classify", return_value=spam) as model:
            va.work("screen")
            model.assert_called_once()
        with va.db() as c:
            m = c.execute("SELECT * FROM messages WHERE folder='Spam'").fetchone()
            self.assertIsNone(m["header"])
            self.assertNotIn("body", m["item"])
            self.assertFalse(
                c.execute(
                    "SELECT 1 FROM jobs WHERE message=%s AND stage IN ('archive','notify')",
                    (m["id"],),
                ).fetchone()
            )
        print("isolated pipeline passed")


if __name__ == "__main__":
    unittest.main()
