#!/usr/bin/env python3
"""Mail poller: poll IMAP mailboxes and push new-mail notifications to Feishu.

Config (all via environment variables, no secrets in code):
  MAILBOXES_JSON        JSON array of mailboxes:
                        [{"name":"zoho","host":"imap.zoho.com.cn","port":993,
                          "user":"x@y.com","password":"app-password",
                          "folders":["INBOX","Notification","Newsletter","&V4NXPpCuTvY-"],
                          "sent_folder":"&XfJT0ZABkK5O9g-"}]
                        ("folder" is still accepted as a single-folder shorthand;
                         folder names are IMAP names, possibly modified UTF-7.)
  FEISHU_APP_ID / FEISHU_APP_SECRET
  FEISHU_RECEIVE_ID        target chat_id / open_id
  FEISHU_RECEIVE_ID_TYPE   chat_id | open_id | user_id | email (default chat_id)
  POLL_INTERVAL_SECONDS    default 300
  IMAP_TIMEOUT_SECONDS     socket timeout for IMAP operations, default 60
  POLL_STALE_SECONDS       restart if the poller makes no progress, default 900
  POLL_WATCHDOG_INTERVAL_SECONDS  watchdog check interval, default 30
  STATE_FILE               default /data/last_uid.json
  SENT_SET_FILE            default /data/sent_set.json (outgoing Message-IDs + recipients)
  PORT                     health HTTP port, default 8000
"""

import base64
import datetime
import email
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.utils import getaddresses, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

import mailai
import hongxiu_rag
import zoho_contacts
import tracking
import followups
import whatsapp
import inquiry
import notify_ledger
import providers
import socketserver
import fcntl
import hmac
from pathlib import Path
import sqlite3

FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
RECEIVE_ID = os.environ.get("FEISHU_RECEIVE_ID", "")
RECEIVE_ID_TYPE = os.environ.get("FEISHU_RECEIVE_ID_TYPE", "chat_id")
MAILBOXES = json.loads(os.environ.get("MAILBOXES_JSON", "[]"))
ACCOUNT_ID = os.environ.get('ACCOUNT_ID')
ADAPTER = None
if ACCOUNT_ID:
    (ACCOUNT,) = MAILBOXES
    if ACCOUNT.get('account_id') != ACCOUNT_ID:
        raise ValueError('wrong mailbox')
    ADAPTER = providers.provider(ACCOUNT)


def scoped(mb):
    if not ADAPTER or mb != ADAPTER.account or mb['account_id'] != ACCOUNT_ID:
        raise PermissionError('wrong mailbox')
    return ADAPTER


def capable(name):
    return bool(ADAPTER and name in ADAPTER.capabilities)

CONTACTS = json.loads(os.environ.get("CONTACTS_JSON", "[]"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))
IMAP_TIMEOUT = int(os.environ.get("IMAP_TIMEOUT_SECONDS", "60"))
POLL_STALE_SECONDS = int(os.environ.get("POLL_STALE_SECONDS", "900"))
POLL_WATCHDOG_INTERVAL = int(os.environ.get("POLL_WATCHDOG_INTERVAL_SECONDS", "30"))
START_FROM_UID = int(os.environ.get("START_FROM_UID", "0"))
STATE_FILE = os.environ.get("STATE_FILE", "/data/last_uid.json")
SENT_SET_FILE = os.environ.get("SENT_SET_FILE", "/data/sent_set.json")
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN", "")
MAIL_CACHE_FILE = os.environ.get("MAIL_CACHE_FILE", "/data/mail_cache.json")
MAIL_STATS_FILE = os.environ.get("MAIL_STATS_FILE", "/data/mail_stats.jsonl")
REPORTS_DIR = os.environ.get("REPORTS_DIR", "/data/reports")
PORT = int(os.environ.get("PORT", "8000"))
CONTACTS_SYNC_TZ = os.environ.get("CONTACTS_SYNC_TZ", "Asia/Shanghai")

_lock = threading.Lock()
_token = {"value": "", "expires_at": 0}
_poll_health_lock = threading.Lock()
_poll_health = {
    "started_at": time.time(),
    "last_progress_at": time.time(),
    "last_cycle_started_at": None,
    "last_cycle_completed_at": None,
    "last_error": "",
    "stage": "starting",
}


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), ACCOUNT_ID,
          *(type(x).__name__ if isinstance(x, Exception) else x for x in a), flush=True)


def poll_progress(stage, error=None):
    """Record non-sensitive liveness details for health checks and the watchdog."""
    now = time.time()
    with _poll_health_lock:
        _poll_health["last_progress_at"] = now
        _poll_health["stage"] = stage
        if stage == "cycle-start":
            _poll_health["last_cycle_started_at"] = now
        elif stage == "cycle-complete":
            _poll_health["last_cycle_completed_at"] = now
            _poll_health["last_error"] = ""
        if error is not None:
            _poll_health["last_error"] = type(error).__name__


def poll_health_snapshot(now=None):
    now = time.time() if now is None else now
    with _poll_health_lock:
        state = dict(_poll_health)
    age = max(0.0, now - state["last_progress_at"])
    stale = bool(MAILBOXES) and age > POLL_STALE_SECONDS
    return {
        "status": "stale" if stale else "ok",
        "poll_configured": bool(MAILBOXES),
        "stage": state["stage"],
        "last_progress_age_seconds": round(age, 1),
        "last_cycle_started_at": state["last_cycle_started_at"],
        "last_cycle_completed_at": state["last_cycle_completed_at"],
        "last_error": state["last_error"],
    }


def poll_is_stale(now=None):
    return poll_health_snapshot(now)["status"] == "stale"


# ---------- Feishu ----------

def feishu_token():
    now = time.time()
    if _token["value"] and _token["expires_at"] > now + 60:
        return _token["value"]
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    data = json.dumps({"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    d = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
    _token["value"] = d["tenant_access_token"]
    _token["expires_at"] = now + int(d.get("expire", 7200))
    return _token["value"]


def feishu_send(text):
    text = f'[{ACCOUNT_ID}] {text}'
    if not (FEISHU_APP_ID and FEISHU_APP_SECRET and RECEIVE_ID):
        log("feishu not configured, skip send")
        return None
    token = feishu_token()
    url = ("https://open.feishu.cn/open-apis/im/v1/messages"
           "?receive_id_type=" + urllib.parse.quote(RECEIVE_ID_TYPE))
    body = json.dumps({
        "receive_id": RECEIVE_ID,
        "msg_type": "text",
        "content": json.dumps({"text": text}),
    }).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    })
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode())


def feishu_post_card(card):
    """Send an interactive card (msg_type=interactive) to the configured receive id."""
    card['header']['title']['content'] = f"[{ACCOUNT_ID}] " + card['header']['title']['content']
    if not (FEISHU_APP_ID and FEISHU_APP_SECRET and RECEIVE_ID):
        log("feishu not configured, skip send")
        return None
    token = feishu_token()
    url = ("https://open.feishu.cn/open-apis/im/v1/messages"
           "?receive_id_type=" + urllib.parse.quote(RECEIVE_ID_TYPE))
    body = json.dumps({
        "receive_id": RECEIVE_ID,
        "msg_type": "interactive",
        "content": json.dumps(card),
    }).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    })
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode())


def _format_attachment_info(attachments):
    if not attachments:
        return ""
    lines = [f"附件：{len(attachments)} 个"]
    for item in attachments[:10]:
        size = int(item.get("size") or 0)
        if size >= 1024 * 1024:
            size_text = f"{size / (1024 * 1024):.1f} MB"
        elif size >= 1024:
            size_text = f"{size / 1024:.1f} KB"
        else:
            size_text = f"{size} B"
        lines.append(f"- {item.get('filename') or '（未命名）'} · {item.get('content_type') or '未知类型'} · {size_text}")
    if len(attachments) > 10:
        lines.append(f"- 其余 {len(attachments) - 10} 个附件未展开")
    return "\n" + "\n".join(lines)


