"""No external network: run actual gateway/worker processes against synthetic mail."""

import contextlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import accounts
import gateway
import notify_ledger
import providers
import tracking
from tests.test_accounts import FakeIMAP, box

BOOT = """
import os,sys,subprocess,gateway
real=subprocess.Popen
def start(cmd,**kw):
    return real([sys.executable,'-c',%r],**kw)
subprocess.Popen=start
gateway.run()
"""

WORKER = """
import os,runpy,providers,urllib.request,sys
from tests.test_accounts import FakeIMAP
def offline(*args,**kwargs):
    os._exit(99)
urllib.request.urlopen=offline
providers.connect=lambda host,port,user,password,timeout: FakeIMAP(user)
runpy.run_path('main.py',run_name='__main__')
"""


class Rehearsal(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "volume"
        self.root.mkdir()
        self.enterContext(patch.object(accounts, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.alice = box("alice")
        self.alice["integrations"].update(
            FEISHU_VERIFICATION_TOKEN="synthetic-token",
            FEISHU_RECEIVE_ID="synthetic-chat",
            FEISHU_APP_ID="synthetic-app",
        )
        os.environ["MAILBOXES_JSON"] = json.dumps([self.alice])
        (self.root / "last_uid.json").write_text('{"same::INBOX":1}')
        (self.root / "mail_cache.json").write_text(
            json.dumps({"INBOX::1": {"folder": "收件箱", "body": "fixture"}})
        )
        with patch.object(notify_ledger, "DB_PATH", str(self.root / "notify_ledger.db")):
            notify_ledger.claim("same::INBOX::1")
        with patch.object(tracking, "DB_PATH", str(self.root / "tracking.db")):
            tracking.init_db()
            with contextlib.closing(sqlite3.connect(tracking.DB_PATH)) as db:
                db.execute("ALTER TABLE tracking DROP COLUMN legacy_owner")
                db.execute(
                    "INSERT INTO tracking(token,recipient,sender) VALUES(?,?,?)",
                    ("old", "fixture@example.org", self.alice["user"]),
                )
                db.commit()
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copytree(self.root, self.tmp / "cold-backup")
        with accounts.registry(True, "migrate") as db:
            (self.aid,) = db["accounts"]
            with patch("providers.connect", return_value=FakeIMAP("alice")):
                accounts.prepare_cutover(db["accounts"][self.aid])
            accounts.change(db, "enable", self.aid)
            self.bid = accounts.change(db, "add", raw=box("bob"))
            accounts.change(db, "enable", self.bid)

    def start(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = {"PORT": str(self.port), "MAIL_DATA_ROOT": str(self.root)}
        self.process = subprocess.Popen(
            [sys.executable, "-c", BOOT % WORKER],
            env=env,
            cwd=Path(accounts.__file__).parent,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(gateway.stop, self.process)
        self.ready(2)

    def request(self, path, data=None, headers=None):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)) as conn:
            conn.request(
                "POST" if data is not None else "GET",
                path,
                json.dumps(data) if data is not None else None,
                headers or {},
            )
            r = conn.getresponse()
            return r.status, r.read()

    def ready(self, count):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.assertIsNone(self.process.poll())
            try:
                status, body = self.request("/health")
                if status == 200 and json.loads(body)["active"] == count:
                    return
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("gateway not ready")

    def counts(self, aid):
        with contextlib.closing(sqlite3.connect(accounts.directory(aid) / "tracking.db")) as db:
            return dict(db.execute("select token,count(*) from tracking_events group by token"))

    def test_legacy_gate_restart_removal_and_restore(self):
        self.start()
        self.assertEqual(self.request("/t/old.gif")[0], 200)
        self.request("/t/not-registered.gif")
        self.assertEqual(self.counts(self.aid), {"old": 1})
        self.assertEqual(self.counts(self.bid), {})
        path = "/api/tracking/register"
        headers = {"X-Tracking-Key": "token-alice"}
        body = {"sender": self.alice["user"], "recipient": "fixture@example.org", "token": "legacy-new"}
        self.assertEqual(self.request(path, body, headers)[0], 200)
        self.assertEqual(self.request(path, dict(body, account_id=self.bid), headers)[0], 403)
        self.assertEqual(self.request(path, dict(body, sender=box("bob")["user"]), headers)[0], 400)
        self.assertEqual(self.request(path, body, {"X-Tracking-Key": "token-bob"})[0], 401)
        self.assertEqual(self.request("/api/templates", headers=headers)[0], 200)
        self.assertEqual(self.request("/api/templates/save", {"account_id": self.bid}, headers)[0], 403)
        self.assertEqual(self.request("/api/templates", headers={"X-Tracking-Key": "token-bob"})[0], 401)
        bob = {"X-Tracking-Key": "token-bob", "X-Legacy-Owner": self.aid}
        other = dict(body, sender=box("bob")["user"], account_id=self.bid)
        self.assertEqual(self.request("/a/" + self.bid + path, other, bob)[0], 200)
        self.request("/t/legacy-new.gif")
        self.assertEqual(self.counts(self.aid), {"old": 1, "legacy-new": 1})
        self.assertEqual(self.counts(self.bid), {})
        self.request("/a/" + self.bid + "/t/legacy-new.gif")
        self.assertEqual(self.counts(self.bid), {"legacy-new": 1})

        def card(key="INBOX::1", chat="synthetic-chat", token="synthetic-token", **extra):
            payload = {
                "header": {
                    "event_type": "card.action.trigger",
                    "app_id": "synthetic-app",
                    "token": token,
                },
                "event": {
                    "context": {"open_chat_id": chat},
                    "action": {"value": dict(action="view_original", key=key, **extra)},
                },
            }
            resp, raw = self.request("/feishu/callback", payload)
            if resp != 200:
                return resp
            return json.loads(raw).get("toast", {}).get("type", "denied")

        self.assertEqual(card(), "success")  # no Feishu secret, network forbidden by worker stub
        self.assertEqual(card(chat="wrong"), "error")
        self.assertEqual(card(token="wrong"), "denied")
        self.assertEqual(card(key="INBOX::2"), "error")
        self.assertEqual(card(account_id=self.bid), "denied")
        self.assertEqual(card(account_id=self.aid), "error")
        self.assertEqual(card(sig="forged"), 404)
        gateway.stop(self.process)
        self.start()
        self.assertEqual(card(), "success")
        self.assertEqual(self.counts(self.aid), {"old": 1, "legacy-new": 1})
        with accounts.registry(True) as db:
            accounts.change(db, "disable", self.aid)
        self.ready(1)
        self.assertEqual(card(), 404)
        self.assertEqual(self.request("/t/old.gif")[0], 404)
        with accounts.registry(True) as db:
            accounts.change(db, "remove", self.aid)
            new = accounts.change(db, "add", raw=self.alice)
            accounts.change(db, "enable", new)
        self.ready(2)
        self.assertNotEqual(new, self.aid)
        self.assertEqual(card(), 404)
        self.assertEqual(self.request(path, body, headers)[0], 404)
        self.assertEqual(self.request("/t/old.gif")[0], 404)
        self.assertEqual(self.counts(new), {})
        gateway.stop(self.process)
        restored = self.tmp / "restored"
        shutil.copytree(self.tmp / "cold-backup", restored)
        for filename in ("last_uid.json", "mail_cache.json"):
            self.assertEqual((restored / filename).read_bytes(), (self.root / filename).read_bytes())
        with contextlib.closing(sqlite3.connect(restored / "tracking.db")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT token FROM tracking").fetchall(), [("old",)])
            self.assertNotIn("legacy_owner", [r[1] for r in db.execute("PRAGMA table_info(tracking)")])
        self.assertFalse((restored / "accounts-v1.json").exists())

    def test_provenance_denied_for_unrecognized_source(self):
        legacy = self.tmp / "unknown.py"
        legacy.write_text('raise AssertionError("must never execute")')
        a = dict(self.alice, legacy=True, provider="zoho")
        with self.assertRaises(ValueError):
            accounts.import_legacy_zoho(a, legacy)
        self.assertNotIn("ZOHO_MAIL_ACCOUNT_ID", a["integrations"])

    def test_mixed_old_sender_requires_quarantine(self):
        root = self.tmp / "cold-backup"
        with sqlite3.connect(root / "tracking.db") as db:
            db.execute("UPDATE tracking SET sender='not-alice@example.org'")
        with patch.object(accounts, "ROOT", root), self.assertRaises(ValueError):
            accounts.initialize(True)
        self.assertFalse((root / "accounts-v1.json").exists())

    def test_zoho_least_privilege(self):
        a = dict(
            self.alice, account_id="zoho-old", legacy=True, provider="zoho", host="imap.zoho.com.cn"
        )
        env = {
            "ZOHO_CLIENT_ID": "test",
            "ZOHO_CLIENT_SECRET": "fixture",
            "ZOHO_REFRESH_TOKEN": "synthetic",
            "CAMPAIGNS_LISTKEY": "list-a",
            "ZOHO_REGION": "cn",
        }
        with patch("urllib.request.urlopen") as network:
            p = providers.provider(a, env)
            p.verify_contacts("synthetic", "list-a")
            with self.assertRaises(PermissionError):
                p.verify_contacts("synthetic", "other")
            with self.assertRaises(PermissionError):
                p.verify_draft(a["user"], "synthetic")
            bound = providers.provider(
                a, dict(env, ZOHO_MAIL_ACCOUNT_ID="123", LEGACY_ZOHO_BOUND="zoho-old")
            )
            self.assertTrue(bound.verify_draft(a["user"], "synthetic").endswith("/123/messages"))
            with self.assertRaises(PermissionError):
                bound.verify_draft("wrong@example.org", "synthetic")
            network.assert_not_called()
