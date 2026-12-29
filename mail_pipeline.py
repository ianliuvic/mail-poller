"""One durable attachment per transaction, then a separate synthesis request."""

from psycopg.types.json import Jsonb

import attachment_review
import clean_mail
import deep
import hx_diag as diag
import mail_synthesis
from vault_source import Review

MAX_SLOTS = 16
MAX_BYTES = 24 * 1024**2


def context(item, objects):
    report = item["clean"]
    parent = report.get("parent")
    if parent:
        import json

        try:
            locator = json.loads(parent["key"])
            if (
                not isinstance(locator, list)
                or len(locator) != 4
                or locator[0] != item["account_id"]
                or parent["message_id"] != item.get("in_reply_to", "").strip()
            ):
                raise Review("parent scope")
        except (TypeError, KeyError, ValueError) as exc:
            diag.note("invalid_parent_scope", "clean.parent", "review")
            raise Review("parent scope") from exc
    view = clean_mail.view(report)
    body = []
    inline = []
    history = []
    for i, speaker, text in view["background_only"]:
        history.append(f"[{i} {speaker}] {text}")
    pairs = []
    for s in report["segments"]:
        if s["role"] == "new":
            body.append(s["text"])
        if s["role"] == "answer":
            q = [text for n, _, text in view["background_only"] if n == s["link"]]
            if len(q) != 1:
                diag.note("ambiguous_question", "segments.link", "partial")
                continue
            pairs.append([s["link"], s["id"]])
            inline.append({"question": q[0], "answer": s["text"]})
    manifest = []
    for n, meta in enumerate(item["attachments"], 1):
        obj = objects[n] if n < len(objects) else None
        manifest.append(
            {
                "attachment_id": f"a{n}",
                "sha256": obj.get("sha256") if obj else None,
                **{
                    k: meta[k]
                    for k in ("filename", "content_type", "section", "size")
                    if k in meta
                },
            }
        )
    aid = item["account_id"]
    return {
        "account_id": aid,
        "message_id": item["key"],
        "direction": item["direction"],
        "clean_body": "\n".join(body),
        "inline_replies": inline,
        "unresolved_inline": len(pairs) != sum(s['role']=='answer' for s in report['segments']),
        "history_summary": (
            {"account_id": aid, "summary": "\n".join(history)} if history else None
        ),
        "attachment_instructions": report.get("attachment_instructions", []),
        "source_map": {
            "message_key": item["key"],
            "parent_key": parent["key"] if parent else None,
            "body": [s["id"] for s in report["segments"] if s["role"] == "new"],
            "inline": pairs,
        },
        "attachments": manifest,
    }


def unavailable(slot, reason, status="failed"):
    return {
        **slot,
        "status": status,
        "facts": [],
        "usage": "",
        "evidence": [],
        "uncertainties": [reason],
        "attempts": 0,
        "reused": False,
        "cleanup_confirmed": True,
    }


