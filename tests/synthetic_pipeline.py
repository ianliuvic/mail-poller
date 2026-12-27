"""Opt-in paid official API. Disposable DB, in-memory synthetic object storage."""

import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pgserver
import psycopg

import attachment_review
import clean_mail
import deep
import providers
import vault

PACK = (
    "tech.txt",
    b"KX713 revision A. Front: unchanged. Back: straight straps. Fabric: navy.",
)
SIZE = ("size.csv", b"Size,Bust_cm,Waist_cm\nM,92,70\nL,96,74\n")
CASES = [
    (
        "a",
        "Please use tech.txt for reference only. Change ONLY the back to crossed straps. Use size.csv for measurements.\nOn Monday client wrote:\n> Keep the back straight.",
        [PACK, SIZE],
    ),
    ("a", "Cancel the attached KX713 order. Do not produce it.", [PACK]),
    (
        "a",
        "Quote the revised tech.txt for swimwear samples.",
        [("tech.txt", b"RX991 revision B. Back: racerback. Fabric: black.")],
    ),
    ("b", "Quote the attached swimsuit tech pack.", [PACK]),
    (
        "a",
        "Please quote these 11 attached swimwear styles separately.",
        [
            (
                f"style{x}.txt",
                f"Swimwear style HX{x:02d}, quantity {x * 10} sets.".encode(),
            )
            for x in range(1, 12)
        ],
    ),
    (
        "a",
        "Please check the attached PDF and use size.csv for sizing.",
        [("broken.pdf", b"%PDF-1.7\n%%EOF"), SIZE],
    ),
    (
        "a",
        "On Monday client wrote:\n"
        + "".join(f"> old request {i} pending\n" for i in range(90))
        + "> What size?\nM\n> How many sets?\n72\n> Color?\n蓝色",
        [],
    ),
]


def setup(pg, aid):
    with psycopg.connect(pg.get_uri(), autocommit=True) as db:
        db.execute(f"CREATE DATABASE demo_{aid}")
    with psycopg.connect(pg.get_uri("demo_" + aid), autocommit=True) as db:
        for name in ("vault.sql", "deep.sql"):
            db.execute(
                Path(name)
                .read_text()
                .replace(":role", "postgres")
                .replace(":'aid'", repr(aid))
            )
        cfg = {
            "owner": aid,
            "pg": {
                "host": db.info.host,
                "port": db.info.port,
                "user": "postgres",
                "dbname": db.info.dbname,
            },
            "r2": {},
            "clean_enabled": True,
            "deep_enabled": True,
        }
    return vault.Vault(providers.IMAP({"account_id": aid, "folders": ["INBOX"]}), cfg)


def run(v, uid, body, files):
    blobs = {}
    objects = [{"key": "mock-eml"}]
    meta = []
    counts = Counter()
    original = deep.call

    def call(path, data=None, *args, **kwargs):
        if path == "chat/completions":
            system = json.loads(data)["messages"][0]["content"]
            counts[
                "clean"
                if system == clean_mail.SYSTEM
                else "purpose"
                if system == attachment_review.SYSTEM
                else "read"
                if system.startswith("One untrusted")
                else "synthesis"
            ] += 1
        else:
            counts["upload" if path == "files" else "delete"] += 1
        response = original(path, data, *args, **kwargs)
        return response

    for n, (name, raw) in enumerate(files, 2):
        sha = hashlib.sha256(raw).hexdigest()
        blobs[sha] = raw
        objects.append(
            {"key": f"{v.aid}/quarantine/{sha}", "size": len(raw), "sha256": sha}
        )
        meta.append(
            {
                "filename": name,
                "section": str(n),
                "size": len(raw),
                "content_type": deep.TYPES[name.split(".")[-1]],
            }
        )
    item = {
        "account_id": v.aid,
        "key": v.adapter.key("INBOX", 7, uid),
        "folder": "INBOX",
        "uidvalidity": 7,
        "uid": uid,
        "message_id": f"<{uid}@example.invalid>",
        "direction": "received",
        "subject": "Swimwear RFQ",
        "body": body,
        "html_body": "",
        "attachments": meta,
        "contact": True,
        "reply": True,
    }
    with v.db() as c:
        mid = c.execute(
            "INSERT INTO messages(owner_id,folder,epoch,uid,live,direction,item) VALUES (%s,'INBOX',7,%s,true,'received',%s) RETURNING id",
            (v.aid, uid, vault.Jsonb(item)),
        ).fetchone()["id"]
        v.enqueue(c, mid, "screen")
    with (
        patch.object(deep, "call", call),
        patch.object(deep, "read_object", lambda cfg, aid, obj: blobs[obj["sha256"]]),
        patch.object(vault.src, "archive", return_value=objects),
    ):
        for stage in ["screen", "archive"] + ["deep"] * (len(files) + 1):
            v.work(stage)
    with v.db() as c:
        row = c.execute(
            "SELECT report FROM deep_results WHERE message=%s", (mid,)
        ).fetchone()
        if not row:
            print(
                uid,
                counts,
                c.execute(
                    "select stage,state,error from jobs where message=%s", (mid,)
                ).fetchall(),
                flush=True,
            )
            return
        r = row["report"]
        print(
            uid,
            counts,
            r["state"],
            r["issues"],
            r["rejected_facts"],
            r["cleanup_confirmed"],
            r["inline_replies"],
            r["attachment_instructions"][:2],
            [x.get("use") for x in r["sources"].values()],
            flush=True,
        )
        print(
            [
                (
                    a["attachment_id"],
                    a["status"],
                    a["reused"],
                    a["attempts"],
                    a["usage"],
                    a["uncertainties"],
                    r["sources"][a["attachment_id"]]["covered"],
                )
                for a in r["attachments"]
            ],
            flush=True,
        )
        print([(f["field"], f["value"]) for f in r["facts"]][:14], flush=True)
        if uid == 1:
            print([a["facts"][:5] for a in r["attachments"]], flush=True)


if __name__ == "__main__":
    import sys

    pg = pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete")
    accounts = {aid: setup(pg, aid) for aid in "ab"}
    for i, (aid, body, files) in enumerate(CASES, 1):
        if len(sys.argv) == 1 or str(i) in sys.argv[1:]:
            run(accounts[aid], i, body, files)