def feishu_send_card(folder_label, label, from_, subject, summary, date, email, name="", show_buttons=False, key="", attachments=None):
    """Send an interactive card. 'view original' on every card; 'add to CAM-03'
    only on explicit stranger inquiries (show_buttons=True)."""
    actions = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "📄 查看原文"},
            "type": "default",
            "value": action_value('view_original', key),
        },
    ]
    if show_buttons and capable('reply'):
        actions.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "✍️ 自动回复"},
            "type": "default",
            "value": action_value('draft_reply', key),
        })
    if show_buttons and capable('contacts'):
        actions.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "➕ 加入 CAM-03"},
            "type": "primary",
            "value": action_value('add_contact', key),
        })
    elements = [
        {
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": f"发件人：{from_}\n主题：{subject}\n时间：{date}\n摘要：{summary}{_format_attachment_info(attachments or [])}",
            },
        },
        {"tag": "hr"},
        {"tag": "action", "actions": actions},
    ]
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": f"{label} · {folder_label}"},
        },
        "elements": elements,
    }
    return feishu_post_card(card)


def feishu_send_inquiry_card_v2(folder_label, label, from_, subject, summary, date, email, name, key,
                                show_draft=False, show_contact=False, attachments=None):
    """Card JSON 2.0 with a multi-line guidance form (submit triggers 'guided_reply').

    Buttons: 查看原文 always; ✍️ 自动回复 when show_draft; ➕ 加入 CAM-03 when show_contact.
    Used for stranger inquiries (both) and contact/reply cards (neither extra button).
    """
    columns = [
        {"tag": "column", "width": "auto", "vertical_align": "top", "elements": [
            {"tag": "button", "text": {"tag": "plain_text", "content": "📄 查看原文"}, "type": "default",
             "value": action_value('view_original', key)}]},
    ]
    if show_draft and capable('reply'):
        columns.append({"tag": "column", "width": "auto", "vertical_align": "top", "elements": [
            {"tag": "button", "text": {"tag": "plain_text", "content": "✍️ 自动回复"}, "type": "default",
             "value": action_value('draft_reply', key)}]})
    if show_contact and capable('contacts'):
        columns.append({"tag": "column", "width": "auto", "vertical_align": "top", "elements": [
            {"tag": "button", "text": {"tag": "plain_text", "content": "➕ 加入 CAM-03"}, "type": "primary",
             "value": action_value('add_contact', key)}]})
    card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": f"{label} · {folder_label}"}},
        "body": {
            "direction": "vertical",
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text",
                 "content": f"发件人：{from_}\n主题：{subject}\n时间：{date}\n摘要：{summary}{_format_attachment_info(attachments or [])}"}},
                {"tag": "hr"},
                {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "default", "columns": columns},
                {"tag": "hr"},
                {"tag": "form", "name": "guide_form", "elements": [
                    {"tag": "input", "name": "guide_input", "input_type": "multiline_text", "rows": 3,
                     "auto_resize": True, "max_length": 1000,
                     "label": {"tag": "plain_text", "content": "💡 指导意见（可选，可多行）"},
                     "placeholder": {"tag": "plain_text", "content": "例如：强调交期优势；报价区间 8-10 USD；附面料样卡"}},
                    {"tag": "button", "name": "submit_guide", "text": {"tag": "plain_text", "content": "✍️ 生成指导型回复"},
                     "type": "primary", "action_type": "form_submit",
                     "value": action_value('guided_reply', key)},
                ]},
            ],
        },
    }
    if not capable('reply'):
        del card['body']['elements'][-2:]
    return feishu_post_card(card)


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save_state(state):
    d = os.path.dirname(STATE_FILE)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_FILE)


# ---------- mail cache (for "view original" button) ----------

def load_mail_cache():
    try:
        with open(MAIL_CACHE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_mail_cache(cache):
    d = os.path.dirname(MAIL_CACHE_FILE)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = MAIL_CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, ensure_ascii=False)
    os.replace(tmp, MAIL_CACHE_FILE)


def cache_mail(key, from_, subject, date, folder, body, attachments=None, max_entries=100, analysis_body=None):
    """Cache an email's body so the 'view original' button can retrieve it later."""
    cache = load_mail_cache()
    cache[key] = {
        'account_id': ACCOUNT_ID,
        "from": from_,
        "subject": subject,
        "date": date,
        "folder": folder,
        "body": (body or "")[:6000],
        **({'analysis_body':analysis_body} if analysis_body is not None else {}),
        "attachments": attachments or [],
    }
    if len(cache) > max_entries:
        for k in list(cache)[:len(cache) - max_entries]:
            cache.pop(k, None)
    save_mail_cache(cache)


# ---------- IMAP ----------

def decode_mime(v):
    if v is None:
        return ""
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return str(v)


def imap_utf7_decode(s):
    """Decode an IMAP modified-UTF-7 folder name (e.g. '&V4NXPpCuTvY-' -> spam)."""
    if not s:
        return s
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "&":
            j = s.find("-", i)
            if j == -1:
                out.append(s[i:])
                break
            if j == i + 1:  # "&-" encodes a literal ampersand
                out.append("&")
                i = j + 1
                continue
            b64 = s[i + 1:j].replace(",", "/")
            try:
                raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
                out.append(raw.decode("utf-16-be", "replace"))
            except Exception:
                out.append(s[i:j])
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def poll_mailbox(mb):
    adapter = scoped(mb)
    name = adapter.id
    state = load_state()
    poll_progress(f"inbox-connect:{name}")
    with adapter.session() as M:
        for folder in mb['folders']:
            poll_progress(f"inbox-select:{name}:{folder}")
            epoch = providers.select(M, folder)
            key = json.dumps([name, folder])
            cursor = state.get(key, {})
            if cursor.get('epoch') != epoch:
                # No safe mapping across epochs. Baseline without live side effects.
                state[key] = {'epoch':epoch, 'uid':max(providers.search(M, 0), default=0)}
                save_state(state)
                continue
            for uid in providers.search(M, cursor['uid']):
                poll_progress(f"inbox-fetch:{name}:{folder}:{uid}")
                raw = providers.fetch(M, uid)
                msg = email.message_from_bytes(raw)
                from_ = decode_mime(msg.get("From"))
                subject = decode_mime(msg.get("Subject"))
                body, _ = mailai.extract_body(msg)
                html_body, _ = mailai.extract_html_body(msg)
                attachments = mailai.extract_attachments(msg)
                date_str = ""
                try:
                    date_str = parsedate_to_datetime(msg.get("Date")).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass
                yield {
                    'account_id': name, 'key':adapter.key(folder, epoch, uid),
                    'uidvalidity':epoch, 'message_id':msg.get('Message-ID', ''),
                    "uid": uid,
                    "folder": folder,
                    "from": from_,
                    "subject": subject,
                    "body": body,
                    "html_body": html_body,
                    "attachments": attachments,
                    "date": date_str,
                    "in_reply_to": msg.get("In-Reply-To") or "",
                    "references": msg.get("References") or "",
                }
                cursor['uid'] = uid
                save_state(state)


def imaplib_connect(host, port, user, pwd):
    return providers.connect(host, port, user, pwd, IMAP_TIMEOUT)


# ---------- Sent set (outgoing Message-IDs + recipients) ----------

def _norm_mid(mid):
    return (mid or "").strip().strip("<>").lower()


def _extract_addrs(header_value):
    if not header_value:
        return []
    try:
        return [addr.lower() for _name, addr in getaddresses([header_value]) if addr and "@" in addr]
    except Exception:
        return []


def load_sent_set(source):
    """Return (set_data, last_uid). last_uid is None if not initialized yet."""
    try:
        with open(SENT_SET_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get('source') != source:
            return {'message_ids':set(), 'recipient_emails':set()}, None
        return (
            {
                "message_ids": set(d.get("message_ids", [])),
                "recipient_emails": set(d.get("recipient_emails", [])),
            },
            int(d.get("last_uid", 0)),
        )
    except Exception:
        return {"message_ids": set(), "recipient_emails": set()}, None


def save_sent_set(sent, last_uid, source):
    d = os.path.dirname(SENT_SET_FILE)
    if d:
        os.makedirs(d, exist_ok=True)
    payload = {
        'source':source,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(sent["message_ids"]),
        "recipient_count": len(sent["recipient_emails"]),
        "last_uid": last_uid,
        "message_ids": sorted(sent["message_ids"]),
        "recipient_emails": sorted(sent["recipient_emails"]),
    }
    tmp = SENT_SET_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp, SENT_SET_FILE)