def inspect_one(c, ctx, slot, obj, load, *, pages=False, remaining=0):
    aid = ctx["account_id"]
    ids = []
    cleanup = True
    try:
        ext = deep.extension(slot)
    except deep.Refused as exc:
        diag.note("extension_or_mime_refused", "attachment.content_type", "review")
        return unavailable(slot, str(exc), "unsupported")
    if not obj or obj.get("error"):
        diag.note('original_unavailable','attachment.object','review')
        return unavailable(slot, (obj or {}).get("error", "original_unavailable"))
    if obj.get("key") != f"{aid}/quarantine/{slot['sha256']}" or not slot["sha256"]:
        diag.note('ownership_or_digest_mismatch','attachment.key','review')
        return unavailable(slot, "ownership_or_digest")
    if type(obj.get("size")) != int or not 0 < obj["size"] <= deep.MAX_FILE:
        diag.note('attachment_size_limit','attachment.size','review')
        return unavailable(slot, "file_limit", "unsupported")
    import render_transport

    if ext in render_transport.FORMATS:
        if not pages:
            return unavailable(slot, "page_disabled", "unsupported")
        import page_review

        try:
            return page_review.inspect(c, ctx, slot, obj, load(obj), ext, remaining)
        except Exception:  # noqa: BLE001 - isolate document failures
            diag.note("page_inspection_failed", "attachment.pages", "review")
            return {
                **unavailable(slot, "page_failure"),
                "page_cost": remaining,
                "cleanup_confirmed": False,
            }
    key = (aid, slot["sha256"], ext, deep.MODEL, deep.FILE_VERSION)
    reads = []
    verified = []
    original = None
    original_part = None

    def read(force):
        nonlocal original, original_part
        if force:
            deep.invalidate(c, key)
        if original is None:
            original = load(obj)
        raw = original
        data, reused, part = deep.reading(
            c,
            aid,
            obj,
            raw,
            ext,
            ids,
            force=force,
            with_original=True,
            original_part=original_part,
        )
        original_part = part
        reads.append(
            {"reused": reused, "checksum": clean_mail.digest(data) if data else None}
        )
        if data:
            verified.append(data)
        return data, reused, part

    try:
        result = attachment_review.review_attachment(
            ctx,
            slot,
            read=read,
            call=deep.call,
            check_reading=deep.check_reading,
            model=deep.MODEL,
            refused=deep.Refused,
        )
    except Review:
        diag.note("source_verification_failed", "attachment.sha256", "review")
        result = unavailable(slot, "source_verification")
    except Exception:  # noqa: BLE001 - isolate storage/SDK failures, never log payloads
        diag.note("attachment_read_failed", "attachment.reading", "review")
        result = unavailable(slot, "read_failure")
    finally:
        for fid in ids:
            try:
                if not deep.call("files/" + fid, method="DELETE", timeout=12).get(
                    "deleted"
                ):
                    diag.note('cleanup_unconfirmed','provider.files.deleted','review')
                    cleanup = False
            except (OSError, ValueError, TypeError, AttributeError, Review):
                diag.note("cleanup_failed", "provider.files.deleted", "review")
                cleanup = False
    if not cleanup:
        result["uncertainties"].append("cleanup_unconfirmed")
        if result["status"] == "complete":
            result["status"] = "partial"
    if result["status"] != "complete":
        deep.invalidate(c, key)
    return {
        **slot,
        **result,
        "format": ext,
        "reading_version": deep.FILE_VERSION,
        "reads": reads,
        "objective_readings": verified,
        "cleanup_confirmed": cleanup,
    }


def annotation_sources(ctx, saved):
    """Derive report sources only from a scope-bound renderer snapshot."""
    import page_review
    import render_transport

    sources = []
    for slot in ctx["attachments"]:
        sid = slot["attachment_id"]
        row = saved[sid]
        if row.get("reading_version") != page_review.VERSION:
            if "annotation_checksum" in row or any(
                str(f.get("location", "")).startswith("note:")
                for f in row.get("facts", [])
                if isinstance(f, dict)
            ):
                raise Review("unexpected annotation source")
            continue
        scope = [ctx["account_id"], ctx["message_id"], sid, slot["sha256"]]
        if scope != [
            row[k] for k in ("account_id", "message_id", "attachment_id", "sha256")
        ]:
            raise Review("annotation scope")
        try:
            (snapshot,) = row["objective_readings"]
            notes = snapshot["annotations"]
            render_transport.validate_notes(notes, deep.extension(slot))
            if row["annotation_checksum"] != clean_mail.digest([*scope, notes]):
                raise Review("annotation checksum")
            locations = {}
            for note in notes:
                ident = note["id"]
                location = "note:" + ident + " " + note["location"]
                locations[location] = note["text"].splitlines()
                sources.append(
                    {
                        "source_id": sid + ":" + ident,
                        "source_key": clean_mail.digest(
                            [*scope, ident, note["location"], note["text"]]
                        ),
                        "attachment_id": sid,
                        "sha256": slot["sha256"],
                        "annotation_id": ident,
                        "kind": ident.split(":")[0],
                        "location": note["location"],
                        "text": note["text"],
                        "source_check": "snapshot_matched",
                        "business_status": "needs_review",
                    }
                )
            for fact in row["facts"]:
                loc = fact["location"]
                if loc.startswith("note:") and (
                    fact["source_id"] != sid
                    or fact["quote"] not in locations.get(loc, [])
                    or fact["value"] != fact["quote"]
                ):
                    raise Review("annotation mismatch")
        except (ValueError, TypeError, KeyError, AttributeError, deep.Refused) as exc:
            diag.note("annotation_schema_mismatch", "attachment.annotations", "review")
            raise Review("annotation schema") from exc
    return sources


