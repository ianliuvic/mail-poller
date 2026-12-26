"""Private per-account PostgreSQL. Each stage commits before the next is visible."""

import datetime as dt
import json
import os
import threading
import time
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

import mailai
import providers
import vault_source as src


def config_path():
    return Path(os.environ["STATE_FILE"]).with_name("vault.private.json")


class Vault:
    def __init__(self, adapter, cfg=None):
        self.adapter = adapter
        self.aid = adapter.id
        self.account = adapter.account
        self.cfg = cfg or json.loads(config_path().read_text())
        self.deep_enabled = self.cfg.get("deep_enabled") is True
        if self.cfg["owner"] != self.aid:
            raise PermissionError("owner")
        if self.cfg["r2"] and self.cfg["r2"].get("owner") != self.aid:
            raise PermissionError("archive owner")
        self.sent = self.account.get("sent_folder")
        self.folders = list(
            dict.fromkeys(self.account["folders"] + ([self.sent] if self.sent else []))
        )

    def db(self):
        c = psycopg.connect(
            **self.cfg["pg"],
            row_factory=dict_row,
            connect_timeout=5,
            options="-c lock_timeout=5000 -c statement_timeout=15000 -c idle_in_transaction_session_timeout=300000",
        )
        if (
            c.execute("SELECT owner_id FROM identity_guard").fetchone()["owner_id"]
            != self.aid
        ):
            c.close()
            raise PermissionError("database owner")
        return c

    def enqueue(self, c, mid, stage):
        c.execute(
            "INSERT INTO jobs(message,stage) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (mid, stage),
        )

    def reserve(self, c, folder, epoch, uid, live):
        if folder not in self.folders or uid <= 0 or epoch <= 0:
            raise ValueError("locator")
        direction = "sent" if folder == self.sent else "received"
        row = c.execute(
            """INSERT INTO messages(owner_id,folder,epoch,uid,live,direction) VALUES (%s,%s,%s,%s,%s,%s)
          ON CONFLICT DO NOTHING RETURNING id""",
            (self.aid, folder, epoch, uid, live, direction),
        ).fetchone()
        if row:
            self.enqueue(c, row["id"], "fetch")
        return bool(row)

    def scan(self, folder, seed=None, dates=None, limit=250):
        if folder not in self.folders or not 1 <= limit <= 500:
            raise ValueError("scope")
        with self.adapter.session() as im:
            epoch = providers.select(im, folder)
            with self.db() as c:
                c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (folder,))
                row = c.execute(
                    "SELECT * FROM cursors WHERE folder=%s", (folder,)
                ).fetchone()
                if dates:
                    start, end = dates
                    if not 1 <= (end - start).days <= 31:
                        raise ValueError("range")
                    if not row or row["epoch"] != epoch:
                        raise ValueError("no verified live boundary")
                    ok, data = im.uid(
                        "search",
                        None,
                        "SINCE "
                        + start.strftime("%d-%b-%Y")
                        + " BEFORE "
                        + end.strftime("%d-%b-%Y"),
                    )
                    if ok != "OK" or not isinstance(data[0], bytes):
                        raise ValueError("search")
                    added = 0
                    for uid in sorted(set(map(int, data[0].split())), reverse=True):
                        if uid <= row["high_uid"]:
                            added += self.reserve(c, folder, epoch, uid, False)
                        if added >= limit:
                            break
                    return added
                if not row and seed and seed["epoch"] == epoch:
                    row = {"epoch": epoch, "high_uid": seed["uid"]}
                if not row or row["epoch"] != epoch:
                    high = max(providers.search(im, 0), default=0)
                    if row or seed:
                        c.execute(
                            "INSERT INTO incidents VALUES (%s,%s,'epoch-reset') ON CONFLICT DO NOTHING",
                            (folder, epoch),
                        )
                    uids = []
                else:
                    high = row["high_uid"]
                    uids = providers.search(im, high)[:limit]
                    for uid in uids:
                        self.reserve(c, folder, epoch, uid, True)
                    if uids:
                        high = uids[-1]
                c.execute(
                    """INSERT INTO cursors(folder,epoch,high_uid) VALUES (%s,%s,%s) ON CONFLICT(folder)
                   DO UPDATE SET epoch=excluded.epoch, high_uid=excluded.high_uid, checked=now()""",
                    (folder, epoch, high),
                )
                return len(uids)

    def capture(self, c, m, context):
        with self.adapter.session() as im:
            if providers.select(im, m["folder"]) != m["epoch"]:
                raise src.Review("expired")
            header, item = src.project(
                im, self.adapter, m["folder"], m["epoch"], m["uid"]
            )
        item["direction"] = m["direction"]
        item["contact"], item["reply"] = context(item)
        c.execute(
            "UPDATE messages SET header=%s,item=%s,fingerprint=%s,model=%s,rules=%s WHERE id=%s",
            (
                header,
                Jsonb(item),
                src.fingerprint(item),
                mailai.DEEPSEEK_MODEL,
                src.RULE,
                m["id"],
            ),
        )
        if m["live"]:
            self.enqueue(c, m["id"], "screen")
            if m["direction"] == "received":
                self.enqueue(c, m["id"], "followup")

    def screen(self, c, m):
        item = m["item"]
        fp = src.fingerprint(item)
        cached = c.execute(
            "SELECT result FROM messages WHERE fingerprint=%s AND result IS NOT NULL AND disposition!='review' ORDER BY id LIMIT 1",
            (fp,),
        ).fetchone()
        result = cached["result"] if cached else src.classify(item)
        action = src.assess(result, item)
        if action == "metadata":
            item = {
                k: item[k]
                for k in (
                    "account_id",
                    "folder",
                    "uidvalidity",
                    "uid",
                    "message_id",
                    "date",
                    "direction",
                    "size",
                    "thread",
                )
            }
            result = {
                k: result[k]
                for k in ("category", "confidence", "value", "action", "inquiry")
            }
            result["reason"] = "spam"
        c.execute(
            """UPDATE messages SET result=%s,disposition=%s,item=%s,header=CASE WHEN %s THEN NULL ELSE header END,
            model=%s,rules=%s,fingerprint=%s WHERE id=%s""",
            (
                Jsonb(result),
                action,
                Jsonb(item),
                action == "metadata",
                mailai.DEEPSEEK_MODEL,
                src.RULE,
                fp,
                m["id"],
            ),
        )
        if action == "archive":
            self.enqueue(c, m["id"], "archive")
        if (
            action in ("archive", "review")
            and m["live"]
            and m["direction"] == "received"
        ):
            self.enqueue(c, m["id"], "notify")
        return "review" if action == "review" else "done"

    def work(self, stage, context=None, notify=None, followup=None):
        # A lost connection releases the row lock. No out-of-band lease to expire.
        if stage == "deep" and not self.deep_enabled:
            return False
        with self.db() as c:
            if stage == "deep":
                c.execute("SET LOCAL idle_in_transaction_session_timeout = '20min'")
            m = c.execute(
                """SELECT m.*,j.attempts FROM jobs j JOIN messages m ON j.message=m.id
                WHERE j.stage=%s AND j.state='pending' AND j.due<=now() AND m.owner_id=%s
                ORDER BY m.live DESC,j.due,m.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED""",
                (stage, self.aid),
            ).fetchone()
            if not m:
                return False
            state = "done"
            error = None
            try:
                with c.transaction():
                    if stage == "fetch":
                        self.capture(c, m, context)
                    elif stage == "screen":
                        state = self.screen(c, m)
                    elif stage == "archive":
                        objects = src.archive(self.adapter, self.cfg["r2"], m["item"])
                        c.execute(
                            "UPDATE messages SET objects=%s WHERE id=%s",
                            (Jsonb(objects), m["id"]),
                        )
                    elif stage == "deep":
                        import deep

                        state = deep.process(self, c, m)
                    elif stage == "followup":
                        if not m["live"] or m["direction"] != "received":
                            raise src.Review("silent")
                        # The screen stage may have minimized a confirmed spam row.
                        if m["disposition"] != "metadata":
                            followup(m["item"])
                    elif stage == "notify":
                        if (
                            not m["live"]
                            or m["direction"] != "received"
                            or m["disposition"] not in ("archive", "review")
                        ):
                            raise src.Review("silent")
                        notify(m["item"], m["result"], m["disposition"])
                    else:
                        raise ValueError("stage")
            except Exception as e:  # noqa: BLE001 - persist failure class without mail content
                error = type(e).__name__
                state = (
                    "review"
                    if isinstance(e, src.Review) or m["attempts"] >= 4
                    else "pending"
                )
            if (
                stage == "archive"
                and self.deep_enabled
                and m["live"]
                and state in ("done", "review")
            ):
                # A failed archive still permits a body-only report. If repaired,
                # re-evaluate the new object manifest without touching delivery.
                self.enqueue(c, m["id"], "deep")
                if state == "done":
                    c.execute(
                        "UPDATE jobs SET state='pending',attempts=0,due=now(),error=NULL WHERE message=%s AND stage='deep' AND state IN ('done','review')",
                        (m["id"],),
                    )
            c.execute(
                """UPDATE jobs SET state=%s,error=%s,attempts=attempts+1,due=now()+%s*interval '1 second'
                WHERE message=%s AND stage=%s""",
                (state, error, 30 * 2 ** min(m["attempts"], 7), m["id"], stage),
            )
            return True

    def start(self, context, notify, followup):
        def loop(stage):
            while True:
                try:
                    if self.work(stage, context, notify, followup):
                        continue
                except Exception as e:  # noqa: BLE001 - recover after database outages
                    print("vault", stage, type(e).__name__, flush=True)
                time.sleep(5)

        stages = ["fetch", "screen", "archive", "notify", "followup"]
        if self.deep_enabled:
            stages.append("deep")
        for stage in stages:
            threading.Thread(target=loop, args=(stage,), daemon=True).start()

    def status(self):
        with self.db() as c:
            return {
                "jobs": c.execute(
                    "SELECT stage,state,count(*),min(due) AS oldest_due FROM jobs WHERE state!='done' GROUP BY stage,state"
                ).fetchall(),
                "incidents": c.execute("SELECT count(*) FROM incidents").fetchone()[
                    "count"
                ],
                "sync": c.execute(
                    "SELECT count(*),min(checked) AS oldest_check FROM cursors"
                ).fetchone(),
                "stored": c.execute(
                    "SELECT count(*) FROM messages WHERE item IS NOT NULL"
                ).fetchone()["count"],
            }