def collect_sent(mb):
    """Incrementally index the mailbox's Sent folder.

    First run does a full backfill (builds the initial Message-ID + recipient set);
    later runs only fetch new UIDs. Returns a stats dict, or None if no sent_folder.
    """
    adapter = scoped(mb)
    sent_folder = mb.get("sent_folder")
    if not sent_folder:
        return None
    name = adapter.id
    with adapter.session() as M:
        source = [name, sent_folder, providers.select(M, sent_folder)]
        sent, last_uid = load_sent_set(source)
        uids = providers.search(M, last_uid or 0)
        added = 0
        header_parser = BytesHeaderParser()
        for uid in uids:
            poll_progress(f"sent-fetch:{name}:{uid}")
            # only need Message-ID + To/Cc headers, so fetch headers (not full body/attachments)
            header_bytes = providers.fetch(M, uid, 'BODY.PEEK[HEADER.FIELDS (MESSAGE-ID TO CC)]')
            msg = header_parser.parsebytes(header_bytes)
            mid = _norm_mid(msg.get("Message-ID"))
            if mid:
                sent["message_ids"].add(mid)
            for hdr in ("To", "Cc"):
                for addr in _extract_addrs(msg.get(hdr)):
                    sent["recipient_emails"].add(addr)
            added += 1
        if uids:
            last_uid = max(uids)
        elif last_uid is None:
            last_uid = 0
        save_sent_set(sent, last_uid, source)
        return {
            'index':sent,
            "added": added,
            "message_ids": len(sent["message_ids"]),
            "recipients": len(sent["recipient_emails"]),
            "last_uid": last_uid,
        }


# ---------- decision pipeline ----------

def _extract_email(from_):
    try:
        for _name, addr in getaddresses([from_]):
            if addr and "@" in addr:
                return addr.strip().lower()
    except Exception:
        pass
    return ""


def _extract_name(from_):
    try:
        for name, addr in getaddresses([from_]):
            if name:
                return name.strip()
    except Exception:
        pass
    return ""


def _extract_message_ids(header_value):
    return re.findall(r"<([^>]+)>", header_value or "")


def _is_reply(in_reply_to, references, subject):
    if in_reply_to or references:
        return True
    return re.match(r"^\s*(re|回复|答复|aw|res)\s*[:：]", subject or "", re.I) is not None


