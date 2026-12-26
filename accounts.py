"""Local administrative CLI and private, versioned account registry."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from providers import PROVIDERS, fetch, provider, search, select

ROOT = Path(os.environ.get("MAIL_DATA_ROOT", "/data"))
FILES = {
    "STATE_FILE": "last_uid.json",
    "SENT_SET_FILE": "sent_set.json",
    "MAIL_CACHE_FILE": "mail_cache.json",
    "MAIL_STATS_FILE": "mail_stats.jsonl",
    "REPORTS_DIR": "reports",
    "TRACKING_DB": "tracking.db",
    "NOTIFY_LEDGER_PATH": "notify_ledger.db",
    "CONTACTS_CACHE_FILE": "contacts.json",
    "INQUIRY_STATE_FILE": "inquiry_seen.json",
    "KNOWLEDGE_DIR": "knowledge",
}
INTEGRATIONS = {
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_RECEIVE_ID",
    "FEISHU_RECEIVE_ID_TYPE",
    "FEISHU_VERIFICATION_TOKEN",
    "TRACKING_PAGE_TOKEN",
    "TRACKING_REGISTER_KEY",
    "TRACKING_SELF_IPS",
    "ZOHO_REGION",
    "ZOHO_CLIENT_ID",
    "ZOHO_CLIENT_SECRET",
    "ZOHO_REFRESH_TOKEN",
    "ZOHO_MAIL_ACCOUNT_ID",
    "CAMPAIGNS_LISTKEY",
    "INQUIRY_WEBHOOK_URL",
    "HONGXIU_RAG_TOKEN",
    "DEEPSEEK_API_KEY",
}
LEGACY_ONLY = {
    "EVOLUTION_BASE_URL",
    "EVOLUTION_API_KEY",
    "EVOLUTION_INSTANCE",
    "WA_OWN_JID",
    "HONGXIU_RAG_URL",
    "DEEPSEEK_BASE_URL",
}
SHARED = {
    "PATH",
    "LANG",
    "TZ",
    "POLL_INTERVAL_SECONDS",
    "IMAP_TIMEOUT_SECONDS",
    "POLL_STALE_SECONDS",
    "POLL_WATCHDOG_INTERVAL_SECONDS",
    "CONTACTS_SYNC_TZ",
    "FOLLOWUP_HOUR",
    "FOLLOWUP_MINUTE",
    "FOLLOWUP_TZ",
    "FOLLOWUP_MAX_ATTEMPTS",
    "FOLLOWUP_SNOOZE_DAYS",
    "FOLLOWUP_GIVE_UP_AFTER_DAYS",
    "TRACKING_DEDUPE_SECONDS",
    "INQUIRY_MIN_CONFIDENCE",
    "INQUIRY_FORM_MIN_CONFIDENCE",
    "INQUIRY_MAX_TEXT_CHARS",
    "WA_SYNC_DAYS",
    "WA_SYNC_INTERVAL_SECONDS",
    "HONGXIU_RAG_TOP_K",
    "HONGXIU_RAG_TIMEOUT_SECONDS",
    "DEEPSEEK_MODEL",
    "DEEPSEEK_REPLY_MODEL",
}


def require(ok):
    if not ok:
        raise ValueError("invalid configuration or source")


def atomic(path, obj):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def normalize(raw):
    require(
        isinstance(raw, dict)
        and set(raw)
        <= {
            "account_id",
            "name",
            "host",
            "port",
            "user",
            "password",
            "folders",
            "folder",
            "sent_folder",
            "provider",
            "brand",
            "integrations",
            "enabled",
        }
    )
    a = dict(raw)
    for k in ("host", "user", "password"):
        require(isinstance(a[k], str) and a[k].strip() and not re.search(r"[\x00\r\n]", a[k]))
    a["host"] = a["host"].lower()
    require(re.fullmatch("[a-z0-9.-]+", a["host"]))
    a["port"] = int(a.get("port", 993))
    require(0 < a["port"] <= 65535)
    a["folders"] = a.get("folders") or [a.pop("folder", "INBOX")]
    folders = a["folders"]
    require(isinstance(folders, list) and len(folders) == len(set(folders)))
    for folder in folders + ([a["sent_folder"]] if a.get("sent_folder") else []):
        require(isinstance(folder, str) and re.fullmatch("[ -~]+", folder))
    zoho = bool(re.fullmatch(r"imap(?:pro)?\.zoho\.com(?:\.cn)?", a["host"]))
    a.setdefault("provider", "zoho" if zoho else "imap")
    require(a["provider"] in PROVIDERS and (a["provider"] != "zoho" or zoho))
    require(a.get("brand") in (None, "hongxiu"))
    require(type(a.get("enabled", True)) is bool)
    e = a.setdefault("integrations", {})
    require(
        isinstance(e, dict)
        and set(e) <= INTEGRATIONS
        and all(isinstance(v, str) and v == v.strip() and "\x00" not in v for v in e.values())
    )
    if a["provider"] != "zoho":
        require(not any(k.startswith(("ZOHO_", "CAMPAIGNS_")) for k in e))
    elif e.get("ZOHO_REGION"):
        require(e["ZOHO_REGION"] == ("cn" if a["host"].endswith(".cn") else "com"))
    if e.get("ZOHO_MAIL_ACCOUNT_ID"):
        require(re.fullmatch("[0-9]+", e["ZOHO_MAIL_ACCOUNT_ID"]))
    if e.get("INQUIRY_WEBHOOK_URL"):
        require(e["INQUIRY_WEBHOOK_URL"].startswith("https://open.feishu.cn/"))
    if e.get("TRACKING_PAGE_TOKEN"):
        require(re.fullmatch("[A-Za-z0-9._~+=/-]+", e["TRACKING_PAGE_TOKEN"]))
    if a.get("name") is not None:
        require(isinstance(a["name"], str))
    return a


def validate(db):
    require(db["version"] == 1)
    identities, destinations = set(), {}
    require(sum(bool(a.get("legacy")) for a in db["accounts"].values()) <= 1)
    for aid, a in db["accounts"].items():
        require(re.fullmatch("[a-z][a-z0-9_-]{2,47}", aid) and aid == a["account_id"])
        if a.get("removed"):
            continue
        require(not a.get("legacy_source_verified") or a.get("legacy"))
        check = {k: v for k, v in a.items() if k not in ("legacy", "legacy_source_verified")}
        require(normalize(check) == check)
        identity = (a["host"], a["user"].casefold())
        require(identity not in identities)
        identities.add(identity)
        e = a["integrations"]
        for k in (
            "TRACKING_PAGE_TOKEN",
            "TRACKING_REGISTER_KEY",
            "FEISHU_RECEIVE_ID",
            "CAMPAIGNS_LISTKEY",
            "INQUIRY_WEBHOOK_URL",
            "ZOHO_MAIL_ACCOUNT_ID",
            "ZOHO_REFRESH_TOKEN",
        ):
            if e.get(k):
                dest = ("tracking" if k.startswith("TRACKING_") else k, e[k])
                require(destinations.setdefault(dest, aid) == aid)


def directory(aid):
    require(re.fullmatch("[a-z][a-z0-9_-]{2,47}", aid))
    return ROOT / "accounts" / aid


def migrate(a):
    """Explicit offline migration. Never update or delete the legacy source."""
    dest = directory(a["account_id"])
    require(not dest.exists())
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        staging = Path(tmp) / "stage"
        staging.mkdir(mode=0o700)
        for var, filename in FILES.items():
            src = Path(os.environ.get(var) or ROOT / filename)
            if not src.exists():
                continue
            require(
                not src.is_symlink()
                and src.resolve().is_relative_to(ROOT.resolve())
                and src.resolve() != ROOT.resolve()
            )
            target = staging / filename
            if filename.endswith(".db"):
                with (
                    sqlite3.connect(src.as_uri() + "?mode=ro", uri=True) as old,
                    sqlite3.connect(target) as new,
                ):
                    old.backup(new)
                    require(new.execute("pragma integrity_check").fetchone() == ("ok",))
                    if var == "TRACKING_DB" and new.execute("PRAGMA table_info(tracking)").fetchall():
                        # Stamp only rows that existed at cutover. Never infer ownership from recipients.
                        require(
                            not new.execute(
                                "SELECT 1 FROM tracking WHERE coalesce(sender,'')<>'' AND lower(trim(sender))<>lower(?) LIMIT 1",
                                (a["user"],),
                            ).fetchone()
                        )
                        new.execute("ALTER TABLE tracking ADD COLUMN legacy_owner TEXT")
                        new.execute(
                            "UPDATE tracking SET legacy_owner=? WHERE coalesce(sender,'')='' OR lower(trim(sender))=lower(?)",
                            (a["account_id"], a["user"]),
                        )
            elif src.is_dir():
                require(not any(p.is_symlink() for p in src.rglob("*")))
                shutil.copytree(src, target)
            else:
                shutil.copyfile(src, target)
        state = staging / FILES["STATE_FILE"]
        if state.exists():
            name = a.get("name", a["user"])
            require(
                all(
                    k == name or k in {name + "::" + f for f in a["folders"]}
                    for k in json.loads(state.read_text())
                )
            )
        # Keep old locators separate. Only a verified legacy callback can use them.
        for var in ("STATE_FILE", "MAIL_CACHE_FILE", "SENT_SET_FILE"):
            path = staging / FILES[var]
            if path.exists():
                path.rename(staging / ("legacy-" + path.name))
        staging.rename(dest)


def import_legacy_zoho(a, source):
    """Read only known constants, never execute legacy code or assume a default identity."""
    content = Path(source).read_bytes()
    require(
        hashlib.sha256(content).hexdigest()
        == "098eeeeeb0f802e8ad74e12e770a7fbeac25756bfa22b04fef63f13e9ebddd2e"
    )
    require(a.get("legacy") and a["provider"] == "zoho")
    old_sender = re.search(r'^REPLY_FROM_ADDR = "([^"\n]+)"$', content.decode(), re.MULTILINE)
    old_id = re.search(
        r'^ZOHO_MAIL_ACCOUNT_ID = os.environ.get\("ZOHO_MAIL_ACCOUNT_ID", "([0-9]+)"\)$',
        content.decode(),
        re.MULTILINE,
    )
    require(old_sender and old_id and old_sender[1].casefold() == a["user"].casefold())
    require(not a["integrations"].get("ZOHO_MAIL_ACCOUNT_ID"))
    a["integrations"]["ZOHO_MAIL_ACCOUNT_ID"] = old_id[1]
    a["legacy_source_verified"] = True


def initialize(legacy=False, brand=None, quarantine=False, source=None):
    boxes = json.loads(os.environ.get("MAILBOXES_JSON", "[]"))
    require(isinstance(boxes, list))
    db = {"version": 1, "accounts": {}}
    if legacy:
        require(len(boxes) == 1)
    elif not quarantine and any((ROOT / f).exists() for f in FILES.values()):
        raise ValueError("legacy data requires explicit migration or quarantine")
    for raw in boxes:
        a = normalize(raw)
        aid = a.setdefault("account_id", "mb_" + secrets.token_hex(10))
        require(aid not in db["accounts"] and not directory(aid).exists())
        if quarantine:
            a["enabled"] = False
        else:
            a.setdefault("enabled", True)
        if legacy:
            a["legacy"] = True
            a["enabled"] = False
            if brand:
                a["brand"] = brand
            a["integrations"] = {
                **{k: os.environ[k] for k in INTEGRATIONS if os.environ.get(k)},
                **a["integrations"],
            }
            if a["provider"] == "zoho":
                a["integrations"].setdefault("ZOHO_REGION", "cn" if a["host"].endswith(".cn") else "com")
            if source:
                import_legacy_zoho(a, source)
        db["accounts"][aid] = a
    validate(db)
    if legacy:
        migrate(a)
    return db


@contextlib.contextmanager
def registry(write=False, init=None, brand=None, source=None):
    ROOT.mkdir(exist_ok=True, mode=0o700)
    with (ROOT / ".registry-lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        path = ROOT / "accounts-v1.json"
        if init:
            require(write and not path.exists())
            db = initialize(init == "migrate", brand, init == "quarantine", source)
        else:
            db = json.loads(path.read_text())
        validate(db)
        yield db
        if write:
            validate(db)
            atomic(path, db)


def environment(a):
    require(a["enabled"] and not a.get("removed"))
    aid = a["account_id"]
    base = directory(aid)
    base.mkdir(exist_ok=True, parents=True, mode=0o700)
    require(not base.is_symlink())
    env = {k: v for k, v in os.environ.items() if k in SHARED or (a.get("legacy") and k in LEGACY_ONLY)}
    env.update(a["integrations"])
    if a.get("legacy"):
        env["LEGACY_OWNER"] = aid
        configured_id = os.getenv("ZOHO_MAIL_ACCOUNT_ID")
        verified = (
            configured_id and a["integrations"].get("ZOHO_MAIL_ACCOUNT_ID") == configured_id
        ) or (not configured_id and a.get("legacy_source_verified"))
        if (
            a["provider"] == "zoho"
            and verified
            and all(
                a["integrations"].get(k) and a["integrations"][k] == os.environ.get(k)
                for k in ("ZOHO_CLIENT_ID", "ZOHO_REFRESH_TOKEN", "ZOHO_CLIENT_SECRET")
            )
        ):
            env["LEGACY_ZOHO_BOUND"] = aid
    env.update({k: str(base / v) for k, v in FILES.items()})
    env.update(
        ACCOUNT_ID=aid,
        TRACKING_SELF_EMAILS=a["user"],
        PYTHONUNBUFFERED="1",
        MAILBOXES_JSON=json.dumps([{k: v for k, v in a.items() if k != "integrations"}]),
    )
    return env


def change(db, action, aid=None, raw=None):
    entries = db["accounts"]
    if action == "add":
        a = normalize(raw)
        require("account_id" not in a)
        aid = "mb_" + secrets.token_hex(10)
        require(aid not in entries and not directory(aid).exists())
        entries[aid] = dict(a, account_id=aid, enabled=False)
    elif action == "credentials":
        a = entries[aid]
        require(not a["enabled"] and set(raw) <= {"password", "integrations"})
        new = {**a, **raw}
        if a.get("legacy"):
            for k in ("FEISHU_APP_ID", "FEISHU_RECEIVE_ID", "FEISHU_RECEIVE_ID_TYPE"):
                require(a["integrations"].get(k) == new["integrations"].get(k))
        for k in ("ZOHO_MAIL_ACCOUNT_ID", "ZOHO_REGION", "CAMPAIGNS_LISTKEY"):
            current = a["integrations"].get(k)
            require(not current or current == new["integrations"].get(k))
        entries[aid] = new
    else:
        require(action in ("enable", "disable", "remove") and not entries[aid].get("removed"))
        if action == "remove":
            require(not entries[aid]["enabled"])
            entries[aid] = {"account_id": aid, "removed": True}
        else:
            if action == "enable" and entries[aid].get("legacy"):
                require((directory(aid) / FILES["STATE_FILE"]).exists())
            entries[aid]["enabled"] = action == "enable"
    validate(db)
    return aid


def history(a, folder, limit):
    """Explicit archive only. No AI, tracking, notification or live cursor writes."""
    require(a["enabled"] and folder in a["folders"] and 0 < limit <= 10000)
    adapter = provider(a, a["integrations"])
    with adapter.session() as client:
        epoch = select(client, folder)
        uids = search(client, 0)[-limit:]
        base = (
            directory(a["account_id"])
            / "history"
            / hashlib.sha256(folder.encode()).hexdigest()
            / str(epoch)
        )
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        for uid in uids:
            path = base / f"{uid}.eml"
            if not path.exists():
                with tempfile.NamedTemporaryFile(dir=base, delete=False) as f:
                    f.write(fetch(client, uid))
                os.replace(f.name, path)
        return len(uids)


def prepare_cutover(a):
    """Offline only: bind a drained old cursor to the observed mailbox epoch."""
    require(a.get("legacy") and not a["enabled"])
    base = directory(a["account_id"])
    destination = base / FILES["STATE_FILE"]
    require(not destination.exists())
    old = json.loads((base / "legacy-last_uid.json").read_text())
    name = a.get("name", a["user"])
    state = {}
    with provider(a, a["integrations"]).session() as client:
        for folder in a["folders"]:
            key = name + "::" + folder
            previous = old.get(key, old.get(name) if folder == "INBOX" else None)
            epoch = select(client, folder)
            highest = max(search(client, 0), default=0)
            # Refuse any gap: never guess whether messages are new or historical.
            require(previous == highest)
            state[json.dumps([a["account_id"], folder])] = {"uid": highest, "epoch": epoch}
    atomic(base / "legacy-cutover.json", state)
    atomic(destination, state)


def cli():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="action", required=True)
    for cmd in (
        "init",
        "migrate",
        "quarantine",
        "list",
        "validate",
        "add",
        "credentials",
        "test",
        "enable",
        "disable",
        "remove",
        "history",
        "attachment",
        "cutover",
    ):
        sp = sub.add_parser(cmd)
        if cmd == "migrate":
            sp.add_argument("--brand", choices=["hongxiu"])
            sp.add_argument("--legacy-source", type=Path)
        if cmd in (
            "credentials",
            "test",
            "enable",
            "disable",
            "remove",
            "history",
            "attachment",
            "cutover",
        ):
            sp.add_argument("id")
        if cmd == "history":
            sp.add_argument("folder")
            sp.add_argument("--limit", type=int, default=100)
        if cmd == "attachment":
            sp.add_argument("key")
            sp.add_argument("index", type=int)
    args = p.parse_args()
    cmd = args.action
    init = cmd if cmd in ("init", "migrate", "quarantine") else None
    with registry(
        bool(init) or cmd in ("add", "credentials", "enable", "disable", "remove", "cutover"),
        init,
        getattr(args, "brand", None),
        getattr(args, "legacy_source", None),
    ) as db:
        entries = db["accounts"]
        if init or cmd in ("list", "validate"):
            for aid, a in entries.items():
                print(
                    aid,
                    "removed"
                    if a.get("removed")
                    else (
                        a["provider"],
                        a["enabled"],
                        sorted(provider(a, a["integrations"]).capabilities),
                    ),
                )
        elif cmd == "cutover":
            prepare_cutover(entries[args.id])
            print("OK")
        elif cmd in ("test", "history", "attachment"):
            a = entries[args.id]
            adapter = provider(a, a["integrations"])
            if cmd == "test":
                with adapter.session() as client:
                    for folder in a["folders"] + ([a["sent_folder"]] if a.get("sent_folder") else []):
                        select(client, folder)
                print("OK")
            elif cmd == "history":
                print(history(a, args.folder, args.limit))
            else:
                require(a["enabled"] and not sys.stdout.isatty())
                sys.stdout.buffer.write(adapter.attachment(args.key, args.index))
        else:
            if cmd in ("credentials", "remove"):
                lock = directory(args.id) / ".poller.lock"
                if lock.exists():
                    with lock.open("a") as f:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            aid = change(
                db,
                cmd,
                getattr(args, "id", None),
                json.load(sys.stdin) if cmd in ("add", "credentials") else None,
            )
    if cmd in ("add", "credentials", "enable", "disable", "remove"):
        print(aid, cmd)


if __name__ == "__main__":
    try:
        cli()
    except Exception as exc:  # noqa: BLE001 - never show secret-bearing provider errors
        sys.exit("操作失败，检查注册表、账号状态、配置或连接：" + type(exc).__name__)
