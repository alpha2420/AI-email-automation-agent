"""Read a Zoho mailbox through the Zoho Mail REST API instead of IMAP.

For Zoho mailboxes whose organisation keeps IMAP switched off. Each mailbox is
connected once with a Zoho "Self Client" (api-console.zoho.in, signed in AS that
mailbox): its Client ID + Client Secret + a freshly generated grant code are
exchanged for a refresh token, which is stored on the sender account
(zoho_client_id / zoho_client_secret / zoho_refresh_token / zoho_account_id /
zoho_dc). From then on the reply checker reads Inbox + Spam through the API.

Scopes the grant code must be generated with: SCOPES below.
"""
import datetime
import email.utils
import html
import re
import threading
import time
from email.parser import HeaderParser
from typing import Dict, List, Optional

import colleague_match
import warmup_network

import requests

SCOPES = "ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.READ"
DATA_CENTERS = ("in", "com", "eu", "com.au", "jp", "sa", "com.cn")   # Canada lives on zohocloud.ca, not zoho.ca
TIMEOUT = 20

_tokens: Dict[str, tuple] = {}     # refresh token -> (access token, expires at)
_lock = threading.Lock()


class ZohoApiError(Exception):
    pass


def dc_for(account: dict) -> str:
    """Zoho data centre from the account's own setting or its SMTP host (smtp.zoho.in -> "in")."""
    if account.get("zoho_dc"):
        return account["zoho_dc"]
    host = (account.get("smtp_server") or account.get("imap_server") or "").lower()
    m = re.search(r"zoho\.([a-z.]+)$", host)
    return m.group(1) if m and m.group(1) in DATA_CENTERS else "com"


def is_connected(account: dict) -> bool:
    return bool(account.get("zoho_refresh_token") and account.get("zoho_client_id") and account.get("zoho_client_secret"))


def _accounts_url(dc: str) -> str:
    return f"https://accounts.zoho.{dc}/oauth/v2/token"


def _mail_url(dc: str) -> str:
    return f"https://mail.zoho.{dc}/api"


def connect(account: dict, client_id: str, client_secret: str, code: str) -> dict:
    """Exchanges a Self Client grant code. Returns the fields to save on the account."""
    client_id, client_secret, code = client_id.strip(), client_secret.strip(), code.strip()
    if not (client_id and client_secret and code):
        raise ZohoApiError("Client ID, Client Secret and the generated code are all required.")
    tried, data, dc = [], None, dc_for(account)
    # The code only works at the data centre the Self Client lives in; try the
    # mailbox's own first, then the others (a .com account on a .in domain, etc.).
    for d in (dc,) + tuple(x for x in DATA_CENTERS if x != dc):
        try:
            r = requests.post(_accounts_url(d), data={"code": code, "client_id": client_id, "client_secret": client_secret,
                                                      "grant_type": "authorization_code"}, timeout=TIMEOUT)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        except (requests.RequestException, ValueError) as e:
            tried.append(f"{d}: unreachable")
            continue
        if body.get("refresh_token"):
            data, dc = body, d
            break
        tried.append(f"{d}: {body.get('error') or r.status_code}")
        if d == dc and body.get("error") == "invalid_code":
            break   # the client exists here (else Zoho says invalid_client): the code itself is expired / used / wrong
    if not data:
        if any("invalid_code" in t for t in tried):
            raise ZohoApiError("Zoho says the code is invalid: it has expired, was already used once, or was made while "
                               "signed in as another mailbox. Generate a NEW code (Generate Code tab, 10 minutes) as this "
                               "mailbox and click Connect straight away.")
        if any("invalid_client" in t for t in tried):
            raise ZohoApiError("Zoho doesn't recognise this Client ID / Client Secret. Copy both again from the Self "
                               "Client's 'Client Secret' tab (no spaces).")
        raise ZohoApiError(f"Zoho didn't accept the code ({'; '.join(tried[:4])}).")
    access = data["access_token"]
    with _lock:
        _tokens[data["refresh_token"]] = (access, time.time() + int(data.get("expires_in", 3600)) - 120)
    account_id, email = _find_account(dc, access, account.get("email") or account.get("smtp_user") or "")
    return {"zoho_client_id": client_id, "zoho_client_secret": client_secret,
            "zoho_refresh_token": data["refresh_token"], "zoho_account_id": account_id, "zoho_dc": dc,
            "zoho_api_email": email}