def load_contacts_emails():
    try:
        with open(zoho_contacts.CACHE_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        if not ADAPTER or (d.get('account_id') != ACCOUNT_ID and not (
                ADAPTER.account.get('legacy') and 'account_id' not in d)):
            return set()
        return {c.get("email", "").lower() for c in d.get("contacts", []) if c.get("email")}
    except Exception:
        return set()


def process_mail(item, contacts_emails, sent_mids, sent_recipients):
    """Return a dict: {should, label, summary, name, buttons}.

    `buttons` is True only for an explicit stranger inquiry (useful verdict) —
    those are the emails where the "加入 CAM-03" button should appear.
    """
    if not ACCOUNT_ID or item['account_id'] != ACCOUNT_ID:
        raise PermissionError('wrong mailbox')
    ADAPTER.parse(item['key'])
    from_ = item["from"]
    subject = item["subject"]
    clean = mailai.strip_quotes(item["body"])
    from_addr = _extract_email(from_)
    try:
        if from_addr:
            followups.note_reply(from_addr)
    except Exception as e:
        log("followup reply hook failed:", e)
    in_reply_to = item.get("in_reply_to", "")
    references = item.get("references", "")
    is_reply = _is_reply(in_reply_to, references, subject)

    is_contact = bool(from_addr and from_addr in contacts_emails)
    refs_my_mid = any(
        _norm_mid(m) in sent_mids
        for m in _extract_message_ids(in_reply_to) + _extract_message_ids(references)
    )
    reply_to_me = is_reply and (refs_my_mid or (from_addr and from_addr in sent_recipients))
    if not capable('analysis'):
        return {'should': True, 'label':'客户' if is_contact else ('回复' if reply_to_me else '新邮件'),
                'summary':'未启用分析', 'name':_extract_name(from_), 'buttons':False}

    # Empty stranger messages have no actionable customer intent. Known contacts and
    # genuine replies remain eligible because short/empty replies can still matter.
    if not clean and not is_contact and not reply_to_me:
        return {"should": False, "label": "意义不明", "summary": "邮件正文为空", "name": _extract_name(from_), "buttons": False}

    verdict, summary, name, err = mailai.classify_useful(
        from_, subject, clean,
        is_contact=is_contact,
        is_reply=reply_to_me,
    )
    name = name or _extract_name(from_)

    if is_contact:
        return {"should": True, "label": "客户", "summary": summary or subject or f"来自 {from_}", "name": name, "buttons": False}
    if reply_to_me:
        return {"should": True, "label": "回复", "summary": summary or subject or f"回复：{subject}", "name": name, "buttons": False}
    if err:
        return {"should": True, "label": "未知", "summary": summary or subject or f"来自 {from_}", "name": name, "buttons": False}
    if verdict == "unrelated":
        return {"should": False, "label": "无关", "summary": summary, "name": name, "buttons": False}
    if verdict == "useful":
        return {"should": True, "label": "泳装相关", "summary": summary, "name": name, "buttons": True}
    return {"should": False, "label": "意义不明", "summary": summary, "name": name, "buttons": False}


FOLDER_DISPLAY = {
    "INBOX": "收件箱",
    "Notification": "通知",
    "Newsletter": "订阅",
}


def _folder_display(folder):
    if folder in FOLDER_DISPLAY:
        return FOLDER_DISPLAY[folder]
    return imap_utf7_decode(folder)


def format_notify_text(folder_label, label, from_, subject, summary, date):
    lines = [f"📬【{label}】{folder_label}"]
    if from_:
        lines.append(f"发件人：{from_}")
    if subject:
        lines.append(f"主题：{subject}")
    if date:
        lines.append(f"时间：{date}")
    if summary:
        lines.append(f"摘要：{summary}")
    return "\n".join(lines)


# ---------- loop ----------

VAULT = None


def vault_context(item):
    addr = _extract_email(item['from'])
    return bool(addr and addr in load_contacts_emails()), _is_reply(
        item['in_reply_to'], item['references'], item['subject'])


def vault_followup(item):
    if item['account_id'] != ACCOUNT_ID:
        raise PermissionError('wrong mailbox')
    addr = _extract_email(item['from'])
    if addr:
        followups.note_reply(addr)


def vault_notify(item, result, disposition):
    from vault_source import Review
    if item['account_id'] != ACCOUNT_ID or item['direction'] != 'received':
        raise Review('wrong scope')
    key = item['key']
    ADAPTER.parse(key)
    sender, subject = item['from'], item['subject']
    address = _extract_email(sender)
    folder = _folder_display(item['folder'])
    original = item['body'] or mailai.html_to_text(item['html_body'])
    body = original
    if 'clean' in item:
        import clean_mail
        body = clean_mail.render(item['clean']) if item['clean']['state']=='complete' else ''
    summary = result['reason']
    buyer = disposition == 'archive' and result['inquiry'] and not (item['contact'] or item['reply'])
    label = ('客户' if item['contact'] else '回复' if item['reply'] else
             '泳装相关' if buyer else '待复核' if disposition == 'review' else '业务邮件')
    cache_mail(key, sender, subject, item['date'], folder, original, item['attachments'],
               analysis_body=body if 'clean' in item else None)
    if not notify_ledger.claim(key):
        raise Review('prior claim')
    log_stats(dict(type='mail', folder=folder, **{'from':sender}, email=address,
                   subject=subject, label=label, notify=True, summary=summary))
    try:
        if buyer and inquiry.notify_if_new_inquiry(mailbox=ACCOUNT_ID, folder=folder,
                from_=sender, email=address, subject=subject, body=body, date=item['date'], strict=True, prepared='clean' in item):
            return
        args = (folder,label,sender,subject,summary,item['date'],address,_extract_name(sender))
        if buyer or item['contact'] or item['reply']:
            reply = feishu_send_inquiry_card_v2(*args,key,show_draft=buyer,show_contact=buyer,attachments=item['attachments'])
        else:
            reply = feishu_send_card(*args,False,key,attachments=item['attachments'])
        if not reply or reply.get('code') != 0:
            raise Review('delivery unconfirmed')
    except Exception as e:
        raise Review('delivery unconfirmed') from e


def vault_poll():
    poll_progress('cycle-start')
    state = load_state()
    errors = []
    for folder in VAULT.folders:
        try:
            poll_progress('vault-search')
            seed = state.get(json.dumps([ACCOUNT_ID,folder]))
            if folder == VAULT.sent and Path(SENT_SET_FILE).exists():
                sent = json.loads(Path(SENT_SET_FILE).read_text())
                if sent['source'][:2] != [ACCOUNT_ID,folder]:
                    raise ValueError('sent ownership')
                seed = {'epoch':sent['source'][2], 'uid':sent['last_uid']}
            VAULT.scan(folder,seed)
        except Exception as e:
            errors.append(e)
    if errors:
        poll_progress('vault-error',errors[0])
    else:
        poll_progress('cycle-complete')


def poll_once():
    if VAULT is not None:
        return vault_poll()
    if not MAILBOXES:
        poll_progress("not-configured")
        return
    poll_progress("cycle-start")
    contacts_emails = load_contacts_emails() if capable('contacts') else set()
    for mb in MAILBOXES:
        name = scoped(mb).id
        sent_mids, sent_recipients = set(), set()
        poll_progress(f"mailbox-start:{name}")
        try:
            poll_progress(f"sent-connect:{name}")
            stats = collect_sent(mb)
            if stats:
                sent_mids = stats['index']['message_ids']
                sent_recipients = stats['index']['recipient_emails']
                log(f"sent sync [{name}]: +{stats['added']} new | {stats['message_ids']} msg-ids | {stats['recipients']} recipients | last_uid={stats['last_uid']}")
        except Exception as e:
            log(f"sent collect failed [{name}]:", e)
            poll_progress(f"sent-error:{name}", e)
        try:
            for item in poll_mailbox(mb):
                poll_progress(f"mail-process:{name}:{item.get('uid', '')}")
                from_ = item["from"]
                subject = item["subject"]
                folder_label = _folder_display(item.get("folder", ""))
                r = process_mail(item, contacts_emails, sent_mids, sent_recipients)
                log(f"mail [{name}/{folder_label}] label={r['label']} notify={r['should']}")
                email = _extract_email(from_)
                log_stats({
                    "type": "mail", "folder": folder_label, "from": from_, "email": email,
                    "subject": subject, "label": r["label"], "notify": r["should"],
                    "summary": r["summary"],
                })
                if not r["should"]:
                    continue
                # A deploy can overlap two pollers. Claim the message in the shared
                # ledger so only one of them notifies Feishu for this UID.
                notify_key = item['key']
                if not notify_ledger.claim(notify_key):
                    log(f"skip duplicate notification: {notify_key}")
                    poll_progress(f"mail-complete:{name}:{item.get('uid', '')}")
                    continue
                key = notify_key
                try:
                    cache_mail(key, from_, subject, item.get("date", ""), folder_label, item.get("body", ""), item.get("attachments", []))
                except Exception as e:
                    log("mail cache write failed:", e)
                # First email from a stranger: screen it strictly. Only a confident
                # swimwear buyer inquiry goes to the dedicated group, and only there.
                if r["label"] == "泳装相关":
                    try:
                        forwarded = inquiry.notify_if_new_inquiry(
                            mailbox=name,
                            folder=folder_label,
                            from_=from_,
                            email=email,
                            subject=subject,
                            body=item.get("html_body") or item.get("body", ""),
                            date=item.get("date", ""),
                        )
                    except Exception as e:
                        log("inquiry forward failed:", e)
                        forwarded = False
                    if forwarded:
                        poll_progress(f"mail-complete:{name}:{item.get('uid', '')}")
                        continue
                try:
                    if r["buttons"]:
                        # stranger inquiry: full button set + guidance form
                        feishu_send_inquiry_card_v2(folder_label, r["label"], from_, subject, r["summary"], item.get("date", ""), email, r["name"], key, show_draft=True, show_contact=True, attachments=item.get("attachments", []))
                    elif r["label"] in ("客户", "回复"):
                        # contact / reply cards: 查看原文 + guidance form (guided auto-reply)
                        feishu_send_inquiry_card_v2(folder_label, r["label"], from_, subject, r["summary"], item.get("date", ""), email, r["name"], key, attachments=item.get("attachments", []))
                    else:
                        feishu_send_card(folder_label, r["label"], from_, subject, r["summary"], item.get("date", ""), email, r["name"], r["buttons"], key, item.get("attachments", []))
                except Exception as e:
                    log("feishu send failed:", e)
                poll_progress(f"mail-complete:{name}:{item.get('uid', '')}")
        except Exception as e:
            log(f"poll failed [{name}]:", e)
            poll_progress(f"inbox-error:{name}", e)
            return
    poll_progress("cycle-complete")


def loop():
    while True:
        try:
            poll_once()
        except Exception as e:
            log("loop error:", e)
        time.sleep(POLL_INTERVAL)


def poll_watchdog_loop():
    """Force a process restart if the daemon poller stops making progress."""
    while True:
        time.sleep(POLL_WATCHDOG_INTERVAL)
        if poll_is_stale():
            snapshot = poll_health_snapshot()
            log(
                "poll watchdog: stale poller; exiting for container restart",
                f"stage={snapshot['stage']}",
                f"age={snapshot['last_progress_age_seconds']}s",
                f"last_error={snapshot['last_error']}",
            )
            os._exit(1)


def contacts_sync_loop():
    """Pull the CAM-03 contact list once at startup, then daily at 00:00 (local)."""
    if not capable('contacts') or not zoho_contacts.is_configured():
        log("zoho contacts sync: not configured, skip")
        return
    try:
        payload = zoho_contacts.sync_contacts(ADAPTER)
        log(f"zoho contacts sync: cached {payload['count']} contacts -> {zoho_contacts.CACHE_FILE}")
    except Exception as e:
        log("zoho contacts sync failed:", e)
    while True:
        try:
            delay = zoho_contacts.seconds_until_next_midnight(CONTACTS_SYNC_TZ)
            log(f"zoho contacts sync: next run in {int(delay)}s (daily 00:00 {CONTACTS_SYNC_TZ})")
            time.sleep(delay)
            payload = zoho_contacts.sync_contacts(ADAPTER)
            log(f"zoho contacts sync: cached {payload['count']} contacts -> {zoho_contacts.CACHE_FILE}")
        except Exception as e:
            log("zoho contacts sync error:", e)
            time.sleep(3600)


# ---------- mail stats (weekly report data) ----------

_stats_lock = threading.Lock()


def log_stats(event):
    """Append one event (mail or action) to the JSONL stats file."""
    try:
        event = dict(event)
        event['account_id'] = ACCOUNT_ID
        event.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        with _stats_lock:
            d = os.path.dirname(MAIL_STATS_FILE)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(MAIL_STATS_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as e:
        log("log_stats failed:", e)


def _topic_bucket(text):
    t = (text or "").lower()
    for cat, kws in CATEGORY_KEYWORDS.items():
        if any(k in t for k in kws):
            return cat
    return "other"


def _aggregate_week(records):
    agg = {
        "total": 0, "by_folder": {}, "by_label": {}, "notify": 0, "filtered": 0,
        "spam_recovered": 0, "top_senders": {}, "topics": {}, "actions": {},
    }
    for r in records:
        if r.get("type") == "action":
            action = r.get("action", "?")
            agg["actions"][action] = agg["actions"].get(action, 0) + 1
            continue
        agg["total"] += 1
        folder = r.get("folder", "?")
        agg["by_folder"][folder] = agg["by_folder"].get(folder, 0) + 1
        label = r.get("label", "?")
        agg["by_label"][label] = agg["by_label"].get(label, 0) + 1
        if r.get("notify"):
            agg["notify"] += 1
            if folder == "垃圾邮件":
                agg["spam_recovered"] += 1
        else:
            agg["filtered"] += 1
        email = r.get("email") or ""
        if email:
            agg["top_senders"][email] = agg["top_senders"].get(email, 0) + 1
        if label == "泳装相关":
            topic = _topic_bucket(f"{r.get('subject', '')} {r.get('summary', '')}")
            agg["topics"][topic] = agg["topics"].get(topic, 0) + 1
    return agg


def _load_stats_window(since_ts):
    records = []
    try:
        with open(MAIL_STATS_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if since_ts and rec.get("ts", "") < since_ts:
                    continue
                if rec.get('account_id') == ACCOUNT_ID or (not rec.get('account_id') and ADAPTER and ADAPTER.account.get('legacy')):
                    records.append(rec)
    except Exception:
        pass
    return records


def seconds_until_sunday_8am(tz_name):
    tz = ZoneInfo(tz_name)
    now = datetime.datetime.now(tz)
    days_ahead = (6 - now.weekday()) % 7  # days until next Sunday
    nxt = (now + datetime.timedelta(days=days_ahead)).replace(hour=8, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += datetime.timedelta(days=7)
    return max(1.0, (nxt - now).total_seconds())


def generate_weekly_report():
    """Aggregate the past week's stats, add LLM insights, send a Feishu card + archive."""
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.datetime.now(tz)
    since = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    records = _load_stats_window(since)
    agg = _aggregate_week(records)

    by_folder, by_label = agg["by_folder"], agg["by_label"]
    overview = (
        f"**收件总数：{agg['total']}**\n"
        f"收件箱 {by_folder.get('收件箱', 0)} ｜ 通知 {by_folder.get('通知', 0)} ｜ "
        f"订阅 {by_folder.get('订阅', 0)} ｜ 垃圾 {by_folder.get('垃圾邮件', 0)}\n"
        f"有效推送 {agg['notify']} ｜ 过滤 {agg['filtered']}"
        + (f" ｜ 垃圾中捞回 {agg['spam_recovered']}" if agg['spam_recovered'] else "")
    )
    labels = " ｜ ".join(
        f"{name} {by_label.get(name, 0)}" for name in ("泳装相关", "客户", "回复", "中性", "未知") if by_label.get(name)
    )
    if labels:
        overview += f"\n{labels}"

    topic_labels = {
        "pricing-moq": "报价/MOQ", "fabric-trims": "面料/辅料", "sampling": "打样",
        "quality-production": "生产/质检", "logistics-payment": "物流/付款",
        "oem-private-label": "OEM/私标", "sales-channels": "批发/分销",
        "guides": "尺码/颜色", "other": "其他",
    }
    topics = "、".join(f"{topic_labels.get(k, k)} {v}" for k, v in sorted(agg['topics'].items(), key=lambda x: -x[1])) or "（无）"
    top_senders = sorted(agg["top_senders"].items(), key=lambda x: -x[1])[:5]
    senders = "、".join(f"{em.split('@')[0]}×{n}" for em, n in top_senders) or "（无）"
    action_labels = {
        "view_original": "查看原文", "draft_reply": "自动回复", "save_draft": "存入草稿", "add_contact": "加入CAM-03",
    }
    actions = " ｜ ".join(
        f"{action_labels.get(k, k)} {v}" for k, v in sorted(agg['actions'].items(), key=lambda x: -x[1])
    ) or "（无）"

    insight_lines = [
        f"[{r.get('label', '')}] {r.get('email', '')} | {r.get('subject', '')[:60]} | {r.get('summary', '')[:100]}"
        for r in records if r.get("type") == "mail" and r.get("notify")
    ]
    insights = "（本周数据较少，暂不生成洞察）"
    if insight_lines and capable('analysis'):
        try:
            insights = mailai.weekly_insights("\n".join(insight_lines[-200:]))
        except Exception as e:
            log("weekly insights failed:", e)

    date_range = f"{since[:10]} ~ {now.strftime('%Y-%m-%d')}"
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": f"📊 本周邮件分析 · {date_range}"}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": overview}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**询盘话题：** {topics}\n**Top 发件人：** {senders}"}},
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**按钮操作：** {actions}"}},
            {"tag": "note", "elements": [{"tag": "lark_md", "content": f"**AI 洞察**\n{insights}"}]},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": f"区间：{date_range}（Asia/Shanghai）；明细已按账号归档"}]},
        ],
    }
    try:
        feishu_post_card(card)
        log(f"weekly report sent: {agg['total']} mails in window")
    except Exception as e:
        log("weekly report send failed:", e)

    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        fname = os.path.join(REPORTS_DIR, f"weekly-{now.strftime('%Y-%m-%d')}.md")
        with open(fname, "w", encoding="utf-8") as fh:
            fh.write(f"# 本周邮件分析 {date_range}\n\n## 总览\n{overview}\n\n## 询盘话题\n{topics}\n\n## Top 发件人\n")
            for em, n in top_senders:
                fh.write(f"- {em} x{n}\n")
            fh.write(f"\n## 按钮操作\n{actions}\n\n## AI 洞察\n{insights}\n")
    except Exception as e:
        log("weekly report archive failed:", e)


def weekly_report_loop():
    """Every Sunday 08:00 Asia/Shanghai: generate and send the weekly report."""
    if not MAILBOXES:
        log("weekly report: no mailboxes configured, skip")
        return
    while True:
        try:
            delay = seconds_until_sunday_8am("Asia/Shanghai")
            log(f"weekly report: next run in {int(delay)}s (Sunday 08:00 Asia/Shanghai)")
            time.sleep(delay)
            generate_weekly_report()
        except Exception as e:
            log("weekly report error:", e)
            time.sleep(3600)


# ---------- follow-up reminders ----------

FOLLOWUP_HOUR = int(os.environ.get("FOLLOWUP_HOUR", "9"))
FOLLOWUP_MINUTE = int(os.environ.get("FOLLOWUP_MINUTE", "30"))
FOLLOWUP_TZ = os.environ.get("FOLLOWUP_TZ", "Asia/Shanghai")


def seconds_until_next_followup_run(now=None):
    tz = ZoneInfo(FOLLOWUP_TZ)
    now = now or datetime.datetime.now(tz)
    target = now.replace(hour=FOLLOWUP_HOUR, minute=FOLLOWUP_MINUTE, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    # 跳过周末：提醒只在工作日发
    while target.weekday() >= 5:
        target += datetime.timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def run_followup_digest(force=False):
    """Close stale cycles and push one digest when something is due."""
    try:
        fixed = followups.reconcile_with_tracking()
        if fixed:
            log(f"followups: reconciled {fixed} outbound email(s) from tracking")
    except Exception as e:
        log("followups reconcile failed:", e)

    try:
        closed = followups.expire_stale()
        if closed:
            log(f"followups: closed {closed} stale cycle(s)")
    except Exception as e:
        log("followups expire failed:", e)

    items = followups.due_items()
    try:
        wa_items = whatsapp.due_items()
    except Exception as e:
        log("whatsapp due failed:", e)
        wa_items = []

    if not items and not wa_items:
        log("followups: nothing due today")
        return {"due": 0, "wa_due": 0}
    if not force and not (FEISHU_APP_ID and FEISHU_APP_SECRET and RECEIVE_ID):
        log("followups: feishu not configured, digest skipped")
        return {"due": len(items), "wa_due": len(wa_items)}

    parts = []
    if items:
        parts.append(followups.build_digest(items))
    if wa_items:
        parts.append(whatsapp.build_digest(wa_items))
    text = "\n\n".join(parts)
    try:
        feishu_send(text)
    except Exception as e:
        log("followups: feishu send failed:", e)
        return {"due": len(items), "wa_due": len(wa_items), "error": str(e)}
    log(f"followups: digest sent (email={len(items)}, whatsapp={len(wa_items)})")
    return {"due": len(items), "wa_due": len(wa_items)}


def followup_loop():
    """Every weekday morning: nudge about customers who never replied."""
    while True:
        try:
            delay = seconds_until_next_followup_run()
            log(f"followups: next digest in {int(delay)}s")
            time.sleep(delay)
            run_followup_digest()
        except Exception as e:
            log("followups loop error:", e)
            time.sleep(1800)


# ---------- WhatsApp sync ----------

WA_SYNC_INTERVAL = int(os.environ.get("WA_SYNC_INTERVAL_SECONDS", "900"))


def wa_sync_loop():
    while True:
        try:
            if whatsapp.configured():
                res = whatsapp.sync()
                log(f"whatsapp sync: {res}")
            else:
                log("whatsapp sync: evolution not configured, skip")
        except Exception as e:
            log("whatsapp sync error:", e)
        time.sleep(max(120, WA_SYNC_INTERVAL))


def followup_reconcile_loop():
    """Keep follow-up cycles in sync with tracked emails, every few minutes."""
    while True:
        try:
            fixed = followups.reconcile_with_tracking()
            if fixed:
                log(f"followups: reconciled {fixed} outbound email(s)")
        except Exception as e:
            log("followups reconcile error:", e)
        time.sleep(300)


# ---------- knowledge pack (reply-draft context) ----------

KNOWLEDGE_DIR = os.environ.get("KNOWLEDGE_DIR", "/data/knowledge")

CATEGORY_KEYWORDS = {
    "pricing-moq": ["moq", "price", "pricing", "quote", "cost", "budget", "报价", "价格", "起订量"],
    "fabric-trims": ["fabric", "spandex", "nylon", "polyester", "trim", "print", "面料", "材质", "辅料"],
    "sampling": ["sample", "sampling", "prototype", "打样", "样品", "样衣"],
    "quality-production": ["quality", "inspection", "production", "lead time", "交期", "生产", "质检"],
    "logistics-payment": ["shipping", "logistic", "delivery", "payment", "deposit", "fob", "ddu", "运输", "付款", "物流", "海运"],
    "oem-private-label": ["oem", "odm", "private label", "custom", "贴牌", "定制"],
    "sales-channels": ["dropshipping", "wholesale", "retail", "分销", "批发"],
    "guides": ["size", "color", "尺码", "颜色", "色卡"],
}


def _read_file(path, default=""):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return default


def load_voice_and_rules():
    return (
        _read_file(os.path.join(KNOWLEDGE_DIR, "voice.md")),
        _read_file(os.path.join(KNOWLEDGE_DIR, "reply-rules.md")),
    )


def validate_knowledge_dir():
    required = ("voice.md", "reply-rules.md")
    missing = [name for name in required if not os.path.isfile(os.path.join(KNOWLEDGE_DIR, name))]
    if missing:
        raise RuntimeError(
            f"knowledge directory is incomplete: {KNOWLEDGE_DIR} (missing: {', '.join(missing)})"
        )
    count = sum(
        1 for _root, _dirs, files in os.walk(KNOWLEDGE_DIR) for name in files if name.endswith(".md")
    )
    log(f"knowledge ready: {count} markdown files -> {KNOWLEDGE_DIR}")


def validate_rag_config():
    if not hongxiu_rag.is_configured():
        raise RuntimeError("Hongxiu RAG is not configured (HONGXIU_RAG_TOKEN is missing)")
    log('hongxiu rag ready')


def select_knowledge_categories(text):
    text = (text or "").lower()
    matched = [cat for cat, kws in CATEGORY_KEYWORDS.items() if any(k in text for k in kws)]
    return matched or ["pricing-moq", "logistics-payment"]


def load_knowledge_for(text, max_chars=14000):
    """Load knowledge .md files whose 分类 matches the email's topic categories."""
    cats = set(select_knowledge_categories(text))
    parts, used = [], 0
    try:
        names = sorted(os.listdir(KNOWLEDGE_DIR))
    except Exception:
        names = []
    for fname in names:
        if not fname.endswith(".md") or fname == "INDEX.md":
            continue
        content = _read_file(os.path.join(KNOWLEDGE_DIR, fname))
        if not content or not any(f"分类：{cat}" in content for cat in cats):
            continue
        if used + len(content) > max_chars:
            continue
        parts.append(content)
        used += len(content)
    return "\n\n---\n\n".join(parts)


def load_sample_reply(categories):
    if "sampling" in categories:
        fname = "sample-order-reply.md"
    elif "pricing-moq" in categories:
        fname = "moq-pricing-reply.md"
    else:
        fname = "rfq-detailed-reply.md"
    return _read_file(os.path.join(KNOWLEDGE_DIR, "reply-samples", fname))


# ---------- Feishu card action dispatch ----------

ACTION_HANDLERS = {}


def action_value(action, key):
    raw = json.dumps([ACCOUNT_ID,action,key]).encode()
    sig = hmac.digest(FEISHU_VERIFICATION_TOKEN.encode(), raw, 'sha256').hex()
    return {'account_id':ACCOUNT_ID, 'action':action, 'key':key, 'sig':sig}


def legacy_action(header, event, value):
    """Translate only an authenticated old card with an exact historical binding."""
    if (not ADAPTER or not ADAPTER.account.get('legacy') or os.getenv('LEGACY_OWNER') != ACCOUNT_ID
            or not FEISHU_APP_ID or header.get('app_id') != FEISHU_APP_ID or not RECEIVE_ID
            or set(value) != {'action','key'} or value['action'] not in
            ('view_original','draft_reply','guided_reply','save_draft')):
        return None
    if RECEIVE_ID_TYPE == 'chat_id':
        target = event.get('context',{}).get('open_chat_id')
    elif RECEIVE_ID_TYPE in ('open_id','user_id','union_id'):
        target = event.get('operator',{}).get(RECEIVE_ID_TYPE)
    else:
        return None
    if target != RECEIVE_ID:
        return None
    old_key = value['key']
    folder, sep, raw_uid = old_key.rpartition('::')
    if not sep or not re.fullmatch('[1-9][0-9]*', raw_uid) or folder not in ADAPTER.account['folders']:
        return None
    uid = int(raw_uid)
    base = Path(MAIL_CACHE_FILE).parent
    old = json.loads((base/'legacy-mail_cache.json').read_text()).get(old_key)
    name = ADAPTER.account.get('name', ADAPTER.account['user'])
    if not old or old.get('folder') != _folder_display(folder) or not notify_ledger.was_claimed(f'{name}::{old_key}'):
        return None
    scope = json.dumps([ACCOUNT_ID,folder])
    baseline = json.loads((base/'legacy-cutover.json').read_text())[scope]
    if uid > baseline['uid'] or load_state()[scope]['epoch'] != baseline['epoch']:
        return None
    key = ADAPTER.key(folder,baseline['epoch'],uid)
    with _lock:
        cache = load_mail_cache()
        if key in cache and not cache[key].get('legacy'):
            return None
        if key not in cache:
            cache[key] = dict(old,account_id=ACCOUNT_ID,legacy=True)
            save_mail_cache(cache)
    return action_value(value['action'],key)


def authorized_action(value):
    try:
        action, key = value['action'], value['key']
        if not FEISHU_VERIFICATION_TOKEN or not ADAPTER or value['account_id'] != ACCOUNT_ID:
            return False
        if not hmac.compare_digest(value['sig'], action_value(action,key)['sig']):
            return False
        folder, epoch, uid = ADAPTER.parse(key)
        state = load_state().get(json.dumps([ACCOUNT_ID,folder]), {})
        if state.get('epoch') != epoch or load_mail_cache().get(key,{}).get('account_id') != ACCOUNT_ID:
            return False
        return capable({'view_original':'read','draft_reply':'reply','guided_reply':'reply',
                        'save_draft':'draft','add_contact':'contacts'}[action])
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def register_action(name):
    def decorator(fn):
        ACTION_HANDLERS[name] = fn
        return fn
    return decorator


def _refresh_contacts_cache():
    try:
        payload = zoho_contacts.sync_contacts(ADAPTER)
        log(f"contacts cache refreshed: {payload['count']} contacts")
    except Exception as e:
        log("contacts cache refresh failed:", e)


def _do_add_contact(email, name):
    """Run in a background thread: add to CAM-03, then report the result via Feishu."""
    try:
        resp = zoho_contacts.subscribe_contact(ADAPTER, email, name)
        ok = str(resp.get("code", "")) == "0"
        if ok:
            log_stats({"type": "action", "action": "add_contact", "email": email})
            threading.Thread(target=_refresh_contacts_cache, daemon=True).start()
        text = f"{'✅' if ok else '❌'} 加入 CAM-03：{email}"
        if name:
            text += f"（{name}）"
        if not ok:
            text += "\n请核对账号和列表配置"
        feishu_send(text)
    except Exception as e:
        log("add_contact failed:", e)
        try:
            feishu_send("❌ 加入 CAM-03 失败，请检查账号配置")
        except Exception as e2:
            log("feishu send failed:", e2)


@register_action("add_contact")
def action_add_contact(value):
    """Add the stranger's email (and extracted name) to CAM-03 in the background.

    Feishu requires the card callback to respond within 3s, so the actual work
    runs in a thread and the result is delivered as a follow-up Feishu message.
    """
    sender = load_mail_cache()[value['key']]['from']
    email = _extract_email(sender)
    name = _extract_name(sender)
    if not email or "@" not in email:
        return {"toast": {"type": "error", "content": "缺少有效邮箱"}}
    threading.Thread(target=_do_add_contact, args=(email, name), daemon=True).start()
    return {"toast": {"type": "info", "content": "正在加入 CAM-03…"}}


@register_action("view_original")
def action_view_original(value):
    """Send the cached email body back to the user via Feishu."""
    key = value.get("key", "")
    log_stats({"type": "action", "action": "view_original", "key": key})
    entry = load_mail_cache().get(key)
    if not entry:
        return {"toast": {"type": "error", "content": "原文不存在或已过期"}}
    body = entry.get("body", "")
    truncated = len(body) >= 6000
    text = (
        f"📄 邮件原文\n"
        f"发件人：{entry.get('from', '')}\n"
        f"主题：{entry.get('subject', '')}\n"
        f"时间：{entry.get('date', '')}\n"
        f"文件夹：{entry.get('folder', '')}\n"
        + _format_attachment_info(entry.get("attachments", []))
        + ("（正文过长，已截断）\n" if truncated else "")
        + "————————————\n"
        + (body if body else "（无正文）")
    )
    try:
        feishu_send(text)
        return {"toast": {"type": "success", "content": "原文已发送"}}
    except Exception as e:
        log("view_original send failed:", e)
        return {"toast": {"type": "error", "content": f"发送失败：{e}"}}


def _do_draft_reply(key, guide=""):
    """Background: build a reply draft (voice + rules + knowledge [+ guide]) and send it to Feishu."""
    try:
        entry = load_mail_cache().get(key)
        if not entry:
            feishu_send("❌ 找不到该邮件（缓存可能已过期）")
            return
        from_ = entry.get("from", "")
        subject = entry.get("subject", "")
        body = entry.get('analysis_body',entry.get('body',''))
        if 'analysis_body' in entry and not body:
            feishu_send('邮件正文待复核，未生成草稿')
            return
        text = f"{subject}\n{body}"
        categories = select_knowledge_categories(text)
        voice, rules = load_voice_and_rules()
        sample = load_sample_reply(categories)
        try:
            knowledge, sources = hongxiu_rag.search_business_knowledge(subject, body if 'analysis_body' in entry else body[:5000], guide)
            log(f"hongxiu rag reply context: {len(knowledge)} chars, {len(sources)} source(s)")
        except Exception as e:
            log("hongxiu rag reply lookup failed:", e)
            feishu_send("❌ Hongxiu RAG 检索失败，未生成草稿")
            return
        draft, err = mailai.draft_reply(from_, subject, body if 'analysis_body' in entry else body[:4000], knowledge, sample, voice, rules, guide, prepared='analysis_body' in entry)
        if err or not draft:
            feishu_send("❌ 草稿生成失败")
            return
        # persist the draft so "save to Zoho draft" can reuse the exact reviewed text
        try:
            cache = load_mail_cache()
            if key in cache:
                cache[key]["draft"] = draft
                save_mail_cache(cache)
        except Exception as e:
            log("draft cache save failed:", e)
        guided = bool(guide and guide.strip())
        card = {
            "config": {"wide_screen_mode": True},
            "header": {"template": "blue", "title": {"tag": "plain_text", "content": "✍️ 指导型回复草稿" if guided else "✍️ 回复草稿"}},
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text", "content": f"致：{from_}\n建议主题：Re: {subject}\n\n{draft}"}},
                {"tag": "hr"},
                {"tag": "action", "actions": [
                    {"tag": "button", "text": {"tag": "plain_text", "content": "📥 存入 Zoho 草稿"},
                     "type": "primary", "value": action_value('save_draft', key)},
                ]},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "⚠️ 未发送；存入草稿后可到 Zoho Mail 草稿箱编辑再发送"}]},
            ],
        }
        if not capable('draft'):
            del card['elements'][1:]
        try:
            feishu_post_card(card)
            log(f"draft card sent: {len(draft)} chars" + (" (guided)" if guided else ""))
        except Exception as e:
            log("draft card send failed:", e)
    except Exception as e:
        log("draft_reply failed:", e)
        try:
            feishu_send("❌ 草稿生成失败")
        except Exception:
            pass