def cli():
    import argparse

    import accounts

    p = argparse.ArgumentParser()
    p.add_argument("id")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("review")
    sub.add_parser("deep-search")
    s = sub.add_parser("search")
    s.add_argument("--thread", action="store_true")
    b = sub.add_parser("backfill")
    b.add_argument("folder")
    b.add_argument("start", type=dt.date.fromisoformat)
    b.add_argument("end", type=dt.date.fromisoformat)
    b.add_argument("--limit", type=int, default=50)
    r = sub.add_parser("retry")
    r.add_argument("message", type=int)
    r.add_argument("stage", choices=["screen", "archive", "fetch", "deep"])
    args = p.parse_args()
    with accounts.registry() as db:
        a = db["accounts"][args.id]
        env = accounts.environment(a)
    v = Vault(
        providers.provider(a, env),
        json.loads(Path(env["STATE_FILE"]).with_name("vault.private.json").read_text()),
    )
    if args.cmd == "status":
        print(json.dumps(v.status(), default=str))
    elif args.cmd == "backfill":
        print(v.scan(args.folder, dates=(args.start, args.end), limit=args.limit))
    else:
        with v.db() as c:
            if args.cmd == "review":
                print(
                    json.dumps(
                        c.execute(
                            "SELECT message,stage,attempts,error FROM jobs WHERE state='review' ORDER BY message LIMIT 100"
                        ).fetchall()
                    )
                )
            elif args.cmd == "deep-search":
                query = input().strip()
                if not query:
                    raise ValueError("empty")
                print(
                    json.dumps(
                        c.execute(
                            """SELECT d.message,m.folder,m.epoch,m.uid,d.version,d.model,d.state,d.report
                    FROM deep_results d JOIN messages m ON m.id=d.message AND m.owner_id=d.owner_id
                    WHERE d.owner_id=%s AND strpos(lower(d.report::text),lower(%s))>0
                    ORDER BY d.updated DESC LIMIT 25""",
                            (v.aid, query),
                        ).fetchall()
                    )
                )
            elif args.cmd == "retry":
                print(
                    c.execute(
                        "UPDATE jobs SET state='pending',due=now(),attempts=0 WHERE message=%s AND stage=%s AND state='review'",
                        (args.message, args.stage),
                    ).rowcount
                )
            else:
                query = input().strip()
                if not query:
                    raise ValueError("empty")
                pred = (
                    "(item->'thread') @> %s"
                    if args.thread
                    else "strpos(lower(item::text),lower(%s))>0"
                )
                print(
                    json.dumps(
                        c.execute(
                            "SELECT id,disposition,item FROM messages WHERE owner_id=%s AND "
                            + pred
                            + " ORDER BY id DESC LIMIT 50",
                            (v.aid, Jsonb([query]) if args.thread else query),
                        ).fetchall()
                    )
                )


if __name__ == "__main__":
    try:
        cli()
    except Exception as e:  # noqa: BLE001 - do not print driver errors with sensitive data
        raise SystemExit(type(e).__name__)
