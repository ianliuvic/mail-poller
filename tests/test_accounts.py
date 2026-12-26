import contextlib
import http.client
import io
import json
import os
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import accounts
import followups
import gateway
import inquiry
import main
import notify_ledger
import providers
import tracking


def box(name):
    return {
        "host": "imap.example.org",
        "user": name + "@example.org",
        "password": "synthetic-" + name,
        "folders": ["INBOX"],
        "sent_folder": "Sent",
        "name": "same",
        "integrations": {"TRACKING_PAGE_TOKEN": "token-" + name},
    }


class FakeIMAP:
    epoch = 41
    high = 1

    def __init__(self, who):
        self.who = who

    def select(self, name, readonly):
        assert readonly
        self.folder = name
        return "OK", []

    def response(self, name):
        assert name == "UIDVALIDITY"
        return name, [str(self.epoch).encode()]

    def uid(self, op, uid, fields):
        if op == "search":
            # Deliberately return a stale UID too, as an IMAP n:* range can do.
            return "OK", [b" ".join(str(n).encode() for n in range(1, self.high + 1))]
        assert "PEEK" in fields
        msg = EmailMessage()
        msg["From"] = "same@example.org"
        msg["To"] = self.who + "@example.org"
        msg["Subject"] = self.who
        msg["Message-ID"] = "<same@example.org>"
        msg.set_content("synthetic " + self.who)
        msg.add_attachment(
            self.who.encode(), maintype="application", subtype="octet-stream", filename="same.bin"
        )
        return "OK", [(b"meta", msg.as_bytes())]

    def logout(self):
        pass