@register_action("draft_reply")
def action_draft_reply(value):
    """Generate a reply draft for a cached stranger inquiry (background, no auto-send)."""
    key = (value.get("key") or "").strip()
    if not key:
        return {"toast": {"type": "error", "content": "缺少邮件标识"}}
    log_stats({"type": "action", "action": "draft_reply", "key": key})
    threading.Thread(target=_do_draft_reply, args=(key,), daemon=True).start()
    return {"toast": {"type": "info", "content": "正在生成回复草稿…"}}


@register_action("guided_reply")
def action_guided_reply(value):
    """Generate a reply draft following the user's typed guidance (multi-line form input)."""
    key = (value.get("key") or "").strip()
    form_value = value.get("form_value") or {}
    guide = (form_value.get("guide_input") or "").strip() if isinstance(form_value, dict) else ""
    if not key:
        return {"toast": {"type": "error", "content": "缺少邮件标识"}}
    if not guide:
        return {"toast": {"type": "error", "content": "请先输入指导意见"}}
    log_stats({"type": "action", "action": "guided_reply", "key": key})
    threading.Thread(target=_do_draft_reply, args=(key, guide), daemon=True).start()
    return {"toast": {"type": "info", "content": "正在按指导意见生成草稿…"}}


# ---------- save draft to Zoho (never send) ----------

