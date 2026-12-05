"""Mailbox warmup network (Instantly-style) and mailbox health checks.

The agent's own mailboxes email each other with natural, non-sales messages,
ramping up a little every day. Receiving mailboxes then engage with that mail
the way a real person would: open it, mark it important, pull it out of Spam
if it landed there, sometimes reply in the thread, and finally file it into a
"Warmup" folder so real inboxes stay clean. Because both ends are ours, every
warmup email tells us where a sender's mail actually lands (Inbox or Spam):
that is each mailbox's health score.

A health check sends one test email from a mailbox to a few receivers on
different providers, sees where it lands, and adds SPF / DKIM / DMARC and
domain blocklist lookups: "is this mailbox in spam?" on demand.

Own SQLite database (warmup_network.db in DATA_DIR) and own threads; it only
gets the mailbox list from main.py through configure(). Nothing is sent while
the master switch is off (the default), except health checks a person starts.
Python 3.9 compatible.
"""
import datetime
import email
import email.utils
import hashlib
import imaplib
import json
import os
import random
import re
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
import uuid
from email.charset import QP, Charset
from email.header import decode_header, make_header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Callable, Dict, List, Optional

import warmup_content as wc

base_dir = os.path.dirname(os.path.abspath(__file__))
DB_DIR = os.getenv("DATA_DIR") or os.path.join(base_dir, "..", "db")
os.makedirs(DB_DIR, exist_ok=True)
DB_PATH = os.path.join(DB_DIR, "warmup_network.db")

RELAYS = ("smtp2go", "sendgrid", "brevo", "mailgun", "ses")
DEFAULT_ON = ("google", "zoho")
DEFAULTS = {"start_daily": 2, "increment": 2, "max_daily": 40, "reply_rate": 50}
SETTING_DEFAULTS = {"master_enabled": False, "window_start": "07:00", "window_end": "22:00",
                    "timezone": "Asia/Kolkata", "weekend_factor": 0.5, "folder": "Warmup", "tag": "",
                    # Outside test inboxes (2026-11-24): addresses that are NOT ours - a personal
                    # Gmail, Yahoo... - so the health check sees what a stranger's inbox does.
                    # [{"email", "password" (app password), "imap_server"}]
                    "seeds": [],
                    # shared warmup pool across workspaces (pool_client.py): joined by default when this
                    # agent is part of the email platform; pool_share = % of new conversations sent to it
                    "pool_enabled": True, "pool_share": 50}
ENGAGE_EVERY = 15 * 60
CHECK_WAIT = 120          # seconds before a health check looks for its test emails
CHECK_POLLS = 4           # then up to this many looks, 45 s apart

_lock = threading.RLock()
_engage_lock = threading.Lock()
_check_lock = threading.Lock()
_get_mailboxes: Callable[[], List[dict]] = lambda: []
_imap_host: Callable[[str], str] = lambda smtp: smtp.replace("smtp.", "imap.", 1)
_state = {"sender": "stopped", "engage": {"running": False, "last_finished": None, "found": 0, "errors": {}},
          "check": {"running": False, "done": 0, "total": 0, "phase": "", "finished_at": None}}
_running = False


def configure(get_mailboxes: Callable[[], List[dict]], imap_host: Callable[[str], str]):
    global _get_mailboxes, _imap_host
    _get_mailboxes, _imap_host = get_mailboxes, imap_host


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _lock, _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS wn_settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS wn_mailboxes (
            account_id TEXT PRIMARY KEY, enabled INTEGER, start_daily INTEGER, increment INTEGER,
            max_daily INTEGER, reply_rate INTEGER, enrolled_at TEXT, ramp_day INTEGER DEFAULT 1,
            last_send_day TEXT, sent_today INTEGER DEFAULT 0, next_send_at TEXT, last_error TEXT,
            paused_reason TEXT, paused_fp TEXT, last_engage_ok_at TEXT, engage_error TEXT);
        CREATE TABLE IF NOT EXISTS wn_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE, thread_id TEXT, depth INTEGER,
            kind TEXT DEFAULT 'warmup', sender_id TEXT, recipient_id TEXT, subject TEXT, sent_at TEXT,
            status TEXT, error TEXT, placement TEXT, found_at TEXT, rescued INTEGER DEFAULT 0,
            opened INTEGER DEFAULT 0, important INTEGER DEFAULT 0, replied INTEGER DEFAULT 0, filed INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_wn_msg_sender ON wn_messages(sender_id, sent_at);
        CREATE INDEX IF NOT EXISTS idx_wn_msg_recipient ON wn_messages(recipient_id, sent_at);
        CREATE TABLE IF NOT EXISTS wn_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id TEXT, recipient_id TEXT, to_email TEXT, to_name TEXT,
            subject TEXT, body TEXT, quote_header TEXT, quote_text TEXT, in_reply_to TEXT, refs TEXT, thread_id TEXT,
            depth INTEGER, send_at TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS wn_health_checks (
            id TEXT PRIMARY KEY, account_id TEXT, started_at TEXT, finished_at TEXT, status TEXT, result TEXT);
        """)
    with _lock, _conn() as c:   # 2026-11-26: a person opens and files mail later, not all at once
        have = {r[1] for r in c.execute("PRAGMA table_info(wn_messages)")}
        for col in ("open_after", "file_after", "file_how"):
            if col not in have:
                c.execute(f"ALTER TABLE wn_messages ADD COLUMN {col} TEXT")
        # shared warmup pool (pool_client.py, 2026-11-30): what was pushed / reported to the pool,
        # and the pool mailboxes this agent's mailboxes heard from (to reply to them)
        if "pool_pushed" not in have:
            c.execute("ALTER TABLE wn_messages ADD COLUMN pool_pushed INTEGER DEFAULT 0")
        if "pool_reported" not in have:
            c.execute("ALTER TABLE wn_messages ADD COLUMN pool_reported TEXT")
        c.execute("CREATE TABLE IF NOT EXISTS wn_pool_peers (member_id TEXT PRIMARY KEY, email TEXT, name TEXT, provider TEXT)")
        if "fail_streak" not in {r[1] for r in c.execute("PRAGMA table_info(wn_mailboxes)")}:
            c.execute("ALTER TABLE wn_mailboxes ADD COLUMN fail_streak INTEGER DEFAULT 0")
        if "tries" not in {r[1] for r in c.execute("PRAGMA table_info(wn_pending)")}:
            c.execute("ALTER TABLE wn_pending ADD COLUMN tries INTEGER DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_wn_msg_engage ON wn_messages(recipient_id, filed, sent_at)")
    if not get_settings().get("tag"):
        save_settings({"tag": wc.new_tag()})
    # 2026-11-25: more conversations in their threads -- mailboxes still on the old default
    # reply rate (30%) move to the new one (50%); rates someone set by hand stay as they are.
    with _lock, _conn() as c:
        if not c.execute("SELECT 1 FROM wn_settings WHERE key='migrated_reply_rate_50'").fetchone():
            c.execute("UPDATE wn_mailboxes SET reply_rate=50 WHERE reply_rate=30")
            c.execute("INSERT INTO wn_settings(key, value) VALUES('migrated_reply_rate_50', 'true')")


def _now() -> datetime.datetime:
    return datetime.datetime.utcnow()


def _iso(dt: Optional[datetime.datetime] = None) -> str:
    return (dt or _now()).replace(microsecond=0).isoformat()


def get_settings() -> dict:
    with _conn() as c:
        rows = {r["key"]: json.loads(r["value"]) for r in c.execute("SELECT key, value FROM wn_settings")}
    return {**SETTING_DEFAULTS, **rows}


def public_settings() -> dict:
    """The settings for the screen: outside test inboxes without their passwords."""
    s = get_settings()
    return {**s, "seeds": [{"email": sd.get("email"), "imap_server": sd.get("imap_server") or "", "has_password": bool(sd.get("password"))}
                           for sd in s.get("seeds") or []]}


def save_seeds(lines: List[dict]) -> List[dict]:
    """[{email, password, imap_server}] as typed; a password left empty keeps the saved one."""
    old = {(sd.get("email") or "").lower(): sd for sd in get_settings().get("seeds") or []}
    out = []
    for ln in lines[:6]:
        email_ = (ln.get("email") or "").strip().lower()
        if "@" not in email_:
            continue
        pw = (ln.get("password") or "").strip() or (old.get(email_) or {}).get("password", "")
        out.append({"email": email_, "password": pw, "imap_server": (ln.get("imap_server") or "").strip()})
    save_settings({"seeds": out})
    return out


def save_settings(new: dict) -> dict:
    with _lock, _conn() as c:
        for k, v in new.items():
            if k in SETTING_DEFAULTS:
                c.execute("INSERT INTO wn_settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (k, json.dumps(v)))
    return get_settings()


def _tz(settings: dict):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.get("timezone") or "Asia/Kolkata")
    except Exception:
        return datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _local_now(settings: dict) -> datetime.datetime:
    return datetime.datetime.now(_tz(settings))


# ---------------------------------------------------------------------------
# Mailboxes and roles
# ---------------------------------------------------------------------------

def role_of(acc: dict) -> str:
    """send_receive / send_only (Microsoft: no IMAP) / receive_only / excluded (relays) /
    no_login (no username or password saved, e.g. the empty 'primary sender' placeholder)."""
    prov = acc.get("provider") or "other"
    if prov in RELAYS:
        return "excluded"
    if not acc.get("smtp_user") or not acc.get("smtp_password"):
        return "no_login"   # 2026-11-26: admin@admin.com failed every 30 min for a week
    if acc.get("receive_only"):
        return "receive_only"
    if prov == "microsoft" and acc.get("auth_type") != "oauth":
        return "send_only"   # password logins can't read Microsoft inboxes; sign-in (OAuth) ones can
    return "send_receive"


def _fingerprint(acc: dict) -> str:
    raw = f"{acc.get('smtp_user')}|{acc.get('smtp_password')}|{acc.get('smtp_server')}|{acc.get('smtp_port')}"
    return hashlib.sha1(raw.encode()).hexdigest()


def _row(c, acc: dict) -> dict:
    r = c.execute("SELECT * FROM wn_mailboxes WHERE account_id=?", (acc["id"],)).fetchone()
    if r:
        return dict(r)
    enabled = 1 if (acc.get("provider") in DEFAULT_ON and role_of(acc) == "send_receive") else 0
    c.execute("INSERT INTO wn_mailboxes(account_id, enabled, start_daily, increment, max_daily, reply_rate, enrolled_at, ramp_day) "
              "VALUES(?,?,?,?,?,?,?,1)", (acc["id"], enabled, DEFAULTS["start_daily"], DEFAULTS["increment"],
                                           DEFAULTS["max_daily"], DEFAULTS["reply_rate"], _iso()))
    return dict(c.execute("SELECT * FROM wn_mailboxes WHERE account_id=?", (acc["id"],)).fetchone())


def mailbox_rows() -> List[dict]:
    """[(account, warmup row)] for every mailbox, rows created with defaults on first sight."""
    out = []
    with _lock, _conn() as c:
        for acc in _get_mailboxes():
            row = _row(c, acc)
            # credentials changed since a login failure paused it -> try again
            if row.get("paused_reason") and row.get("paused_fp") and row["paused_fp"] != _fingerprint(acc):
                c.execute("UPDATE wn_mailboxes SET paused_reason=NULL, paused_fp=NULL, last_error=NULL WHERE account_id=?",
                          (acc["id"],))
                row["paused_reason"] = None
            if role_of(acc) == "no_login" and (row.get("last_error") or row.get("fail_streak")):
                c.execute("UPDATE wn_mailboxes SET last_error=NULL, fail_streak=0 WHERE account_id=?", (acc["id"],))
                row.update(last_error=None, fail_streak=0)
            out.append((acc, row))
    return out


def update_mailbox(account_id: str, **fields) -> None:
    allowed = {"enabled", "start_daily", "increment", "max_daily", "reply_rate", "ramp_day", "last_send_day", "sent_today",
               "next_send_at", "last_error", "paused_reason", "paused_fp", "last_engage_ok_at", "engage_error", "fail_streak"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    with _lock, _conn() as c:
        c.execute(f"UPDATE wn_mailboxes SET {', '.join(k + '=?' for k in fields)} WHERE account_id=?",
                  (*fields.values(), account_id))


def target_today(row: dict, settings: dict, local: datetime.datetime) -> int:
    n = min(int(row["start_daily"]) + int(row["increment"]) * (int(row["ramp_day"] or 1) - 1), int(row["max_daily"]))
    if local.weekday() >= 5:
        n = int(round(n * float(settings.get("weekend_factor") or 0.5)))
    return max(0, n)


def _window(settings: dict, local: datetime.datetime):
    def at(hhmm):
        h, m = (int(x) for x in (hhmm or "00:00").split(":"))
        return local.replace(hour=h, minute=m, second=0, microsecond=0)
    start, end = at(settings.get("window_start") or "07:00"), at(settings.get("window_end") or "22:00")
    if end <= start:
        end = end + datetime.timedelta(days=1)
    return start, end


# ---------------------------------------------------------------------------
# SMTP / IMAP
# ---------------------------------------------------------------------------

class LoginFailed(Exception):
    pass


# the connection itself dropped or timed out -- not a refusal by the provider
_DROPPED = (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionError, socket.timeout, ssl.SSLError)


# Provider-side locks: Zoho "5.4.6 Unusual sending activity", Google "daily user sending limit exceeded",
# Microsoft "5.7.708 / account blocked" ...
PROVIDER_BLOCK_RE = re.compile(r"5\.4\.6|unusual sending activity|sending limit exceeded|daily user sending quota|"
                               r"5\.7\.708|5\.7\.705|account (?:has been )?(?:blocked|suspended|disabled)|unblockme", re.I)


def _html_paras(text: str) -> str:
    import html as _h
    return "".join(f"<p>{_h.escape(p).replace(chr(10), '<br>')}</p>" for p in text.split("\n\n"))


def _mailbox_rng(acc: dict, what: str) -> random.Random:
    """Randomness that stays the same for one mailbox: a person's habits don't change per email."""
    return random.Random(hashlib.sha1(f"{(acc.get('email') or acc.get('smtp_user') or '').lower()}|{what}".encode()).hexdigest())


def mailbox_trait(acc: dict, what: str, low: float, high: float) -> float:
    return _mailbox_rng(acc, what).uniform(low, high)


def _style(acc: dict) -> dict:
    """How this mailbox's emails look -- the way its provider's mail app writes them, with the
    person's own font. Fixed per mailbox (2026-11-26: every warmup email used to be the same
    Arial <p> block with Gmail's quote markup, whatever the provider)."""
    r = _mailbox_rng(acc, "style")
    prov = acc.get("provider") or "other"
    fonts = {"google": ["", "", "", "arial, sans-serif", "verdana, sans-serif", "tahoma, sans-serif", "georgia, serif"],
             "zoho": ["Verdana, Arial, Helvetica, sans-serif", "Verdana, Arial, Helvetica, sans-serif", "Arial, Helvetica, sans-serif",
                      "Tahoma, Arial, sans-serif"],
             "microsoft": ["Calibri, sans-serif", "Aptos, Calibri, sans-serif", "Arial, sans-serif"]}
    return {"prov": prov if prov in fonts else "other", "plain_only": r.random() < 0.15,
            "font": r.choice(fonts.get(prov) or ["", "Arial, sans-serif", "Helvetica, Arial, sans-serif"]),
            "size": {"zoho": "10pt", "microsoft": "11pt"}.get(prov, r.choice(["", "", "14px", "13px"]))}


