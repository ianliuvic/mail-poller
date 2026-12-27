"""Manual official-API exercise with a private disposable PostgreSQL cluster."""

import hashlib
import tempfile
from pathlib import Path

import pgserver
import psycopg
from psycopg.rows import dict_row

import clean_mail as cm
import deep


def main():
    pg = pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="delete")
    with psycopg.connect(pg.get_uri(), row_factory=dict_row, autocommit=True) as c:
        for name in ["vault.sql", "deep.sql"]:
            c.execute(
                Path(name)
                .read_text()
                .replace(":role", "postgres")
                .replace(":'aid'", "'a'")
            )
        for number, (body, code) in enumerate(
            [
                ("Please quote the attached swimwear order.", "KX713"),
                ("Cancel the attached order. Do not produce it.", "KX713"),
                ("Please quote this revised swimwear order.", "RX991"),
            ],
            1,
        ):
            raw = f"Swimwear style {code}, 325 sets, size M.".encode()
            sha = hashlib.sha256(raw).hexdigest()
            obj = {"key": f"a/quarantine/{sha}", "sha256": sha, "size": len(raw)}
            item = {
                "account_id": "a",
                "body": body,
                "direction": "received",
                "message_id": f"<{number}@example.invalid>",
                "attachments": [
                    {
                        "filename": "order.txt",
                        "section": "2",
                        "content_type": "text/plain",
                    }
                ],
            }
            _, item["clean"] = cm.classify(item, lambda: None)
            report = deep.analyze(item, [{}, obj], lambda _, raw=raw: raw, c)
            print(
                number,
                report["state"],
                report["sources"]["a1"],
                report["cleanup_confirmed"],
                [
                    (f["field"], f["value"])
                    for f in report["facts"]
                    if f["field"] in ["intent", "quantity", "style", "change"]
                ],
                flush=True,
            )
        print(
            "independent results",
            c.execute("select count(*) as n from file_readings").fetchone()["n"],
        )


if __name__ == "__main__":
    main()