REPLY_FROM_ADDR = ADAPTER.account['user'] if ADAPTER else ''


def _draft_content_html(content):
    """Convert the plain draft to safe HTML and color only T/W/L signature lines."""
    lines = (content or "").splitlines()
    rendered = []
    for line in lines:
        escaped = html.escape(line)
        if line.startswith(("T (+86)", "W www.", "L www.")):
            escaped = f'<strong style="color:#a02025">{html.escape(line[0])}</strong>{html.escape(line[1:])}'
        elif line == "Your trusted swimwear manufacturing partner in China.":
            escaped = '<small><em style="color:#808080">Your trusted swimwear manufacturing partner in China.</em></small>'
        rendered.append(escaped)
        if line == "Your trusted swimwear manufacturing partner in China.":
            rendered.append("<hr>")
    return "<br>".join(rendered)


def _zoho_mail_save_draft(from_addr, to_addr, subject, content, in_reply_to="", ref_header=""):
    """Save a reply draft via the Zoho Mail official API (mode=draft, NEVER sends).

    inReplyTo/refHeader make Zoho treat the draft as a reply to the original message,
    so it threads correctly when sent (equivalent to web-UI reply -> save draft).
    """
    if not capable('draft') or from_addr != REPLY_FROM_ADDR:
        raise PermissionError('draft disabled')
    token = zoho_contacts._access_token()
    url = ADAPTER.verify_draft(from_addr, token)
    payload = {
        "mode": "draft",
        "fromAddress": from_addr,
        "toAddress": to_addr,
        "subject": subject,
        "content": _draft_content_html(content),
        "mailFormat": "html",
    }
    if in_reply_to:
        payload["inReplyTo"] = in_reply_to
    if ref_header:
        payload["refHeader"] = ref_header
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
        "Authorization": "Zoho-oauthtoken " + token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _quote_original(msg):
    body, _ = mailai.extract_body(msg)
    body = (body or "").strip()[:12000]
    if not body:
        return ""
    return "> " + body.replace("\n", "\n> ")