def _html_body(text: str, st: dict) -> str:
    import html as _h
    paras = [p for p in text.split("\n\n")]
    esc = lambda p: _h.escape(p).replace("\n", "<br>")
    if st["prov"] == "other":
        inner = "".join(f"<p>{esc(p)}</p>" for p in paras)
    else:   # Gmail / Zoho / Outlook all write one <div> per line, with an empty <div><br></div> between paragraphs
        inner = '<div><br></div>'.join(f"<div>{esc(p)}</div>" for p in paras)
    style = "; ".join(x for x in (f"font-family: {st['font']}" if st["font"] else "",
                                  f"font-size: {st['size']}" if st["size"] else "") if x)
    if st["prov"] == "google":
        return f'<div dir="ltr">' + (f'<div class="gmail_default" style="{style}">{inner}</div>' if style else inner) + "</div>"
    return f'<div style="{style}">{inner}</div>' if style else f"<div>{inner}</div>"


def _html_quote(header: str, text: str, st: dict) -> str:
    import html as _h
    hdr = _h.escape(header).replace("\n", "<br>")
    body = _h.escape(text).replace("\n", "<br>")
    if st["prov"] == "google":
        return (f'<br><div class="gmail_quote"><div dir="ltr" class="gmail_attr">{hdr}<br></div>'
                f'<blockquote class="gmail_quote" style="margin:0px 0px 0px 0.8ex;border-left:1px solid rgb(204,204,204);padding-left:1ex">'
                f'{body}</blockquote></div>')
    if st["prov"] == "zoho":
        return (f'<br><div class="zmail_extra_hr" style="border-top: 1px solid rgb(204, 204, 204); height: 0px; margin-top: 10px; '
                f'margin-bottom: 10px; line-height: 0px;"><br></div><div class="zmail_extra"><div><br></div>'
                f'<div>{hdr}<br></div><div><br></div><blockquote style="border-left: 1px solid rgb(204, 204, 204); '
                f'padding-left: 6px; margin: 0px 0px 0px 5px;">{body}</blockquote></div>')
    return (f'<br><hr style="display:inline-block;width:98%" tabindex="-1"><div id="divRplyFwdMsg" dir="ltr">'
            f'<span style="font-size:11pt;color:rgb(0,0,0)">{hdr}</span><div>&nbsp;</div></div><div>{body}</div>')


def _quote_header_for(replier: dict, writer_name: str, writer_addr: str, sent: Optional[datetime.datetime],
                 to_name: str, to_addr: str, subject: str) -> str:
    """'On ... wrote:' the way the REPLYING mailbox's provider writes it (Gmail, Zoho, Outlook)."""
    prov = replier.get("provider") or "other"
    who = f"{writer_name} <{writer_addr}>" if writer_name else writer_addr
    when = (sent or _now().replace(tzinfo=datetime.timezone.utc)).astimezone(_tz(get_settings()))
    if prov == "google":
        return f"On {when.strftime('%a, %d %b %Y at %H:%M')}, {who} wrote:"
    if prov == "zoho":
        return f"---- On {when.strftime('%a, %d %b %Y %H:%M:%S %z')} {who} wrote ---"
    to = f"{to_name} <{to_addr}>" if to_name else to_addr
    return (f"From: {who}\nSent: {when.strftime('%A, %d %B %Y %H:%M')}\nTo: {to}\nSubject: {subject}")


def _boundary(prov: str) -> str:
    h = uuid.uuid4().hex
    if prov == "google":
        return "000000000000" + h[:16]
    if prov == "zoho":
        return f"----=_Part_{random.randint(100000, 999999)}_{random.randint(10**8, 10**9)}.{int(time.time() * 1000)}"
    if prov == "microsoft":
        return f"_000_{h[:20].upper()}namprd{random.randint(10, 20)}prod_"
    return "----=_NextPart_" + h[:24]


