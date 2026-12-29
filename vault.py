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

import clean_mail
import hx_diag as diag
import mailai
import providers
import vault_source as src


def screen_diagnostic(exc):
    # Never record exception text, payloads, or arbitrary provider codes.
    stage = 'screen'
    tb = exc.__traceback__
    while tb:
        name = tb.tb_frame.f_code.co_name
        if name in ('lines', 'classify', '_classify', 'validate', 'assess', 'call', 'parent_context'):
            stage = name
        tb = tb.tb_next
    reason = 'other'
    if type(exc) is ValueError and len(exc.args)==1 and type(exc.args[0]) is str and exc.args[0] in (
        'schema','segment','coverage or attribution','source mismatch','missing text',
        'unknown question','context','unsupported summary','instructions','instruction source',
        'instruction target','incomplete','triage','window triage','invalid model response'):
        reason = exc.args[0].replace(' ', '_')
    if isinstance(exc, json.JSONDecodeError):
        reason = 'invalid_json'
    return {'error_stage': stage, 'error_reason': reason}


def config_path():
    return Path(os.environ["STATE_FILE"]).with_name("vault.private.json")


class Vault:
    def __init__(self, adapter, cfg=None):
        self.adapter = adapter
        self.aid = adapter.id
        self.account = adapter.account
        self.cfg = cfg or json.loads(config_path().read_text())
        self.deep_enabled = self.cfg.get("deep_enabled") is True
        self.clean_enabled = self.cfg.get("clean_enabled") is True
        if self.deep_enabled and not self.clean_enabled:
            raise ValueError("deep requires cleaning")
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

    def deep_search(self, c, query):
        if not query.strip():
            raise ValueError("empty")
        return c.execute(
            """SELECT d.message,m.folder,m.epoch,m.uid,d.version,d.model,d.state,d.report
            FROM deep_results d JOIN messages m ON m.id=d.message AND m.owner_id=d.owner_id
            WHERE d.owner_id=%s AND strpos(lower(d.report::text),lower(%s))>0
            ORDER BY d.updated DESC LIMIT 25""",
            (self.aid, query),
        ).fetchall()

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
                clean_mail.digest(item)
                if self.clean_enabled
                else src.fingerprint(item),
                clean_mail.MODEL if self.clean_enabled else mailai.DEEPSEEK_MODEL,
                clean_mail.VERSION if self.clean_enabled else src.RULE,
                m["id"],
            ),
        )
        if m["live"]:
            self.enqueue(c, m["id"], "screen")
            if m["direction"] == "received" and not self.clean_enabled:
                self.enqueue(c, m["id"], "followup")

    def save_clean(self, c, m, report):
        c.execute(
            """INSERT INTO clean_results(owner_id,message,version,model,report)
          VALUES (%s,%s,%s,%s,%s) ON CONFLICT(message,version) DO UPDATE SET
          report=excluded.report,model=excluded.model,updated=now()""",
            (self.aid, m["id"], clean_mail.VERSION, clean_mail.MODEL, Jsonb(report)),
        )

    def verified(self, m):
        item = m["item"] or {}
        return (
            m["folder"] in self.folders
            and item.get("account_id") == self.aid
            and item.get("key") == self.adapter.key(m["folder"], m["epoch"], m["uid"])
            and item.get("direction") == m["direction"]
            and (item.get("folder"), item.get("uidvalidity"), item.get("uid"))
            == (m["folder"], m["epoch"], m["uid"])
        )

    def screen(self, c, m):
        item = m["item"]
        if not self.clean_enabled and (
            "clean" in item or m["rules"] == clean_mail.VERSION
        ):
            raise src.Review("clean disabled")
        if self.clean_enabled:
            if not self.verified(m):
                raise src.Review("scope")
            result, report = clean_mail.classify(
                item, lambda: clean_mail.parent_context(c, item)
            )
            fp = report["input_hash"]
            action = src.assess(result, item)
            if action=='review' or report['state']!='complete':
                diag.note('unconfirmed_triage' if action=='review' else 'unresolved_attribution','screen','review')
            if report["state"] != "complete":
                action = "review"
                result["reason"] = "正文归属或上下文待复核"
            if action == "metadata":
                report = {"state": "metadata", "input_hash": fp}
            else:
                item = {**item, "clean": report}
            self.save_clean(c, m, report)
            if (
                m["live"]
                and m["direction"] == "received"
                and action == "archive"
                and report["state"] == "complete"
            ):
                self.enqueue(c, m["id"], "followup")
        else:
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
                clean_mail.MODEL if self.clean_enabled else mailai.DEEPSEEK_MODEL,
                clean_mail.VERSION if self.clean_enabled else src.RULE,
                fp,
                m["id"],
            ),
        )
        if action == "archive" or (self.clean_enabled and action == "review"):
            self.enqueue(c, m["id"], "archive")
            if (
                action == "archive"
                and self.deep_enabled
                and m["disposition"] == "review"
            ):
                # A later successful screen may follow an already archived review.
                prior = c.execute(
                    "SELECT state FROM jobs WHERE message=%s AND stage='archive'",
                    (m["id"],),
                ).fetchone()
                if prior and prior["state"] in ("done", "review"):
                    self.enqueue(c, m["id"], "deep")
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
            if stage in ("deep", "screen"):
                c.execute("SET LOCAL idle_in_transaction_session_timeout = '20min'")
            ledger = (
                stage == "screen"
                and self.clean_enabled
                and c.execute(
                    "SELECT to_regclass('public.original_ready') AS rel"
                ).fetchone()["rel"]
                is not None
            )
            join = (
                "JOIN public.original_ready a ON a.message=m.id AND a.owner_id=m.owner_id"
                if ledger
                else ""
            )
            marker = ",a.known AS history_known" if ledger else ""
            m = c.execute(
                f"""SELECT m.*,j.attempts{marker} FROM jobs j JOIN messages m ON j.message=m.id {join}
                WHERE j.stage=%s AND j.state='pending' AND j.due<=now() AND m.owner_id=%s
                ORDER BY m.live DESC,j.due,m.id LIMIT 1 FOR UPDATE OF j,m SKIP LOCKED""",
                (stage, self.aid),
            ).fetchone()
            if not m:
                return False
            state = "done"
            diag.bind('email',(self.aid,m['id']),stage,m['attempts'])
            error = None
            try:
                with c.transaction():
                    if stage == "fetch":
                        self.capture(c, m, context)
                    elif stage == "screen":
                        if m.get("history_known"):
                            m["item"] = dict(m["item"], contact=True)
                        state = self.screen(c, m)
                    elif stage == "archive":
                        objects = src.archive(self.adapter, self.cfg["r2"], m["item"])
                        if any(obj.get("error") for obj in objects):
                            for n,obj in enumerate(objects):
                                if obj.get('error'): diag.note('archive_object_failed',f'objects[{n}]','review')
                            state = "review"
                            error = "PartialArchive"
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
                diag.note('job_exception','job','review' if isinstance(e,src.Review) or m['attempts']>=4 else 'retry')
                error = type(e).__name__
                if stage == 'screen':
                    diagnostic = screen_diagnostic(e)
                    print('screen_error', m['id'], m['attempts']+1, diagnostic['error_stage'], diagnostic['error_reason'], flush=True)
                state = (
                    "review"
                    if isinstance(e, src.Review) or m["attempts"] >= 4
                    else "pending"
                )
            if (
                stage == "screen"
                and error
                and state == "review"
                and self.clean_enabled
                and self.verified(m)
            ):
                report = {
                    "state": "review",
                    "error": error,
                    "version": clean_mail.VERSION,
                    "model": clean_mail.MODEL,
                }
                report.update(diagnostic)
                self.save_clean(c, m, report)
                self.enqueue(c, m["id"], "archive")
                c.execute(
                    "UPDATE messages SET disposition='review',item=%s,result=%s WHERE id=%s",
                    (
                        Jsonb({**m["item"], "clean": report}),
                        Jsonb({"reason": "正文清洗失败，待复核", "inquiry": False}),
                        m["id"],
                    ),
                )
                if m["live"] and m["direction"] == "received":
                    self.enqueue(c, m["id"], "notify")
            if (
                stage == "archive"
                and self.deep_enabled
                and m["disposition"] == "archive"
                and m["item"].get("clean", {}).get("state") == "complete"
                and m["live"]
                and state in ("done", "review")
            ):
                # A failed archive still permits a body-only report. If repaired,
                # re-evaluate the new object manifest without touching delivery.
                self.enqueue(c, m["id"], "deep")
                if state == "done" or error == "PartialArchive":
                    c.execute(
                        "UPDATE jobs SET state='pending',attempts=0,due=now(),error=NULL WHERE message=%s AND stage='deep' AND state IN ('done','review')",
                        (m["id"],),
                    )
            if state == "continue":
                c.execute(
                    "UPDATE jobs SET due=now(),attempts=0,error=NULL WHERE message=%s AND stage='deep'",
                    (m["id"],),
                )
                return True
            c.execute(
                """UPDATE jobs SET state=%s,error=%s,attempts=attempts+1,due=now()+%s*interval '1 second'
                WHERE message=%s AND stage=%s""",
                (state, error, 30 * 2 ** min(m["attempts"], 7), m["id"], stage),
            )
            return True

    def start(self, context, notify, followup):
        def loop(stage):
            failures = 0
            while True:
                diag.bind('email', (self.aid, 'worker', stage), stage, failures)
                try:
                    busy = self.work(stage, context, notify, followup)
                    failures = 0
                    if busy:
                        continue
                except Exception as e:  # noqa: BLE001 - recover after database outages
                    diag.note('worker_transaction_failed', 'jobs.transaction', 'retry', failures)
                    failures += 1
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
    detail = sub.add_parser("attachment-results")
    detail.add_argument("message", type=int)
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
            elif args.cmd == "attachment-results":
                print(
                    json.dumps(
                        c.execute(
                            """SELECT a.attachment_id,a.version,a.fingerprint,a.report FROM attachment_results a
                    JOIN messages m ON a.message=m.id AND m.owner_id=a.owner_id
                    WHERE a.owner_id=%s AND a.message=%s ORDER BY a.updated""",
                            (v.aid, args.message),
                        ).fetchall()
                    )
                )
            elif args.cmd == "deep-search":
                query = input().strip()
                print(json.dumps(v.deep_search(c, query)))
            elif args.cmd == "retry":
                changed = c.execute(
                    "UPDATE jobs SET state='pending',due=now(),attempts=0 WHERE message=%s AND stage=%s AND state='review'",
                    (args.message, args.stage),
                ).rowcount
                if changed and args.stage == "deep":
                    c.execute(
                        """UPDATE attachment_results SET report=jsonb_set(report,'{retry}','true'::jsonb)
                        WHERE message=%s AND owner_id=%s AND report->>'status' IN ('failed','partial')""",
                        (args.message, v.aid),
                    )
                print(changed)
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
        diag.bind('email','vault','startup',None)
        diag.note('vault_command_failed','vault.main','stopped')
        raise SystemExit(type(e).__name__)