def _find_account(dc: str, access: str, want_email: str):
    r = requests.get(f"{_mail_url(dc)}/accounts", headers={"Authorization": f"Zoho-oauthtoken {access}"}, timeout=TIMEOUT)
    rows = (r.json() or {}).get("data") or [] if r.ok else []
    if not rows:
        raise ZohoApiError(f"Connected, but Zoho Mail returned no mailbox (HTTP {r.status_code}). "
                           f"Was the code generated with these scopes: {SCOPES}?")
    want = want_email.lower().strip()
    for row in rows:
        addrs = {(row.get("primaryEmailAddress") or "").lower(), (row.get("mailboxAddress") or "").lower()}
        addrs |= {(e.get("mailId") or "").lower() for e in row.get("emailAddress") or [] if isinstance(e, dict)}
        if want and want in addrs:
            return str(row["accountId"]), want
    got = rows[0].get("primaryEmailAddress") or rows[0].get("mailboxAddress") or "?"
    raise ZohoApiError(f"This Self Client belongs to {got}, not {want_email}. Sign in to api-console as "
                       f"{want_email} and create the Self Client there.")


def _access_token(account: dict) -> str:
    rt = account["zoho_refresh_token"]
    with _lock:
        tok = _tokens.get(rt)
        if tok and tok[1] > time.time():
            return tok[0]
    r = requests.post(_accounts_url(dc_for(account)), data={
        "refresh_token": rt, "client_id": account["zoho_client_id"], "client_secret": account["zoho_client_secret"],
        "grant_type": "refresh_token"}, timeout=TIMEOUT)
    body = r.json() if r.ok else {}
    if not body.get("access_token"):
        raise ZohoApiError(f"Zoho refused the saved connection ({body.get('error') or r.status_code}). Connect the mailbox again.")
    with _lock:
        _tokens[rt] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)) - 120)
    return body["access_token"]


def _get(account: dict, path: str, **params):
    url = f"{_mail_url(dc_for(account))}/accounts/{account['zoho_account_id']}{path}"
    r = requests.get(url, params=params, headers={"Authorization": f"Zoho-oauthtoken {_access_token(account)}"},
                     timeout=TIMEOUT)
    if r.status_code == 401:     # token revoked / expired early: refresh once
        with _lock:
            _tokens.pop(account["zoho_refresh_token"], None)
        r = requests.get(url, params=params, headers={"Authorization": f"Zoho-oauthtoken {_access_token(account)}"},
                         timeout=TIMEOUT)
    if not r.ok:
        raise ZohoApiError(f"Zoho Mail API {path}: HTTP {r.status_code} {r.text[:200]}")
    return (r.json() or {}).get("data")


def folders(account: dict) -> List[dict]:
    """Inbox and Spam folders (by type, falling back to name)."""
    rows = _get(account, "/folders") or []
    out = [f for f in rows if (f.get("folderType") in ("Inbox", "Spam") and f.get("path", "").count("/") <= 1)
           or (f.get("folderName") or "").lower() in ("inbox", "spam", "junk")]
    seen, uniq = set(), []
    for f in out:
        if f["folderId"] not in seen:
            seen.add(f["folderId"])
            uniq.append(f)
    return uniq


def list_messages(account: dict, since: datetime.datetime, max_per_folder: int = 1000) -> List[dict]:
    """Messages received since `since` (UTC) in Inbox + Spam, newest first."""
    since_ms = since.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000 if since.tzinfo is None else since.timestamp() * 1000
    out = []
    for f in folders(account):
        start = 1
        while start <= max_per_folder:
            rows = _get(account, "/messages/view", folderId=f["folderId"], start=start, limit=200,
                        sortBy="date", sortorder="false") or []
            stop = False
            for m in rows:
                received = int(m.get("receivedTime") or 0)
                if received and received < since_ms:
                    stop = True
                    break
                out.append({"zoho_id": str(m.get("messageId")), "folder_id": str(f["folderId"]),
                            "folder": f.get("folderName") or f.get("folderType"),
                            "from": _addr(m.get("fromAddress") or m.get("sender") or ""),
                            "subject": html.unescape(m.get("subject") or ""),
                            "date": datetime.datetime.fromtimestamp(received / 1000, datetime.timezone.utc) if received else None,
                            "summary": m.get("summary") or ""})
            if stop or len(rows) < 200:
                break
            start += 200
    return out


def _addr(value: str) -> str:
    m = re.search(r"[\w.+'-]+@[\w-]+(\.[\w-]+)+", html.unescape(value or ""))
    return m.group(0).lower() if m else ""