def _smtp_send(acc: dict, to_name: str, to_email: str, subject: str, body: str, message_id: str,
               thread_id: str, in_reply_to: str = "", references: str = "", quote_header: str = "", quote_text: str = ""):
    """No warmup label of any kind (2026-11-26): the X-Warmup-Id header and the tag line on
    every email were the easiest way to spot the network. Our own records (wn_messages, by
    Message-ID) say which mail is warmup; thread_id stays in the database only."""
    st = _style(acc)
    cs = Charset("utf-8")
    cs.body_encoding = QP
    plain = body
    html = _html_body(body, st)
    if quote_text:   # quote the message being answered, the way this provider's mail app does
        if st["prov"] in ("google", "zoho"):
            plain = body + "\n\n" + quote_header + "\n\n" + "\n".join("> " + ln for ln in quote_text.splitlines())
        else:
            plain = body + "\n\n________________________________\n" + quote_header + "\n\n" + quote_text
        html += _html_quote(quote_header, quote_text, st)
    if st["plain_only"]:
        msg = MIMEText(plain, "plain", cs)
    else:
        msg = MIMEMultipart("alternative")
        msg.set_boundary(_boundary(st["prov"]))
        msg.attach(MIMEText(plain, "plain", cs))
        msg.attach(MIMEText(html, "html", cs))
    msg["From"] = email.utils.formataddr((acc.get("name") or "", acc.get("email") or acc.get("smtp_user")))
    msg["To"] = email.utils.formataddr((to_name or "", to_email))
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = email.utils.format_datetime(datetime.datetime.now(_tz(get_settings())).replace(microsecond=0))
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references or in_reply_to).strip()
    host, port = acc.get("smtp_server") or "smtp.gmail.com", int(acc.get("smtp_port") or 587)
    # A dropped connection while connecting / logging in ("Connection unexpectedly closed") is
    # usually momentary: one more try a few seconds later. Never once the email has been handed
    # over (sendmail), so nothing can go out twice.
    server = None
    for attempt in (1, 2):
        try:
            server = smtplib.SMTP_SSL(host, port, timeout=30) if port == 465 else smtplib.SMTP(host, port, timeout=30)
            if port != 465:
                server.starttls()
            try:
                server.login(acc.get("smtp_user"), acc.get("smtp_password"))
            except smtplib.SMTPAuthenticationError as e:
                raise LoginFailed(f"SMTP login refused ({e.smtp_code})")
            break
        except _DROPPED as e:
            try:
                server.close()
            except Exception:
                pass
            if attempt == 2:
                raise
            time.sleep(random.uniform(4, 9))
    server.sendmail(acc.get("email") or acc.get("smtp_user"), [to_email], msg.as_string())
    try:
        server.quit()
    except Exception:
        pass   # already accepted: a slow goodbye is not a failed send


def _domain(addr: str) -> str:
    return (addr or "").rsplit("@", 1)[-1].lower()


def _imap_connect(acc: dict):
    host = acc.get("imap_server") or _imap_host(acc.get("smtp_server") or "smtp.gmail.com")
    m = imaplib.IMAP4_SSL(host, int(acc.get("imap_port") or 993), timeout=30)
    m.login(acc.get("smtp_user"), acc.get("smtp_password"))
    return m


_SIDE_FOLDER_RE = re.compile(r"(^|/)(notifications?|newsletters?|updates|promotions|social|bulk mail)$", re.I)


def _folders(m) -> Dict[str, object]:
    """{'spam': [names], 'warmup_exists': bool, 'gmail': bool}"""
    from inbox_viewer import _parse_list_line
    spam, side, names, archive = [], [], set(), []
    typ, data = m.list()
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        name, flags = _parse_list_line(line.decode(errors="replace"))
        if not name or "\\noselect" in flags:
            continue
        names.add(name.lower())
        if "\\junk" in flags or "spam" in name.lower() or "junk" in name.lower():
            spam.append(name)
        elif "\\archive" in flags or name.lower() in ("archive", "archives"):
            archive.append(name)
        elif _SIDE_FOLDER_RE.search(name):
            side.append(name)   # Zoho files some mail under Notification / Newsletter: not spam, but not INBOX
    caps = " ".join(c.decode() if isinstance(c, bytes) else str(c) for c in (m.capabilities or ()))
    return {"spam": spam, "side": side, "names": names, "archive": archive, "gmail": "X-GM-EXT-1" in caps, "move": "MOVE" in caps}


def _q(name: str) -> str:
    return '"' + name.replace('"', '\\"') + '"'


def _move(m, uid: bytes, dest: str, info: dict) -> bool:
    if info["move"]:
        typ, _ = m.uid("MOVE", uid, _q(dest))
        if typ == "OK":
            return True
    typ, _ = m.uid("COPY", uid, _q(dest))
    if typ != "OK":
        return False
    m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    m.expunge()
    return True


def _header(raw: bytes) -> email.message.Message:
    return email.message_from_bytes(raw)


def _dec(v) -> str:
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:
        return v or ""


# ---------------------------------------------------------------------------
# Database helpers for messages
# ---------------------------------------------------------------------------

def _record(message_id, thread_id, depth, sender_id, recipient_id, subject, status, error="", kind="warmup"):
    with _lock, _conn() as c:
        c.execute("INSERT OR IGNORE INTO wn_messages(message_id, thread_id, depth, kind, sender_id, recipient_id, subject, sent_at, status, error) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", (message_id, thread_id, depth, kind, sender_id, recipient_id, subject,
                                                  _iso(), status, error[:300]))


def _msg(message_id: str) -> Optional[dict]:
    with _conn() as c:
        r = c.execute("SELECT * FROM wn_messages WHERE message_id=?", (message_id,)).fetchone()
    return dict(r) if r else None


def _set_msg(message_id: str, **fields):
    with _lock, _conn() as c:
        c.execute(f"UPDATE wn_messages SET {', '.join(k + '=?' for k in fields)} WHERE message_id=?", (*fields.values(), message_id))


def _new_mid(acc: dict) -> str:
    return f"<{uuid.uuid4().hex}@{_domain(acc.get('email') or acc.get('smtp_user')) or 'mail.local'}>"


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------

def _choose_recipient(sender: dict, receivers: List[dict]) -> Optional[dict]:
    cands = [r for r in receivers if r["id"] != sender["id"] and (r.get("email") or "").lower() != (sender.get("email") or "").lower()]
    if not cands:
        return None
    since = _iso(_now() - datetime.timedelta(hours=24))
    with _conn() as c:
        recent = {r[0] for r in c.execute("SELECT recipient_id FROM wn_messages WHERE sender_id=? AND depth=0 AND sent_at>=?",
                                          (sender["id"], since))}
    fresh = [r for r in cands if r["id"] not in recent] or cands
    sd = _domain(sender.get("email"))
    weights = [3 if _domain(r.get("email")) != sd else 1 for r in fresh]
    return random.choices(fresh, weights=weights, k=1)[0]


def _note_send_failure(acc: dict, e: Exception, what: str = "Send") -> str:
    """A send that failed for a reason other than the password: wait longer after every failure
    in a row (30 min, 1 h, 2 h ... up to a day) instead of trying every 30 minutes forever --
    a mailbox hammering at its provider looks suspicious. Returns the next try time (UTC ISO)."""
    with _conn() as c:
        r = c.execute("SELECT fail_streak FROM wn_mailboxes WHERE account_id=?", (acc["id"],)).fetchone()
    streak = int((r[0] if r else 0) or 0) + 1
    wait = min(30 * 2 ** (streak - 1), 24 * 60) * random.uniform(0.9, 1.2)
    nxt = _now() + datetime.timedelta(minutes=wait)
    local = nxt.replace(tzinfo=datetime.timezone.utc).astimezone(_tz(get_settings()))
    msg = (f"{what} failed: {e}" if streak == 1 else
           f"{what} failed {streak} times in a row ({e}). Next try {local.strftime('%d %b %H:%M')}.")
    update_mailbox(acc["id"], fail_streak=streak, last_error=msg[:300], next_send_at=_iso(nxt))
    return _iso(nxt)


def _pool_recipient(sender: dict) -> Optional[dict]:
    try:
        import pool_client
        return pool_client.pick_recipient(sender)
    except Exception as e:
        print(f"warmup pool pick failed: {e}", flush=True)
        return None


def _pool_peer(sender_id: str) -> Optional[dict]:
    """A pool mailbox (another workspace's) that wrote to one of ours."""
    if not str(sender_id).startswith("pool:"):
        return None
    import pool_client
    return pool_client.peer(sender_id)


def send_one(sender: dict, recipient: dict, settings: dict) -> bool:
    # thread id = topic + random part, kept in our database: every reply continues the same
    # conversation, and the random part fixes its details (project, document, day ...)
    seed = uuid.uuid4().hex[:12]
    content = wc.new_scenario(sender.get("name") or "", recipient.get("name") or "", "", seed=seed)
    mid, thread = _new_mid(sender), content["topic"] + "-" + seed
    try:
        _smtp_send(sender, recipient.get("name"), recipient.get("email"), content["subject"], content["body"], mid, thread)
        _record(mid, thread, 0, sender["id"], recipient["id"], content["subject"], "sent")
        update_mailbox(sender["id"], fail_streak=0)
        return True
    except LoginFailed as e:
        update_mailbox(sender["id"], paused_reason=str(e), paused_fp=_fingerprint(sender), last_error=str(e))
    except Exception as e:
        if PROVIDER_BLOCK_RE.search(str(e)):
            # the provider locked outgoing mail: stop until a person unblocks it and re-enables warmup
            reason = "Provider blocked sending (unusual activity). Unblock it in the mailbox's provider, then turn warmup back on."
            update_mailbox(sender["id"], paused_reason=reason, paused_fp=_fingerprint(sender), last_error=str(e)[:300], enabled=0)
            _record(mid, thread, 0, sender["id"], recipient["id"], content["subject"], "failed", str(e))
            return False
        _note_send_failure(sender, e)
        _record(mid, thread, 0, sender["id"], recipient["id"], content["subject"], "failed", str(e))
    return False