class Accounts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(accounts, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {"MAILBOXES_JSON": "[]"}, clear=True))
        self.enterContext(
            patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden"))
        )
        self.enterContext(patch("imaplib.IMAP4_SSL", side_effect=AssertionError("network forbidden")))
        self.db = accounts.initialize()
        self.people = []
        for who in ("alice", "bob"):
            aid = accounts.change(self.db, "add", raw=box(who))
            accounts.change(self.db, "enable", aid)
            self.people.append(self.db["accounts"][aid])

    @contextlib.contextmanager
    def worker(self, a, client):
        env = accounts.environment(a)
        adapter = providers.provider(a, env)
        with contextlib.ExitStack() as stack:
            for mod, attrs in (
                (
                    main,
                    dict(
                        ACCOUNT_ID=a["account_id"],
                        ADAPTER=adapter,
                        MAILBOXES=[a],
                        FEISHU_VERIFICATION_TOKEN="synthetic-token",
                        **{k: env[k] for k in accounts.FILES if hasattr(main, k)},
                    ),
                ),
                (
                    tracking,
                    {
                        "DB_PATH": env["TRACKING_DB"],
                        "ACCOUNT_ID": a["account_id"],
                        "SELF_EMAILS": {a["user"]},
                    },
                ),
                (followups, {"DB_PATH": env["TRACKING_DB"]}),
                (inquiry, {"STATE_FILE": env["INQUIRY_STATE_FILE"]}),
                (notify_ledger, {"DB_PATH": env["NOTIFY_LEDGER_PATH"]}),
            ):
                stack.enter_context(patch.multiple(mod, **attrs))
            tracking.init_db()
            followups.init_db()
            stack.enter_context(patch("providers.connect", return_value=client))
            yield adapter

    def test_same_identifiers_callbacks_restart_epoch_and_sent(self):
        actions = []
        for who, a in zip(("alice", "bob"), self.people):
            client = FakeIMAP(who)
            with self.worker(a, client) as adapter, patch("main.feishu_post_card") as card:
                main.poll_once()
                card.assert_not_called()
                client.high = 2
                main.poll_once()
                card.assert_called_once()
                key = adapter.key("INBOX", 41, 2)
                entry = main.load_mail_cache()[key]
                self.assertEqual(entry["subject"], who)
                self.assertEqual(adapter.attachment(key, 0), who.encode())
                self.assertFalse(notify_ledger.claim(key))
                index = main.collect_sent(a)["index"]
                self.assertEqual(index["recipient_emails"], {a["user"]})
                self.assertEqual(index["message_ids"], {"same@example.org"})
                action = main.action_value("view_original", key)
                self.assertTrue(main.authorized_action(action))
                self.assertFalse(main.authorized_action(dict(action, action="add_contact")))
                self.assertFalse(main.authorized_action(main.action_value("save_draft", key)))
                self.assertEqual(main._load_stats_window("")[0]["subject"], who)
                if actions:
                    self.assertFalse(main.authorized_action(actions[0]))
                    with self.assertRaises(ValueError):
                        adapter.attachment(actions[0]["key"], 0)
                actions.append(action)
            with self.worker(a, client) as restarted, patch("main.feishu_post_card") as card:
                main.poll_once()
                self.assertTrue(main.authorized_action(action))
                client.epoch += 1
                main.poll_once()
                self.assertFalse(main.authorized_action(action))
                card.assert_not_called()
                with self.assertRaises(ValueError):
                    restarted.original(key)
                client.high = 3
                main.poll_once()
                card.assert_called_once()
        self.assertNotEqual(actions[0]["key"], actions[1]["key"])

    def test_tracking_session_contact_and_followup(self):
        for a in self.people:
            with self.worker(a, FakeIMAP("test")):
                self.assertEqual(followups.list_items(), [])
                self.assertFalse(inquiry.already_screened("same@example.org"))
                inquiry._remember("same@example.org", True, 0.8, "ok", "subject")
                self.assertTrue(inquiry.already_screened("same@example.org"))
                self.assertFalse(
                    tracking.register("t", "same@example.org", "subject", "wrong@example.org", "test")
                )
                self.assertTrue(tracking.register("t", "same@example.org", "subject", a["user"], "test"))
                self.assertEqual(len(followups.list_items()), 1)
                self.assertEqual(tracking.snapshot()["rows"][0]["sender"], a["user"])
                self.assertFalse(
                    tracking.register("t2", "same@example.org", "subject", a["user"], "test", "missing")
                )

    def test_history_archive_never_changes_live_state(self):
        for a in self.people:
            with self.worker(a, FakeIMAP(a["user"])), patch("main.feishu_post_card") as card:
                self.assertEqual(accounts.history(a, "INBOX", 10), 1)
                self.assertEqual(main.load_state(), {})
                self.assertEqual(len(list(accounts.directory(a["account_id"]).rglob("*.eml"))), 1)
                card.assert_not_called()

    def test_registry_restart_readd_and_secrets(self):
        with accounts.registry(True, "init") as db:
            aid = accounts.change(db, "add", raw=box("alice"))
            accounts.change(db, "enable", aid)
        with accounts.registry(True) as db:
            self.assertTrue(db["accounts"][aid]["enabled"])
            base = accounts.directory(aid)
            base.mkdir(parents=True)
            (base / "history").touch()
            accounts.change(db, "disable", aid)
            accounts.change(db, "remove", aid)
            other = accounts.change(db, "add", raw=box("alice"))
            self.assertNotEqual(other, aid)
            self.assertTrue((base / "history").exists())
            with self.assertRaises(ValueError):
                accounts.change(db, "enable", aid)
            with self.assertRaises(ValueError):
                accounts.change(db, "add", raw=dict(box("bob"), account_id=aid))
        path = self.root / "accounts-v1.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with (
            patch.object(sys, "argv", ["accounts.py", "list"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            accounts.cli()
        self.assertNotIn("synthetic-", output.getvalue())
        self.assertNotIn("token-", output.getvalue())

    def test_migration_preserves_legacy_and_quarantines_ambiguous(self):
        old = self.root / "last_uid.json"
        old.write_text('{"same::INBOX":10}')
        (self.root / "mail_cache.json").write_text('{"INBOX::10":{}}')
        with sqlite3.connect(self.root / "tracking.db") as conn:
            conn.execute("create table fixture (id integer)")
            conn.execute("insert into fixture values (123)")
        os.environ["MAILBOXES_JSON"] = json.dumps([box("alice"), box("bob")])
        with self.assertRaises(ValueError):
            accounts.initialize(True)
        os.environ["MAILBOXES_JSON"] = json.dumps([box("alice")])
        with self.assertRaises(ValueError):
            accounts.initialize()
        with accounts.registry(True, "migrate") as db:
            (aid,) = db["accounts"]
        base = accounts.directory(aid)
        self.assertEqual(old.read_text(), (base / "legacy-last_uid.json").read_text())
        self.assertFalse((base / "mail_cache.json").exists())
        with sqlite3.connect(base / "tracking.db") as conn:
            self.assertEqual(conn.execute("select id from fixture").fetchone(), (123,))
        with self.assertRaises(ValueError), accounts.registry(True, "migrate"):
            pass
        a = db["accounts"][aid]
        a["enabled"] = False
        client = FakeIMAP("alice")
        with patch("providers.connect", return_value=client):
            with self.assertRaises(ValueError):
                accounts.prepare_cutover(a)
            client.high = 10
            accounts.prepare_cutover(a)
            self.assertEqual(
                json.loads((base / "last_uid.json").read_text())[json.dumps([aid, "INBOX"])],
                {"epoch": 41, "uid": 10},
            )
            with self.assertRaises(ValueError):
                accounts.prepare_cutover(a)

    def test_cli_secret_redaction_and_restart(self):
        def cli(*args, data=None):
            return subprocess.run(
                [sys.executable, str(Path(accounts.__file__)), *args],
                input=json.dumps(data),
                check=False,
                text=True,
                capture_output=True,
                env={"MAIL_DATA_ROOT": str(self.root)},
                timeout=5,
            )

        self.assertEqual(cli("init").returncode, 0)
        result = cli("add", data=box("alice"))
        self.assertEqual(result.returncode, 0)
        aid = result.stdout.split()[0]
        self.assertIn(aid, cli("list").stdout)
        self.assertEqual(cli("credentials", aid, data={"password": "new-secret"}).returncode, 0)
        self.assertEqual(cli("enable", aid).returncode, 0)
        self.assertNotEqual(cli("remove", aid).returncode, 0)
        self.assertEqual(cli("disable", aid).returncode, 0)
        self.assertEqual(cli("remove", aid).returncode, 0)
        bad = cli("add", data=dict(box("alice"), host="bad\nhost"))
        self.assertNotEqual(bad.returncode, 0)
        self.assertNotIn("synthetic-", bad.stdout + bad.stderr)
        self.assertNotIn("new-secret", cli("list").stdout)

    def test_zoho_identity_and_credentials(self):
        os.environ.update(ZOHO_REFRESH_TOKEN="not-inherited", FEISHU_APP_SECRET="not-inherited")
        for a in self.people:
            self.assertNotIn("not-inherited", accounts.environment(a).values())
            with patch("providers.connect", return_value=FakeIMAP("test")) as connect:
                with providers.provider(a, {}).session():
                    pass
                self.assertEqual(connect.call_args.args[2:4], (a["user"], a["password"]))
        zoho = dict(self.people[0], host="imap.zoho.com.cn", provider="zoho")
        env = {
            "ZOHO_CLIENT_ID": "id",
            "ZOHO_CLIENT_SECRET": "private",
            "ZOHO_REFRESH_TOKEN": "fake",
            "ZOHO_MAIL_ACCOUNT_ID": "9876",
            "ZOHO_REGION": "cn",
        }
        adapter = providers.provider(zoho, env)
        self.assertNotIn("draft", providers.provider(zoho, {}).capabilities)
        with patch("urllib.request.urlopen") as call:

            def response(address):
                return io.BytesIO(
                    json.dumps({"data": [{"accountId": 9876, "primaryEmailAddress": address}]}).encode()
                )

            call.return_value = response("other@example.org")
            with self.assertRaises(PermissionError):
                adapter.verify_draft(zoho["user"], "token")
            call.return_value = response(zoho["user"])
            self.assertTrue(adapter.verify_draft(zoho["user"], "token").endswith("/9876/messages"))
            self.assertEqual(call.call_args.args[0].get_method(), "GET")

    def test_routes_require_source(self):
        with self.assertRaises(ValueError):
            gateway.route("/tracking", b"")
        self.assertEqual(gateway.route("/a/alice/tracking", b""), ("alice", "/tracking"))
        with self.assertRaises(KeyError):
            gateway.route("/feishu/callback", b"{}")
        with patch.object(tracking, "PAGE_TOKEN", ""):
            self.assertFalse(tracking.authorized({}, {}))

    def test_http_gateway_isolates_dashboard(self):
        # Real loopback HTTP and private Unix socket, no poller or external network.
        path = str(self.root / "local")
        with (
            socketserver.UnixStreamServer(path, main.Health) as local,
            gateway.ThreadingHTTPServer(("127.0.0.1", 0), gateway.Gateway) as web,
        ):
            web.routes = {"alice": path}
            web.valid = True
            for server in (local, web):
                threading.Thread(target=server.serve_forever, daemon=True).start()
            try:

                def request(path, cookie=""):
                    conn = http.client.HTTPConnection(*web.server_address, timeout=3)
                    try:
                        conn.request("GET", path, headers={"Cookie": cookie})
                        r = conn.getresponse()
                        r.read()
                        return r.status
                    finally:
                        conn.close()

                with patch.multiple(tracking, PAGE_TOKEN="alice-only", ACCOUNT_ID="alice"):
                    self.assertEqual(request("/health"), 200)
                    self.assertEqual(request("/tracking"), 404)
                    self.assertEqual(request("/a/bob/tracking"), 404)
                    self.assertEqual(request("/a/alice/tracking", "tracking_auth=bob-only"), 401)
                    self.assertEqual(request("/a/alice/tracking", "tracking_auth=alice-only"), 200)
            finally:
                web.shutdown()
                local.shutdown()

    def test_invalid_settings(self):
        for bad in [
            {"provider": "zoho"},
            {"brand": "other"},
            {"folders": ["bad\n"]},
            {"password": ""},
            {"integrations": {"STATE_FILE": "other"}},
            {"integrations": {"ZOHO_REFRESH_TOKEN": "test"}},
        ]:
            with self.assertRaises(ValueError):
                accounts.normalize(dict(box("a"), **bad))
        with self.assertRaises(ValueError):
            accounts.change(
                self.db, "add", raw=dict(box("c"), integrations={"TRACKING_PAGE_TOKEN": "token-alice"})
            )
