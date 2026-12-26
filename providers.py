"""Mailbox boundary. IMAP locators never stand in for provider REST IDs."""

import contextlib
import email
import imaplib
import json
import os
import re
import ssl
import urllib.request
from typing import Protocol


class MailProvider(Protocol):
    capabilities: set

    def session(self): ...
    def original(self, key): ...
    def verify_draft(self, sender, token): ...


def connect(host, port, user, password, timeout=60):
    client = imaplib.IMAP4_SSL(host, port, timeout=timeout, ssl_context=ssl.create_default_context())
    try:
        client.sock.settimeout(timeout)
        client.login(user, password)
        return client
    except Exception:
        client.shutdown()
        raise


def select(client, folder):
    if (
        client.select('"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"', readonly=True)[0]
        != "OK"
    ):
        raise ValueError("folder unavailable")
    epoch = int(client.response("UIDVALIDITY")[1][0])
    if epoch <= 0:
        raise ValueError("UIDVALIDITY unavailable")
    return epoch


def search(client, last):
    status, data = client.uid("search", None, f"UID {last + 1}:*" if last else "ALL")
    if status != "OK" or not data or not isinstance(data[0], bytes):
        raise ValueError("UID search failed")
    return sorted({int(x) for x in data[0].split() if int(x) > last})


def fetch(client, uid, fields="BODY.PEEK[]"):
    status, parts = client.uid("fetch", str(uid), f"({fields})")
    if status == "OK":
        for part in parts:
            if isinstance(part, tuple) and isinstance(part[1], bytes):
                return part[1]
    raise ValueError("UID fetch failed")


class IMAP:
    def __init__(self, account, env=None):
        self.account = account
        self.id = account["account_id"]
        self.env = os.environ if env is None else env
        self.capabilities = {"read", "history", "attachment", "original"}
        if account.get("sent_folder"):
            self.capabilities.add("sent")
        if account.get("brand") == "hongxiu" and self.env.get("DEEPSEEK_API_KEY"):
            self.capabilities.add("analysis")
            if self.env.get("HONGXIU_RAG_TOKEN"):
                self.capabilities.add("reply")

    @contextlib.contextmanager
    def session(self):
        a = self.account
        client = connect(
            a["host"],
            int(a.get("port", 993)),
            a["user"],
            a["password"],
            int(self.env.get("IMAP_TIMEOUT_SECONDS", 60)),
        )
        try:
            yield client
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    def key(self, folder, epoch, uid):
        return json.dumps([self.id, folder, epoch, uid], separators=(",", ":"))

    def parse(self, key):
        owner, folder, epoch, uid = json.loads(key)
        if (
            owner != self.id
            or folder not in self.account["folders"]
            or any(type(v) is not int or v <= 0 for v in (epoch, uid))
            or self.key(folder, epoch, uid) != key
        ):
            raise ValueError("invalid source")
        return folder, epoch, uid

    def original(self, key):
        folder, epoch, uid = self.parse(key)
        with self.session() as client:
            if select(client, folder) != epoch:
                raise ValueError("expired UID")
            return email.message_from_bytes(fetch(client, uid))

    def attachment(self, key, index):
        if type(index) is not int or index < 0:
            raise ValueError("invalid attachment")
        parts = [
            p
            for p in self.original(key).walk()
            if not p.is_multipart() and (p.get_filename() or p.get_content_disposition() == "attachment")
        ]
        return parts[index].get_payload(decode=True)

    def verify_draft(self, sender, token):
        raise PermissionError("draft unavailable")


class Zoho(IMAP):
    def __init__(self, account, env=None):
        super().__init__(account, env)
        e = self.env
        region = e.get("ZOHO_REGION")
        self.api_id = e.get("ZOHO_MAIL_ACCOUNT_ID", "")
        if region in ("cn", "com") and all(
            e.get(k) for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN")
        ):
            if e.get("CAMPAIGNS_LISTKEY"):
                self.capabilities.add("contacts")
            if not re.fullmatch("[0-9]+", self.api_id):
                return
            self.capabilities.add("draft")
            self.base = "https://mail.zoho." + ("com.cn" if region == "cn" else "com") + "/api/accounts"

    def verify_draft(self, sender, token):
        if "draft" not in self.capabilities or sender != self.account["user"] or not token:
            raise PermissionError("draft unavailable")
        # A confirmed single-mailbox migration can keep the original OAuth grant.
        if self.account.get("legacy") and self.env.get("LEGACY_ZOHO_BOUND") == self.id:
            return f"{self.base}/{self.api_id}/messages"
        req = urllib.request.Request(self.base, headers={"Authorization": "Zoho-oauthtoken " + token})
        with urllib.request.urlopen(req, timeout=30) as response:
            accounts = json.load(response)["data"]
        if not any(
            str(a.get("accountId")) == self.api_id
            and sender.casefold() == (a.get("primaryEmailAddress") or "").casefold()
            for a in accounts
        ):
            raise PermissionError("unverified Zoho identity")
        return f"{self.base}/{self.api_id}/messages"

    def verify_contacts(self, token, listkey):
        if (
            not token
            or "contacts" not in self.capabilities
            or self.env.get("CAMPAIGNS_LISTKEY") != listkey
        ):
            raise PermissionError("unverified campaign list")


PROVIDERS = {"imap": IMAP, "zoho": Zoho}


def provider(account, env=None) -> MailProvider:
    return PROVIDERS[account["provider"]](account, env)