def headers(account: dict, folder_id: str, zoho_id: str) -> dict:
    """The original headers (Message-ID, References, X-Warmup-Id...) as a dict."""
    data = _get(account, f"/folders/{folder_id}/messages/{zoho_id}/header")
    raw = data.get("headerContent") if isinstance(data, dict) else data
    if isinstance(raw, dict):    # some accounts return parsed headers: {name: [values]}
        return {k.lower(): (v[0] if isinstance(v, list) and v else v) for k, v in raw.items()}
    msg = HeaderParser().parsestr(raw or "")
    return {k.lower(): v for k, v in msg.items()}


def content_text(account: dict, folder_id: str, zoho_id: str) -> str:
    data = _get(account, f"/folders/{folder_id}/messages/{zoho_id}/content") or {}
    body = data.get("content") if isinstance(data, dict) else str(data)
    body = re.sub(r"(?is)<(script|style).*?</\1>", " ", body or "")
    body = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", body)
    return html.unescape(re.sub(r"<[^>]+>", "", body)).strip()


def inbox_count(account: dict) -> str:
    """For the 'Test receive' button: proves the connection works."""
    f = folders(account)
    inbox = next((x for x in f if x.get("folderType") == "Inbox"), None)
    if not inbox:
        return "connected"
    rows = _get(account, "/messages/view", folderId=inbox["folderId"], start=1, limit=1) or []
    return "connected, Inbox readable" + ("" if rows else " (empty)")


BOUNCE_FROM = ("mailer-daemon", "postmaster", "bounce", "mail-noreply", "noreply")


def check_replies(account: dict, lead_emails: set, days: int = 3, own_domains: Optional[set] = None) -> List[dict]:
    """Same output as main.check_imap_replies: lead replies + bounce notices of the
    last `days` days. Never marks anything read (the API calls are read-only)."""
    since = datetime.datetime.utcnow() - datetime.timedelta(days=days)
    out = []
    for m in list_messages(account, since):
        sender = m["from"]
        is_bounce = any(x in sender for x in BOUNCE_FROM)
        maybe_colleague = (own_domains is not None and sender not in lead_emails and not is_bounce
                           and colleague_match.may_be_colleague(sender, lead_emails, own_domains))
        if sender not in lead_emails and not is_bounce and not maybe_colleague:
            continue
        try:
            h = headers(account, m["folder_id"], m["zoho_id"])
        except ZohoApiError:
            h = {}
        if warmup_network.is_warmup(h):
            continue
        body = content_text(account, m["folder_id"], m["zoho_id"])
        matched = sender if sender in lead_emails else None
        if is_bounce:
            if warmup_network.is_warmup(None, body):
                continue
            text = (m["subject"] + " " + body).lower()
            matched = next((le for le in lead_emails if le in text), None)
            if not matched:
                continue
        colleague = {}
        if maybe_colleague:
            cands, quoted = colleague_match.candidates(sender, body, lead_emails, own_domains)
            if not cands:
                continue
            colleague = {"colleague_candidates": cands, "colleague_quoted": quoted, "from_email": sender}
        out.append({**colleague, "sender": matched, "body": body, "subject": m["subject"],
                    "is_bounce": is_bounce, "message_id": (h.get("message-id") or f"<zoho-{m['zoho_id']}>").strip(),
                    "date_val": m["date"], "references": (h.get("references") or "").strip(),
                    "in_reply_to": (h.get("in-reply-to") or "").strip(), "folder": m["folder"]})
    return out


# ---------------------------------------------------------------- Inbox tab (browse / search)

def inbox_folders(account: dict) -> List[dict]:
    """[{id, label, kind}] for the Inbox tab: Inbox, Sent, Spam (by Zoho folder type)."""
    rows = _get(account, "/folders") or []
    out, kinds = [], (("Inbox", "Inbox", "inbox"), ("Sent", "Sent", "sent"), ("Spam", "Spam / Junk", "junk"))
    for ftype, label, kind in kinds:
        f = next((x for x in rows if x.get("folderType") == ftype), None) or \
            next((x for x in rows if (x.get("folderName") or "").lower() == ftype.lower()), None)
        if f:
            out.append({"id": str(f["folderId"]), "label": label, "kind": kind})
    return out or [{"id": str(rows[0]["folderId"]), "label": rows[0].get("folderName") or "Inbox", "kind": "inbox"}] if rows else out