def sender_tick():
    settings = get_settings()
    if not settings.get("master_enabled"):
        _state["sender"] = "off"
        return
    local = _local_now(settings)
    today = local.date().isoformat()
    start, end = _window(settings, local)
    if not (start <= local < end):
        _state["sender"] = "outside sending window"
        return
    pairs = mailbox_rows()
    for acc, row in pairs:
        if row["last_send_day"] != today:   # a new day: reset the count; the ramp only advances after a day that sent
            row["ramp_day"] = int(row["ramp_day"] or 1) + (1 if row["last_send_day"] and int(row["sent_today"] or 0) > 0 else 0)
            row["sent_today"] = 0
            update_mailbox(acc["id"], ramp_day=row["ramp_day"], sent_today=0, last_send_day=today, next_send_at=None)
    # The day's limit covers EVERY warmup email a mailbox sends (2026-11-25: replies used to come on
    # top of it). Replies go first, so conversations carry on in their threads; new conversations
    # only use what is left after the replies still due today.
    sending = {acc["id"]: row for acc, row in pairs
               if row["enabled"] and not row["paused_reason"] and role_of(acc) in ("send_receive", "send_only")}
    budget = {aid: max(target_today(row, settings, local) - int(row["sent_today"] or 0), 0) for aid, row in sending.items()}
    for aid, n in send_due_replies(settings, {a["id"]: a for a, r in pairs if not r["paused_reason"]}, budget).items():
        sending[aid]["sent_today"] = int(sending[aid]["sent_today"] or 0) + n
        update_mailbox(aid, sent_today=sending[aid]["sent_today"])
    end_utc = _iso(end.astimezone(datetime.timezone.utc).replace(tzinfo=None))
    with _conn() as c:
        queued = {r[0]: r[1] for r in c.execute("SELECT sender_id, COUNT(*) FROM wn_pending WHERE send_at < ? GROUP BY sender_id",
                                                (end_utc,))}
    broken = broken_receivers()
    # only inboxes the engage pass can actually read (same rule as the health check): mail sent to
    # an inbox that fails to log in (IMAP off, wrong password) is never found, opened or replied to
    receivers = [a for a, r in pairs if r["enabled"] and not r["paused_reason"] and role_of(a) in ("send_receive", "receive_only")
                 and a["id"] not in broken and not r.get("engage_error")]
    _state["sender"] = "running"
    for acc, row in pairs:
        if acc["id"] not in sending:
            continue
        target = target_today(row, settings, local)
        if row["sent_today"] + queued.get(acc["id"], 0) >= target:   # replies still due today come first
            continue
        if row["next_send_at"] and _iso() < row["next_send_at"]:
            continue
        # the shared pool takes part of the new conversations (pool_client decides, by its share)
        rcpt = _pool_recipient(acc) or _choose_recipient(acc, receivers)
        if not rcpt:
            continue
        if send_one(acc, rcpt, settings):
            sent = row["sent_today"] + 1
            row["sent_today"] = sent
            left = max(target - sent - queued.get(acc["id"], 0), 0)
            secs = max((end - _local_now(settings)).total_seconds(), 60)
            gap = max(120, secs / max(left, 1) * random.uniform(0.65, 1.35)) if left else None
            update_mailbox(acc["id"], sent_today=sent, last_error=None,
                           next_send_at=_iso(_now() + datetime.timedelta(seconds=gap)) if gap else None)


# ---------------------------------------------------------------------------
# Engagement (receiver side)
# ---------------------------------------------------------------------------

MAX_DEPTH = 6            # replies at depth 0..5 -> threads of up to 7 messages
# Once someone has replied, the conversation often carries on in the same thread, less likely
# with every message (2026-11-26: 60%, then x0.7 each time -> mostly 2-4 message threads).
CONTINUE_RATE = 60
CONTINUE_DECAY = 0.7


def _clean_subject(raw: str) -> str:
    """'Re: RE: Fwd:  Quick   question' (maybe folded / encoded) -> 'Quick question'."""
    s = re.sub(r"\s+", " ", _dec(raw or "")).strip()
    while True:
        new = re.sub(r"^(re|fw|fwd|aw|sv)\s*:\s*", "", s, flags=re.I)
        if new == s:
            return s
        s = new


def _plain_text(msg) -> str:
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or ""):
            try:
                return (part.get_payload(decode=True) or b"").decode(part.get_content_charset() or "utf-8", errors="replace")
            except Exception:
                continue
    return ""


def schedule_reply(m, uid, h, receiver: dict, writer: dict, row: dict, settings: dict):
    """Queues the receiver's reply to `writer` for a human-like time later."""
    typ, data = m.uid("FETCH", uid, "(BODY.PEEK[])")
    full = email.message_from_bytes(data[0][1]) if typ == "OK" and data and isinstance(data[0], tuple) else h
    original = _plain_text(full).strip()   # keeps its own quotes: replies nest the whole history, like Gmail
    if settings.get("tag"):   # threads from before 2026-11-26 still carry the old tag line: not in the quote
        original = re.sub(r"\n*[ \t>]*" + re.escape(settings["tag"]) + r"[ \t]*", "", original).strip()
    name, addr = email.utils.parseaddr(_dec(full.get("Reply-To") or full.get("From") or ""))
    addr = addr or writer.get("email")
    depth = int(row["depth"] or 0) + 1
    topic, _, seed = (row.get("thread_id") or "").partition("-")
    if topic in wc.SCENARIOS:
        body = wc.scenario_reply(topic, depth, receiver.get("name") or "", name or writer.get("name") or "", "", seed=seed)
    else:   # threads started before scenarios existed
        body = wc.reply_message(receiver.get("name") or "", name or writer.get("name") or "", "",
                                original_text=original, depth=depth).rstrip()
    try:
        when = email.utils.parsedate_to_datetime(full.get("Date"))
    except Exception:
        when = None
    quote_head = _quote_header_for(receiver, name or writer.get("name") or "", addr, when, receiver.get("name") or "",
                                   receiver.get("email") or "", _dec(h.get("Subject")))
    mid = (h.get("Message-ID") or "").strip()
    refs = (re.sub(r"\s+", " ", h.get("References") or "") + " " + mid).strip()
    send_at = _human_delay(settings)
    with _lock, _conn() as c:
        c.execute("INSERT INTO wn_pending(sender_id, recipient_id, to_email, to_name, subject, body, quote_header, quote_text, "
                  "in_reply_to, refs, thread_id, depth, send_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (receiver["id"], writer["id"], addr, name or writer.get("name") or "", "Re: " + _clean_subject(h.get("Subject")),
                   body, quote_head, original[:6000], mid, refs, row["thread_id"], depth, send_at, _iso()))


def _human_delay(settings: dict) -> str:
    """30 min - 6 h from now, moved into the next sending window when it falls outside."""
    local = _local_now(settings) + datetime.timedelta(minutes=random.randint(30, 360))
    start, end = _window(settings, local)
    if local < start:
        local = start + datetime.timedelta(minutes=random.randint(5, 90))
    elif local >= end:
        nxt, _ = _window(settings, local + datetime.timedelta(days=1))
        local = nxt + datetime.timedelta(minutes=random.randint(5, 90))
    return _iso(local.astimezone(datetime.timezone.utc).replace(tzinfo=None))


def _next_window_start(settings: dict) -> str:
    """A few minutes into tomorrow's sending window (UTC ISO)."""
    nxt, _ = _window(settings, _local_now(settings) + datetime.timedelta(days=1))
    local = nxt + datetime.timedelta(minutes=random.randint(5, 120))
    return _iso(local.astimezone(datetime.timezone.utc).replace(tzinfo=None))