def finalize_annotations(report, sources):
    """Exact citations are distinct from approval or semantic verification."""
    cited = {
        (span["id"], span["location"], span["quote"])
        for fact in report["facts"]
        for span in fact["evidence"]
    }
    report["annotations"] = []
    for source in sources:
        loc = "note:" + source["annotation_id"] + " " + source["location"]
        matched = (source["attachment_id"], loc, source["text"]) in cited
        report["annotations"].append({**source, "exact_citation": matched})
    if sources:
        report["issues"].append("annotation_review")
        report["state"] = "partial"
        for fact in report["facts"]:
            fact["uncertain"] = True


def advance(c, m, fp, load, *, pages=False):
    item = m["item"]
    objects = m["objects"] or []
    ctx = context(item, objects)
    aid = ctx["account_id"]
    if aid != m["owner_id"] or ctx["direction"] != m["direction"]:
        raise Review("scope")
    manifest = ctx["attachments"]
    expected = [slot["attachment_id"] for slot in manifest]
    key = (aid, m["id"], deep.VERSION, fp)
    rows = c.execute(
        """SELECT attachment_id,report FROM attachment_results WHERE owner_id=%s AND message=%s AND version=%s AND fingerprint=%s""",
        key,
    ).fetchall()
    saved = {r["attachment_id"]: r["report"] for r in rows}
    remaining = max(0, 48 - sum(r.get("page_cost", 0) for r in saved.values()))
    total = 0
    processed = False
    for n, slot in enumerate(manifest, 1):
        sid = slot["attachment_id"]
        obj = objects[n] if n < len(objects) else None
        size = (obj or {}).get("size", 0)
        if type(size) != int or size < 0:
            size = 0
        over = n > MAX_SLOTS or total + size > MAX_BYTES
        if not over and size <= deep.MAX_FILE:
            total += size
        if sid in saved:
            row = saved[sid]
            if (
                row["account_id"] != aid
                or row["message_id"] != ctx["message_id"]
                or row["attachment_id"] != sid
                or row["sha256"] != slot["sha256"]
            ):
                raise Review("stored scope")
            if not row.get("retry"):
                continue
        if over:
            diag.note('attachment_request_limit',f'attachments[{n-1}]','review')
            report = unavailable(slot, "request_limit", "unsupported")
        elif processed:
            continue
        else:
            report = inspect_one(
                c, ctx, slot, obj, load, pages=pages, remaining=remaining
            )
            processed = True
        if sid in saved:
            report["page_cost"] = saved[sid].get("page_cost", 0) + report.get(
                "page_cost", 0
            )
        report.update(account_id=aid, message_id=ctx["message_id"])
        saved[sid] = report
        c.execute(
            """INSERT INTO attachment_results(owner_id,message,version,fingerprint,attachment_id,report)
                     VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(owner_id,message,version,fingerprint,attachment_id)
                     DO UPDATE SET report=excluded.report,updated=now()""",
            (*key, sid, Jsonb(report)),
        )
    if processed:
        return None
    annotations = annotation_sources(ctx, saved)
    ctx["attachments"] = [
        {k: x for k, x in saved[sid].items() if k != "objective_readings"}
        for sid in expected
    ]
    try:
        report = mail_synthesis.synthesize(
            ctx, deep.call, expected_attachment_ids=expected
        )
    except (ValueError, KeyError, TypeError) as exc:
        diag.note("synthesis_scope_failed", "synthesis.sources", "review")
        raise Review("synthesis scope") from exc
    finalize_annotations(report, annotations)
    if ctx['unresolved_inline']:
        report['state'] = 'partial'
        report['issues'].append('ambiguous_question')
        for fact in report['facts']:
            fact['uncertain'] = True
    report.update(
        attachments=ctx["attachments"],
        cleanup_confirmed=all(r["cleanup_confirmed"] for r in ctx["attachments"]),
        synthesis_version=mail_synthesis.VERSION,
        clean_version=clean_mail.VERSION,
        current=ctx["clean_body"],
        inline_replies=ctx["inline_replies"],
        history_summary=ctx["history_summary"],
        source_map=ctx["source_map"],
        attachment_instructions=ctx["attachment_instructions"],
    )
    return report