def _search_key(query: str) -> str:
    """Inbox-tab query (from:x to:x subject:x after:YYYY-MM-DD before:YYYY-MM-DD words) -> Zoho searchKey."""
    parts = []
    for key, val in parse_query(query):
        if key == "from":
            parts.append(f"sender:{val}")
        elif key == "to":
            parts.append(f"to:{val}")
        elif key == "subject":
            parts.append(f"subject:{val}")
        elif key in ("after", "before"):
            try:
                d = datetime.datetime.strptime(val.replace("/", "-"), "%Y-%m-%d")
                parts.append(("fromDate:" if key == "after" else "toDate:") + d.strftime("%d-%b-%Y"))
            except ValueError:
                pass
        elif key == "text":
            parts.append(f"entire:{val}")
    return "::".join(parts)


def parse_query(query: str) -> List[tuple]:
    """'from:anna subject:"price list" after:2026-10-20 is:unread hello' ->
    [('from','anna'), ('subject','price list'), ('after','2026-10-20'), ('is','unread'), ('text','hello')]"""
    out = []
    for m in re.finditer(r'(\w+):"([^"]*)"|(\w+):(\S+)|"([^"]*)"|(\S+)', query or ""):
        if m.group(1):
            key, val = m.group(1).lower(), m.group(2)
        elif m.group(3) and m.group(3).lower() in ("from", "to", "subject", "after", "before", "is", "since", "older", "newer"):
            key, val = m.group(3).lower(), m.group(4)
        else:
            key, val = "text", m.group(5) if m.group(5) is not None else (m.group(0))
        key = {"since": "after", "newer": "after", "older": "before"}.get(key, key)
        if val:
            out.append((key, val))
    return out


def page_messages(account: dict, folder_id: str, page: int = 1, page_size: int = 25, query: str = "") -> dict:
    page, page_size = max(1, page), max(1, min(page_size, 100))
    start = (page - 1) * page_size + 1
    if query.strip():
        key = _search_key(query)
        rows = _get(account, "/messages/search", searchKey=key or f"entire:{query.strip()}", start=start, limit=page_size) or [] 
    else:
        rows = _get(account, "/messages/view", folderId=folder_id, start=start, limit=page_size,
                    sortBy="date", sortorder="false") or []
    unread_only = any(k == "is" and v.lower() == "unread" for k, v in parse_query(query))
    msgs = []
    for m in rows:
        received = int(m.get("receivedTime") or m.get("sentDateInGMT") or 0)
        is_read = str(m.get("status", "1")) != "0"
        if unread_only and is_read:
            continue
        sender = html.unescape(m.get("sender") or m.get("fromAddress") or "")
        msgs.append({
            "id": f"{m.get('folderId') or folder_id}:{m.get('messageId')}",
            "from_name": re.sub(r"\s*<[^>]*>", "", sender).strip() or _addr(m.get("fromAddress") or ""),
            "from_email": _addr(m.get("fromAddress") or sender),
            "to_name": _addr(html.unescape(m.get("toAddress") or "")),
            "to_email": _addr(html.unescape(m.get("toAddress") or "")),
            "subject": html.unescape(m.get("subject") or "") or "(no subject)",
            "snippet": html.unescape(m.get("summary") or "")[:110],
            "date": email.utils.format_datetime(datetime.datetime.fromtimestamp(received / 1000, datetime.timezone.utc)) if received else "",
            "is_read": is_read,
        })
    has_more = len(rows) >= page_size
    return {"total": start - 1 + len(rows) + (1 if has_more else 0), "page": page, "page_size": page_size,
            "messages": msgs, "has_more": has_more, "via": "zoho_api"}


def message(account: dict, message_ref: str) -> dict:
    folder_id, _, zoho_id = message_ref.partition(":")
    data = _get(account, f"/folders/{folder_id}/messages/{zoho_id}/content") or {}
    body_html = data.get("content") if isinstance(data, dict) else str(data)
    try:
        h = headers(account, folder_id, zoho_id)
    except ZohoApiError:
        h = {}
    name, addr = email.utils.parseaddr(h.get("from", ""))
    return {"id": message_ref, "from_name": name or addr, "from_email": addr, "to": h.get("to", ""),
            "subject": h.get("subject", "") or "(no subject)", "date": h.get("date", ""),
            "body_text": content_text(account, folder_id, zoho_id) if not body_html else "", "body_html": body_html or ""}