def send_due_replies(settings: dict, accounts: Dict[str, dict], budget: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    """Sends the replies that are due. With `budget` ({mailbox: emails it may still send today}),
    a reply only goes out while its mailbox is under today's limit; the rest wait for tomorrow's
    window. A mailbox that can't send warmup any more (switched off, paused) ends the thread.
    Returns {mailbox: replies sent}."""
    with _conn() as c:
        due = [dict(r) for r in c.execute("SELECT * FROM wn_pending WHERE send_at <= ? ORDER BY send_at LIMIT 100", (_iso(),))]
        backoff = {r[0]: r[1] for r in c.execute("SELECT account_id, next_send_at FROM wn_mailboxes WHERE fail_streak > 0 AND next_send_at > ?",
                                                 (_iso(),))}
    sent: Dict[str, int] = {}
    for p in due:
        sid = p["sender_id"]
        acc = accounts.get(sid)
        if budget is not None and acc and sid in budget and budget[sid] <= 0:
            with _lock, _conn() as c:   # today's limit reached: the reply waits, still in its thread
                c.execute("UPDATE wn_pending SET send_at=? WHERE id=?", (_next_window_start(settings), p["id"]))
            continue
        if sid in backoff:   # its mailbox keeps failing: the reply waits for the next try
            with _lock, _conn() as c:
                c.execute("UPDATE wn_pending SET send_at=? WHERE id=?", (backoff[sid], p["id"]))
            continue
        with _lock, _conn() as c:
            c.execute("DELETE FROM wn_pending WHERE id=?", (p["id"],))
        if not acc or (budget is not None and sid not in budget):
            continue
        rmid = _new_mid(acc)
        try:
            _smtp_send(acc, p["to_name"], p["to_email"], p["subject"], p["body"], rmid, p["thread_id"],
                       p["in_reply_to"], p["refs"], p["quote_header"], p["quote_text"])
            _record(rmid, p["thread_id"], p["depth"], sid, p["recipient_id"], p["subject"], "sent")
            sent[sid] = sent.get(sid, 0) + 1
            if budget is not None:
                budget[sid] -= 1
            update_mailbox(acc["id"], fail_streak=0)
        except LoginFailed as e:
            update_mailbox(acc["id"], paused_reason=str(e), paused_fp=_fingerprint(acc), last_error=str(e))
        except Exception as e:
            nxt = _note_send_failure(acc, e, "Reply")
            backoff[sid] = nxt
            if int(p.get("tries") or 0) < 3:   # keep the reply: it goes out with the mailbox's next try
                with _lock, _conn() as c:
                    c.execute("INSERT INTO wn_pending(sender_id, recipient_id, to_email, to_name, subject, body, quote_header, "
                              "quote_text, in_reply_to, refs, thread_id, depth, send_at, created_at, tries) "
                              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (p["sender_id"], p["recipient_id"], p["to_email"], p["to_name"], p["subject"], p["body"],
                               p["quote_header"], p["quote_text"], p["in_reply_to"], p["refs"], p["thread_id"], p["depth"],
                               nxt, p["created_at"], int(p.get("tries") or 0) + 1))
    return sent


LOOKBACK_DAYS = 5   # how far back an inbox is searched (mail can sit unread a day, or in the inbox for a day or two)


def _open_delay() -> datetime.timedelta:
    """When a person gets round to reading an email after it arrives: mostly within the
    hour or two, sometimes later that day, about 1 in 12 the next day."""
    r = random.random()
    if r < 0.40:
        mins = random.uniform(3, 30)
    elif r < 0.75:
        mins = random.uniform(30, 120)
    elif r < 0.92:
        mins = random.uniform(120, 360)
    else:
        mins = random.uniform(12 * 60, 30 * 60)
    return datetime.timedelta(minutes=mins)


def _filing_plan() -> tuple:
    """(how, after): what happens to an email once read -- most go into the Warmup folder soon,
    some are archived, some stay in the inbox for a day or so first."""
    r = random.random()
    if r < 0.60:
        return "folder", datetime.timedelta(minutes=random.uniform(0, 40))
    if r < 0.85:
        return "archive", datetime.timedelta(minutes=random.uniform(0, 90))
    return "folder", datetime.timedelta(hours=random.uniform(4, 36))


def _engage_candidates(receiver_id: str) -> List[dict]:
    """Warmup mail sent to this inbox in the last few days that isn't settled yet (not filed)."""
    since = _iso(_now() - datetime.timedelta(days=LOOKBACK_DAYS))
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM wn_messages WHERE recipient_id=? AND filed=0 AND status='sent' AND kind='warmup' AND sent_at>=?",
            (receiver_id, since))]


_UID_RE = re.compile(rb"UID (\d+)")


def _inbox_headers(m, since: str) -> List[tuple]:
    """[(uid, Message-ID, from address, subject)] of the mail in the selected folder since a date."""
    typ, data = m.uid("SEARCH", None, "SINCE", since)
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    out = []
    for i in range(0, len(uids), 200):
        typ, rows = m.uid("FETCH", b",".join(uids[i:i + 200]), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])")
        if typ != "OK":
            continue
        for part in rows or []:
            if not isinstance(part, tuple):
                continue
            um = _UID_RE.search(part[0])
            if not um:
                continue
            h = _header(part[1])
            out.append((um.group(1), (h.get("Message-ID") or "").strip(), email.utils.parseaddr(_dec(h.get("From") or ""))[1].lower(),
                        _dec(h.get("Subject") or "").strip()))
    return out


def _settle(m, uid: bytes, row: dict, info: dict, settings: dict) -> None:
    """File a read email the way its plan says: the Warmup folder, or archived."""
    folder_name = settings.get("folder") or "Warmup"
    how = row.get("file_how") or "folder"
    if how == "archive" and info.get("gmail"):
        typ, _ = m.uid("STORE", uid, "-X-GM-LABELS", "(\\Inbox)")   # Gmail's Archive button
        if typ == "OK":
            _set_msg(row["message_id"], filed=2)
            return
    if how == "archive" and info.get("archive"):
        if _move(m, uid, info["archive"][0], info):
            _set_msg(row["message_id"], filed=2)
            return
    if folder_name.lower() not in info["names"]:
        m.create(_q(folder_name))
        info["names"].add(folder_name.lower())
    if _move(m, uid, folder_name, info):
        _set_msg(row["message_id"], filed=1)


def _open(m, uid: bytes, row: dict, receiver: dict, accounts: Dict[str, dict], info: dict, settings: dict,
          reply_rate: int) -> None:
    """Read it, maybe mark it important, maybe answer it, and plan when to file it."""
    m.uid("STORE", uid, "+FLAGS", "(\\Seen)")
    important = 0
    # each mailbox has its own habit: marks 20-40% of its mail important (it used to be every email)
    if random.random() < mailbox_trait(receiver, "important", 0.20, 0.40):
        if info["gmail"]:
            m.uid("STORE", uid, "+X-GM-LABELS", "(\\Important)")
        else:
            m.uid("STORE", uid, "+FLAGS", "(\\Flagged)")
        important = 1
    elif info["gmail"] and random.random() < 0.05:
        m.uid("STORE", uid, "+FLAGS", "(\\Flagged)")   # the odd star
        important = 1
    how, after = _filing_plan()
    _set_msg(row["message_id"], opened=1, important=important, file_how=how, file_after=_iso(_now() + after))
    row.update(opened=1, file_how=how, file_after=_iso(_now() + after))
    # Reply in the thread like a person would: later (30 min - 6 h, inside the sending window),
    # quoting the message, matching its topic. The first reply depends on the mailbox's reply rate
    # (varied per mailbox: 60-110% of the setting), then less likely with every message.
    depth = int(row["depth"] or 0)
    if not row["replied"] and depth < MAX_DEPTH:
        rate = (reply_rate * mailbox_trait(receiver, "reply", 0.6, 1.1) if depth == 0
                else CONTINUE_RATE * (CONTINUE_DECAY ** (depth - 1)))
        writer = accounts.get(row["sender_id"]) or _pool_peer(row["sender_id"])
        if writer and random.random() * 100 < rate:
            typ, data = m.uid("FETCH", uid, "(BODY.PEEK[HEADER])")
            if typ == "OK" and data and isinstance(data[0], tuple):
                schedule_reply(m, uid, _header(data[0][1]), receiver, writer, row, settings)
                _set_msg(row["message_id"], replied=1)
        else:
            _set_msg(row["message_id"], replied=-1)