def _do_save_draft(key):
    """Background: save the reviewed reply as a threaded draft via the Zoho Mail API."""
    try:
        if not capable('draft'):
            feishu_send("❌ 存入草稿失败：无效的邮件标识")
            return
        entry = load_mail_cache().get(key)
        draft = (entry or {}).get("draft", "")
        if not draft:
            feishu_send("❌ 找不到草稿内容（请先点「✍️ 自动回复」生成）")
            return
        msg = ADAPTER.original(key)
        if msg is None:
            feishu_send("❌ 无法读取原始邮件")
            return

        from_ = decode_mime(msg.get("From"))
        subject = decode_mime(msg.get("Subject"))
        if entry.get('legacy'):
            # UIDVALIDITY was unavailable before cutover. Never attach a draft to a reused UID.
            body, _ = mailai.extract_body(msg)
            date_text = parsedate_to_datetime(msg.get('Date')).strftime('%Y-%m-%d %H:%M')
            if (not entry.get('body') or (from_,subject,date_text,body[:6000]) !=
                    tuple(entry.get(k) for k in ('from','subject','date','body'))):
                raise PermissionError('unverified legacy source')
        msg_id = (msg.get("Message-ID") or "").strip()
        refs = (msg.get("References") or "").strip()
        date = msg.get("Date") or ""

        to_value = _extract_email(from_)
        if not to_value:
            raise ValueError('no reply address')
        reply_subject = subject or ""
        if not re.match(r"^\s*(re|回复)\s*[:：]", reply_subject, re.I):
            reply_subject = f"Re: {reply_subject}"

        content = (
            f"{draft}\n\n发件人: {from_}\n到: {REPLY_FROM_ADDR}\n日期: {date}\n主题: {subject}\n\n{_quote_original(msg)}"
        )
        ref_header = (refs + " " + msg_id).strip() if msg_id else refs

        resp = _zoho_mail_save_draft(
            REPLY_FROM_ADDR, to_value, reply_subject, content,
            in_reply_to=msg_id, ref_header=ref_header,
        )
        if str(resp.get('status',{}).get('code')) not in ('200','201'):
            raise ValueError('provider rejected draft')
        log('draft saved via Zoho API')
        feishu_send(
            f"✅ 已存入 Zoho 草稿箱（作为原邮件回复）\n致：{to_value}\n主题：{reply_subject}\n"
            "（草稿未发送；可在 Zoho Mail 草稿箱编辑后发送）"
        )
    except Exception as e:
        log("save_draft failed:", e)
        try:
            feishu_send("❌ 存入草稿失败，请核对账号身份及权限")
        except Exception:
            pass


