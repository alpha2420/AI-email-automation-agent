"""
Read-only mailbox browsing for the "Inbox" tab -- lets an admin pick one of
the already-configured sender accounts and browse its real IMAP mailbox
(Inbox + Spam/Junk), separate from the automated reply/bounce detection
main.py's background worker already does. Deliberately isolated in its own
file (no shared state with campaigns/leads) since it's a fully independent
concern: viewing mail, not sending or classifying it.

Every IMAP operation here is read-only by construction:
- mail.select(folder, readonly=True) never allows a write back to the server.
- BODY.PEEK[...] (never bare BODY[...]) fetches content without the side
  effect of flipping a message's \\Seen flag -- browsing must never mark a
  real inbox's mail as read out from under the account's owner.
"""
import imaplib
import email
import email.utils
import email.header
import re
from typing import Dict, Any, List, Optional


def _connect(account: Dict[str, Any]) -> imaplib.IMAP4_SSL:
    smtp_user = account.get("smtp_user") or account.get("email")
    smtp_password = account.get("smtp_password") or account.get("imap_password")
    imap_server = account.get("imap_server")
    imap_port = int(account.get("imap_port") or 993)
    if not smtp_user or not smtp_password or not imap_server:
        raise RuntimeError("This account has no IMAP credentials configured.")
    mail = imaplib.IMAP4_SSL(imap_server, imap_port, timeout=15)
    mail.login(smtp_user, smtp_password)
    return mail


# One LIST line: (\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"  -- or "." as the
# delimiter (Hostinger: INBOX.Sent), or an unquoted name.
_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+(?P<name>.+)$')
_SENT_NAMES = ("sent", "sent mail", "sent items", "sent messages", "sent-mail")


def _parse_list_line(line: str):
    m = _LIST_RE.match(line.strip())
    if not m:
        return None, ""
    name = m.group("name").strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1]
    return name, m.group("flags").lower()


def discover_folders(account: Dict[str, Any]) -> List[Dict[str, str]]:
    """Returns [{"id": "INBOX", "label": "Inbox"}, {"id": "<sent folder>", "label": "Sent"},
    {"id": "<spam folder>", "label": "Spam / Junk"}] -- Gmail, Office365, Zoho and
    Hostinger all name these folders differently, so they're found by the
    special-use flag (\\Sent, \\Junk) the server reports, or by name."""
    mail = _connect(account)
    try:
        inbox = [{"id": "INBOX", "label": "Inbox"}]
        sent, junk = [], []
        seen = {"inbox"}
        status, folder_list = mail.list()
        if status == "OK":
            for f in folder_list:
                if not isinstance(f, bytes):
                    continue
                name, flags = _parse_list_line(f.decode(errors="replace"))
                if not name or name.lower() in seen or "\\noselect" in flags:
                    continue
                leaf = re.split(r"[/.]", name)[-1].strip().lower()
                if "\\sent" in flags or leaf in _SENT_NAMES:
                    sent.append({"id": name, "label": "Sent", "kind": "sent"})
                    seen.add(name.lower())
                elif "\\junk" in flags or "spam" in name.lower() or "junk" in name.lower():
                    junk.append({"id": name, "label": "Spam / Junk", "kind": "junk"})
                    seen.add(name.lower())
        # A server that flags its sent folder \\Sent sometimes also has a legacy
        # "Sent" folder; keep the flagged one first so it's the default "Sent".
        return inbox + sent + junk
    finally:
        try:
            mail.logout()
        except Exception:
            pass


_HEADER_FETCH = "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
# Full-message fetch for the list view -- Gmail's list shows a one-line body
# snippet next to the subject, which a headers-only fetch can't provide.
# Costs more bytes per page than headers alone, but page_size is capped at
# 100, so it stays a single bounded batch fetch, not an unbounded mailbox scan.
_FULL_FETCH = "(FLAGS BODY.PEEK[])"
_SEQ_RE = re.compile(rb"^(\d+) \(")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")


