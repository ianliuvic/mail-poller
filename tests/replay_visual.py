"""Offline replay of the nine frozen synthetic reports. No provider access."""

import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import clean_mail
import deep
import mail_pipeline
import page_review
import vault
from tests.test_deep import item
from tests.test_mail_synthesis import model

FROZEN = "c75d727778caecc7f58d62c0257843fdc4570509de37b0e150b3f0a776678ab5"


def samples(root):
    files = {
        key: (root / (key + ".json")).read_bytes()
        for key in ["D1", "D2", "D3", "D4", "P1", "X1", "X2", "X3", "X4"]
    }
    hashes = "".join(hashlib.sha256(raw).hexdigest() + "\n" for raw in files.values())
    if hashlib.sha256(hashes.encode()).hexdigest() != FROZEN:
        raise ValueError("unexpected synthetic input")
    return {k: json.loads(raw) for k, raw in files.items()}


def context(d):
    r = d["result"]
    return {
        "account_id": "a",
        "message_id": r["source_map"]["message_key"],
        "direction": "received",
        "clean_body": r["current"],
        "attachments": r["attachments"],
        **{
            k: r[k]
            for k in ("inline_replies", "history_summary", "attachment_instructions")
        },
    }


def replay(v, d):
    """Feed only historically accepted candidates back through current gates."""
    ctx = context(d)
    old = d["result"]
    row = d["attachment"]
    msg = item()
    _, folder, epoch, uid = json.loads(ctx["message_id"])
    msg.update(
        folder=folder,
        uidvalidity=epoch,
        uid=uid,
        key=ctx["message_id"],
        body=ctx["clean_body"],
        attachments=[
            {k: row[k] for k in ("filename", "content_type", "size", "section")}
        ],
    )
    msg["clean"]["segments"][0]["text"] = ctx["clean_body"]
    msg["clean"]["attachment_instructions"] = ctx["attachment_instructions"]
    sha = row["sha256"]
    objects = [{}, {"key": f"a/quarantine/{sha}", "size": row["size"], "sha256": sha}]
    (snapshot,) = row["objective_readings"]
    # page-1 retained split lines. These fixed fixtures have single-line notes.
    notes = []
    for loc, lines in snapshot["units"]:
        if loc.startswith("note:"):
            ident, where = loc[5:].split(" ", 1)
            (text,) = lines
            notes.append({"id": ident, "location": where, "text": text})
    snapshot["annotations"] = notes
    row["annotation_checksum"] = clean_mail.digest(
        [v.aid, msg["key"], "a1", sha, notes]
    )
    row["reading_version"] = page_review.VERSION
    with v.db() as c:
        mid = c.execute(
            "INSERT INTO messages(owner_id,folder,epoch,uid,live,direction,item,disposition,objects) VALUES ('a',%s,%s,%s,true,'received',%s,'archive',%s) RETURNING id",
            (folder, epoch, uid, vault.Jsonb(msg), vault.Jsonb(objects)),
        ).fetchone()["id"]
        v.enqueue(c, mid, "deep")
    with (
        patch.object(mail_pipeline, "inspect_one", return_value=row),
        patch.object(deep, "call", side_effect=AssertionError),
    ):
        assert v.work("deep")

    def accepted_only(path, raw):
        response = model(old["facts"], list(old["sources"].values()))(path, raw)
        response["usage"] = {}
        return response

    with patch.object(deep, "call", accepted_only):
        assert v.work("deep")
    with v.db() as c:
        report = c.execute(
            "SELECT report FROM deep_results WHERE message=%s AND owner_id=%s",
            (mid, v.aid),
        ).fetchone()["report"]
        assert len(report["annotations"]) == len(notes)
        assert report["state"] == "partial" and report["rejected_facts"] == 0
        assert len(report["facts"]) == len(old["facts"])
        for note in report["annotations"]:
            assert any(
                x["message"] == mid and note in x["report"]["annotations"]
                for x in v.deep_search(c, note["source_key"])
            )
        return report


if __name__ == "__main__":
    import tempfile

    import pgserver

    from tests.synthetic_pipeline import setup

    os.umask(0o077)
    data = samples(Path(sys.argv[1]))
    dest = Path(sys.argv[2])
    dest.mkdir(mode=0o700)
    db = setup(pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete"), "a")
    db.cfg["page_enabled"] = True
    for key, trial in data.items():
        result = replay(db, trial)
        print(
            key,
            result["state"],
            len(result["facts"]),
            result["rejection_reasons"],
            [(n["source_id"], n["exact_citation"]) for n in result["annotations"]],
        )
        (dest / (key + ".json")).write_text(
            json.dumps(result, ensure_ascii=False, indent=2)
        )