@register_action("save_draft")
def action_save_draft(value):
    """Save the reviewed reply draft into the Zoho Mail Drafts folder (background, no send)."""
    key = (value.get("key") or "").strip()
    if not key:
        return {"toast": {"type": "error", "content": "缺少邮件标识"}}
    log_stats({"type": "action", "action": "save_draft", "key": key})
    threading.Thread(target=_do_save_draft, args=(key,), daemon=True).start()
    return {"toast": {"type": "info", "content": "正在存入草稿箱…"}}


def handle_feishu_callback(body_bytes):
    """Handle a Feishu event-subscription POST. Returns a JSON-serializable dict."""
    try:
        body = json.loads(body_bytes.decode("utf-8"))
    except Exception as e:
        log("feishu callback: bad json:", e)
        return {"code": 1, "msg": "bad json"}

    # URL verification (configured when saving the event subscription)
    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge", "")}

    header = body.get("header") or {}
    token = header.get("token") or body.get("token") or ""
    if not FEISHU_VERIFICATION_TOKEN or not isinstance(token, str) or not hmac.compare_digest(token.encode(), FEISHU_VERIFICATION_TOKEN.encode()):
        log("feishu callback: token mismatch, ignoring")
        return {"code": 1, "msg": "invalid token"}

    event_type = header.get("event_type", "")
    if event_type == "card.action.trigger":
        event = body.get("event") or {}
        action = event.get("action") or {}
        value = action.get("value") or {}
        if not isinstance(value, dict):
            value = {"raw": value}
        if 'account_id' not in value and 'sig' not in value:
            try:
                value = legacy_action(header,event,value) or {}
            except (OSError,ValueError,TypeError,KeyError,AttributeError,sqlite3.Error):
                value = {}
        if not authorized_action(value):
            return {'toast':{'type':'error','content':'账号或邮件标识无效、已过期或操作未授权'}}
        form_value = action.get("form_value") or {}
        if isinstance(form_value, dict):
            value["form_value"] = form_value  # expose form inputs to handlers
        operator = event.get("operator") or {}
        log("feishu card action:", json.dumps({
            "action": value.get("action"),
            "email": value.get("email"),
            "operator_open_id": operator.get("open_id", ""),
        }, ensure_ascii=False))
        handler = ACTION_HANDLERS.get(value.get("action", ""))
        if handler:
            if value['action'] in ('add_contact','save_draft'):
                if not notify_ledger.claim(json.dumps([ACCOUNT_ID,'callback',value['sig']])):
                    return {'toast':{'type':'warning','content':'已受理，请勿重复提交'}}
            return handler(value)
        return {"toast": {"type": "warning", "content": "未知操作"}}
    log("feishu callback event:", event_type)
    return {"code": 0}


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        if tracking.handle(self, "GET"):
            return
        if self.path.rstrip("/") == "/feishu/callback":
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            if "challenge" in params:
                data = json.dumps({"challenge": params["challenge"][0]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        if urllib.parse.urlparse(self.path).path.rstrip("/") in ("", "/health"):
            snapshot = poll_health_snapshot()
            data = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
            self.send_response(503 if snapshot["status"] == "stale" or snapshot['stage'].startswith('inbox-error:') else 200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()
        self.wfile.write(b"not found")

    def do_POST(self):
        if tracking.handle(self, "POST"):
            return
        if self.path.rstrip("/") == "/feishu/callback":
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length > 0 else b""
            resp = handle_feishu_callback(raw)
            data = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")

    def do_HEAD(self):
        # 邮件客户端/扫描器常发 HEAD：返回图片头但不记录
        if tracking.handle(self, "HEAD"):
            return
        self.send_response(200)
        self.end_headers()

    def do_OPTIONS(self):
        if tracking.handle(self, "OPTIONS"):
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if not ADAPTER or not os.getenv('WORKER_SOCKET'):
        raise SystemExit('Start gateway.py to enforce account isolation')
    lock = open(os.path.join(os.path.dirname(STATE_FILE), '.poller.lock'), 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    log(
        f"mail-poller starting: {len(MAILBOXES)} mailbox(es), interval={POLL_INTERVAL}s, "
        f"imap_timeout={IMAP_TIMEOUT}s, stale_after={POLL_STALE_SECONDS}s, port={PORT}"
    )
    if capable('reply'):
        try:
            validate_knowledge_dir()
            validate_rag_config()
        except RuntimeError:
            ADAPTER.capabilities.discard('reply')
    tracking.init_db()
    followups.init_db()
    whatsapp.init_db()
    try:
        seeded = followups.backfill_from_tracking()
        if seeded:
            log(f"followups: seeded {seeded} customer(s) from existing tracking rows")
        fixed = followups.reconcile_with_tracking()
        if fixed:
            log(f"followups: reconciled {fixed} outbound email(s)")
    except Exception as e:
        log("followups backfill failed:", e)
    log(
        f"tracking: db={tracking.DB_PATH} dashboard={'protected' if tracking.PAGE_TOKEN else 'disabled'}"
    )
    if Path(STATE_FILE).with_name('vault.private.json').exists():
        import vault
        VAULT = vault.Vault(ADAPTER)
        VAULT.start(vault_context, vault_notify, vault_followup)
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=poll_watchdog_loop, daemon=True).start()
    threading.Thread(target=contacts_sync_loop, daemon=True).start()
    threading.Thread(target=weekly_report_loop, daemon=True).start()
    threading.Thread(target=followup_loop, daemon=True).start()
    threading.Thread(target=wa_sync_loop, daemon=True).start()
    threading.Thread(target=followup_reconcile_loop, daemon=True).start()
    with socketserver.UnixStreamServer(os.environ['WORKER_SOCKET'], Health) as server:
        server.serve_forever()