def engage_mailbox(receiver: dict, row: dict, accounts: Dict[str, dict], settings: dict) -> int:
    """One look into this inbox, like a person checking their mail. Warmup mail is recognised by
    its Message-ID (our own record of what we sent here) -- no tag or header needed (2026-11-26).
    Spam is rescued at once; reading, marking and filing each happen at their own time."""
    cands = _engage_candidates(receiver["id"])
    if not cands:
        return 0
    by_mid = {r["message_id"]: r for r in cands}
    by_subject: Dict[tuple, List[dict]] = {}   # providers that rewrite Message-IDs: sender + subject
    for r in sorted(cands, key=lambda x: x["id"]):
        snd = accounts.get(r["sender_id"]) or _pool_peer(r["sender_id"]) or {}
        if not r.get("placement"):
            by_subject.setdefault(((snd.get("email") or "").lower(), (r.get("subject") or "").strip().lower()), []).append(r)
    since = (_now() - datetime.timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
    found = 0
    now = _iso()
    m = _imap_connect(receiver)
    try:
        info = _folders(m)
        for folder, kind in [(f, "spam") for f in info["spam"]] + [(f, "side") for f in info.get("side", [])] + [("INBOX", "inbox")]:
            typ, _ = m.select(_q(folder))
            if typ != "OK":
                continue
            for uid, mid, frm, subject in _inbox_headers(m, since):
                r = by_mid.get(mid)
                if r is None:
                    lst = by_subject.get((frm, subject.lower()))
                    if not lst:
                        continue
                    r = lst.pop(0)
                    if mid and mid not in by_mid:   # remember the provider's Message-ID
                        with _lock, _conn() as c:
                            c.execute("UPDATE wn_messages SET message_id=? WHERE id=?", (mid, r["id"]))
                        _remember_ids([mid])
                        r["message_id"] = mid
                        by_mid[mid] = r
                try:
                    if not r.get("placement"):
                        r["placement"] = "spam" if kind == "spam" else "inbox"
                        _set_msg(r["message_id"], placement=r["placement"], found_at=now)
                        found += 1
                    if kind == "spam":   # pull it out of Spam at once: the strongest "not spam" signal there is
                        if _move(m, uid, "INBOX", info):
                            _set_msg(r["message_id"], rescued=1)
                        continue   # it's read later in INBOX
                    if kind == "side":   # Zoho's Notification / Newsletter folders: delivered, move it to INBOX
                        _move(m, uid, "INBOX", info)
                        continue
                    if not r.get("opened"):
                        if not r.get("open_after"):
                            r["open_after"] = _iso(_now() + _open_delay())
                            _set_msg(r["message_id"], open_after=r["open_after"])
                        if now < r["open_after"]:
                            continue   # still unread, like a person who hasn't got to it yet
                        _open(m, uid, r, receiver, accounts, info, settings, int(row["reply_rate"]))
                    elif not r.get("file_after"):   # read before 2026-11-26 but never filed: plan it now
                        how, after = _filing_plan()
                        r.update(file_how=how, file_after=_iso(_now() + after))
                        _set_msg(r["message_id"], file_how=how, file_after=r["file_after"])
                    if r.get("file_after") and now >= r["file_after"]:
                        _settle(m, uid, r, info, settings)
                except imaplib.IMAP4.abort:
                    raise
                except Exception as e:
                    print(f"warmup: engaging one message failed for {receiver.get('email')}: {e}", flush=True)
            try:
                m.expunge()
            except Exception:
                pass
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return found


def mark_missing():
    """Sent warmup mail no receiver has seen 24 h later counts as missing --
    but only once that receiver has been read successfully since."""
    cutoff = _iso(_now() - datetime.timedelta(hours=24))
    with _lock, _conn() as c:
        c.execute("""UPDATE wn_messages SET placement='missing' WHERE status='sent' AND placement IS NULL AND sent_at < ?
                     AND EXISTS (SELECT 1 FROM wn_mailboxes b WHERE b.account_id = wn_messages.recipient_id
                                 AND b.last_engage_ok_at IS NOT NULL
                                 AND datetime(b.last_engage_ok_at) > datetime(wn_messages.sent_at, '+2 hours'))""",
                  (cutoff,))


def _engage_one(acc: dict, row: dict, accounts: Dict[str, dict], settings: dict) -> int:
    st = _state["engage"]
    try:
        n = engage_mailbox(acc, row, accounts, settings)
        update_mailbox(acc["id"], last_engage_ok_at=_iso(), engage_error=None)
        st["errors"].pop(acc.get("email"), None)
        return n
    except imaplib.IMAP4.error as e:
        msg = f"Inbox login failed: {e}"[:300]
    except Exception as e:
        msg = f"Inbox check failed: {e}"[:300]
    st["errors"][acc.get("email")] = msg
    update_mailbox(acc["id"], engage_error=msg)
    return 0


def _engageable(acc: dict, row: dict) -> bool:
    return bool(row["enabled"]) and role_of(acc) in ("send_receive", "receive_only")


def engage_pass(trigger: str = "auto") -> bool:
    """Every inbox now (the 'Check inboxes now' button)."""
    if not _engage_lock.acquire(blocking=False):
        return False
    st = _state["engage"]
    st.update(running=True, found=0, errors={}, trigger=trigger)
    try:
        settings = get_settings()
        pairs = mailbox_rows()
        accounts = {a["id"]: a for a, _ in pairs}
        for acc, row in pairs:
            if _engageable(acc, row):
                st["found"] += _engage_one(acc, row, accounts, settings)
                _next_engage[acc["id"]] = time.time() + _engage_gap()
        mark_missing()
    finally:
        st.update(running=False, last_finished=_iso() + "Z")
        _engage_lock.release()
    return True


# Each inbox is checked on its own rhythm -- every 10-45 minutes, at random -- instead of all
# of them at the same moment every 15 minutes, and not at night (2026-11-26).
_next_engage: Dict[str, float] = {}


def _engage_gap() -> float:
    return random.uniform(10, 45) * 60


def engage_due() -> int:
    """Checks the inboxes whose turn it is. Returns how many were checked."""
    if not _engage_lock.acquire(blocking=False):
        return 0
    st = _state["engage"]
    done = 0
    try:
        settings = get_settings()
        local = _local_now(settings)
        start, end = _window(settings, local)
        awake_from, awake_to = start - datetime.timedelta(minutes=30), end + datetime.timedelta(minutes=60)
        if local < awake_from:
            wake = (awake_from - local).total_seconds()
        elif local >= awake_to:
            nxt, _ = _window(settings, local + datetime.timedelta(days=1))
            wake = (nxt - datetime.timedelta(minutes=30) - local).total_seconds()
        else:
            wake = 0
        pairs = mailbox_rows()
        accounts = {a["id"]: a for a, _ in pairs}
        t = time.time()
        due = []
        for acc, row in pairs:
            if not _engageable(acc, row):
                continue
            if acc["id"] not in _next_engage:   # first sight (or a restart): spread them over the next 20 minutes
                _next_engage[acc["id"]] = t + random.uniform(0, 20 * 60)
                continue
            if t < _next_engage[acc["id"]]:
                continue
            if wake:   # night: the first look is a little after the morning starts
                _next_engage[acc["id"]] = t + wake + random.uniform(0, 45 * 60)
                continue
            due.append((acc, row))
        if due:
            st.update(running=True, trigger="auto")
            found = 0
            for acc, row in due:
                found += _engage_one(acc, row, accounts, settings)
                _next_engage[acc["id"]] = time.time() + _engage_gap()
                done += 1
            mark_missing()
            st.update(found=found, last_finished=_iso() + "Z")
    finally:
        st["running"] = False
        _engage_lock.release()
    return done


# ---------------------------------------------------------------------------
# Is this email warmup? (for the campaign reply checkers)
# ---------------------------------------------------------------------------
# Warmup mail carries no label any more, so the reply checkers ask our own records instead:
# an email whose Message-ID (or one it answers / one quoted in a bounce) is warmup or a
# health check of ours is never a lead's reply or a lead's bounce.
_known_ids: set = set()
_known = {"max_id": 0, "at": 0.0}
_known_lock = threading.Lock()
_MID_RE = re.compile(r"<[^<>\s@]+@[^<>\s]+>")


def _remember_ids(ids) -> None:
    with _known_lock:
        _known_ids.update(i for i in ids if i)


def _refresh_known() -> None:
    if time.time() - _known["at"] < 30:
        return
    try:
        with _conn() as c:
            rows = c.execute("SELECT id, message_id FROM wn_messages WHERE id > ?", (_known["max_id"],)).fetchall()
    except Exception:
        return
    with _known_lock:
        for r in rows:
            if r[1]:
                _known_ids.add(r[1])
            _known["max_id"] = max(_known["max_id"], r[0])
        _known["at"] = time.time()


def is_warmup(h=None, body: str = "") -> bool:
    """True for warmup / health-check mail between our own mailboxes (or a bounce of one).
    `h`: the email's headers (email.message.Message or a dict, any key case)."""
    def get(name):
        if h is None:
            return ""
        v = h.get(name)
        if v is None and isinstance(h, dict):
            v = h.get(name.lower())
        return str(v or "")
    if get("X-Warmup-Id"):   # mail sent before 2026-11-26 still carries the old header
        return True
    if body and "x-warmup-id" in body.lower():
        return True
    _refresh_known()
    ids = [get("Message-ID").strip()] + _MID_RE.findall(get("In-Reply-To") + " " + get("References"))
    if body:
        ids += _MID_RE.findall(body[:200000])
    with _known_lock:
        return any(i and i in _known_ids for i in ids)


# ---------------------------------------------------------------------------
# Health score and stats
# ---------------------------------------------------------------------------

BROKEN_MIN_SAMPLE, BROKEN_FOUND_RATE = 6, 0.3


def broken_receivers(days: int = 7) -> set:
    """Receivers whose inbox is read fine but where most warmup mail never shows up
    (their mail server drops it, e.g. a blocklisted self-hosted domain). They get no
    more warmup mail, and their 'missing' doesn't count against the senders."""
    since = _iso(_now() - datetime.timedelta(days=days))
    out = set()
    with _conn() as c:
        for r in c.execute("""SELECT recipient_id, SUM(placement IN ('inbox','spam')) found, SUM(placement='missing') missing
                              FROM wn_messages WHERE sent_at >= ? AND status='sent' GROUP BY recipient_id""", (since,)):
            seen = (r["found"] or 0) + (r["missing"] or 0)
            if seen >= BROKEN_MIN_SAMPLE and (r["found"] or 0) / seen < BROKEN_FOUND_RATE:
                out.add(r["recipient_id"])
    return out


def stats(days: int = 7) -> Dict[str, dict]:
    since = _iso(_now() - datetime.timedelta(days=days))
    out = {}
    broken = broken_receivers(days)
    skip = ",".join("?" for _ in broken)
    with _conn() as c:
        for r in c.execute(f"""SELECT sender_id, COUNT(*) n, SUM(placement='inbox') inbox, SUM(placement='spam') spam,
                                     SUM(placement='missing') missing, SUM(rescued) rescued, SUM(status='failed') failed
                              FROM wn_messages WHERE sent_at >= ? {"AND recipient_id NOT IN (" + skip + ")" if broken else ""}
                              GROUP BY sender_id""", (since, *broken)):
            out.setdefault(r["sender_id"], {}).update(sent=r["n"], inbox=r["inbox"] or 0, spam=r["spam"] or 0,
                                                      missing=r["missing"] or 0, rescued=r["rescued"] or 0, failed=r["failed"] or 0)
        for r in c.execute("""SELECT recipient_id, COUNT(*) n, SUM(depth>0) replies_in FROM wn_messages
                              WHERE sent_at >= ? AND status='sent' GROUP BY recipient_id""", (since,)):
            out.setdefault(r["recipient_id"], {}).update(received=r["n"])
        for r in c.execute("""SELECT recipient_id, COUNT(*) n FROM wn_messages WHERE sent_at >= ? AND status='sent' AND depth>0
                              GROUP BY recipient_id""", (since,)):
            out.setdefault(r["recipient_id"], {}).update(replies_received=r["n"])
    for s in out.values():
        seen = s.get("inbox", 0) + s.get("spam", 0) + s.get("missing", 0)
        s["health"] = round(100 * s.get("inbox", 0) / seen) if seen >= 3 else None
    return out


def history(account_id: str, days: int = 14) -> dict:
    since = _iso(_now() - datetime.timedelta(days=days))
    with _conn() as c:
        daily = [dict(r) for r in c.execute(
            """SELECT substr(sent_at,1,10) day, SUM(sender_id=?) sent, SUM(recipient_id=?) received,
                      SUM(sender_id=? AND placement='inbox') inbox, SUM(sender_id=? AND placement='spam') spam,
                      SUM(sender_id=? AND placement='missing') missing, SUM(recipient_id=? AND depth>0) replies
               FROM wn_messages WHERE sent_at >= ? AND (sender_id=? OR recipient_id=?) GROUP BY day ORDER BY day""",
            (account_id,) * 6 + (since, account_id, account_id))]
        recent = [dict(r) for r in c.execute(
            "SELECT * FROM wn_messages WHERE sender_id=? OR recipient_id=? ORDER BY sent_at DESC LIMIT 25", (account_id, account_id))]
    return {"daily": daily, "recent": recent}


def totals(today: str) -> dict:
    with _conn() as c:
        r = c.execute("""SELECT SUM(sent_at >= ?) sent_today, SUM(placement='inbox') inbox, SUM(placement='spam') spam,
                                SUM(placement='missing') missing, SUM(rescued) rescued, SUM(depth>0) replies
                         FROM wn_messages WHERE sent_at >= ? AND status='sent'""",
                      (today, _iso(_now() - datetime.timedelta(days=7)))).fetchone()
    d = {k: (r[k] or 0) for k in r.keys()}
    seen = d["inbox"] + d["spam"] + d["missing"]
    d["inbox_rate"] = round(100 * d["inbox"] / seen) if seen else None
    return d


# ---------------------------------------------------------------------------
# Health check: "is this mailbox in spam?"
# ---------------------------------------------------------------------------

DKIM_SELECTORS = {"google": ["google"], "zoho": ["zmail", "zoho"], "microsoft": ["selector1", "selector2"],
                  "brevo": ["brevo1", "brevo2", "mail"], "sendgrid": ["s1", "s2"], "mailgun": ["k1", "mx", "smtp", "pic"],
                  "smtp2go": ["s1", "s2"], "ses": [],
                  "other": ["default", "selector1", "google", "mail", "k1", "s1", "dkim", "brevo1", "zmail", "hostingermail1", "hostingermail2"]}
BLOCKLISTS = [("Spamhaus DBL", "dbl.spamhaus.org"), ("SURBL", "multi.surbl.org"), ("URIBL", "multi.uribl.com")]


_PUBLIC_DNS = None


def _resolve(name: str, rtype: str):
    """System resolver first; on a timeout / server failure retry through public DNS
    (some routers and hosts time out on long CNAME chains such as Brevo's DKIM)."""
    global _PUBLIC_DNS
    import dns.resolver
    try:
        return dns.resolver.resolve(name, rtype, lifetime=6)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        raise
    except Exception:
        if _PUBLIC_DNS is None:
            _PUBLIC_DNS = dns.resolver.Resolver(configure=False)
            _PUBLIC_DNS.nameservers = ["1.1.1.1", "8.8.8.8"]
        return _PUBLIC_DNS.resolve(name, rtype, lifetime=8)


def _txt(name: str) -> List[str]:
    try:
        return [b"".join(r.strings).decode(errors="replace") for r in _resolve(name, "TXT")]
    except Exception:
        return []


def _a(name: str) -> Optional[List[str]]:
    """A records, [] when the name doesn't exist, None when the lookup itself failed."""
    try:
        import dns.resolver
        return [r.address for r in _resolve(name, "A")]
    except Exception as e:
        return [] if e.__class__.__name__ in ("NXDOMAIN", "NoAnswer") else None


def dns_report(domain: str, provider: str) -> dict:
    spf = [t for t in _txt(domain) if t.lower().startswith("v=spf1")]
    dmarc = [t for t in _txt("_dmarc." + domain) if t.lower().startswith("v=dmarc1")]
    dkim = None
    for sel in DKIM_SELECTORS.get(provider, []) + ([] if provider == "other" else DKIM_SELECTORS["other"][:3]):
        recs = [t for t in _txt(f"{sel}._domainkey.{domain}") if "p=" in t]
        if recs:
            dkim = sel
            break
    lists = []
    for label, zone in BLOCKLISTS:
        res = _a(f"{domain}.{zone}")
        if res is None:
            lists.append({"list": label, "status": "unknown"})
        elif not res:
            lists.append({"list": label, "status": "clean"})
        elif any(a.startswith("127.255.255.") or a == "127.0.0.1" and zone == "multi.uribl.com" for a in res):
            lists.append({"list": label, "status": "unknown", "detail": "the list refused this lookup"})
        else:
            lists.append({"list": label, "status": "listed", "detail": ", ".join(res)})
    dm_policy = ""
    if dmarc:
        m = re.search(r"\bp=(\w+)", dmarc[0], re.I)
        dm_policy = m.group(1).lower() if m else ""
    return {"domain": domain, "spf": spf[0] if spf else "", "dmarc": dmarc[0] if dmarc else "", "dmarc_policy": dm_policy,
            "dkim_selector": dkim, "blocklists": lists}


def _readable(acc: dict, cache: Dict[str, bool]) -> bool:
    """Only use test inboxes the agent can actually log in to (checked once per run)."""
    if acc["id"] not in cache:
        try:
            m = _imap_connect(acc)
            m.logout()
            cache[acc["id"]] = True
        except Exception:
            cache[acc["id"]] = False
    return cache[acc["id"]]


def _pick_receivers(sender: dict, receivers: List[dict], n: int = 4, cache: Optional[Dict[str, bool]] = None) -> List[dict]:
    cache = {} if cache is None else cache
    pool = [r for r in receivers if r["id"] != sender["id"] and (r.get("email") or "").lower() != (sender.get("email") or "").lower()]
    random.shuffle(pool)
    chosen, provs, doms = [], set(), set()
    for key in ("provider", "domain", None):
        for r in pool:
            if len(chosen) >= n or r in chosen:
                continue
            if cache.get(r["id"]) is False:
                continue
            if key == "provider" and r.get("provider") in provs:
                continue
            if key == "domain" and _domain(r.get("email")) in doms:
                continue
            if not _readable(r, cache):
                continue
            chosen.append(r)
            provs.add(r.get("provider"))
            doms.add(_domain(r.get("email")))
    return chosen


def mark_not_spam(m, info: dict, folder: str, uid, where: str, token: str) -> bool:
    """In an inbox we can log in to: a test email in Spam goes back to the inbox -- for Gmail,
    Yahoo and Zoho that IS "Report not spam" -- then it is marked read and important.
    Returns True when it was rescued from Spam."""
    rescued = False
    if where == "spam":
        m.select(_q(folder))
        rescued = _move(m, uid, "INBOX", info)
    m.select("INBOX")
    typ, data = m.uid("SEARCH", None, "BODY", _q(token))
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    for u in uids[-1:]:
        m.uid("STORE", u, "+FLAGS", "(\\Seen)")
        if info.get("gmail"):
            m.uid("STORE", u, "+X-GM-LABELS", "(\\Important)")
        else:
            m.uid("STORE", u, "+FLAGS", "(\\Flagged)")
    return rescued


def _find_check(m, info: dict, token: str) -> Optional[tuple]:
    """('inbox'|'spam', folder, uid) of the health-check email carrying token."""
    for folder, where in [("INBOX", "inbox")] + [(f, "inbox") for f in info.get("side", [])] + [(f, "spam") for f in info["spam"]]:
        typ, _ = m.select(_q(folder))
        if typ != "OK":
            continue
        typ, data = m.uid("SEARCH", None, "BODY", _q(token))
        uids = (data[0] or b"").split() if typ == "OK" and data else []
        if uids:
            return where, folder, uids[-1]
    return None


PROVIDER_NAMES = {"google": "Gmail / Google", "zoho": "Zoho", "microsoft": "Microsoft 365", "other": "Other"}

SEED_IMAP = {"gmail.com": ("imap.gmail.com", "Gmail (personal)"), "googlemail.com": ("imap.gmail.com", "Gmail (personal)"),
             "yahoo.com": ("imap.mail.yahoo.com", "Yahoo"), "ymail.com": ("imap.mail.yahoo.com", "Yahoo"),
             "aol.com": ("imap.aol.com", "AOL"), "icloud.com": ("imap.mail.me.com", "iCloud"), "me.com": ("imap.mail.me.com", "iCloud"),
             "zoho.com": ("imap.zoho.com", "Zoho (personal)"), "gmx.com": ("imap.gmx.com", "GMX"),
             "outlook.com": ("outlook.office365.com", "Outlook.com"), "hotmail.com": ("outlook.office365.com", "Outlook.com")}


def seed_receivers(settings: Optional[dict] = None) -> List[dict]:
    """The outside test inboxes as receivers the check can send to and read."""
    out = []
    for sd in (settings or get_settings()).get("seeds") or []:
        email_ = (sd.get("email") or "").strip().lower()
        if "@" not in email_ or not sd.get("password"):
            continue
        host, label = SEED_IMAP.get(_domain(email_), (sd.get("imap_server") or "", _domain(email_)))
        out.append({"id": "seed:" + email_, "email": email_, "name": "", "provider": "outside", "external": True, "label": label,
                    "smtp_user": email_, "smtp_password": sd["password"], "imap_server": sd.get("imap_server") or host, "imap_port": 993})
    return [r for r in out if r["imap_server"]]


def health_check(account_ids: List[str], trigger: str = "manual") -> bool:
    """Sends one test email per mailbox to a few receivers, waits, sees where it
    landed, adds DNS / blocklist checks. Several mailboxes are checked in one
    batch so 'check all' takes minutes, not hours."""
    if not _check_lock.acquire(blocking=False):
        return False
    st = _state["check"]
    st.update(running=True, done=0, total=len(account_ids), phase="sending test emails", finished_at=None)
    try:
        settings = get_settings()
        pairs = mailbox_rows()
        by_id = {a["id"]: (a, r) for a, r in pairs}
        broken = broken_receivers()
        receivers = [a for a, r in pairs if role_of(a) in ("send_receive", "receive_only") and not r["engage_error"]
                     and a["id"] not in broken]
        seeds = seed_receivers(settings)
        by_id.update({sd["id"]: (sd, {}) for sd in seeds})
        stats7 = stats(7)
        login_ok = {}   # receiver id -> can we read its inbox (shared by every mailbox in this run)
        checks = []
        # 1. send
        for aid in account_ids:
            if aid not in by_id:
                continue
            acc, row = by_id[aid]
            cid = uuid.uuid4().hex[:12]
            res = {"id": cid, "account_id": aid, "email": acc.get("email"), "started_at": _iso() + "Z", "placements": [],
                   "reasons": [], "warmup_health": (stats7.get(aid) or {}).get("health")}
            if role_of(acc) == "excluded":
                res["send"] = {"ok": None, "message": "Relay mailbox: its own provider handles reputation (see Tracking)."}
                res["targets"] = []
            elif role_of(acc) == "receive_only":
                res["send"] = {"ok": None, "message": "Receive-only mailbox: it never sends."}
                res["targets"] = []
            else:
                targets = _pick_receivers(acc, receivers, cache=login_ok) + seeds
                token = "ref" + uuid.uuid4().hex[:10]
                res["token"], res["targets"], res["sent"] = token, [], []
                for rcpt in targets:
                    content = wc.new_message(acc.get("name") or "", rcpt.get("name") or "", token)
                    mid = _new_mid(acc)
                    try:
                        _smtp_send(acc, rcpt.get("name"), rcpt.get("email"), content["subject"], content["body"], mid, "check-" + cid)
                        _record(mid, "check-" + cid, 0, aid, rcpt["id"], content["subject"], "sent", kind="check")
                        res["targets"].append({"id": rcpt["id"], "email": rcpt.get("email"), "provider": rcpt.get("provider"), "mid": mid,
                                               "external": bool(rcpt.get("external")), "seed_label": rcpt.get("label")})
                    except LoginFailed as e:
                        res["send"] = {"ok": False, "message": f"{e}: the mailbox password is wrong or app passwords are required."}
                        break
                    except Exception as e:
                        res["send"] = {"ok": False, "message": f"Sending failed: {e}"[:300]}
                        break
                if "send" not in res:
                    res["send"] = ({"ok": True, "message": f"Test email sent to {len(res['targets'])} mailboxes."}
                                   if res["targets"] else {"ok": None, "message": "No receiving mailboxes available to test with."})
            res["dns"] = dns_report(_domain(acc.get("email")), acc.get("provider") or "other")
            checks.append(res)
        # 2. wait, then look for each test email in each receiver (one login per receiver per poll)
        pending = [(c, t) for c in checks for t in c["targets"]]
        if pending:
            st["phase"] = "waiting for delivery"
            time.sleep(CHECK_WAIT)
        for poll in range(CHECK_POLLS):
            if not pending:
                break
            st["phase"] = f"looking for the test emails ({poll + 1}/{CHECK_POLLS})"
            by_rcpt = {}
            for c, t in pending:
                by_rcpt.setdefault(t["id"], []).append((c, t))
            still = []
            for rid, items in by_rcpt.items():
                rcpt = by_id.get(rid, (None, None))[0]
                try:
                    m = _imap_connect(rcpt)
                    info = _folders(m)
                    for c, t in items:
                        hit = _find_check(m, info, c["token"])
                        if not hit:
                            still.append((c, t))
                            continue
                        where, folder, uid = hit
                        t["placement"] = where
                        _set_msg(t["mid"], placement=where, found_at=_iso())
                        if t.get("external"):
                            # an outside test inbox: "Not spam" (out of Spam into the inbox), read and
                            # important -- but never filed into the Warmup folder (2026-11-25)
                            mark_not_spam(m, info, folder, uid, where, c["token"])
                            continue
                        # clean up like warmup mail: out of spam, read, filed
                        m.select(_q(folder))
                        if where == "spam":
                            _move(m, uid, "INBOX", info)
                            _set_msg(t["mid"], rescued=1)
                            m.select("INBOX")
                            hit = _find_check(m, info, c["token"])
                            uid = hit[2] if hit else None
                        if uid:
                            m.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                            fname = settings.get("folder") or "Warmup"
                            if fname.lower() not in info["names"]:
                                m.create(_q(fname))
                                info["names"].add(fname.lower())
                            _move(m, uid, fname, info)
                    m.logout()
                except Exception as e:
                    for c, t in items:
                        t["placement"] = "unreadable"
                        t["detail"] = f"couldn't read this inbox: {e}"[:200]
            pending = still
            if pending and poll < CHECK_POLLS - 1:
                time.sleep(45)
        for c, t in pending:
            t["placement"] = "not_found"
        # 3. verdicts
        for c in checks:
            _verdict(c, by_id.get(c["account_id"], ({}, {}))[1])
            with _lock, _conn() as conn:
                conn.execute("INSERT INTO wn_health_checks(id, account_id, started_at, finished_at, status, result) VALUES(?,?,?,?,?,?)",
                             (c["id"], c["account_id"], c["started_at"], _iso() + "Z", c["status"], json.dumps(c)))
            st["done"] += 1
    finally:
        st.update(running=False, phase="", finished_at=_iso() + "Z")
        _check_lock.release()
    return True


def _verdict(c: dict, row: dict):
    """Outside test inboxes decide when there are any (2026-11-24): they are what a
    prospect's inbox does. Our own mailboxes trust each other, so they alone can
    only say the mail is sent and signed - the reasons say so."""
    reasons = c["reasons"]
    all_targets = c.get("targets") or []
    outside = [t for t in all_targets if t.get("external")]
    for t in outside:
        t["label"] = f"Outside: {t.get('seed_label') or _domain(t.get('email'))}"
    out_placed = [t for t in outside if t.get("placement") in ("inbox", "spam")]
    targets = out_placed and outside or [t for t in all_targets if not t.get("external")]
    placed = [t for t in targets if t.get("placement") in ("inbox", "spam")]
    spam = [t for t in placed if t["placement"] == "spam"]
    for t in targets:
        if not t.get("external"):
            t["label"] = f"{PROVIDER_NAMES.get(t.get('provider'), t.get('provider'))} ({_domain(t.get('email'))})"
    status = "healthy"
    if c["send"].get("ok") is False:
        status = "not_working"
        reasons.append(c["send"]["message"])
    elif placed and len(spam) * 2 >= len(placed):
        status = "in_spam"
        reasons.append(f"Landed in Spam at {len(spam)} of {len(placed)} test inboxes: " + ", ".join(t["label"] for t in spam))
    elif spam:
        status = "warning"
        reasons.append("Landed in Spam at " + ", ".join(t["label"] for t in spam))
    if c["send"].get("ok") and targets and not placed:
        status = "warning" if status == "healthy" else status
        if all(t.get("placement") == "unreadable" for t in targets):
            # the receivers' fault, not this mailbox's: say so instead of "didn't arrive"
            reasons.append("Placement not measured: none of the test inboxes could be read this time. Run the check again.")
        else:
            reasons.append("The test emails didn't arrive within a few minutes (bounced, delayed or blocked).")
    if c["send"].get("ok") is None and not targets and "relay" not in (c["send"].get("message") or "").lower() \
            and "receive-only" not in (c["send"].get("message") or "").lower():
        # nothing was sent, so inbox placement is unknown: never report that as Healthy
        status = "warning" if status == "healthy" else status
        reasons.append(c["send"].get("message") or "Placement not measured.")
    d = c["dns"]
    missing = [x for x, ok in (("SPF", d["spf"]), ("DKIM", d["dkim_selector"]), ("DMARC", d["dmarc"])) if not ok]
    if missing:
        status = "warning" if status == "healthy" else status
        reasons.append(f"Missing {', '.join(missing)} for {d['domain']}: mail is more likely to go to spam.")
    listed = [b["list"] for b in d["blocklists"] if b["status"] == "listed"]
    if listed:
        status = "in_spam" if status in ("healthy", "warning") else status
        reasons.append(f"{d['domain']} is on a blocklist: {', '.join(listed)}.")
    wh = c.get("warmup_health")
    if wh is not None and wh < 75:
        status = "warning" if status == "healthy" else status
        reasons.append(f"Warmup health is low ({wh}% inbox over 7 days).")
    if row and row.get("engage_error"):
        reasons.append("Its inbox can't be read for warmup: " + row["engage_error"])
    if status == "healthy" and not reasons:
        reasons.append("Inbox at every outside test inbox, domain authentication in place, not blocklisted." if out_placed else
                       "Inbox at every test mailbox, domain authentication in place, not blocklisted.")
    if not out_placed:
        reasons.append("Only tested with our own mailboxes, which trust each other: add outside test inboxes "
                       "(Warmup settings) to see where a prospect's copy lands." if not outside else
                       "The outside test inboxes could not be read this time - placement there is unknown.")
    c["outside"] = {"tested": len(outside), "placed": len(out_placed), "spam": sum(t["placement"] == "spam" for t in out_placed)}
    c["status"] = status


def latest_checks() -> Dict[str, dict]:
    with _conn() as c:
        rows = c.execute("""SELECT h.* FROM wn_health_checks h JOIN (SELECT account_id, MAX(started_at) s FROM wn_health_checks
                            GROUP BY account_id) l ON l.account_id = h.account_id AND l.s = h.started_at""").fetchall()
    return {r["account_id"]: {**json.loads(r["result"]), "status": r["status"]} for r in rows}


def check_history(account_id: str, limit: int = 10) -> List[dict]:
    with _conn() as c:
        rows = c.execute("SELECT * FROM wn_health_checks WHERE account_id=? ORDER BY started_at DESC LIMIT ?",
                         (account_id, limit)).fetchall()
    return [{**json.loads(r["result"]), "status": r["status"]} for r in rows]


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

def _sender_loop():
    while _running:
        try:
            sender_tick()
        except Exception as e:
            _state["sender"] = f"error: {e}"[:200]
            print(f"warmup sender error: {e}", flush=True)
        time.sleep(60)


def _engage_loop():
    time.sleep(90)
    while _running:
        if get_settings().get("master_enabled"):
            try:
                engage_due()
            except Exception as e:
                print(f"warmup engage error: {e}", flush=True)
        time.sleep(60)


def start():
    global _running
    if _running:
        return
    init_db()
    _running = True
    threading.Thread(target=_sender_loop, daemon=True).start()
    threading.Thread(target=_engage_loop, daemon=True).start()


def state() -> dict:
    return json.loads(json.dumps(_state))