def _decode_header_value(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(raw)
        return "".join(
            (p.decode(enc or "utf-8", errors="replace") if isinstance(p, bytes) else p)
            for p, enc in parts
        )
    except Exception:
        return raw


def _imap_quote(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(v: str) -> str:
    import datetime as _dt
    return _dt.datetime.strptime(v.replace("/", "-"), "%Y-%m-%d").strftime("%d-%b-%Y")


def search_ids(mail, query: str) -> List[bytes]:
    """Whole-folder search. Gmail gets the query as-is (X-GM-RAW: Gmail's own search
    syntax, so from:, to:, subject:, after:, before:, is:unread, has:attachment all
    work); other servers get it translated to standard IMAP SEARCH criteria."""
    from zoho_mail_api import parse_query
    caps = " ".join(c.decode() if isinstance(c, bytes) else str(c) for c in (mail.capabilities or ()))
    if "X-GM-EXT-1" in caps:
        q = re.sub(r"\b(after|before):(\d{4})-(\d{2})-(\d{2})", r"\1:\2/\3/\4", query.strip())
        status, data = mail.search(None, "X-GM-RAW", _imap_quote(q))
    else:
        crit = []
        for key, val in parse_query(query):
            try:
                if key == "from":
                    crit += ["FROM", _imap_quote(val)]
                elif key == "to":
                    crit += ["TO", _imap_quote(val)]
                elif key == "subject":
                    crit += ["SUBJECT", _imap_quote(val)]
                elif key == "after":
                    crit += ["SINCE", _imap_date(val)]
                elif key == "before":
                    crit += ["BEFORE", _imap_date(val)]
                elif key == "is" and val.lower() in ("unread", "read"):
                    crit += ["UNSEEN" if val.lower() == "unread" else "SEEN"]
                elif key == "text":
                    crit += ["TEXT", _imap_quote(val)]
            except ValueError:
                raise RuntimeError(f"Dates must look like 2026-10-22 (got '{val}').")
        if not crit:
            crit = ["ALL"]
        if any(ord(ch) > 127 for ch in query):
            status, data = mail.search("UTF-8", *[c.encode("utf-8") for c in crit])
        else:
            status, data = mail.search(None, *crit)
    if status != "OK":
        raise RuntimeError("The mail server refused this search.")
    return data[0].split() if data and data[0] else []


def list_messages(account: Dict[str, Any], folder: str = "INBOX", page: int = 1, page_size: int = 25,
                  query: str = "") -> Dict[str, Any]:
    mail = _connect(account)
    try:
        status, sel_data = mail.select(f'"{folder}"', readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not open folder '{folder}'.")
        total = int(sel_data[0]) if sel_data and sel_data[0] else 0

        if query.strip():
            all_ids = search_ids(mail, query)
            total = len(all_ids)
        else:
            status, search_data = mail.search(None, "ALL")
            all_ids = search_data[0].split() if status == "OK" and search_data and search_data[0] else []
        all_ids = list(reversed(all_ids))  # IMAP SEARCH returns ascending (oldest-first) order

        page = max(1, page)
        page_size = max(1, min(page_size, 100))  # hard cap -- never let a bad page_size fetch the whole mailbox
        start = (page - 1) * page_size
        page_ids = all_ids[start:start + page_size]

        messages = []
        if page_ids:
            id_set = b",".join(page_ids)
            status, fetch_data = mail.fetch(id_set, _FULL_FETCH)
            if status == "OK":
                for item in fetch_data:
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta, raw_bytes = item[0], item[1]
                    seq_match = _SEQ_RE.match(meta)
                    flags_match = _FLAGS_RE.search(meta)
                    seq_id = seq_match.group(1).decode() if seq_match else None
                    flags = flags_match.group(1).decode(errors="replace") if flags_match else ""
                    msg = email.message_from_bytes(raw_bytes)
                    from_raw = msg.get("From", "")
                    name, addr = email.utils.parseaddr(from_raw)
                    to_name, to_addr = email.utils.parseaddr(msg.get("To", ""))
                    body = _extract_body(msg)
                    messages.append({
                        "id": seq_id,
                        "from_name": _decode_header_value(name) or addr,
                        "from_email": addr,
                        "to_name": _decode_header_value(to_name) or to_addr,
                        "to_email": to_addr,
                        "subject": _decode_header_value(msg.get("Subject", "")) or "(no subject)",
                        "snippet": make_snippet(body["body_text"], body["body_html"]),
                        "date": msg.get("Date", ""),
                        "is_read": "\\Seen" in flags,
                    })
            # IMAP fetch results aren't guaranteed to preserve request order -- sort back
            # to newest-first by the sequence number we requested them in.
            order = {mid.decode(): i for i, mid in enumerate(page_ids)}
            messages.sort(key=lambda m: order.get(m["id"], 0))

        return {"total": total, "page": page, "page_size": page_size, "messages": messages}
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def _extract_body(msg) -> Dict[str, str]:
    """Shared by get_message (full read) and list_messages (Gmail-style list
    snippet) -- walks a parsed message and pulls out its text/plain and
    text/html parts, skipping attachments and nested multipart containers."""
    body_text, body_html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart" or part.get_filename():
                continue
            ctype = part.get_content_type()
            try:
                payload = part.get_payload(decode=True)
            except Exception:
                payload = None
            if not payload:
                continue
            decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if ctype == "text/plain" and not body_text:
                body_text = decoded
            elif ctype == "text/html" and not body_html:
                body_html = decoded
    else:
        try:
            payload = msg.get_payload(decode=True)
        except Exception:
            payload = None
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                body_html = decoded
            else:
                body_text = decoded
    return {"body_text": body_text, "body_html": body_html}


_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def make_snippet(body_text: str, body_html: str, length: int = 110) -> str:
    """A one-line preview like Gmail shows next to the subject in the list
    view. Prefers the plain-text part; falls back to a crude HTML-tag-strip
    of the HTML part (good enough for a preview snippet, not a rendering)."""
    source = body_text or _TAG_RE.sub(" ", body_html or "")
    flat = _WHITESPACE_RE.sub(" ", source).strip()
    return flat[:length]


def get_message(account: Dict[str, Any], folder: str, message_id: str) -> Dict[str, Any]:
    mail = _connect(account)
    try:
        status, sel_data = mail.select(f'"{folder}"', readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not open folder '{folder}'.")
        status, data = mail.fetch(message_id.encode(), "(BODY.PEEK[])")
        if status != "OK" or not data or not isinstance(data[0], tuple):
            raise RuntimeError("Message not found.")
        raw = data[0][1]
        msg = email.message_from_bytes(raw)
        body = _extract_body(msg)
        body_text, body_html = body["body_text"], body["body_html"]

        name, addr = email.utils.parseaddr(msg.get("From", ""))
        return {
            "id": message_id,
            "from_name": _decode_header_value(name) or addr,
            "from_email": addr,
            "to": _decode_header_value(msg.get("To", "")),
            "subject": _decode_header_value(msg.get("Subject", "")) or "(no subject)",
            "date": msg.get("Date", ""),
            "body_text": body_text,
            # Rendered client-side inside a sandboxed iframe (no allow-scripts) --
            # this can be a real spam/phishing email, so its HTML must never run
            # in the app's own page context.
            "body_html": body_html,
        }
    finally:
        try:
            mail.logout()
        except Exception:
            pass
