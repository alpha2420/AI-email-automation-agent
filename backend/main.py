import os
import sys
import re
import random
import json
# Inject backend directory into search path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import time
import collections
import datetime
import threading
import smtplib
import sqlite3
import uuid
import bcrypt
from email.mime.text import MIMEText
from html import escape as html_escape
from email.mime.multipart import MIMEMultipart
from email.mime.image import MIMEImage
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Depends, Header
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, HTMLResponse, RedirectResponse
import urllib.parse
import requests
from pydantic import BaseModel
import pandas as pd
import io
import csv
from typing import List, Dict, Any, Optional
import socket

# Set default socket timeout to 10 seconds to prevent IMAP/SMTP hanging
socket.setdefaulttimeout(10)

# Basic syntax check for uploaded lead emails (e.g. "asit65678&^@domain.com") --
# deliberately not RFC 5322-strict, just enough to reject obvious garbage before it
# ever gets queued for a real send attempt. Junk-detection elsewhere in this file is
# purely reactive (SMTP rejection / bounce notice), so nothing else catches this upstream.
EMAIL_FORMAT_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# All "today"/"sent today" bookkeeping (per-account daily caps, warmup day
# tracking, the global daily limit, account-exhaustion marking) must agree on
# what day it is with the send-window/weekend gate in campaign_worker_loop --
# which already pins itself to IST because the production VPS runs on a
# different timezone (typically UTC). Every other "today" calculation in this
# file used to call the naive datetime.date.today() (server-local date)
# instead, which agrees with IST's calendar day only by the coincidence of
# where the server's local midnight happens to fall relative to the 6:30 PM -
# 12:30 AM IST send window -- on a server whose midnight falls inside that
# window, a daily cap could silently reset mid-window and let an account send
# well past its intended per-day limit in a single evening. One shared,
# explicitly-IST helper for every "what day is it" check removes that
# dependency on server timezone entirely.
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# Per-campaign send schedules (see _campaign_window_open) need real IANA
# timezone/DST handling -- unlike IST, US timezones actually shift with
# daylight saving, so a fixed UTC offset would be wrong for roughly half the
# year. zoneinfo is stdlib since Python 3.9; the tzdata pip package (in
# requirements.txt) is the fallback data source on a minimal Linux image
# that lacks /usr/share/zoneinfo.
import zoneinfo
_DAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

def today_ist_str() -> str:
    return datetime.datetime.now(IST).date().isoformat()

# Timestamps written into lead history / last_sent_time (and later compared
# against, e.g. for follow-up delay math) need the same IST-correctness as
# today_ist_str() above, but must stay timezone-*naive* -- every timestamp
# already stored before this fix is naive, and subtracting a naive datetime
# from a timezone-aware one raises TypeError, which would crash follow-up
# delay checks on every lead sent before this change. Returning
# now(IST) with tzinfo stripped keeps the naive type (safe arithmetic against
# old data) while making the actual wall-clock *value* correct IST time
# regardless of the server's own OS timezone.
def now_ist_naive() -> datetime.datetime:
    return datetime.datetime.now(IST).replace(tzinfo=None)

# The send window is 6:30 PM - 12:30 AM IST -- it crosses midnight, so a plain
# calendar date is the wrong unit for "which day's cap does this send count
# against." A send at 00:15 AM is still part of the evening that started at
# 18:30 the day before; only the 18:30 boundary should roll the day over, not
# calendar midnight. Without this, the last ~30 minutes of every night's
# sending get counted against the *next* day's cap instead of the one it was
# actually sent under -- letting that day's real cap be exceeded by whatever
# went out in that sliver, and starting the next evening's budget already
# partly spent before its window even opens.
def business_day_str(dt: datetime.datetime) -> str:
    minutes = dt.hour * 60 + dt.minute
    if minutes >= 18 * 60 + 30:
        return dt.date().isoformat()
    return (dt.date() - datetime.timedelta(days=1)).isoformat()

def today_business_day_str() -> str:
    return business_day_str(now_ist_naive())

# Explicit, temporary exception to the weekend/send-window restriction --
# see PRIORITY_FINISH_CAMPAIGN_IDS usage in campaign_worker_loop. Added
# 2026-09-01 for lead10_1500, lead10_825, and smtp_day4 specifically, per
# direct request to push these to completion regardless of the schedule.
# Not a general bypass -- every other campaign stays fully restricted.
# Clear this set (empty it) once these three finish.
PRIORITY_FINISH_CAMPAIGN_IDS = {
    # lead10_1500 and lead10_825 removed 2026-09-01 -- now respecting the
    # normal 6:30-11:30 PM window on purpose, so their follow-up 1 lands
    # inside it tomorrow instead of firing the moment it's time-eligible.
    "395e5cc2-74be-4956-8151-171eb6cd1f36",  # smtp_day4 -- still finishing
}

from enum import Enum
from lead_manager import LeadManager, JUNK_STATUSES, HUMAN_REPLY_STATUSES, REPLY_COUNT_STATUSES, counts_as_replied
from agent_logic import normalize_drafts, generate_remarks_draft, classify_reply_intent, clean_reply_text, reply_translation, INTENT_STAGE, analyze_and_draft, classify_reply, generate_custom_followup, qualify_and_draft_reply, generate_generic_draft, generate_deep_research_draft, DEFAULT_SOLUTION_PROFILE, stage_label, generate_intent_draft, DEFAULT_INTENT_PLAYBOOK, standard_templates, standard_template_by_id
import inbox_viewer
import email_verifier
import deliverability
import warmup_pool
import colleague_match
import mail_auth   # "Sign in with Google / Microsoft" mailboxes: installs the token login for SMTP / IMAP

class ConversationStage(Enum):
    COLD_OUTREACH = "COLD_OUTREACH"
    MQL = "MQL"
    SQL_SAMPLE_APPROVAL = "SQL_SAMPLE_APPROVAL"
    OBJECTION_HANDLING = "OBJECTION_HANDLING"
    DEAL_CLOSURE = "DEAL_CLOSURE"

app = FastAPI(title="Go4Database AI Sales Outreach Agent")
# Compress JSON / HTML / JS over the wire: /api/leads alone is several MB of JSON that the
# UI re-polls every few seconds; gzip cuts that roughly 10x.
from fastapi.middleware.gzip import GZipMiddleware
from fastapi import Request, Response
import hashlib
app.add_middleware(GZipMiddleware, minimum_size=2048)
lead_manager = LeadManager()

# Global session management tracking (token -> user dict)
active_sessions = {}

def get_current_user(x_session_token: Optional[str] = Header(None), token: Optional[str] = None):
    tok = x_session_token or token
    if not tok or tok not in active_sessions:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return active_sessions[tok]

def verify_admin(user: dict = Depends(get_current_user)):
    if user.get("role") != "Admin":
        raise HTTPException(status_code=403, detail="Forbidden: Admin access required")
    return user

# Global worker variables
worker_thread = None
imap_worker_thread = None
worker_running = False

# Separate worker state for the standalone email-verification feature -- kept
# entirely independent from the real-campaign worker_running flag above so
# stopping/starting one can never affect the other.
verification_worker_thread = None
verification_bounce_thread = None
verification_worker_running = False

# Same isolation, for the standalone warmup pool feature.
warmup_pool_worker_thread = None
warmup_pool_bounce_thread = None
warmup_pool_worker_running = False

# Throttles new Gemini analysis kickoffs globally across ALL campaigns combined,
# not just per-campaign. Each campaign already limits itself to one new analysis
# per poll pass, but that's per-campaign -- with N campaigns running at once, up
# to N new calls can still fire in the same ~2s window, and that scales with
# however many campaigns happen to be running. This caps the combined rate
# regardless of campaign count.
_last_analysis_kickoff_time = 0.0
_analysis_kickoff_lock = threading.Lock()
ANALYSIS_KICKOFF_MIN_INTERVAL_SECONDS = 2.0

def try_reserve_analysis_kickoff_slot() -> bool:
    global _last_analysis_kickoff_time
    with _analysis_kickoff_lock:
        now = time.time()
        if now - _last_analysis_kickoff_time >= ANALYSIS_KICKOFF_MIN_INTERVAL_SECONDS:
            _last_analysis_kickoff_time = now
            return True
        return False

# Ensure static directory exists
os.makedirs("static", exist_ok=True)

# Accounts that hit Gmail's *real* daily sending limit (as opposed to our own
# internal per-account cap) today. A failed send never gets recorded in a
# lead's history, so without this the account-rotation logic has no way to
# know it's dead for the rest of the day and keeps re-selecting it for every
# new lead's initial pitch, wasting attempts on guaranteed failures.
_account_exhausted_today = {}  # email (lowercased) -> date string (YYYY-MM-DD)
_account_exhausted_lock = threading.Lock()

_BLOCKED_SENDER_MARKERS = ("daily user sending limit exceeded", "5.4.5", "outbound sending is disabled",
                           "sending is disabled", "account has been disabled", "account is disabled", "account suspended",
                           "account has been suspended", "user is suspended")


def is_gmail_daily_limit_error(e: Exception) -> bool:
    """The provider refuses this MAILBOX (daily limit hit, outbound sending disabled,
    suspended) -- not the recipient. The mailbox is skipped for the rest of the day."""
    msg = str(e).lower()
    return any(m in msg for m in _BLOCKED_SENDER_MARKERS)

# A mailbox that keeps failing for a reason other than the recipient (login refused,
# connection closed) is benched for the rest of the day too. Before this, a follow-up
# whose sender had stopped working was retried on the same lead every few seconds
# (2026-11-06: 4,971 tries for one lead), and every follow-up behind it waited.
# A login refusal benches it at once; anything else after 3 failures in a day.
_mailbox_failures = {}  # (email, business day) -> failures
MAILBOX_FAILURES_BEFORE_BENCH = 3

def note_mailbox_send_failure(email: str, e: Exception):
    import smtplib
    if not email:
        return
    if is_gmail_daily_limit_error(e) or isinstance(e, smtplib.SMTPAuthenticationError):
        mark_account_exhausted_today(email)
        return
    key = (email.lower().strip(), today_business_day_str())
    with _account_exhausted_lock:
        _mailbox_failures[key] = _mailbox_failures.get(key, 0) + 1
        failures = _mailbox_failures[key]
    if failures >= MAILBOX_FAILURES_BEFORE_BENCH:
        mark_account_exhausted_today(email)

def mark_account_exhausted_today(email: str):
    if not email:
        return
    with _account_exhausted_lock:
        _account_exhausted_today[email.lower().strip()] = today_business_day_str()

def is_account_exhausted_today(email: str) -> bool:
    with _account_exhausted_lock:
        return _account_exhausted_today.get(email.lower().strip()) == today_business_day_str()

# Helper: SMTP Sender
def send_email_via_smtp(settings: dict, to_email: str, subject: str, body: str, message_id: Optional[str] = None,
                        cc: Optional[List[str]] = None, in_reply_to: Optional[str] = None, references: Optional[str] = None,
                        quote: Optional[tuple] = None, include_logo: bool = True,
                        extra_headers: Optional[dict] = None, plain_only: bool = False) -> bool:
    """
    Attempts to send a real email using configured SMTP settings.
    If credentials are empty, returns False (which triggers Mock simulation).
    """
    if not settings.get("smtp_user") or not settings.get("smtp_password"):
        return False # Fallback to mock

    import re

    try:
        # multipart/alternative: a plain-text version (real blank lines between paragraphs) plus
        # the HTML one. HTML-only mail lost its paragraph spacing in clients / previews that
        # drop <p> margins (and scores worse with spam filters).
        msg = MIMEMultipart('alternative')
        msg['From'] = f"{settings.get('sender_name')} <{settings.get('sender_email') or settings.get('smtp_user')}>"
        msg['To'] = to_email
        msg['Subject'] = subject
        if message_id:
            msg['Message-ID'] = message_id
        if settings.get('reply_to'):
            msg['Reply-To'] = settings['reply_to']
        # A reply in the lead's own thread (the MQL auto-reply): CC and threading headers.
        cc = [c for c in (cc or []) if c and c.lower() != to_email.lower()]
        if cc:
            msg['Cc'] = ", ".join(cc)
        if in_reply_to:
            msg['In-Reply-To'] = in_reply_to
            msg['References'] = f"{references} {in_reply_to}".strip() if references and in_reply_to not in references else (references or in_reply_to)

        # Render as real paragraphs (proper <p> spacing) instead of flattening every
        # newline into a single <br> block, which reads as one dense wall of text.
        # The signature block (marked by apply_sender_signature) always gets its own
        # distinct top margin, so the gap before "Best, ..." is guaranteed and
        # consistent regardless of how the AI wrote its own closing line.
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', body) if p.strip()]
        paragraphs_html = ""
        plain_parts = []
        # Each paragraph is its own <div> followed by an empty-line <div><br></div> (how Gmail
        # itself writes mail), so the gap survives in every client, margins or not.
        for p in paragraphs:
            if p.startswith(SIGNATURE_BLOCK_MARKER):
                sig_text = p[len(SIGNATURE_BLOCK_MARKER):]
                plain_parts.append(sig_text)
                paragraphs_html += f'<div style="margin: 8px 0 0 0;">{html_escape(sig_text).replace(chr(10), "<br>")}</div>'
            else:
                plain_parts.append(p)
                paragraphs_html += f'<div>{html_escape(p).replace(chr(10), "<br>")}</div><div><br></div>'
        plain_body = "\n\n".join(plain_parts)
        # The message this one answers, quoted under it the way mail apps do ("On ..., X wrote:"),
        # so people CC'd on a reply see what they are being copied in on.
        # quote is one (header, text) pair or a list of them, newest first (the whole thread so far).
        quote_html = ""
        for q_head, q_text in ([quote] if isinstance(quote, tuple) else (quote or [])):
            q_text = (q_text or "").strip()
            if not q_text:
                continue
            plain_body += "\n\n" + q_head + "\n" + "\n".join("> " + line for line in q_text.splitlines())
            quote_html += (f'<div style="margin-top: 18px; color: #555555;">{html_escape(q_head)}</div>'
                           f'<blockquote style="margin: 6px 0 0 0.8ex; border-left: 1px solid #cccccc; padding-left: 1ex; color: #555555;">'
                           f'{html_escape(q_text).replace(chr(10), "<br>")}</blockquote>')
        # Logo has a genuinely transparent background (see static/logo.png), so it
        # blends into the email instead of looking like an attached photo the way the
        # old opaque-background JPEG version did.
        logo_path = os.path.join(os.path.dirname(__file__), "..", "static", "logo.png")
        logo_html = ""
        if include_logo and os.path.exists(logo_path):
            logo_html = '<img src="cid:logo_img" alt="Go4Database" style="height: 26px; display: block; margin-top: 6px;">'

        html_content = f"""
        <html>
          <body style="font-family: Arial, sans-serif; font-size: 14px; color: #333333; line-height: 1.5;">
            {paragraphs_html}
            {logo_html}
            {quote_html}
          </body>
        </html>
        """

        for k, v in (extra_headers or {}).items():
            msg[k] = v
        if plain_only:
            # Cold email as plain text only, like a person writes it: no HTML, no
            # image (2026-11-24 - HTML + an inline logo reads as marketing to spam filters).
            simple = MIMEText(plain_body, 'plain', 'utf-8')
            for k, v in msg.items():
                if k.lower() not in ('content-type', 'mime-version', 'content-transfer-encoding'):
                    simple[k] = v
            msg = simple
        else:
            msg.attach(MIMEText(plain_body, 'plain', 'utf-8'))
            # the HTML and its inline logo travel together in multipart/related
            html_part = MIMEMultipart('related')
            html_part.attach(MIMEText(html_content, 'html', 'utf-8'))
            if include_logo and os.path.exists(logo_path):
                with open(logo_path, 'rb') as f:
                    img_data = f.read()
                img = MIMEImage(img_data, _subtype='png')
                img.add_header('Content-ID', '<logo_img>')
                img.add_header('Content-Disposition', 'inline', filename='logo.png')
                html_part.attach(img)
            msg.attach(html_part)

        # Explicit timeout -- without one, a stalled connection (bad server, network
        # hiccup, provider throttling) can hang a lead in "Sending" indefinitely,
        # since there's nothing to catch and fall back from.
        if int(settings.get("smtp_port") or 587) == 465:   # implicit SSL (e.g. Zoho / some relays on 465)
            server = smtplib.SMTP_SSL(settings.get("smtp_server", "smtp.gmail.com"), 465, timeout=30)
        else:
            server = smtplib.SMTP(settings.get("smtp_server", "smtp.gmail.com"), settings.get("smtp_port", 587), timeout=30)
            server.starttls()
        server.login(settings.get("smtp_user"), settings.get("smtp_password"))
        server.sendmail(msg['From'], [to_email] + cc, msg.as_string())
        server.quit()
        return True
    except Exception as e:
        print(f"SMTP sending failed via {settings.get('smtp_user')}: {e}", flush=True)
        raise e

_MX_CACHE: dict = {}


def _domain_has_mail_server(email_addr: str) -> bool:
    domain = (email_addr or "").rsplit("@", 1)[-1].lower()
    if not domain:
        return False
    hit = _MX_CACHE.get(domain)
    if hit and time.time() - hit[1] < 86400:
        return hit[0]
    try:
        ok = bool(email_verifier.has_mail_server(domain))
    except Exception:
        ok = True    # a DNS hiccup must not junk a good lead
    _MX_CACHE[domain] = (ok, time.time())
    return ok


def unsubscribe_secret() -> str:
    secret = lead_manager.get_settings().get("unsubscribe_secret")
    if not secret:
        secret = uuid.uuid4().hex + uuid.uuid4().hex
        lead_manager.update_settings({"unsubscribe_secret": secret})
    return secret


def _unsubscribe_base(settings: dict) -> str:
    """Public address of this app for unsubscribe links, including the subpath it is served
    under (URL_PREFIX). Without the subpath the link opens another site on the same domain."""
    base = (settings.get("public_base_url") or settings.get("oauth_public_base") or "https://go4database.in").strip().rstrip("/")
    return base if base.endswith(URL_PREFIX) else base + URL_PREFIX


def send_campaign_email(account: dict, lead: dict, campaign_id: str, subject: str, body: str, include_logo: bool = True) -> bool:
    """Every campaign email (first one and follow-ups) goes through here (2026-11-24):
    no email to a domain without a mail server (it would only bounce), the subject
    repaired when a template left it broken, "Hi <first name>," instead of "Hello,",
    plain text (setting plain_text_emails, on by default), and a one-click
    unsubscribe link in the headers."""
    import smtplib
    if not _domain_has_mail_server(lead.get("email")):
        raise smtplib.SMTPRecipientsRefused({lead.get("email"): (550, b"No mail server for this domain - not sent")})
    settings = lead_manager.get_settings()
    subject, repaired = deliverability.clean_subject(subject, lead.get("company"))
    if repaired:
        lead_manager.add_log("INFO", f"Subject tidied before sending to {lead.get('email')}: '{subject}'", lead.get("id"), campaign_id)
    body = deliverability.personal_greeting(body, lead.get("name"))
    url = f"{_unsubscribe_base(settings)}/api/u/{deliverability.unsub_token(unsubscribe_secret(), lead.get('id') or '', campaign_id or '')}"
    reply_address = account.get("reply_to") or account.get("sender_email") or account.get("smtp_user")
    headers = deliverability.list_unsubscribe_headers(reply_address, url)
    plain = settings.get("plain_text_emails", True) is not False
    return send_email_via_smtp(account, lead["email"], subject, body, include_logo=include_logo and not plain,
                               extra_headers=headers, plain_only=plain)


def get_imap_server_from_smtp(smtp_server: str) -> str:
    smtp_lower = smtp_server.lower()
    if "gmail.com" in smtp_lower:
        return "imap.gmail.com"
    elif "yahoo.com" in smtp_lower:
        return "imap.mail.yahoo.com"
    elif "office365.com" in smtp_lower or "outlook.com" in smtp_lower:
        return "outlook.office365.com"
    if smtp_lower.startswith("smtp."):
        return "imap." + smtp_server[5:]
    return smtp_server

def classify_relay(account: dict) -> bool:
    """True for paid SMTP relays (no real inbox of their own) vs. a Gmail/Office365 mailbox.
    An account with reply_to set has already delegated replies elsewhere -- that's the
    existing signal check_imap_replies() uses to skip IMAP for relay accounts, so prefer
    it here too; fall back to sniffing the smtp_server hostname if reply_to isn't set."""
    if account.get("reply_to"):
        return True
    s = (account.get("smtp_server") or "").lower()
    return any(p in s for p in ("brevo", "sendgrid", "mautic", "-relay."))

# USD per 1M tokens, (input, output). Google keeps retiring/renaming Gemini
# models -- if a model isn't listed here, estimate_gemini_cost returns None
# rather than guessing, so a stale/missing price never silently produces a
# wrong dollar figure.
GEMINI_PRICING_USD_PER_1M = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-flash-latest": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-pro-latest": (2.00, 12.00),
}

def estimate_gemini_cost(model_name: Optional[str], prompt_tokens: Optional[int], output_tokens: Optional[int]) -> Optional[float]:
    if not model_name or model_name not in GEMINI_PRICING_USD_PER_1M:
        return None
    in_price, out_price = GEMINI_PRICING_USD_PER_1M[model_name]
    return ((prompt_tokens or 0) / 1_000_000 * in_price) + ((output_tokens or 0) / 1_000_000 * out_price)

GO4DATABASE_CONTACT_PHONE = "+1 339-330-0131"

def format_sender_signature(selected_account: dict) -> str:
    name = selected_account.get("sender_name", "Go4Database Agent")
    title = (selected_account.get("title") or "").strip()
    lines = [name]
    if title:
        lines.append(title)
    lines.append(GO4DATABASE_CONTACT_PHONE)
    return "\n".join(lines)

SIGNATURE_BLOCK_MARKER = "⁣SIGNATURE_BLOCK⁣"
_CLOSING_LINE_RE = re.compile(r'(?:Best(?: regards| wishes)?|Kind regards|Warm regards|Regards|Thanks|Many thanks|Cheers|Warmly|Sincerely|Thank you)[,.!]?\s*$', re.IGNORECASE)
_SENDER_NAME_RE = re.compile(r"\[\s*sender[ _]?name\s*\]|\{\{?\s*sender[ _]?name\s*\}?\}", re.IGNORECASE)


def _person_name(display: str) -> str:
    """The person in a mailbox's display name, for "This is [Sender Name] from Go4Database":
    "Sam from Go4Database" -> "Sam" (else it read "This is Sam from Go4Database from
    Go4Database"), "Anna Scott | Go4Database" -> "Anna Scott", "Sales (Brevo)" -> "Sales"."""
    name = re.sub(r"\s*\(.*?\)\s*", " ", display or "").strip()
    name = re.split(r"\s+(?:from|at|@)\s+|\s*[|,–—]\s*|\s+-\s+", name, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    return name or (display or "").strip()


def fill_sender_name(text: str, selected_account: dict) -> str:
    """Every [Sender Name] / {{sender_name}} -> the person's name only ("Sam", not "Sam from Go4Database")."""
    name = _person_name(selected_account.get("sender_name") or selected_account.get("name") or "")
    return _SENDER_NAME_RE.sub(name or "the Go4Database team", text or "")


def _template_options(lead: dict, campaign: dict) -> tuple:
    """(add signature block, add logo image) for this lead's emails: the ticks on the template its
    emails came from (read now, so changing a tick applies to emails already written). AI-written
    emails: signature yes, logo yes; a template not found: signature no, logo yes."""
    if not _as_written(campaign):
        return True, True
    seg = lead.get("matched_segment") or {}
    tid = seg.get("template_id")
    tpl = None
    try:
        if tid:
            tpl = next(iter(lead_manager.get_templates_by_ids([tid])), None)
        if tpl is None and seg.get("go4db_offer"):
            tpl = next((t for t in lead_manager.get_templates() if t.get("label") == seg.get("go4db_offer")), None)
    except Exception:
        tpl = None
    if not tpl:
        return False, True
    return bool(tpl.get("add_signature")), bool(tpl.get("add_logo", True))


def _as_written(campaign: dict) -> bool:
    """Your own templates (Templates mode, and every General Solution) go out exactly as written:
    no signature block is added; [Sender Name] is just the person's name. AI-written emails get
    the mailbox's signature."""
    return bool(SOLUTION_NAME) or (campaign or {}).get("content_mode") == "generic"


def apply_sender_signature(body: str, selected_account: dict, as_written: bool = False) -> str:
    """
    Puts the sending mailbox's signature on an email, in its own block (send_email_via_smtp
    gives it its own top margin).

    [Sender Name] is a variable, not a cut mark: inside a sentence ("This is [Sender Name]
    from Go4Database") it becomes the sender's name. Only a [Sender Name] on a line of its
    own marks where the signature goes; the closing line before it ("Best regards,") and the
    signature lines right after it ("Go4Database") are replaced by ours, and anything after
    that (an opt-out line) stays, below the signature. With no [Sender Name] line the
    signature goes at the end. (It used to cut the email at the FIRST [Sender Name], so a
    template opening "This is [Sender Name] ..." went out as just "Hello, This is" -- 2026-11-19.)
    """
    if as_written:
        # a template you wrote: your own sign-off stays, nothing is added
        return fill_sender_name(body, selected_account)
    signature = format_sender_signature(selected_account)
    name = _person_name(selected_account.get("sender_name") or selected_account.get("name") or "")
    lines = (body or "").splitlines()

    sig_at = None   # the last line that is only [Sender Name]
    for i in range(len(lines) - 1, -1, -1):
        if _SENDER_NAME_RE.fullmatch(lines[i].strip() or "-"):
            sig_at = i
            break

    footer = ""
    if sig_at is not None:
        before, after = lines[:sig_at], lines[sig_at + 1:]
        # the signature lines straight after the placeholder (up to the first blank line) are ours to replace
        k = 0
        while k < len(after) and after[k].strip():
            k += 1
        footer = "\n".join(after[k:]).strip()
        lines = before

    message = "\n".join(lines)
    message = _SENDER_NAME_RE.sub(name or "the Go4Database team", message)   # in a sentence: the name
    footer = _SENDER_NAME_RE.sub(name or "the Go4Database team", footer)

    # drop a closing line ("Best regards,") right before the signature, so it isn't doubled
    mlines = message.rstrip().splitlines()
    if mlines and _CLOSING_LINE_RE.match(mlines[-1].strip()):
        mlines = mlines[:-1]
    message = "\n".join(mlines).rstrip()

    out = f"{message}\n\n{SIGNATURE_BLOCK_MARKER}Best,\n{signature}"
    return out + (f"\n\n{footer}" if footer else "")

def get_send_delay_seconds(settings: dict) -> float:
    min_delay = float(settings.get("min_delay", 5))
    max_delay = float(settings.get("max_delay", min_delay))
    if max_delay < min_delay:
        max_delay = min_delay
    return random.uniform(min_delay, max_delay)

def resolve_reply_to(acc: dict) -> str:
    """Each account gets its own distinct Reply-To mailbox (not shared across
    accounts, so replies stay traceable to the account that sent them).
    Exists for relay accounts (Brevo, SendGrid, etc.) whose SMTP identity has
    no real inbox of its own -- outgoing mail gets a Reply-To pointing at a
    real mailbox that IS polled for replies instead."""
    return acc.get("reply_to") or ""


def get_sendable_accounts(accounts: list) -> list:
    """Excludes accounts flagged receive_only -- these exist purely to have
    their inbox polled for replies (typically the shared Reply-To catch-all
    mailbox) and must never be picked to send a campaign."""
    return [a for a in accounts if not a.get("receive_only")]


def is_frozen(acc: dict) -> bool:
    """A mailbox frozen until a date (e.g. a new domain warming up for 14-15 days) never sends
    a campaign, whatever a campaign's mailbox list says. Warmup and reply checking go on."""
    until = str(acc.get("frozen_until") or "").strip()[:10]
    return bool(until) and until > datetime.datetime.now().strftime("%Y-%m-%d")


def not_frozen(accounts: list) -> list:
    return [a for a in accounts if not is_frozen(a)]


ZOHO_API_FIELDS = ("zoho_client_id", "zoho_client_secret", "zoho_refresh_token", "zoho_account_id", "zoho_dc", "zoho_api_email")


def get_all_enabled_sender_accounts(settings: dict) -> list:
    accounts = []

    # 1. Add primary account if configured
    primary_user = settings.get("smtp_user")
    primary_pass = settings.get("smtp_password") or ""
    if primary_user:
        accounts.append({
            "id": "primary",
            "name": settings.get("sender_name") or "Primary Sender",
            "email": settings.get("sender_email") or primary_user,
            "sender_name": settings.get("sender_name") or "Primary Sender",
            "sender_email": settings.get("sender_email") or primary_user,
            "title": settings.get("sender_title", ""),
            "smtp_user": primary_user,
            "smtp_password": primary_pass,
            "smtp_server": settings.get("smtp_server") or "smtp.gmail.com",
            "smtp_port": int(settings.get("smtp_port") or 587),
            "imap_server": settings.get("imap_server") or get_imap_server_from_smtp(settings.get("smtp_server") or "smtp.gmail.com"),
            "imap_port": int(settings.get("imap_port") or 993),
            "is_active": True,
            "daily_cap": int(settings.get("daily_cap") or 50),
            "reply_to": resolve_reply_to(settings),
            "receive_only": False
        })

    # 2. Add active additional accounts
    additional_accounts = settings.get("sender_accounts", [])
    for acc in additional_accounts:
        if acc.get("is_active", True) and acc.get("smtp_user"):
            accounts.append({
                "id": acc.get("id") or acc.get("smtp_user"),
                "name": acc.get("name") or settings.get("sender_name") or "Rotation Sender",
                "email": acc.get("email") or acc.get("smtp_user"),
                "sender_name": acc.get("name") or settings.get("sender_name") or "Rotation Sender",
                "sender_email": acc.get("email") or acc.get("smtp_user"),
                "title": acc.get("title", ""),
                "smtp_user": acc.get("smtp_user"),
                "smtp_password": acc.get("smtp_password") or "",
                "smtp_server": acc.get("smtp_server") or "smtp.gmail.com",
                "smtp_port": int(acc.get("smtp_port") or 587),
                "imap_server": acc.get("imap_server") or get_imap_server_from_smtp(acc.get("smtp_server") or "smtp.gmail.com"),
                "imap_port": int(acc.get("imap_port") or 993),
                "is_active": True,
                # Dropped here before -- every account silently fell back to the
                # 50/day default downstream, capping the intentionally
                # high-capacity bizday account at 50 instead of its real 5000.
                "daily_cap": int(acc.get("daily_cap") or 50),
                "reply_to": resolve_reply_to(acc),
                "receive_only": bool(acc.get("receive_only", False)),
                "frozen_until": acc.get("frozen_until") or "",
                # Zoho Mail API tokens -- without them the reply checker can't see that a
                # Zoho mailbox is API-connected and falls back to IMAP, which its org keeps off.
                **{k: acc[k] for k in ZOHO_API_FIELDS if acc.get(k)},
            })

    return accounts

def get_active_sender_accounts(settings: dict) -> list:
    accounts = get_sendable_accounts(get_all_enabled_sender_accounts(settings))

    # By default, do not exclude accounts that have completed warmup so that outreach continues.
    # Exclude them only if 'pause_on_warmup_complete' is explicitly set to True in settings.
    if not settings.get("pause_on_warmup_complete", False):
        return accounts
        
    try:
        warmup_progress = calculate_warmup_progress(lead_manager.state)
        filtered_accounts = []
        for acc in accounts:
            email = acc["email"].lower().strip()
            progress = warmup_progress.get(email, {})
            if not progress.get("is_completed", False):
                filtered_accounts.append(acc)
            else:
                print(f"[WARMUP COMPLETE] Excluding {email} from active pool.")
        return filtered_accounts
    except Exception as e:
        print(f"Error filtering warmup completed accounts: {e}")
        return accounts


def get_followup_account(settings: dict, c: dict, is_real_campaign: bool, sender_account_id: str,
                         progress: Optional[dict] = None) -> Optional[dict]:
    """
    Follow-ups are normally pinned to whichever account sent the initial pitch
    (keeps the whole thread coming from one address). When that account can't send
    -- switched off, removed from the mailbox list, no login saved, or refused by its
    provider today (daily limit / sending disabled) -- fall back to another active,
    non-exhausted account allowed for this campaign instead of leaving the lead stuck.

    Real campaigns never fall back to a credential-less "primary" sender: that path
    used to mark follow-ups as [SIMULATED] "sent" when nothing was sent at all.
    Returns None when no account can send right now (the follow-up waits).
    """
    selected_account = get_sender_account_by_id(settings, sender_account_id)
    email = (selected_account.get("email") or "").lower().strip()
    if not is_real_campaign:
        if email == "simulated@example.com" or not is_account_exhausted_today(email):
            return selected_account
    else:
        missing = sender_account_id != "primary" and selected_account.get("id") != sender_account_id
        usable = (not missing and selected_account.get("is_active", True) is not False
                  and not is_frozen(selected_account)
                  and selected_account.get("smtp_user") and selected_account.get("smtp_password")
                  and not is_account_exhausted_today(email))
        if usable:
            return selected_account

    active_accounts = get_sendable_accounts(get_all_enabled_sender_accounts(settings)) if is_real_campaign else get_active_sender_accounts(settings)
    active_accounts = not_frozen(active_accounts)
    allowed_str = c.get("allowed_emails") or ""
    if allowed_str:
        allowed_list = [e.strip().lower() for e in allowed_str.split(",") if e.strip()]
        if allowed_list:
            active_accounts = [a for a in active_accounts if a.get("email", "").lower().strip() in allowed_list]

    candidates = []
    for acc in active_accounts:
        acc_email = (acc.get("email") or "").lower().strip()
        if not acc_email or is_account_exhausted_today(acc_email):
            continue
        if is_real_campaign and not (acc.get("smtp_user") and acc.get("smtp_password")):
            continue
        left = int(acc.get("daily_cap", 50)) - int(((progress or {}).get(acc_email) or {}).get("sent_today", 0))
        if is_real_campaign and progress is not None and left <= 0:
            continue
        candidates.append((left, acc))
    if candidates:
        # the spare mailbox with the most quota left, so stuck follow-ups spread out
        return max(candidates, key=lambda x: x[0])[1]

    # Nothing else available: a real campaign waits; a warmup run keeps the old behaviour
    # (original account -> existing error-handling path, retry next pass).
    return None if is_real_campaign else selected_account

def get_sender_account_by_id(settings: dict, account_id: str) -> dict:
    primary_user = settings.get("smtp_user")
    primary_pass = settings.get("smtp_password")
    
    # Check primary first
    if account_id == "primary":
        return {
            "id": "primary",
            "name": settings.get("sender_name") or "Primary Sender",
            "email": settings.get("sender_email") or primary_user or "simulated@example.com",
            "sender_name": settings.get("sender_name") or "Primary Sender",
            "sender_email": settings.get("sender_email") or primary_user or "simulated@example.com",
            "title": settings.get("sender_title", ""),
            "smtp_user": primary_user or "",
            "smtp_password": primary_pass or "",
            "smtp_server": settings.get("smtp_server") or "smtp.gmail.com",
            "smtp_port": int(settings.get("smtp_port") or 587),
            "imap_server": settings.get("imap_server") or get_imap_server_from_smtp(settings.get("smtp_server") or "smtp.gmail.com"),
            "imap_port": int(settings.get("imap_port") or 993),
            "is_active": True,
            "reply_to": resolve_reply_to(settings)
        }

    # Check additional accounts
    additional_accounts = settings.get("sender_accounts", [])
    for acc in additional_accounts:
        if acc.get("id") == account_id or (not acc.get("id") and acc.get("smtp_user") == account_id):
            return {
                "id": acc.get("id") or acc.get("smtp_user"),
                "name": acc.get("name") or settings.get("sender_name") or "Rotation Sender",
                "email": acc.get("email") or acc.get("smtp_user"),
                "sender_name": acc.get("name") or settings.get("sender_name") or "Rotation Sender",
                "sender_email": acc.get("email") or acc.get("smtp_user"),
                "title": acc.get("title", ""),
                "smtp_user": acc.get("smtp_user"),
                "smtp_password": acc.get("smtp_password"),
                "smtp_server": acc.get("smtp_server") or "smtp.gmail.com",
                "smtp_port": int(acc.get("smtp_port") or 587),
                "imap_server": acc.get("imap_server") or get_imap_server_from_smtp(acc.get("smtp_server") or "smtp.gmail.com"),
                "imap_port": int(acc.get("imap_port") or 993),
                "is_active": acc.get("is_active", True),
                # Without it every follow-up fell back to the 50/day default, so the
                # 300/day Brevo senders stopped after 50 follow-ups each (2026-11-06).
                "daily_cap": int(acc.get("daily_cap") or 50),
                "reply_to": resolve_reply_to(acc),
                "frozen_until": acc.get("frozen_until") or "",
            }

    # Fallback to primary
    return {
        "id": "primary",
        "name": settings.get("sender_name") or "Primary Sender",
        "email": settings.get("sender_email") or primary_user or "simulated@example.com",
        "sender_name": settings.get("sender_name") or "Primary Sender",
        "sender_email": settings.get("sender_email") or primary_user or "simulated@example.com",
        "title": settings.get("sender_title", ""),
        "smtp_user": primary_user or "",
        "smtp_password": primary_pass or "",
        "smtp_server": settings.get("smtp_server") or "smtp.gmail.com",
        "smtp_port": int(settings.get("smtp_port") or 587),
        "imap_server": settings.get("imap_server") or get_imap_server_from_smtp(settings.get("smtp_server") or "smtp.gmail.com"),
        "imap_port": int(settings.get("imap_port") or 993),
        "is_active": True,
        "reply_to": resolve_reply_to(settings)
    }

def scheduled_start_utc(sd: str) -> datetime.datetime:
    """A campaign's scheduled start as UTC. The New Campaign form and the Schedule box
    send India time with no zone ("2026-11-11T18:30"). Read as the server's own time
    (UTC on the VPS) a 6:30 PM start began at midnight India time instead."""
    dt = datetime.datetime.fromisoformat(sd.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(datetime.timezone.utc)


def parse_ist_to_utc(dt_str: str):
    """Lead history / last_sent_time are written with now_ist_naive(): India time with no
    timezone. They must be read as IST -- parse_dt_to_utc() reads a naive time as the
    SERVER's local zone, which is UTC on the VPS, putting every send 5 h 30 min in the
    future: replies, auto-replies and bounces arriving within 5.5 h of the first email then
    looked older than it and were thrown away as 'old news' (e.g. 90 bounces + 2 OOO in
    US_1550)."""
    try:
        dt = datetime.datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def parse_dt_to_utc(dt_str: str):
    try:
        dt = datetime.datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.astimezone(datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt
    except Exception:
        return None

# A mailbox whose IMAP login is refused (wrong / revoked password) is tried again after an
# hour, not every minute: two such mailboxes made 920 of 1,100 error log lines in 4 days
# (2026-11-19). A new password is tried at once.
_IMAP_AUTH_FAILED: Dict[str, tuple] = {}
IMAP_AUTH_RETRY_SECONDS = 3600


def check_imap_replies(account: dict, all_lead_emails: set, own_domains: Optional[set] = None) -> list:
    """
    Connects to the IMAP server, checks for new/unread and recent emails,
    and returns a list of dictionaries with sender email, body, subject, message_id,
    and bounce status for any emails that come from our leads.
    """
    import imaplib
    import email
    import email.utils
    import re

    smtp_user = account.get("smtp_user")
    smtp_password = account.get("smtp_password")
    smtp_server = account.get("smtp_server")

    if not smtp_user or not smtp_password or not smtp_server:
        return []
    failed = _IMAP_AUTH_FAILED.get(smtp_user.lower())
    if failed and failed[1] == hash(smtp_password) and time.time() - failed[0] < IMAP_AUTH_RETRY_SECONDS:
        return []

    # Relay-only providers (SendGrid, Brevo, Aliyun DirectMail, etc.) have no
    # real mailbox at all -- there's nothing to poll, and guessing an IMAP host
    # from their SMTP hostname just produces a dead address that times out
    # every cycle. Any account with reply_to set has already delegated its
    # replies to that target account's inbox instead, so it's a relay by
    # definition -- skip it rather than maintaining a hostname allowlist.
    if account.get("reply_to"):
        return []

    imap_server = account.get("imap_server") or get_imap_server_from_smtp(smtp_server)
    imap_port = int(account.get("imap_port") or 993)
    
    replies_found = []
    try:
        # 10s was too short: busy Google inboxes timed out mid-search every few cycles
        mail = imaplib.IMAP4_SSL(imap_server, imap_port, timeout=30)
        mail.login(smtp_user, smtp_password)

        folders_to_check = ["INBOX"]
        try:
            status, folder_list = mail.list()
            if status == "OK":
                for f in folder_list:
                    f_str = f.decode()
                    if "\\junk" in f_str.lower() or "spam" in f_str.lower() or "junk" in f_str.lower():
                        parts = f_str.split(' "/" ')
                        if len(parts) > 1:
                            spam_folder = parts[1].strip('"')
                            if spam_folder not in folders_to_check:
                                folders_to_check.append(spam_folder)
                        else:
                            parts = f_str.split()
                            if parts:
                                spam_folder = parts[-1].strip('"')
                                if spam_folder not in folders_to_check:
                                    folders_to_check.append(spam_folder)
                        break
        except Exception as list_err:
            print(f"Error listing folders for spam check: {list_err}")
            
        mailbox_selected = False
        
        for folder in folders_to_check:
            try:
                select_status, select_data = mail.select(f'"{folder}"')
                if select_status != "OK":
                    continue
                mailbox_selected = True
                
                # 1. Fetch UNSEEN message IDs
                status_unseen, messages_unseen = mail.search(None, "UNSEEN")
                unseen_ids = messages_unseen[0].split() if status_unseen == "OK" and messages_unseen[0] else []
                
                # 2. Fetch ALL message IDs to check the last 50
                status_all, messages_all = mail.search(None, "ALL")
                all_ids = messages_all[0].split() if status_all == "OK" and messages_all[0] else []
                recent_ids = all_ids[-50:]

                # 3. Everything from the last 3 days too: a busy mailbox (warmup,
                # bounces, other campaigns) pushes an already-read reply out of
                # the newest 50 within hours, and it was never seen again.
                since = (datetime.datetime.utcnow() - datetime.timedelta(days=3)).strftime("%d-%b-%Y")
                status_since, messages_since = mail.search(None, "SINCE", since)
                since_ids = messages_since[0].split() if status_since == "OK" and messages_since[0] else []

                # Combine IDs chronologically, removing duplicates
                combined_set = set(unseen_ids + recent_ids + since_ids)
                mail_ids = sorted(list(combined_set), key=lambda x: int(x))
                
                if not mail_ids:
                    continue
                    
                # Batch fetch headers to speed up check significantly (1 roundtrip instead of len(mail_ids) roundtrips)
                try:
                    mail_ids_bytes = b",".join(mail_ids)
                    res_headers, header_data = mail.fetch(mail_ids_bytes, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE X-WARMUP-ID IN-REPLY-TO REFERENCES)])")
                except Exception as fetch_err:
                    print(f"Error batch fetching headers: {fetch_err}", flush=True)
                    continue
                    
                if res_headers != "OK" or not header_data:
                    continue
                
                for part in header_data:
                    if not isinstance(part, tuple):
                        continue
                        
                    # Extract the mail_id (sequence number) from part[0]
                    try:
                        mail_id = part[0].split()[0]
                    except Exception:
                        continue
                        
                    header_msg = email.message_from_bytes(part[1])
                    # Warmup / health-check mail between our own mailboxes is never a
                    # lead reply -- even when a team mailbox is also a (test) lead.
                    if warmup_network.is_warmup(header_msg):
                        continue
                    
                    msg_id_val = None
                    from_email = None
                    subject_val = ""
                    date_val = None
                    
                    from_header = header_msg.get("From", "")
                    parsed_from = email.utils.parseaddr(from_header)
                    if parsed_from and parsed_from[1]:
                        from_email = parsed_from[1].lower().strip()
                    
                    msg_id_val = header_msg.get("Message-ID")
                    if msg_id_val:
                        msg_id_val = msg_id_val.strip()
                        
                    subject_val = header_msg.get("Subject", "")
                    date_header = header_msg.get("Date")
                    if date_header:
                        try:
                            date_val = email.utils.parsedate_to_datetime(date_header)
                            if date_val.tzinfo is None:
                                date_val = date_val.replace(tzinfo=datetime.timezone.utc)
                            else:
                                date_val = date_val.astimezone(datetime.timezone.utc)
                        except Exception:
                            date_val = None
                    
                    # Check if it is a bounce
                    is_bounce = False
                    if from_email and any(x in from_email for x in ["mailer-daemon", "postmaster", "bounce", "mail-noreply", "noreply"]):
                        is_bounce = True
                    
                    matched_lead_email = None
                    if from_email and from_email in all_lead_emails:
                        matched_lead_email = from_email
                    
                    # A colleague at the lead's company answering for them (only on the
                    # reply check pass, which passes own_domains -- not the bounce scans)
                    maybe_colleague = (own_domains is not None and not matched_lead_email and not is_bounce
                                       and colleague_match.may_be_colleague(from_email, all_lead_emails, own_domains))

                    # If it is not from a lead and not a bounce, we don't need to process it
                    if not matched_lead_email and not is_bounce and not maybe_colleague:
                        continue
                        
                    # Fetch the full email body
                    res, msg_data = mail.fetch(mail_id, "(RFC822)")
                    if res != "OK":
                        continue
                        
                    for response_part in msg_data:
                        if isinstance(response_part, tuple):
                            msg = email.message_from_bytes(response_part[1])
                            
                            body = ""
                            if msg.is_multipart():
                                for part_walk in msg.walk():
                                    content_type = part_walk.get_content_type()
                                    content_disposition = str(part_walk.get("Content-Disposition"))
                                    if content_type == "text/plain" and "attachment" not in content_disposition:
                                        try:
                                            body = part_walk.get_payload(decode=True).decode(part_walk.get_content_charset() or "utf-8", errors="ignore")
                                        except Exception:
                                            pass
                                        break
                            else:
                                try:
                                    body = msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", errors="ignore")
                                except Exception:
                                    pass
                                    
                            if not body:
                                for part_walk in msg.walk():
                                    content_type = part_walk.get_content_type()
                                    if content_type == "text/html":
                                        try:
                                            html_body = part_walk.get_payload(decode=True).decode(part_walk.get_content_charset() or "utf-8", errors="ignore")
                                            body = re.sub('<[^<]+?>', '', html_body)
                                        except Exception:
                                            pass
                                        break
                                        
                            if is_bounce and warmup_network.is_warmup(None, body or ""):
                                continue   # a bounce of a warmup email, not of a campaign email
                            if is_bounce:
                                search_text = (subject_val + " " + body).lower()
                                for le in all_lead_emails:
                                    if le in search_text:
                                        matched_lead_email = le
                                        break
                            
                            colleague = {}
                            if maybe_colleague:
                                cands, quoted = colleague_match.candidates(from_email, body, all_lead_emails, own_domains)
                                if not cands:
                                    continue
                                colleague = {"colleague_candidates": cands, "colleague_quoted": quoted,
                                             "from_email": from_email}

                            if matched_lead_email or is_bounce or colleague:
                                mail.store(mail_id, "+FLAGS", "\\Seen")
                                
                                replies_found.append({
                                    "sender": matched_lead_email,
                                    "body": body.strip(),
                                    "subject": subject_val,
                                    "is_bounce": is_bounce,
                                    "message_id": msg_id_val,
                                    "date_val": date_val,
                                    # kept so a hand-off to the Sales Agent can continue this exact thread
                                    "references": (msg.get("References") or "").strip(),
                                    "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
                                    **colleague,
                                })
            except Exception as folder_err:
                print(f"Error checking folder {folder} for {smtp_user}: {folder_err}", flush=True)
                
        if mailbox_selected:
            try:
                mail.close()
            except Exception:
                pass
        mail.logout()
    except Exception as e:
        print(f"IMAP check failed for {smtp_user}: {e}", flush=True)
        auth = "AUTHENTICATIONFAILED" in str(e).upper() or "INVALID CREDENTIALS" in str(e).upper()
        if auth:
            _IMAP_AUTH_FAILED[smtp_user.lower()] = (time.time(), hash(smtp_password))
        lead_manager.add_log("ERROR", f"IMAP connection failed for {smtp_user}: {str(e)}"
                             + (" -- the password was refused; tried again in an hour, or as soon as it is changed." if auth else ""))
        
    return replies_found

def discover_imap_folders(mail) -> list:
    """Returns [INBOX, <spam/junk folder if found>] for an already-logged-in IMAP4 connection."""
    folders = ["INBOX"]
    try:
        status, folder_list = mail.list()
        if status == "OK":
            for f in folder_list:
                f_str = f.decode()
                if "\\junk" in f_str.lower() or "spam" in f_str.lower() or "junk" in f_str.lower():
                    parts = f_str.split(' "/" ')
                    if len(parts) > 1:
                        spam_folder = parts[1].strip('"')
                    else:
                        parts = f_str.split()
                        spam_folder = parts[-1].strip('"') if parts else None
                    if spam_folder and spam_folder not in folders:
                        folders.append(spam_folder)
                    break
    except Exception as list_err:
        print(f"Error listing IMAP folders: {list_err}")
    return folders

def send_deliverability_test(subject: str, body: str, sender_account: dict, seed_accounts: list) -> list:
    """
    Sends a copy of subject/body to each seed inbox from sender_account, tagging each
    with its own Message-ID so check_seed_folder_placement can later find it and report
    which folder (Inbox vs Spam/Junk) it actually landed in for that provider.
    """
    import email.utils as email_utils

    results = []
    for seed in seed_accounts:
        message_id = email_utils.make_msgid()
        sent_ok = False
        error = None
        try:
            sent_ok = send_email_via_smtp(sender_account, seed["email"], subject, body, message_id=message_id)
        except Exception as e:
            error = str(e)

        results.append({
            "seed_email": seed["email"],
            "label": seed.get("label") or seed["email"],
            "message_id": message_id,
            "folder_status": "Sent - Pending Check" if sent_ok else "Send Failed",
            "error": error,
            "checked_at": None
        })
    return results

def check_seed_folder_placement(seed_account: dict, message_id: str) -> str:
    """
    Logs into a seed inbox via IMAP and reports which folder the given Message-ID landed
    in: "Inbox", "Spam", or "Not Found Yet" if it hasn't arrived/synced there yet.
    """
    import imaplib

    imap_server = seed_account.get("imap_server") or get_imap_server_from_smtp(seed_account.get("smtp_server") or "smtp.gmail.com")
    imap_port = int(seed_account.get("imap_port") or 993)

    try:
        mail = imaplib.IMAP4_SSL(imap_server, imap_port, timeout=10)
        mail.login(seed_account["email"], seed_account["imap_password"])
        folders = discover_imap_folders(mail)

        found_in = None
        for idx, folder in enumerate(folders):
            try:
                select_status, _ = mail.select(f'"{folder}"')
                if select_status != "OK":
                    continue
                status, msg_ids = mail.search(None, "HEADER", "Message-ID", f'"{message_id}"')
                if status == "OK" and msg_ids[0]:
                    found_in = "Inbox" if idx == 0 else "Spam"
                    break
            except Exception as folder_err:
                print(f"Error checking seed folder {folder}: {folder_err}")

        try:
            mail.logout()
        except Exception:
            pass

        return found_in or "Not Found Yet"
    except Exception as e:
        return f"Error: {e}"

# The worker pass used to rescan every lead's full history (sent-today per mailbox and
# globally) 5 times a second, even when nothing was due; on a big database that kept the
# CPU busy and made every page of the app slow during the send window. Now: recompute at
# most every few seconds, count each send the moment it happens (so caps stay exact), and
# rest a few seconds when a pass had nothing to do.
_worker_stats_lock = threading.Lock()
_worker_activity = [0]           # campaigns that processed a lead in the current pass
_sends_since_calc = [0]          # sends since the cached counts were computed
_progress_cache = {"at": 0.0, "day": None, "progress": None, "global": 0}
PROGRESS_RECALC_SECONDS = 3
IDLE_PASS_SLEEP_SECONDS = 5


def _note_sent(progress: dict, email: Optional[str]):
    """A send just happened: bump the cached per-mailbox and global counts right away."""
    e = (email or "").lower().strip()
    with _worker_stats_lock:
        _sends_since_calc[0] += 1
        if progress is not None and e:
            entry = progress.setdefault(e, {"completed_days": 0, "is_completed": False, "dates": set(),
                                            "total_sent": 0, "sent_today": 0})
            entry["sent_today"] = int(entry.get("sent_today", 0)) + 1


# Last check before any email goes out (first email or follow-up): an address that
# bounced, was junked or unsubscribed -- in this lead's own history or as a lead in
# ANY campaign -- is never emailed again. Bounce detection reads the bounce notice
# from the inbox; when one is missed the lead stayed "Sent" and kept getting
# follow-ups. The cross-campaign list is rebuilt at most once a minute.
# A rejection that is about the SENDING mailbox (its domain's reputation, SPF/DKIM/DMARC,
# a spam block) and not about the address: the lead's address is fine, so it must not be
# marked Junk -- and so blocked in every campaign. Seen 2026-11-18: Gmail's "Message
# rejected" for a brand-new domain marked good leads Junk in two campaigns.
_DEAD_ADDRESS_RE = re.compile(
    r"user unknown|unknown user|no such user|does not exist|doesn'?t exist|address not found|"
    r"mailbox (?:not found|unavailable|does not exist)|invalid (?:recipient|address|mailbox)|"
    r"recipient (?:address )?rejected: (?:user|unknown|undeliverable)|account (?:has been )?disabled|"
    r"5\.1\.[0-9]|5\.2\.1|5\.4\.1|recipient address rejected: access denied|mailbox is disabled|no mailbox here", re.I)
_SENDER_BLOCK_RE = re.compile(
    r"message (?:blocked|rejected)|blocked (?:because|due|by|for)|\bspam\b|reputation|unauthenticated|"
    r"not authenticated|authentication (?:failed|required)|dmarc|\bspf\b|\bdkim\b|polic(?:y|ies)|"
    r"black ?list|block ?list|spamhaus|\bdenied\b|5\.7\.[0-9]+|"
    r"support\.google\.com/mail/(?:\?p=|answer/)(?:69585|81126|188131|UnsolicitedMessageError|UnsolicitedRateLimitError)", re.I)


def _is_sender_block(text: str) -> bool:
    """True when a rejection blames the sending mailbox, not the recipient's address."""
    text = text or ""
    return bool(_SENDER_BLOCK_RE.search(text)) and not _DEAD_ADDRESS_RE.search(text)


def _lead_sent_from(lead: dict, account: dict) -> bool:
    """Was this lead ever emailed from this mailbox? (A bounce notice lands in the mailbox
    that sent the email, so only that mailbox's leads can be the one that bounced.)"""
    if account.get("id") and lead.get("sender_account_id") == account.get("id"):
        return True
    mailbox = (account.get("email") or "").lower().strip()
    if not mailbox:
        return False
    return any(str(h.get("action", "")).startswith("Email Sent") and mailbox in str(h.get("details", "")).lower()
               for h in (lead.get("history") or []))


_BLOCK_HISTORY_MARKERS = ("Bounce", "Junk", "Invalid Email", "Unsubscribed", "Hard bounce", "Rejected", "Spam complaint")
# Newer entries that override an older bounce: a restart (only clean leads), or a status
# someone set by hand afterwards (they decided the lead is fine).
_BLOCK_RESET_ACTIONS = ("Campaign Restarted", "Manual Update", "Marked ")
_bad_address_cache = {"at": 0.0, "emails": {}}
_bad_address_lock = threading.Lock()


def _bad_addresses() -> dict:
    with _bad_address_lock:
        if time.time() - _bad_address_cache["at"] > 60:
            bad = {}
            for c_ in lead_manager.get_campaigns():
                for l in lead_manager.get_leads(campaign_id=c_["id"]):
                    if l.get("status") in JUNK_STATUSES and l.get("email"):
                        bad.setdefault(l["email"].lower().strip(), (c_.get("name") or c_["id"], l.get("status")))
            for email_, status_, kind_, camp_ in lead_manager.get_remembered_contacts():   # deleted campaigns
                if kind_ == "junk" and email_:
                    bad.setdefault(email_, (f"{camp_} (deleted)", status_))
            _bad_address_cache.update(at=time.time(), emails=bad)
        return _bad_address_cache["emails"]


def _history_block(lead: dict):
    """The bounce / junk entry in this lead's history that still counts, or None."""
    for h in reversed(lead.get("history") or []):
        action = str(h.get("action", ""))
        if action.startswith(_BLOCK_RESET_ACTIONS):
            return None
        if any(m in action for m in _BLOCK_HISTORY_MARKERS):
            return action
    return None


def _send_anyway(lead: dict) -> bool:
    """Someone pressed 'Send anyway' on this lead, and it hasn't replied or bounced since."""
    for h in reversed(lead.get("history") or []):
        a = str(h.get("action", ""))
        if a == "Marked send anyway":
            return True
        if a in ("Reply Received", "Email Bounced") or a.startswith("Bounced"):
            return False
    return False


def _send_blocked(lead: dict, campaign_id: str) -> bool:
    """True (and the lead is marked Junk) when this lead must not get another email."""
    if _send_anyway(lead):
        return False
    reason = None
    action = _history_block(lead)
    if action:
        reason = f"Its history already shows \"{action}\""
    if not reason:
        hit = _bad_addresses().get((lead.get("email") or "").lower().strip())
        if hit:
            reason = f"This address is {hit[1]} in campaign '{hit[0]}'"
    if not reason:
        replied = _already_replied(lead)
        if replied:
            # a person who already answered (MQL, interested, a question...) never gets a
            # cold email or follow-up again -- from this campaign or any other
            lead_manager.update_lead_status(lead["id"], "Already_Replied", "Not emailed: already replied",
                                            f"{replied}, so no cold emails are sent to it.", campaign_id=campaign_id)
            lead_manager.add_log("INFO", f"Not emailing {lead.get('email')}: {replied}.", lead["id"], campaign_id)
            return True
        return False
    lead_manager.update_lead_status(lead["id"], "Junk", "Not emailed: bounced / junk before",
                                    f"{reason}, so no more emails are sent to it.", campaign_id=campaign_id)
    lead_manager.add_log("ERROR", f"Not emailing {lead.get('email')}: {reason}. Marked Junk.", lead["id"], campaign_id)
    return True


# People who already answered: every lead whose status says a person replied, in any
# campaign (rebuilt at most once a minute), by address.
_replied_cache = {"at": 0.0, "emails": {}}


def _replied_addresses() -> dict:
    with _bad_address_lock:
        if time.time() - _replied_cache["at"] > 60:
            out = {}
            for c_ in lead_manager.get_campaigns():
                for l in lead_manager.get_leads(campaign_id=c_["id"]):
                    if l.get("status") in _HUMAN_REPLY_STATUSES and l.get("email"):
                        out.setdefault(l["email"].lower().strip(), []).append((l["id"], c_.get("name") or c_["id"], l.get("status")))
            for email_, status_, kind_, camp_ in lead_manager.get_remembered_contacts():   # deleted campaigns
                if kind_ == "replied" and email_:
                    out.setdefault(email_, []).append((None, f"{camp_} (deleted)", status_ or "Replied"))
            _replied_cache.update(at=time.time(), emails=out)
        return _replied_cache["emails"]


def _own_real_reply(lead: dict) -> bool:
    """A real (not simulated) reply in this lead's history since its last reset (restart /
    status set by hand). An out-of-office lead never reaches here (it isn't sent to)."""
    for h in reversed(lead.get("history") or []):
        action = str(h.get("action", ""))
        if action.startswith(_BLOCK_RESET_ACTIONS):
            return False
        if action == "Reply Received" and "[SIMULATED]" not in str(h.get("details", "")):
            return True
    return False


def _already_replied(lead: dict):
    """Why this lead must not get a cold email because its person already replied, or None."""
    if _own_real_reply(lead):
        return "This lead already replied"
    for lead_id, camp, status in _replied_addresses().get((lead.get("email") or "").lower().strip(), []):
        if lead_id != lead.get("id"):
            return f"This person already replied in campaign '{camp}' ({status.replace('_', ' ')})"
    return None


# Background Worker for Email Campaign Sending and Follow-up Checks
def process_one_campaign(c, campaigns, settings, logged_global_limit, sent_today_global, warmup_progress, pause_followups):
    if c.get("stopped"):
        return   # a stopped campaign never sends again (Start un-stops it)
    if c.get("is_running", False) or c.get("start_date"):
        # Check start_date if configured
        start_date_str = c.get("start_date")
        if start_date_str:
            try:
                start_date_dt = scheduled_start_utc(start_date_str)
                now_compare = datetime.datetime.now(datetime.timezone.utc)

                if now_compare < start_date_dt:
                    # Scheduled for future, skip it
                    return
                elif not c.get("is_running", False) and (now_compare - start_date_dt) > datetime.timedelta(hours=24):
                    # a start time more than a day old is stale (e.g. kept on a campaign that was
                    # paused by hand): drop it instead of suddenly starting the campaign
                    lead_manager.set_campaign_start_date(c["id"], None)
                    return
                elif not c.get("is_running", False):
                    # Past start_date, start it!
                    lead_manager.set_campaign_running(True, campaign_id=c["id"])
                    lead_manager.set_campaign_start_date(c["id"], None)
                    c["is_running"] = True
                    lead_manager.add_log("SYSTEM", f"Campaign automatically started based on scheduled start date: {start_date_str}", None, c["id"])
            except Exception as parse_err:
                print(f"Error parsing campaign start_date '{start_date_str}': {parse_err}", flush=True)

        if not c.get("is_running", False):
            return

        campaign_id = c["id"]
        campaign_type = c.get("campaign_type", "warmup")
        is_real_campaign = (campaign_type == "real" or "real" in c.get("name", "").lower() or "outreach" in c.get("name", "").lower())
        leads = lead_manager.get_leads(campaign_id=campaign_id)
        now = now_ist_naive()
                
        lead_processed = False
                
        for lead in leads:
            # Reject a syntactically malformed email before wasting an AI analysis
            # call or a real send attempt on something that could never be a
            # deliverable address. Runs on every pass (not just at CSV-upload time),
            # so it also catches leads that entered the system some other way, or
            # already existed before this check was added.
            if lead["status"] != "Junk" and lead["email"] and not EMAIL_FORMAT_RE.match(lead["email"]):
                lead_manager.update_lead_status(
                    lead["id"], "Junk", "Invalid Email Format",
                    f"Email address does not look like a real, deliverable address: {lead['email']} (never attempted).",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("ERROR", f"Skipped {lead['name']} ({lead['email']}): malformed email address. Marked as Junk.", lead["id"], campaign_id)
                continue

            # 0. Auto-analyze if Pending and campaign is running
            if lead["status"] == "Pending":
                if not try_reserve_analysis_kickoff_slot():
                    # Globally throttled right now (another campaign just kicked one
                    # off) -- skip this lead and keep scanning for a Ready lead to
                    # send instead of wasting the whole pass.
                    continue
                with lead_manager.lock:
                    lead["status"] = "Analyzing"
                # "generic" vs "customized" branching happens inside
                # run_ai_analysis_background (it looks up the campaign's
                # content_mode itself) -- always pass the real key here.
                api_key = settings.get("gemini_api_key", "")
                threading.Thread(
                    target=run_ai_analysis_background,
                    args=(lead["id"], api_key, campaign_id),
                    daemon=True
                ).start()
                lead_processed = True
                # Only kick off one new analysis per loop pass (throttled by the
                # poll interval below, and globally across all campaigns by
                # try_reserve_analysis_kickoff_slot) instead of firing a thread for
                # every pending lead at once — a 1,000-lead batch would otherwise
                # spawn ~1,000 concurrent Gemini calls in one burst and trip rate
                # limits, and with multiple campaigns running the same risk exists
                # even at "one per campaign per pass" without a shared global cap.
                break
                    
            # 1. Process Initial Pitch
            is_eligible_initial = False
            if lead["status"] == "Ready":
                if settings.get("automation_mode", False):
                    is_eligible_initial = True
                elif lead.get("is_approved", False):
                    is_eligible_initial = True
                    
            if is_eligible_initial and _send_blocked(lead, campaign_id):
                continue
            if is_eligible_initial:
                if is_real_campaign:
                    active_accounts = get_sendable_accounts(get_all_enabled_sender_accounts(settings))
                else:
                    active_accounts = get_active_sender_accounts(settings)
                active_accounts = not_frozen(active_accounts)   # frozen mailboxes never send a campaign
                            
                # Filter by campaign's allowed_emails if configured
                allowed_str = c.get("allowed_emails") or ""
                if allowed_str:
                    allowed_list = [email.strip().lower() for email in allowed_str.split(",") if email.strip()]
                    if allowed_list:
                        filtered_accounts = [acc for acc in active_accounts if acc.get("email", "").lower().strip() in allowed_list]
                        if not filtered_accounts and active_accounts:
                            lead_manager.add_log("SYSTEM", f"No active sender accounts match the allowed list: {allowed_str}. Outreach paused.", None, campaign_id)
                            lead_manager.set_campaign_running(False, campaign_id=campaign_id)
                            break
                        active_accounts = filtered_accounts
                            
                has_configured_accounts = bool(settings.get("smtp_user") or settings.get("sender_accounts"))
                        
                if not active_accounts and has_configured_accounts:
                    lead_manager.add_log("SYSTEM", "All configured sender accounts have completed their warmup. Outreach paused.", None, campaign_id)
                    lead_manager.set_campaign_running(False, campaign_id=campaign_id)
                    break
                            
                if not active_accounts:
                    # Create a mock/simulated account so simulation mode still runs
                    active_accounts = [{
                        "id": "primary",
                        "name": settings.get("sender_name") or "Primary Sender (Simulated)",
                        "email": settings.get("sender_email") or "simulated@example.com",
                        "sender_name": settings.get("sender_name") or "Primary Sender (Simulated)",
                        "sender_email": settings.get("sender_email") or "simulated@example.com",
                        "smtp_user": "",
                        "smtp_password": "",
                        "smtp_server": "",
                        "smtp_port": 587,
                        "imap_server": "",
                        "imap_port": 993,
                        "is_active": True
                    }]
                        
                # Check Global Limit
                global_limit = int(settings.get("daily_limit", 50))
                if sent_today_global >= global_limit:
                     today_str = today_ist_str()
                     if logged_global_limit.get(campaign_id) != today_str:
                         lead_manager.add_log("SYSTEM", f"Reached global daily email limit of {global_limit}. Waiting for tomorrow.", None, campaign_id)
                         logged_global_limit[campaign_id] = today_str
                     break
 
                # Select rotation account that is not capped
                selected_account = None
                default_schedule = {
                    "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
                    "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
                }
                warmup_schedule = settings.get("warmup_schedule", default_schedule)
                warmup_total_cap = 999999 if is_real_campaign else int(settings.get("warmup_total_cap", 50))
                        
                # Scoped per-campaign (not a single global counter) so that two
                # campaigns restricted to different, non-overlapping sender pools
                # (via allowed_emails) each get their own independent, clean
                # round-robin instead of contaminating each other's rotation index.
                rotation_key = f"rotation_index_{campaign_id}"
                rot_idx = settings.get(rotation_key, 0)
                if rot_idx >= len(active_accounts):
                    rot_idx = 0

                for i in range(len(active_accounts)):
                    idx = (rot_idx + i) % len(active_accounts)
                    acc = active_accounts[idx]
                    email = acc.get("email", "").lower().strip()

                    if email == "simulated@example.com":
                        selected_account = acc
                        with lead_manager.lock:
                            settings[rotation_key] = (idx + 1) % len(active_accounts)
                        lead_manager.update_settings({rotation_key: settings[rotation_key]})
                        break

                    if is_account_exhausted_today(email):
                        continue

                    prog = warmup_progress.get(email, {})
                    sent_dates = prog.get("dates", [])
                    today_str = today_business_day_str()
                    if today_str in sent_dates:
                        day = len(sent_dates)
                    else:
                        day = len(sent_dates) + 1

                    limit = int(acc.get("daily_cap", 50)) if is_real_campaign else int(warmup_schedule.get(str(day)) or warmup_schedule.get(day) or 50)
                    sent_today = prog.get("sent_today", 0)
                    total_sent = 0 if is_real_campaign else prog.get("total_sent", 0)

                    if sent_today < limit and total_sent < warmup_total_cap:
                        selected_account = acc
                        with lead_manager.lock:
                            settings[rotation_key] = (idx + 1) % len(active_accounts)
                        lead_manager.update_settings({rotation_key: settings[rotation_key]})
                        break
                                
                if not selected_account and has_configured_accounts:
                    limit_type = "outreach (50 emails/day)" if is_real_campaign else "warmup"
                    today_str = today_ist_str()
                    if logged_global_limit.get(f"{campaign_id}_accounts") != today_str:
                        lead_manager.add_log("SYSTEM", f"All active sender accounts have reached their daily {limit_type} limit today. Waiting for tomorrow.", None, campaign_id)
                        logged_global_limit[f"{campaign_id}_accounts"] = today_str
                    break
                        
                if not selected_account:
                    # Fallback if no account configured at all (simulation mode)
                    selected_account = active_accounts[0]

                lead_manager.update_lead_status(
                    lead["id"], "Sending", "Sending Email 1", 
                    f"Preparing to send initial pitch from {selected_account['email']}: '{lead['email_drafts']['initial_pitch']['subject']}'",
                    campaign_id=campaign_id
                )
                        
                draft = lead["email_drafts"]["initial_pitch"]
                subject = fill_sender_name(draft["subject"], selected_account)
                add_sig, add_logo = _template_options(lead, c)
                body = apply_sender_signature(draft["body"], selected_account, as_written=_as_written(c) and not add_sig)
                        
                try:
                    sent_real = send_campaign_email(selected_account, lead, campaign_id, subject, body, include_logo=add_logo)
                    if sent_real:
                        details = f"Email sent successfully via SMTP to {lead['email']} (Sender: {selected_account['email']})"
                    else:
                        details = f"[SIMULATED] Email sent successfully to {lead['email']} (Sender: {selected_account['email']})"
                            
                    new_history = list(lead["history"]) + [{
                        "timestamp": now.isoformat(),
                        "action": "Email Sent (Initial)",
                        "details": details + f"\nSubject: {subject}"
                    }]
                    lead_manager.update_lead_sent_state(
                        lead["id"], "Sent", now.isoformat(), 1, new_history,
                        sender_account_id=selected_account["id"], campaign_id=campaign_id
                    )
                    _note_sent(warmup_progress, selected_account.get("email"))
                    lead_manager.add_log("INFO", f"Sent initial pitch to {lead['name']} ({lead['company']}) from {selected_account['email']}.", lead["id"], campaign_id)
                    if sent_real:
                        lead_manager.log_usage_event(
                            "email_sent", campaign_id=campaign_id, sender_account_id=selected_account["id"],
                            sender_email=selected_account["email"], is_relay=classify_relay(selected_account),
                            recipient_email=lead["email"], notes="initial_pitch"
                        )
                            
                except Exception as e:
                    import smtplib
                    if isinstance(e, smtplib.SMTPRecipientsRefused) and not _is_sender_block(str(e)):
                        lead_manager.update_lead_status(
                            lead["id"], "Junk", "Bounced (Immediate)", 
                            f"SMTP server refused recipient address (wrong email): {str(e)}",
                            campaign_id=campaign_id
                        )
                        lead_manager.add_log("ERROR", f"Failed to send initial email to {lead['name']} ({lead['email']}): Recipient refused. Marked as Junk.", lead["id"], campaign_id)
                    else:
                        note_mailbox_send_failure(selected_account["email"], e)
                        lead_manager.update_lead_status(
                            lead["id"], "Ready", "Send Error",
                            f"Failed to send email: {str(e)}",
                            campaign_id=campaign_id
                        )
                        lead_manager.add_log("ERROR", f"Failed to send email to {lead['name']}: {str(e)}", lead["id"], campaign_id)
                        
                lead_processed = True
                time.sleep(get_send_delay_seconds(settings))
                break
                    
            # 2. Process Auto Follow-up 1
            if lead["status"] == "Sent" and lead.get("sequence_step") == 1 and not pause_followups:
                last_sent = datetime.datetime.fromisoformat(lead["last_sent_time"])
                delay_hours = float(settings.get("followup_delay_1_hours", 48))
                delay_seconds = int(delay_hours * 3600)
                        
                if (now - last_sent).total_seconds() >= delay_seconds:
                    if _send_blocked(lead, campaign_id):
                        continue
                    sender_account_id = lead.get("sender_account_id", "primary")
                    selected_account = get_followup_account(settings, c, is_real_campaign, sender_account_id, warmup_progress)
                    if selected_account is None:
                        continue   # no mailbox of this campaign can send right now: the follow-up waits
                            
                    # Check Global Limit
                    global_limit = int(settings.get("daily_limit", 50))
                    if sent_today_global >= global_limit:
                         today_str = today_ist_str()
                         if logged_global_limit.get(campaign_id) != today_str:
                             lead_manager.add_log("SYSTEM", f"Reached global daily email limit of {global_limit}. Waiting for tomorrow.", None, campaign_id)
                             logged_global_limit[campaign_id] = today_str
                         break

                    # Check per-mailbox limits
                    email = selected_account.get("email", "").lower().strip()
                    if is_account_exhausted_today(email):
                        # provider refused this mailbox today (daily limit / sending disabled):
                        # the follow-up waits instead of failing again every cycle
                        continue
                    if email != "simulated@example.com":
                        prog = warmup_progress.get(email, {})
                                
                        if is_real_campaign:
                            sent_today = prog.get("sent_today", 0)
                            if sent_today >= int(selected_account.get("daily_cap", 50)):
                                # Mailbox hit daily limit for outreach
                                continue
                        else:
                            # Check total cap
                            total_sent = prog.get("total_sent", 0)
                            warmup_total_cap = int(settings.get("warmup_total_cap", 50))
                            if total_sent >= warmup_total_cap:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 1 for {lead['name']}: sender {email} completed warmup (reached total cap of {warmup_total_cap}).", lead["id"], campaign_id)
                                continue
                                    
                            # Check warmup days cap (14 days)
                            sent_dates = prog.get("dates", [])
                            if len(sent_dates) >= 14:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 1 for {lead['name']}: sender {email} completed 14-day warmup.", lead["id"], campaign_id)
                                continue
                                    
                            # Check daily warmup limit
                            today_str = today_business_day_str()
                            if today_str in sent_dates:
                                day = len(sent_dates)
                            else:
                                day = len(sent_dates) + 1
                                        
                            default_schedule = {
                                "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
                                "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
                            }
                            warmup_schedule = settings.get("warmup_schedule", default_schedule)
                            daily_limit = int(warmup_schedule.get(str(day)) or warmup_schedule.get(day) or 50)
                            sent_today = prog.get("sent_today", 0)
                                    
                            if sent_today >= daily_limit:
                                continue

                    if not ((lead.get("email_drafts") or {}).get("follow_up_1") or {}).get("body"):
                        continue   # no draft for this step (never generated): skip quietly rather than crash mid-"Sending"
                    lead_manager.update_lead_status(
                        lead["id"], "Sending", "Sending Follow-up 1", 
                        f"Sending automatic follow-up 1 from {selected_account['email']} (no reply detected)",
                        campaign_id=campaign_id
                    )
                            
                    draft = lead["email_drafts"]["follow_up_1"]
                    subject = fill_sender_name(draft["subject"], selected_account)
                    add_sig, add_logo = _template_options(lead, c)
                    body = apply_sender_signature(draft["body"], selected_account, as_written=_as_written(c) and not add_sig)
                            
                    try:
                        sent_real = send_campaign_email(selected_account, lead, campaign_id, subject, body, include_logo=add_logo)
                        if sent_real:
                            details = f"Follow-up 1 sent via SMTP to {lead['email']} (Sender: {selected_account['email']})"
                        else:
                            details = f"[SIMULATED] Follow-up 1 sent to {lead['email']} (Sender: {selected_account['email']})"
                                    
                        new_history = list(lead["history"]) + [{
                            "timestamp": now.isoformat(),
                            "action": "Email Sent (Follow-up 1)",
                            "details": details + f"\nSubject: {subject}"
                        }]
                        lead_manager.update_lead_sent_state(
                            lead["id"], "Follow_Up_1_Sent", now.isoformat(), 2, new_history,
                            sender_account_id=selected_account["id"], campaign_id=campaign_id
                        )
                        _note_sent(warmup_progress, selected_account.get("email"))
                        lead_manager.add_log("INFO", f"Sent follow-up 1 to {lead['name']} ({lead['company']}) from {selected_account['email']}.", lead["id"], campaign_id)
                        if sent_real:
                            lead_manager.log_usage_event(
                                "email_sent", campaign_id=campaign_id, sender_account_id=selected_account["id"],
                                sender_email=selected_account["email"], is_relay=classify_relay(selected_account),
                                recipient_email=lead["email"], notes="followup_1"
                            )
                                
                    except Exception as e:
                        import smtplib
                        if isinstance(e, smtplib.SMTPRecipientsRefused) and not _is_sender_block(str(e)):
                            lead_manager.update_lead_status(
                                lead["id"], "Junk", "Bounced (Immediate)", 
                                f"SMTP server refused recipient address (wrong email): {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 1 to {lead['name']} ({lead['email']}): Recipient refused. Marked as Junk.", lead["id"], campaign_id)
                        else:
                            note_mailbox_send_failure(selected_account["email"], e)
                            lead_manager.update_lead_status(
                                lead["id"], "Sent", "Send Error",
                                f"Failed to send follow-up 1: {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 1 to {lead['name']}: {str(e)}", lead["id"], campaign_id)
                            
                    lead_processed = True
                    time.sleep(get_send_delay_seconds(settings))
                    break
                    
            # 3. Process Auto Follow-up 2
            if lead["status"] == "Follow_Up_1_Sent" and lead.get("sequence_step") == 2 and not pause_followups:
                last_sent = datetime.datetime.fromisoformat(lead["last_sent_time"])
                delay_hours = float(settings.get("followup_delay_2_hours", 48))
                delay_seconds = int(delay_hours * 3600)
                        
                if (now - last_sent).total_seconds() >= delay_seconds:
                    if _send_blocked(lead, campaign_id):
                        continue
                    sender_account_id = lead.get("sender_account_id", "primary")
                    selected_account = get_followup_account(settings, c, is_real_campaign, sender_account_id, warmup_progress)
                    if selected_account is None:
                        continue   # no mailbox of this campaign can send right now: the follow-up waits
                            
                    # Check Global Limit
                    global_limit = int(settings.get("daily_limit", 50))
                    if sent_today_global >= global_limit:
                         today_str = today_ist_str()
                         if logged_global_limit.get(campaign_id) != today_str:
                             lead_manager.add_log("SYSTEM", f"Reached global daily email limit of {global_limit}. Waiting for tomorrow.", None, campaign_id)
                             logged_global_limit[campaign_id] = today_str
                         break

                    # Check per-mailbox limits
                    email = selected_account.get("email", "").lower().strip()
                    if is_account_exhausted_today(email):
                        # provider refused this mailbox today (daily limit / sending disabled):
                        # the follow-up waits instead of failing again every cycle
                        continue
                    if email != "simulated@example.com":
                        prog = warmup_progress.get(email, {})
                                
                        if is_real_campaign:
                            sent_today = prog.get("sent_today", 0)
                            if sent_today >= int(selected_account.get("daily_cap", 50)):
                                # Mailbox hit daily limit for outreach
                                continue
                        else:
                            # Check total cap
                            total_sent = prog.get("total_sent", 0)
                            warmup_total_cap = int(settings.get("warmup_total_cap", 50))
                            if total_sent >= warmup_total_cap:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 2 for {lead['name']}: sender {email} completed warmup (reached total cap of {warmup_total_cap}).", lead["id"], campaign_id)
                                continue
                                    
                            # Check warmup days cap (14 days)
                            sent_dates = prog.get("dates", [])
                            if len(sent_dates) >= 14:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 2 for {lead['name']}: sender {email} completed 14-day warmup.", lead["id"], campaign_id)
                                continue
                                    
                            # Check daily warmup limit
                            today_str = today_business_day_str()
                            if today_str in sent_dates:
                                day = len(sent_dates)
                            else:
                                day = len(sent_dates) + 1
                                        
                            default_schedule = {
                                "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
                                "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
                            }
                            warmup_schedule = settings.get("warmup_schedule", default_schedule)
                            daily_limit = int(warmup_schedule.get(str(day)) or warmup_schedule.get(day) or 50)
                            sent_today = prog.get("sent_today", 0)
                                    
                            if sent_today >= daily_limit:
                                continue

                    if not ((lead.get("email_drafts") or {}).get("follow_up_2") or {}).get("body"):
                        continue   # no draft for this step (never generated): skip quietly rather than crash mid-"Sending"
                    lead_manager.update_lead_status(
                        lead["id"], "Sending", "Sending Follow-up 2", 
                        f"Sending follow-up 2 from {selected_account['email']} (no reply detected)",
                        campaign_id=campaign_id
                    )
                            
                    draft = lead["email_drafts"]["follow_up_2"]
                    subject = fill_sender_name(draft["subject"], selected_account)
                    add_sig, add_logo = _template_options(lead, c)
                    body = apply_sender_signature(draft["body"], selected_account, as_written=_as_written(c) and not add_sig)
                            
                    try:
                        sent_real = send_campaign_email(selected_account, lead, campaign_id, subject, body, include_logo=add_logo)
                        if sent_real:
                            details = f"Follow-up 2 sent via SMTP to {lead['email']} (Sender: {selected_account['email']})"
                        else:
                            details = f"[SIMULATED] Follow-up 2 sent to {lead['email']} (Sender: {selected_account['email']})"
                                    
                        new_history = list(lead["history"]) + [{
                            "timestamp": now.isoformat(),
                            "action": "Email Sent (Follow-up 2)",
                            "details": details + f"\nSubject: {subject}"
                        }]
                        lead_manager.update_lead_sent_state(
                            lead["id"], "Follow_Up_2_Sent", now.isoformat(), 3, new_history,
                            sender_account_id=selected_account["id"], campaign_id=campaign_id
                        )
                        _note_sent(warmup_progress, selected_account.get("email"))
                        lead_manager.add_log("INFO", f"Sent follow-up 2 to {lead['name']} ({lead['company']}) from {selected_account['email']}.", lead["id"], campaign_id)
                        if sent_real:
                            lead_manager.log_usage_event(
                                "email_sent", campaign_id=campaign_id, sender_account_id=selected_account["id"],
                                sender_email=selected_account["email"], is_relay=classify_relay(selected_account),
                                recipient_email=lead["email"], notes="followup_2"
                            )
                                
                    except Exception as e:
                        import smtplib
                        if isinstance(e, smtplib.SMTPRecipientsRefused) and not _is_sender_block(str(e)):
                            lead_manager.update_lead_status(
                                lead["id"], "Junk", "Bounced (Immediate)", 
                                f"SMTP server refused recipient address (wrong email): {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 2 to {lead['name']} ({lead['email']}): Recipient refused. Marked as Junk.", lead["id"], campaign_id)
                        else:
                            note_mailbox_send_failure(selected_account["email"], e)
                            lead_manager.update_lead_status(
                                lead["id"], "Follow_Up_1_Sent", "Send Error",
                                f"Failed to send follow-up 2: {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 2 to {lead['name']}: {str(e)}", lead["id"], campaign_id)
                            
                    lead_processed = True
                    time.sleep(get_send_delay_seconds(settings))
                    break

            # 4. Process Auto Follow-up 3
            if lead["status"] == "Follow_Up_2_Sent" and lead.get("sequence_step") == 3 and not pause_followups:
                last_sent = datetime.datetime.fromisoformat(lead["last_sent_time"])
                delay_hours = float(settings.get("followup_delay_3_hours", 48))
                delay_seconds = int(delay_hours * 3600)
                        
                if (now - last_sent).total_seconds() >= delay_seconds:
                    if _send_blocked(lead, campaign_id):
                        continue
                    sender_account_id = lead.get("sender_account_id", "primary")
                    selected_account = get_followup_account(settings, c, is_real_campaign, sender_account_id, warmup_progress)
                    if selected_account is None:
                        continue   # no mailbox of this campaign can send right now: the follow-up waits
                            
                    # Check Global Limit
                    global_limit = int(settings.get("daily_limit", 50))
                    if sent_today_global >= global_limit:
                         today_str = today_ist_str()
                         if logged_global_limit.get(campaign_id) != today_str:
                             lead_manager.add_log("SYSTEM", f"Reached global daily email limit of {global_limit}. Waiting for tomorrow.", None, campaign_id)
                             logged_global_limit[campaign_id] = today_str
                         break

                    # Check per-mailbox limits
                    email = selected_account.get("email", "").lower().strip()
                    if is_account_exhausted_today(email):
                        # provider refused this mailbox today (daily limit / sending disabled):
                        # the follow-up waits instead of failing again every cycle
                        continue
                    if email != "simulated@example.com":
                        prog = warmup_progress.get(email, {})
                                
                        if is_real_campaign:
                            sent_today = prog.get("sent_today", 0)
                            if sent_today >= int(selected_account.get("daily_cap", 50)):
                                # Mailbox hit daily limit for outreach
                                continue
                        else:
                            # Check total cap
                            total_sent = prog.get("total_sent", 0)
                            warmup_total_cap = int(settings.get("warmup_total_cap", 50))
                            if total_sent >= warmup_total_cap:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 3 for {lead['name']}: sender {email} completed warmup (reached total cap of {warmup_total_cap}).", lead["id"], campaign_id)
                                continue
                                    
                            # Check warmup days cap (14 days)
                            sent_dates = prog.get("dates", [])
                            if len(sent_dates) >= 14:
                                lead_manager.add_log("SYSTEM", f"Skipping follow-up 3 for {lead['name']}: sender {email} completed 14-day warmup.", lead["id"], campaign_id)
                                continue
                                    
                            # Check daily warmup limit
                            today_str = today_business_day_str()
                            if today_str in sent_dates:
                                day = len(sent_dates)
                            else:
                                day = len(sent_dates) + 1
                                        
                            default_schedule = {
                                "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
                                "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
                            }
                            warmup_schedule = settings.get("warmup_schedule", default_schedule)
                            daily_limit = int(warmup_schedule.get(str(day)) or warmup_schedule.get(day) or 50)
                            sent_today = prog.get("sent_today", 0)
                                    
                            if sent_today >= daily_limit:
                                continue

                    lead_manager.update_lead_status(
                        lead["id"], "Sending", "Sending Follow-up 3", 
                        f"Sending final follow-up 3 from {selected_account['email']} (no reply detected)",
                        campaign_id=campaign_id
                    )
                            
                    drafts = lead.get("email_drafts") or {}
                    draft = drafts.get("follow_up_3")
                    if not draft:
                        draft = {
                            "subject": f"Closing the loop / {lead.get('company')}",
                            "body": f"Hi {lead.get('name', 'there')},\n\nI haven't heard back, so I'll assume that growing your database isn't a priority for {lead.get('company')} right now.\n\nBest,\n[Sender Name]"
                        }
                    subject = fill_sender_name(draft["subject"], selected_account)
                    add_sig, add_logo = _template_options(lead, c)
                    body = apply_sender_signature(draft["body"], selected_account, as_written=_as_written(c) and not add_sig)
                            
                    try:
                        sent_real = send_campaign_email(selected_account, lead, campaign_id, subject, body, include_logo=add_logo)
                        if sent_real:
                            details = f"Final Follow-up 3 sent via SMTP to {lead['email']} (Sender: {selected_account['email']})"
                        else:
                            details = f"[SIMULATED] Final Follow-up 3 sent to {lead['email']} (Sender: {selected_account['email']})"
                                    
                        new_history = list(lead["history"]) + [{
                            "timestamp": now.isoformat(),
                            "action": "Email Sent (Follow-up 3 / Close)",
                            "details": details + f"\nSubject: {subject}"
                        }]
                        lead_manager.update_lead_sent_state(
                            lead["id"], "Follow_Up_3_Sent", now.isoformat(), 4, new_history,
                            sender_account_id=selected_account["id"], campaign_id=campaign_id
                        )
                        _note_sent(warmup_progress, selected_account.get("email"))
                        lead_manager.add_log("INFO", f"Sent final follow-up 3 to {lead['name']} ({lead['company']}) from {selected_account['email']}. Campaign completed for lead.", lead["id"], campaign_id)
                        if sent_real:
                            lead_manager.log_usage_event(
                                "email_sent", campaign_id=campaign_id, sender_account_id=selected_account["id"],
                                sender_email=selected_account["email"], is_relay=classify_relay(selected_account),
                                recipient_email=lead["email"], notes="followup_3"
                            )
                                
                    except Exception as e:
                        import smtplib
                        if isinstance(e, smtplib.SMTPRecipientsRefused) and not _is_sender_block(str(e)):
                            lead_manager.update_lead_status(
                                lead["id"], "Junk", "Bounced (Immediate)", 
                                f"SMTP server refused recipient address (wrong email): {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 3 to {lead['name']} ({lead['email']}): Recipient refused. Marked as Junk.", lead["id"], campaign_id)
                        else:
                            note_mailbox_send_failure(selected_account["email"], e)
                            lead_manager.update_lead_status(
                                lead["id"], "Follow_Up_2_Sent", "Send Error",
                                f"Failed to send follow-up 3: {str(e)}",
                                campaign_id=campaign_id
                            )
                            lead_manager.add_log("ERROR", f"Failed to send follow-up 3 to {lead['name']}: {str(e)}", lead["id"], campaign_id)
                            
                    lead_processed = True
                    time.sleep(get_send_delay_seconds(settings))
                    break

        if lead_processed:
            with _worker_stats_lock:
                _worker_activity[0] += 1

def imap_reply_checker_loop():
    """
    Runs on its own independent loop/thread, decoupled from campaign_worker_loop.
    Previously this ran inside the same loop as campaign dispatch, gated by "run
    every 30s since the last check finished" -- with enough sender accounts and a
    backlog of bounces/replies, a single pass could take far longer than 30s, so
    the loop would immediately start another IMAP check instead of ever reaching
    the send-dispatch code below it, silently starving sending of any time to run
    at all. Now a slow IMAP pass can never block campaign sending.
    """
    global worker_running
    while worker_running:
        try:
            run_reply_check_pass()
        except Exception as e:
            print(f"BG worker: reply check pass failed: {e}", flush=True)
        time.sleep(30)


# One reply-check pass at a time: the background loop and the Replies tab's
# "Check now" button share this lock, so they never read the same inboxes twice
# at once.
_reply_check_lock = threading.Lock()
_reply_check_state = {"running": False, "last_started": None, "last_finished": None, "found": 0,
                      "last_found": 0, "trigger": None, "error": None}


def run_reply_check_pass(trigger: str = "auto") -> bool:
    """Reads every sender inbox once for replies and bounces. False when a pass
    is already running."""
    if not _reply_check_lock.acquire(blocking=False):
        return False
    _reply_check_state.update(running=True, found=0, trigger=trigger, error=None,
                              last_started=datetime.datetime.utcnow().isoformat() + "Z")
    try:
        _reply_check_pass_body()
    except Exception as e:
        _reply_check_state["error"] = str(e)[:300]
        raise
    finally:
        _reply_check_state.update(running=False, last_found=_reply_check_state["found"],
                                  last_finished=datetime.datetime.utcnow().isoformat() + "Z")
        _reply_check_lock.release()
    return True


def _reply_check_accounts(settings: dict) -> list:
    """Every mailbox with credentials -- switched-off ones too. A mailbox taken out of
    rotation (or whose campaign was paused / stopped) still receives replies to what it
    already sent, and those must not be lost."""
    return get_all_enabled_sender_accounts(
        {**settings, "sender_accounts": [dict(a, is_active=True) for a in settings.get("sender_accounts") or []]})


def _is_microsoft_account(account: dict) -> bool:
    smtp_server = (account.get("smtp_server") or "").lower()
    imap_server = (account.get("imap_server") or "").lower()
    return any(x in smtp_server or x in imap_server for x in ("office365", "outlook"))


_REPLIED_LEAD_STATUSES = {"Replied", "Nurture", "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Handed_to_Sales"}


def _process_inbound(account: dict, reply: dict, campaigns: list, source: str = "live") -> int:
    """Matches one inbound message (reply or bounce) to its lead(s) in every campaign --
    running, paused or finished -- updates the lead and logs it in the reply feed.
    Returns how many lead records it updated."""
    sender = reply["sender"]
    body = reply["body"] or ""
    msg_id = reply.get("message_id")
    is_bounce = reply.get("is_bounce")
    date_val = reply.get("date_val")
    subject_val = reply.get("subject") or ""
    mailbox = account.get("email")
    done = 0
    # Persistent de-dup: the reply feed (on disk) remembers every message already handled.
    # processed_message_ids below lives in memory only and is empty after every restart, so
    # on its own it let the same bounces / replies of the last few days be handled again.
    if msg_id and reply_feed.known(msg_id.strip()):
        return 0
    if is_bounce and reply_feed.DELAY_RE.search(subject_val):
        # "Delivery Status Notification (Delay)": the server is still trying -- not a bounce
        # (a Delay notice marked a good lead Junk, 2026-11-19). A real failure follows if it gives up.
        return 0

    for c in campaigns:
        campaign_id = c["id"]
        leads = lead_manager.get_leads(campaign_id=campaign_id)

        matched_lead = None
        if is_bounce:
            search_text = (subject_val + " " + body).lower()
            for lead in leads:
                # only a lead this mailbox emailed: the same address in another campaign,
                # sent from another mailbox, did not bounce
                if lead.get("email") and lead["email"].lower().strip() in search_text and _lead_sent_from(lead, account):
                    matched_lead = lead
                    break
        elif sender:
            matched_lead = next((l for l in leads if l["email"].lower().strip() == sender), None)
        elif reply.get("colleague_candidates"):
            # someone else at the lead's company answered (see colleague_match)
            matched_lead = colleague_match.pick_lead(leads, reply)

        if not matched_lead:
            continue
        lead_body = body
        if not is_bounce and not sender and reply.get("from_email"):
            lead_body = colleague_match.note(reply["from_email"], matched_lead.get("email") or "") + body
        if is_bounce and matched_lead.get("status") in ("Junk", "Blocked"):
            continue   # already marked: a re-read bounce must not log / count again
        if not is_bounce and date_val and matched_lead.get("status") in _REPLIED_LEAD_STATUSES:
            # a reply no newer than one we already recorded for this lead is the same reply re-read
            recorded = [parse_dt_to_utc(r.get("timestamp")) for r in matched_lead.get("replies") or []]
            if any(t and t >= date_val for t in recorded):
                continue
        if source != "live":
            # A deep scan re-reads old mail: only act on what the agent never recorded
            if reply_feed.known(reply_feed.message_key(msg_id, matched_lead.get("email") or "", subject_val, date_val)):
                continue
            if matched_lead.get("status") in _REPLIED_LEAD_STATUSES or (is_bounce and matched_lead.get("status") == "Junk"):
                continue

        # Deduplicate
        already_processed = False
        with lead_manager.lock:
            campaign_obj = lead_manager.state["campaigns"].get(campaign_id)
            if campaign_obj:
                if "processed_message_ids" not in campaign_obj:
                    campaign_obj["processed_message_ids"] = []
                if msg_id:
                    if msg_id in campaign_obj["processed_message_ids"]:
                        already_processed = True
                    else:
                        campaign_obj["processed_message_ids"].append(msg_id)

        if already_processed:
            continue

        # Verify dates
        last_sent_str = matched_lead.get("last_sent_time")
        if not last_sent_str:
            continue
        # Only mail from before our FIRST email to this lead is old news. Comparing
        # with the LAST send lost every reply that arrived shortly before a
        # follow-up went out (it then looked "older than our last email" forever).
        first_sent_str = next((h.get("timestamp") for h in matched_lead.get("history") or []
                               if str(h.get("action", "")).startswith("Email Sent")), None)
        first_sent_dt = parse_ist_to_utc(first_sent_str or last_sent_str)
        if first_sent_dt and date_val and date_val <= first_sent_dt:
            continue

        # a reply in another language is translated to English once, here (stored with the reply)
        translation = None if is_bounce else reply_translation(lead_body, matched_lead)
        feed = dict(kind=reply_feed.kind_of(is_bounce, subject_val, lead_body), source=source, campaign=c, lead=matched_lead,
                    mailbox=mailbox, subject=subject_val, body=lead_body, received=date_val, message_id=msg_id or "",
                    folder=reply.get("folder") or "",
                    # "en" = checked, nothing to translate; NULL = translation failed, the backfill retries it
                    lang=None if is_bounce else ("en" if not translation else (translation["lang"] if translation.get("text_en") else None)),
                    body_en=(translation or {}).get("text_en", ""))
        if is_bounce:
            # A stale/delayed bounce notification must not clobber a lead
            # that has already genuinely replied -- a human response is
            # strictly more informative than a late DSN, and overwriting
            # it silently hid several real replies from the reply count.
            if matched_lead.get("status") in _REPLIED_LEAD_STATUSES:
                continue
            if _is_sender_block(subject_val + " " + body):
                # the receiving server refused OUR mailbox (reputation / authentication), not
                # the address: note it on the lead, count it against the mailbox, keep the lead
                # "Blocked": this campaign stops emailing them (sending again only bounces again and
                # hurts the mailbox), but it is NOT Junk, so other campaigns can still reach them
                lead_manager.update_lead_status(
                    matched_lead["id"], "Blocked", "Not delivered: our mailbox was blocked",
                    f"The receiving server refused the email because of the sending mailbox ({mailbox}), not the address: "
                    f"{subject_val}\n\n{body[:250]}...", campaign_id=campaign_id)
                note_mailbox_send_failure(mailbox, Exception("blocked by the receiving server"))
                lead_manager.add_log("ERROR", f"{mailbox} was blocked by the receiving server for {matched_lead['email']} "
                                              f"(mailbox reputation / authentication, not a bad address). Marked Blocked, not Junk.",
                                     matched_lead["id"], campaign_id)
                reply_feed.record(**feed)
                done += 1
                continue
            # update_lead_status persists to SQL, unlike the old direct
            # mutation + save_state() no-op which lost bounce status on restart.
            lead_manager.update_lead_status(
                matched_lead["id"], "Junk", "Email Bounced",
                f"Delivery bounce notice: {subject_val}\n\n{body[:250]}... (Account: {mailbox})",
                campaign_id=campaign_id
            )
            lead_manager.add_log("ERROR", f"Outbound email to {matched_lead['name']} ({matched_lead['email']}) bounced. Marked as Junk. (Account: {mailbox})", matched_lead["id"], campaign_id)
        elif deliverability.is_unsubscribe_reply(subject_val, lead_body):
            # the List-Unsubscribe mailto: (subject "unsubscribe"), or a reply that only says so
            lead_manager.update_lead_status(matched_lead["id"], "Unsubscribed", "Unsubscribed (by email)",
                                            f"Asked to be removed: {subject_val}", campaign_id=campaign_id)
            lead_manager.add_log("INFO", f"{matched_lead['email']} unsubscribed by email - no more emails to them.", matched_lead["id"], campaign_id)
            feed["kind"] = "auto_reply"   # an unsubscribe request, not a reply (Gmail's one-click sends it automatically)
        elif matched_lead.get("status") == "Handed_to_Sales":
            # The Sales Agent owns this conversation now and reads the
            # same mailbox -- never answer the same customer twice.
            reply_feed.record(**feed)
            continue
        else:
            print(f"BG worker: processing reply from {matched_lead['name']} in campaign {campaign_id} ({source})", flush=True)
            # in the feed first: the AI's verdict (out-of-office or a person) then relabels this message
            feed_id = reply_feed.record(**feed)
            handle_received_reply(matched_lead, lead_body, campaign_id, is_simulated=False, to_email=mailbox,
                                  reply_meta={"message_id": msg_id, "references": reply.get("references", ""),
                                              "subject": subject_val, "translation": translation,
                                              "feed_id": feed_id, "feed_kind": feed["kind"]})
            done += 1
            continue
        reply_feed.record(**feed)
        done += 1
    return done


def _reply_check_pass_body():
        campaigns = lead_manager.get_campaigns()
        settings = lead_manager.get_settings()

        print(f"BG worker: starting IMAP check for {len(campaigns)} campaigns...", flush=True)
        all_accounts = _reply_check_accounts(settings)
        if all_accounts:
            # 1. Collect all lead emails (every campaign: paused / stopped ones still get replies)
            all_lead_emails = set()
            for c in campaigns:
                leads = lead_manager.get_leads(campaign_id=c["id"])
                for l in leads:
                    if l.get("email"):
                        all_lead_emails.add(l["email"].lower().strip())

            # our own mailboxes' domains: mail between them is never a colleague's reply
            own_domains = {colleague_match.domain_of(a.get("email") or a.get("smtp_user") or "") for a in all_accounts} - {""}

            # 2. Poll each account once
            for account in all_accounts:
                if not account.get("smtp_user") or not account.get("smtp_password"):
                    continue

                # Skip IMAP polling for Microsoft 365 / Outlook accounts since Basic Auth is disabled by Microsoft
                # (ones connected with Microsoft sign-in read their inbox over OAuth)
                if _is_microsoft_account(account) and not mail_auth.is_oauth(account):
                    continue

                if zoho_mail_api.is_connected(account):
                    # Zoho mailbox read through the Zoho Mail API (its org keeps IMAP off)
                    try:
                        real_replies = zoho_mail_api.check_replies(account, all_lead_emails, own_domains=own_domains)
                    except Exception as e:
                        print(f"Zoho API check failed for {account.get('email')}: {e}", flush=True)
                        lead_manager.add_log("ERROR", f"Zoho Mail API check failed for {account.get('email')}: {e}")
                        real_replies = []
                else:
                    real_replies = check_imap_replies(account, all_lead_emails, own_domains)
                if real_replies:
                    _reply_check_state["found"] += len(real_replies)
                    print(f"BG worker: found {len(real_replies)} replies/bounces for account {account['email']}", flush=True)

                    # 3. Match replies with campaigns
                    for reply in real_replies:
                        _process_inbound(account, reply, campaigns, "live")


# ---------------- "Check every campaign": deep read of every mailbox ----------------

_deep_scan_state = {"running": False, "days": 0, "done": 0, "total": 0, "current": "", "found": 0, "new_replies": 0,
                    "new_bounces": 0, "errors": [], "started_at": None, "finished_at": None}
_deep_scan_lock = threading.Lock()


def run_deep_reply_scan(days: int = 14) -> bool:
    """Reads EVERY message of the last `days` days in every mailbox (INBOX, Spam, All Mail)
    for every campaign's leads, and processes whatever the live checker missed exactly
    like a live reply. Nothing is marked as read."""
    if not _deep_scan_lock.acquire(blocking=False):
        return False
    st = _deep_scan_state
    st.update(running=True, days=days, done=0, total=0, current="", found=0, new_replies=0, new_bounces=0, errors=[],
              started_at=datetime.datetime.utcnow().isoformat() + "Z", finished_at=None)
    try:
        campaigns = lead_manager.get_campaigns()
        settings = lead_manager.get_settings()
        lead_emails = set()
        for c in campaigns:
            for l in lead_manager.get_leads(campaign_id=c["id"]):
                if l.get("email") and l.get("last_sent_time"):
                    lead_emails.add(l["email"].lower().strip())
        boxes, seen_users = [], set()
        own_domains = {colleague_match.domain_of(a.get("email") or a.get("smtp_user") or "")
                       for a in _reply_check_accounts(settings)} - {""}
        for a in _reply_check_accounts(settings):
            user_key = (a.get("smtp_user") or "").lower()
            # relays hand their replies to their Reply-To inbox (scanned as its own account)
            if not user_key or not a.get("smtp_password") or a.get("reply_to") or user_key in seen_users:
                continue
            if _is_microsoft_account(a) and not mail_auth.is_oauth(a):
                st["errors"].append(f"{a.get('email')}: Microsoft 365, inbox not readable (set a Reply-To to a Google / Zoho mailbox)")
                continue
            seen_users.add(user_key)
            boxes.append(a)
        st["total"] = len(boxes)
        since = datetime.datetime.utcnow() - datetime.timedelta(days=days)
        for a in boxes:
            st["current"] = a.get("email")
            try:
                if zoho_mail_api.is_connected(a):
                    found = zoho_mail_api.check_replies(a, lead_emails, days=days, own_domains=own_domains)
                else:
                    host = a.get("imap_server") or get_imap_server_from_smtp(a.get("smtp_server") or "")
                    found = reply_feed.deep_read_imap(host, int(a.get("imap_port") or 993), a["smtp_user"],
                                                      a["smtp_password"], lead_emails, since, own_domains=own_domains)
            except Exception as e:
                st["errors"].append(f"{a.get('email')}: {str(e)[:160]}")
                found = []
            st["found"] += len(found)
            for r in found:
                try:
                    n = _process_inbound(a, r, campaigns, "deep_scan")
                except Exception as e:
                    print(f"deep scan: could not process a message for {a.get('email')}: {e}", flush=True)
                    continue
                if n:
                    st["new_bounces" if r.get("is_bounce") else "new_replies"] += 1
            st["done"] += 1
        lead_manager.add_log("INFO", f"Check every campaign ({days} days): {st['new_replies']} missed repl"
                                     f"{'y' if st['new_replies'] == 1 else 'ies'} and {st['new_bounces']} missed bounce(s) recovered "
                                     f"from {st['total']} mailboxes.")
    finally:
        st.update(running=False, current="", finished_at=datetime.datetime.utcnow().isoformat() + "Z")
        _deep_scan_lock.release()
    return True


def verification_worker_loop():
    """Sends the actual probe emails for email-verification batches. Deliberately
    a separate loop from campaign_worker_loop: no send-window/weekday gate (runs
    any time), and its per-mailbox daily count is tracked entirely inside
    email_verifier.py, never touching the real campaigns' 50/day cap."""
    global verification_worker_running
    while verification_worker_running:
        try:
            batches = email_verifier.get_batches()
            settings = lead_manager.get_settings()
            accounts_by_id = {a["id"]: a for a in not_frozen(get_sendable_accounts(get_all_enabled_sender_accounts(settings)))}

            for batch in batches:
                if not batch["is_running"]:
                    continue
                sender_ids = [sid for sid in batch["sender_account_ids"] if sid in accounts_by_id]
                if not sender_ids:
                    continue

                pending = email_verifier.get_pending_emails(batch["id"], limit=25)
                for row in pending:
                    domain = row["email"].rsplit("@", 1)[-1] if "@" in row["email"] else ""
                    if domain and not email_verifier.has_mail_server(domain):
                        # Domain has no MX (or fallback A) record at all -- it could
                        # never receive mail, so don't waste a real send attempt or
                        # any mailbox's daily quota confirming that.
                        email_verifier.update_email_status(
                            row["id"], "Junk", reason=f"Domain '{domain}' has no valid mail server (no MX/A record).",
                            mark_sent=True
                        )
                        continue

                    account = None
                    for sid in sender_ids:
                        acc = accounts_by_id[sid]
                        if email_verifier.get_sent_count_today(acc["email"]) < batch["daily_limit_per_sender"]:
                            account = acc
                            break
                    if not account:
                        # Every ticked mailbox for this batch is at today's cap --
                        # move on to the next batch instead of busy-looping here.
                        break

                    msg_id = f"<verify-{row['id']}@go4database.in>"
                    try:
                        send_email_via_smtp(account, row["email"], email_verifier.VERIFY_SUBJECT, email_verifier.VERIFY_BODY, message_id=msg_id)
                        email_verifier.update_email_status(
                            row["id"], "Valid", sent_via_account=account["email"], message_id=msg_id, mark_sent=True
                        )
                    except smtplib.SMTPRecipientsRefused as e:
                        email_verifier.update_email_status(
                            row["id"], "Junk", reason=f"SMTP server refused recipient address: {e}",
                            sent_via_account=account["email"], mark_sent=True
                        )
                    except Exception as e:
                        email_verifier.update_email_status(row["id"], "Junk", reason=f"Send failed: {e}", sent_via_account=account["email"], mark_sent=True)
                    time.sleep(max(0, batch.get("send_delay_seconds", 5)))
        except Exception as loop_err:
            print(f"verification_worker_loop error: {loop_err}", flush=True)
        time.sleep(5)


def verification_bounce_checker_loop():
    """Independent bounce scan for verification sends. Reuses check_imap_replies()
    (a generic, side-effect-free IMAP scan) but never touches lead_manager/campaign
    state -- results are only ever written into email_verifier.py's own tables."""
    global verification_worker_running
    while verification_worker_running:
        try:
            valid_emails = email_verifier.get_valid_emails_awaiting_bounce()
            if valid_emails:
                addr_set = {e["email"] for e in valid_emails}
                settings = lead_manager.get_settings()
                accounts_used = {e["sent_via_account"] for e in valid_emails if e.get("sent_via_account")}
                accounts_by_email = {a["email"]: a for a in get_all_enabled_sender_accounts(settings)}
                for acc_email in accounts_used:
                    account = accounts_by_email.get(acc_email)
                    if not account:
                        continue
                    results = check_imap_replies(account, addr_set)
                    for r in results:
                        if not r.get("is_bounce"):
                            continue
                        search_text = ((r.get("subject") or "") + " " + (r.get("body") or "")).lower()
                        for addr in addr_set:
                            if addr in search_text:
                                email_verifier.mark_bounced_by_email(addr, f"Delivery bounce notice: {(r.get('subject') or '')[:150]}")
        except Exception as loop_err:
            print(f"verification_bounce_checker_loop error: {loop_err}", flush=True)
        time.sleep(30)


def warmup_pool_sender_loop():
    """Sends the actual warmup emails for isolated warmup runs. Entirely
    separate from campaign_worker_loop: no send-window/weekday gate (runs any
    time), and every counter (per-account daily cap, per-account day number)
    lives inside warmup_pool.py, never touching the real campaigns' global
    daily_limit or account rotation."""
    global warmup_pool_worker_running
    while warmup_pool_worker_running:
        try:
            runs = warmup_pool.get_runs()
            settings = lead_manager.get_settings()
            accounts_by_email = {a["email"]: a for a in get_all_enabled_sender_accounts(settings)}

            for run in runs:
                if not run["is_running"]:
                    continue
                sender_emails = [e for e in run["sender_account_ids"] if e in accounts_by_email]
                if not sender_emails:
                    continue

                pending = warmup_pool.get_pending_run_leads(run["id"], limit=25)
                for run_lead in pending:
                    account_email = None
                    # Round-robin starting from the run's stored rotation index, not
                    # always from sender_emails[0] -- starting from 0 every time meant
                    # whichever account happened to be first in the list absorbed
                    # nearly all volume (it's rare for a small pool to actually push
                    # it to its day-cap), starving every other ticked mailbox, which
                    # could then sit unsent for days despite having plenty of headroom.
                    n = len(sender_emails)
                    rot_idx = run.get("rotation_index", 0) % n
                    for i in range(n):
                        candidate = sender_emails[(rot_idx + i) % n]
                        day_num = warmup_pool.get_account_day_number(run["id"], candidate)
                        day_cap = run["daily_cap_schedule"].get(str(day_num)) or run["daily_cap_schedule"].get(min(day_num, 14)) or 50
                        if warmup_pool.get_account_sent_today(run["id"], candidate) < int(day_cap):
                            account_email = candidate
                            new_rot_idx = ((rot_idx + i) + 1) % n
                            warmup_pool.set_run_rotation_index(run["id"], new_rot_idx)
                            run["rotation_index"] = new_rot_idx
                            break
                    if not account_email:
                        # Every ticked mailbox for this run is at today's cap for its
                        # current day-in-schedule -- move to the next run.
                        break

                    account = accounts_by_email[account_email]
                    drafts = json.loads(run_lead["drafts"])
                    stage = run_lead["stage"]
                    draft = drafts.get(stage)
                    if not draft:
                        warmup_pool.mark_run_lead_junk(run_lead["id"], f"Missing drafted content for stage {stage}")
                        continue

                    msg_id = f"<warmup-{run_lead['id']}-{stage}@go4database.in>"
                    try:
                        send_email_via_smtp(account, run_lead["email"], draft["subject"], draft["body"], message_id=msg_id)
                        warmup_pool.record_send(run["id"], run_lead, account_email, stage)
                    except smtplib.SMTPRecipientsRefused as e:
                        warmup_pool.mark_run_lead_junk(run_lead["id"], f"SMTP server refused recipient address: {e}")
                    except Exception as e:
                        # Transient failure (network/DNS hiccup, temporary SMTP error, etc.) --
                        # do NOT mark Junk, just log and leave Pending so it retries next cycle.
                        print(f"warmup_pool_sender_loop: transient send error for {run_lead['email']}: {e}", flush=True)
                    time.sleep(max(0, run["send_delay_seconds"]))
        except Exception as loop_err:
            print(f"warmup_pool_sender_loop error: {loop_err}", flush=True)
        time.sleep(5)


def warmup_pool_bounce_checker_loop():
    """Independent bounce scan for warmup sends. Reuses check_imap_replies()
    (a generic, side-effect-free IMAP scan) but never touches lead_manager/
    campaign state -- results are only ever written into warmup_pool.py's own
    tables."""
    global warmup_pool_worker_running
    while warmup_pool_worker_running:
        try:
            runs = warmup_pool.get_runs()
            settings = lead_manager.get_settings()
            accounts_by_email = {a["email"]: a for a in get_all_enabled_sender_accounts(settings)}

            for run in runs:
                if not run["is_running"]:
                    continue
                with warmup_pool._lock:
                    conn = warmup_pool._get_conn()
                    pending_rows = conn.execute(
                        "SELECT id, email FROM run_leads WHERE run_id = ? AND status = 'Pending' AND assigned_account IS NOT NULL",
                        (run["id"],)
                    ).fetchall()
                    conn.close()
                if not pending_rows:
                    continue
                addr_to_lead = {r["email"]: r["id"] for r in pending_rows}
                addr_set = set(addr_to_lead.keys())

                for account_email in run["sender_account_ids"]:
                    account = accounts_by_email.get(account_email)
                    if not account:
                        continue
                    results = check_imap_replies(account, addr_set)
                    for r in results:
                        if not r.get("is_bounce"):
                            continue
                        search_text = ((r.get("subject") or "") + " " + (r.get("body") or "")).lower()
                        for addr in addr_set:
                            if addr in search_text and addr in addr_to_lead:
                                warmup_pool.mark_run_lead_junk(
                                    addr_to_lead[addr], f"Delivery bounce notice: {(r.get('subject') or '')[:150]}"
                                )
        except Exception as loop_err:
            print(f"warmup_pool_bounce_checker_loop error: {loop_err}", flush=True)
        time.sleep(30)


# Set when a campaign is started, restarted or its sending hours change, so the send
# loop doesn't sit out the rest of its one-minute idle wait before noticing.
_WORKER_WAKE = threading.Event()


def _wake_sender():
    _WORKER_WAKE.set()


def _campaign_has_room(campaign: dict, settings: dict, warmup_progress: dict) -> bool:
    """Can any mailbox this campaign may use send another email today?"""
    allowed = {e.strip().lower() for e in (campaign.get("allowed_emails") or "").split(",") if e.strip()}
    for a in not_frozen(get_sendable_accounts(get_all_enabled_sender_accounts(settings))):
        e = (a.get("email") or "").lower().strip()
        if allowed and e not in allowed:
            continue
        if is_account_exhausted_today(e):
            continue
        if int((warmup_progress.get(e) or {}).get("sent_today", 0)) < int(a.get("daily_cap") or 50):
            return True
    return False


def campaign_worker_loop():
    """Supervisor: runs the send loop and restarts it if a pass raises. The loop used
    to be a bare thread target, so ONE uncaught exception (a race on shared state,
    a malformed timestamp) ended sending for every campaign until a manual restart,
    with nothing in the UI to say so."""
    import traceback
    failures = 0
    while worker_running:
        try:
            _campaign_worker_loop_inner()
            return
        except Exception as exc:
            failures += 1
            wait = min(5 * failures, 60)
            print(f"[campaign_worker_loop] crashed (#{failures}): {exc!r} -- restarting in {wait}s", flush=True)
            traceback.print_exc()
            try:
                lead_manager.add_log("ERROR", f"Send loop hit an error ({type(exc).__name__}: {exc}) and was restarted automatically.")
            except Exception:
                pass
            time.sleep(wait)


def _parse_hhmm_to_minutes(value: Optional[str], default: int) -> int:
    """Parses a "HH:MM" string (as sent by an <input type="time"> field) into
    minutes since midnight. Falls back to `default` for anything missing or
    malformed rather than raising -- a bad schedule input should never be
    able to crash campaign creation."""
    if not value:
        return default
    try:
        h, m = value.strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return default


def _campaign_window_open(campaign: dict) -> bool:
    """Per-campaign send-window gate. Each campaign now carries its own
    schedule_timezone / schedule_from_minutes / schedule_to_minutes /
    schedule_days (set at import time, see the Schedule fields on the Import
    tab) instead of every campaign sharing one hardcoded global rule. A
    campaign that hasn't customized these (including every campaign created
    before this feature existed) gets defaults that reproduce the exact old
    global rule: Asia/Kolkata, 18:30-00:30, Monday-Saturday -- so nothing
    already running changes behavior. "Instant" in the UI is just a from/to
    of 00:00-24:00, not a separate code path, so there's only ever one
    gating mechanism to reason about."""
    tz_name = campaign.get("schedule_timezone") or "Asia/Kolkata"
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        tz = IST
    now_local = datetime.datetime.now(tz)

    days = campaign.get("schedule_days") or ["mon", "tue", "wed", "thu", "fri", "sat"]
    if _DAY_CODES[now_local.weekday()] not in days:
        return False

    from_min = campaign.get("schedule_from_minutes")
    to_min = campaign.get("schedule_to_minutes")
    from_min = 18 * 60 + 30 if from_min is None else from_min
    to_min = 30 if to_min is None else to_min
    minutes_now = now_local.hour * 60 + now_local.minute
    if from_min <= to_min:
        return from_min <= minutes_now < to_min
    else:
        # Crosses midnight (e.g. 18:30 -> 00:30 the next day).
        return minutes_now >= from_min or minutes_now < to_min


def _campaign_worker_loop_inner():
    global worker_running
    lead_manager.add_log("SYSTEM", "Campaign background worker thread started.")
    logged_global_limit = {} # campaign_id -> last_logged_date string (YYYY-MM-DD)
    logged_window_open = {} # campaign_id -> last_logged_date string (YYYY-MM-DD) this campaign's window opened

    while worker_running:
        campaigns = lead_manager.get_campaigns()
        settings = lead_manager.get_settings()

        # PRIORITY_FINISH_CAMPAIGN_IDS: an explicit, narrow exception -- these
        # specific campaigns keep sending even outside their own schedule,
        # per direct request (2026-09-01) to push them to completion
        # regardless. Temporary by nature (tied to these 3 campaigns
        # specifically, not a general bypass) -- clear this set once they're done.
        campaigns_to_process = []
        for c in campaigns:
            if c["id"] in PRIORITY_FINISH_CAMPAIGN_IDS:
                campaigns_to_process.append(c)
                continue
            if _campaign_window_open(c):
                campaigns_to_process.append(c)
                tz_name = c.get("schedule_timezone") or "Asia/Kolkata"
                try:
                    today_str = datetime.datetime.now(zoneinfo.ZoneInfo(tz_name)).date().isoformat()
                except Exception:
                    today_str = datetime.datetime.now(IST).date().isoformat()
                if logged_window_open.get(c["id"]) != today_str:
                    lead_manager.add_log("SYSTEM", f"Send window open for '{c['name']}': starting today's sending.", campaign_id=c["id"])
                    logged_window_open[c["id"]] = today_str

        if not campaigns_to_process:
            # Nothing eligible to run this pass (every campaign is either
            # outside its own days/window, or there simply are no campaigns) --
            # recheck in a minute instead of polling every 0.2s for nothing -- or at once
            # when a campaign is started / its hours change (_wake_sender).
            _WORKER_WAKE.wait(60)
            _WORKER_WAKE.clear()
            continue

        # Computed once per pass instead of once per lead/per stage/per campaign --
        # these two used to re-scan every lead's full history across all campaigns
        # from scratch on every single eligibility check, which meant up to 4x per
        # lead, times every campaign, times 12 concurrent campaign threads, all
        # fighting over the GIL for the same recomputation on every ~2s pass. That
        # was the actual cause of sends lagging and campaigns not finishing their
        # daily quota within the send window, not the limits themselves.
        pass_now = now_ist_naive()
        pc = _progress_cache
        if (pc["progress"] is None or time.time() - pc["at"] >= PROGRESS_RECALC_SECONDS
                or pc["day"] != (pass_now.date(), today_business_day_str())):
            g = sum(1 for c_temp in campaigns for l in lead_manager.get_leads(campaign_id=c_temp["id"])
                    for h in l.get("history", []) if h.get("action", "").startswith("Email Sent")
                    and datetime.datetime.fromisoformat(h.get("timestamp", "2000-01-01")).date() == pass_now.date())
            prog = calculate_warmup_progress(lead_manager.state)
            with _worker_stats_lock:
                pc.update(at=time.time(), day=(pass_now.date(), today_business_day_str()), progress=prog)
                pc["global"] = g
                _sends_since_calc[0] = 0
        with _worker_stats_lock:
            sent_today_global = pc["global"] + _sends_since_calc[0]
        warmup_progress = pc["progress"]

        # A brand-new lead's first email matters more than a follow-up running a
        # day late -- if any running REAL campaign still has un-sent initial
        # pitches waiting, every real campaign skips follow-ups this pass so the
        # shared account pool's remaining daily capacity goes toward getting
        # those first emails out today instead. Scoped to "real" campaigns only
        # -- a warmup campaign's Ready backlog doesn't count here, since warmup
        # pools are *designed* to always have a large standing backlog (that's
        # what the slow ramp-up throttle is) and would otherwise permanently
        # starve every real campaign's follow-ups for as long as it keeps running.
        automation_mode = settings.get("automation_mode", False)
        pause_followups = False
        open_ids = {c_["id"] for c_ in campaigns_to_process}
        for c_temp in campaigns:
            if not c_temp.get("is_running", False) or c_temp.get("campaign_type") != "real":
                continue
            # only first emails that can actually go out now hold the follow-ups back: a campaign
            # outside its hours, or whose mailboxes are all full / broken, must not freeze every
            # other campaign's follow-ups (2 stuck first emails held 2,000+ follow-ups, 2026-11-19)
            if c_temp["id"] not in open_ids or not _campaign_has_room(c_temp, settings, warmup_progress):
                continue
            for l in lead_manager.get_leads(campaign_id=c_temp["id"]):
                if l["status"] == "Ready" and (automation_mode or l.get("is_approved", False)):
                    pause_followups = True
                    break
            if pause_followups:
                break

        # Bounce guard (2026-11-24): a list that bounces a lot burns every mailbox
        # it touches. A real campaign above bounce_pause_percent (default 5) of
        # at least 100 emailed leads is paused and says why; Start resumes it.
        limit = float(settings.get("bounce_pause_percent", 5) or 0)
        if limit > 0:
            keep = []
            for c in campaigns_to_process:
                if c.get("campaign_type") == "real" and c.get("is_running"):
                    emailed, bounced, _ = deliverability.bounce_rate(lead_manager.get_leads(campaign_id=c["id"]))
                    # counted from the last Start: pressing Start after a pause gives the list a fresh look
                    base_e, base_b = (c.get("bounce_base") or [0, 0])[:2]
                    emailed, bounced = emailed - int(base_e), bounced - int(base_b)
                    pct = bounced * 100.0 / emailed if emailed > 0 else 0.0
                    if emailed >= 100 and pct > limit:
                        lead_manager.set_campaign_running(False, campaign_id=c["id"])
                        lead_manager.add_log("ERROR", f"Paused '{c['name']}': {bounced} of {emailed} emails bounced ({pct:.1f}%, the limit is {limit:g}%). "
                                                      f"A list that bounces this much puts every mailbox in spam - clean the list (Email Verifier), then press Start.",
                                             None, c["id"])
                        continue
                keep.append(c)
            campaigns_to_process = keep

        with _worker_stats_lock:
            _worker_activity[0] = 0
        campaign_threads = []
        for c in campaigns_to_process:
            t = threading.Thread(target=process_one_campaign, args=(c, campaigns, settings, logged_global_limit, sent_today_global, warmup_progress, pause_followups), daemon=True)
            t.start()
            campaign_threads.append(t)
        for t in campaign_threads:
            t.join()

        # Nothing was sent or drafted this pass (e.g. tonight's follow-ups aren't due yet):
        # rest instead of re-checking every lead 5 times a second. New work is picked up
        # within IDLE_PASS_SLEEP_SECONDS.
        with _worker_stats_lock:
            idle = _worker_activity[0] == 0
        if idle:
            time.sleep(IDLE_PASS_SLEEP_SECONDS)
            continue

        # Poll every 0.2 seconds for outbound eligibility (was 2s) -- each pass sends
        # at most one lead per campaign, so this interval directly caps that
        # campaign's real throughput; tightened for a one-off push to clear a large
        # backlog before the send window closes. Real SMTP connect/login overhead
        # and each provider's own rate limits (independent of this setting -- see
        # the Gmail 550 "Daily user sending limit exceeded" rejections on the
        # guest post agent this same evening) are the actual floor underneath this.
        time.sleep(0.2)

def recover_interrupted_leads():
    """
    A server restart (or crash) leaves no chance for a lead mid-"Sending" or
    mid-"Analyzing" to ever finish -- its in-memory thread is just gone. Nothing
    auto-retries those statuses, so without this they sit stuck forever (found
    leads stuck for 21-24 hours this way). Since a fresh process start guarantees
    any such in-flight operation was interrupted, reset them to a retryable state
    once at startup instead of requiring manual recovery each time.
    """
    recovered_sending = 0
    recovered_analyzing = 0
    for c in lead_manager.get_campaigns():
        campaign_id = c["id"]
        for lead in lead_manager.get_leads(campaign_id=campaign_id):
            if lead["status"] == "Sending":
                lead_manager.update_lead_status(
                    lead["id"], "Ready", "Recovered after restart",
                    "Was stuck in Sending status when the server restarted (interrupted mid-send); reset to Ready for a clean retry.",
                    campaign_id=campaign_id
                )
                recovered_sending += 1
            elif lead["status"] == "Analyzing":
                lead_manager.update_lead_status(
                    lead["id"], "Pending", "Recovered after restart",
                    "Was stuck in Analyzing status when the server restarted (interrupted mid-analysis); reset to Pending for a clean retry.",
                    campaign_id=campaign_id
                )
                recovered_analyzing += 1
    if recovered_sending or recovered_analyzing:
        print(f"Startup recovery: reset {recovered_sending} stuck 'Sending' and {recovered_analyzing} stuck 'Analyzing' leads.", flush=True)

def _clear_stale_start_dates():
    # Scheduled starts were never read by the worker (get_campaigns didn't return start_date),
    # so past dates are stale: clear them instead of suddenly starting old paused campaigns.
    try:
        for c in lead_manager.get_campaigns():
            sd = c.get("start_date")
            if not sd or c.get("is_running"):
                continue
            try:
                past = scheduled_start_utc(sd) <= datetime.datetime.now(datetime.timezone.utc)
            except Exception:
                past = True
            if past:
                lead_manager.set_campaign_start_date(c["id"], None)
                lead_manager.add_log("SYSTEM", f"Scheduled start {sd} had already passed; schedule cleared (start it by hand).", None, c["id"])
    except Exception as e:
        print(f"start-date cleanup failed: {e}", flush=True)



@app.on_event("startup")
def startup_event():
    global worker_thread, imap_worker_thread, worker_running
    global verification_worker_thread, verification_bounce_thread, verification_worker_running
    global warmup_pool_worker_thread, warmup_pool_bounce_thread, warmup_pool_worker_running
    recover_interrupted_leads()
    _clear_stale_start_dates()   # before the worker starts, or it would act on them first
    worker_running = True
    worker_thread = threading.Thread(target=campaign_worker_loop, daemon=True)
    worker_thread.start()
    imap_worker_thread = threading.Thread(target=imap_reply_checker_loop, daemon=True)
    imap_worker_thread.start()
    threading.Thread(target=tracking_sync_loop, daemon=True).start()
    threading.Thread(target=translation_backfill_loop, daemon=True, name="translation-backfill").start()

    email_verifier.init_db()
    verification_worker_running = True
    verification_worker_thread = threading.Thread(target=verification_worker_loop, daemon=True)
    verification_worker_thread.start()
    verification_bounce_thread = threading.Thread(target=verification_bounce_checker_loop, daemon=True)
    verification_bounce_thread.start()

    # The old lead-pool "warmup" (sales sequences to real leads) is retired: its
    # data stays in warmup_pool.db but its sender no longer runs. Real warmup is
    # the mailbox-to-mailbox network below (OFF until switched on in the UI).
    warmup_pool.init_db()
    warmup_network.configure(lambda: _mailbox_list(lead_manager.get_settings()), get_imap_server_from_smtp)
    mail_auth.configure(lead_manager.get_settings, _oauth_find_account, _oauth_save_refresh_token)
    warmup_network.start()
    pool_client.start()   # the shared warmup pool, when this agent is part of the email platform
    inbox_test.init_db()
    inbox_test.configure(lambda: _mailbox_list(lead_manager.get_settings()), _inbox_test_send)
    spam_monitor.configure(lambda: _mailbox_list(lead_manager.get_settings()))
    spam_monitor.start()

    # Reply feed (Replies & Alerts tab): first run fills it from replies already on the leads
    def _feed_init():
        try:
            reply_feed.init_db()
            with lead_manager.lock:
                camps = [{"id": cid, "name": c.get("name"), "leads": list(c.get("leads") or [])}
                         for cid, c in lead_manager.state.get("campaigns", {}).items()]
            n = reply_feed.backfill(camps)
            if n:
                print(f"Reply feed: {n} earlier replies / bounces added from lead history", flush=True)
            fixed = reply_feed.clean_up_once({(c["id"], l.get("id")): l.get("status") for c in camps for l in c["leads"]})
            if fixed:
                print(f"Reply feed clean-up: {fixed['removed']} duplicate copies removed, "
                      f"{fixed['relabelled']} automatic messages relabelled", flush=True)
        except Exception as e:
            print(f"Reply feed init failed: {e}", flush=True)
    threading.Thread(target=_feed_init, daemon=True).start()

@app.on_event("shutdown")
def shutdown_event():
    global worker_running, verification_worker_running, warmup_pool_worker_running
    worker_running = False
    verification_worker_running = False
    warmup_pool_worker_running = False

# Auth and User Management Routes
class LoginPayload(BaseModel):
    email: Optional[str] = None
    username: Optional[str] = None
    password: str

class UserPayload(BaseModel):
    name: str
    email: Optional[str] = None
    username: Optional[str] = None
    password: str
    role: str
    permissions: Optional[List[str]] = []

class AssignLeadPayload(BaseModel):
    assigned_to: Optional[str] = None

def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()

def verify_password(stored: str, provided: str) -> bool:
    """Verifies against a bcrypt hash; falls back to a plain-string comparison
    for any account not yet migrated (see scripts/hash_existing_passwords.py),
    so this never locks anyone out mid-migration."""
    if stored and stored.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            return bcrypt.checkpw(provided.encode(), stored.encode())
        except Exception:
            return False
    return stored == provided

@app.post("/api/auth/login")
def auth_login(payload: LoginPayload):
    email = payload.email or payload.username
    password = payload.password
    
    if not email:
        raise HTTPException(status_code=422, detail="Email or username is required")
        
    # Standardize input for default admin
    if email.lower() in ("admin", "admin@admin.com"):
        target_email = "admin@admin.com"
    else:
        target_email = email
    
    users = lead_manager.state.get("users", [])
    user = next((u for u in users if (
        u.get("email") == target_email or 
        u.get("username") == target_email or 
        u.get("email") == email or 
        u.get("username") == email
    ) and verify_password(u["password"], password)), None)
    
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return _open_session(user)


def _open_session(user: dict) -> dict:
    token = str(uuid.uuid4())
    active_sessions[token] = user

    perms = user.get("permissions", [])
    if user.get("role") == "Admin":
        perms = ["sessions", "overview", "import", "inbox", "leads", "hot-leads", "replies", "agent-training", "hyper-agent", "email-preview", "warmup", "settings"]
        
    return {
        "status": "success",
        "token": token,
        "user": {
            "id": user["id"],
            "name": user["name"],
            "email": user.get("email") or user.get("username"),
            "role": user["role"],
            "permissions": perms
        }
    }

# --- General Solution (general_solution/): settings for an isolated instance ---
# SOLUTION_NAME set = this process is one solution of the General Solution
# control panel, not the main Go4Database Email Agent.
SOLUTION_NAME = os.getenv("SOLUTION_NAME", "").strip()
CONTROL_SECRET = os.getenv("CONTROL_SECRET", "")


class SSOPayload(BaseModel):
    token: str


def _verify_control_token(token: str, purpose: str) -> None:
    """A token "<expiry>.<hmac>" signed by the control panel with CONTROL_SECRET,
    valid for at most two minutes and only for `purpose`."""
    import hmac, hashlib
    if not CONTROL_SECRET:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        exp_str, sig = token.split(".", 1)
        exp = int(exp_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid token")
    expected = hmac.new(CONTROL_SECRET.encode(), f"{purpose}:{exp}".encode(), hashlib.sha256).hexdigest()
    now = time.time()
    if not (now <= exp <= now + 120) or not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="Expired or invalid token")


def _solution_admin() -> dict:
    admin = next((u for u in lead_manager.state.get("users", []) if u.get("role") == "Admin"), None)
    if not admin:
        raise HTTPException(status_code=404, detail="No admin user")
    return admin


@app.post("/api/auth/sso")
def auth_sso(payload: SSOPayload):
    """The control panel's "Open" button: opens a session as this solution's admin."""
    _verify_control_token(payload.token, "sso")
    return _open_session(_solution_admin())


class ControlPasswordPayload(BaseModel):
    token: str
    new_password: str


@app.post("/api/auth/control-reset-password")
def auth_control_reset_password(payload: ControlPasswordPayload):
    """The control panel's "Reset password" button (main admin only)."""
    _verify_control_token(payload.token, "reset")
    if len(payload.new_password) < 10:
        raise HTTPException(status_code=400, detail="Password too short")
    admin = dict(_solution_admin())
    admin["password"] = hash_password(payload.new_password)
    lead_manager.add_user(admin)
    for tok, u in list(active_sessions.items()):   # old logins of this user end
        if u.get("id") == admin["id"]:
            active_sessions.pop(tok, None)
    return {"status": "success", "email": admin.get("email")}


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(get_current_user)):
    perms = user.get("permissions", [])
    if user.get("role") == "Admin":
        perms = ["sessions", "overview", "import", "inbox", "leads", "hot-leads", "replies", "agent-training", "hyper-agent", "email-preview", "warmup", "settings"]
        
    return {
        "id": user["id"],
        "name": user["name"],
        "email": user.get("email") or user.get("username"),
        "role": user["role"],
        "permissions": perms
    }

@app.post("/api/auth/logout")
def auth_logout(x_session_token: Optional[str] = Header(None), token: Optional[str] = None):
    tok = x_session_token or token
    if tok in active_sessions:
        del active_sessions[tok]
    return {"status": "success"}

class ChangePasswordPayload(BaseModel):
    current_password: str
    new_password: str


class SetPasswordPayload(BaseModel):
    new_password: str


def _stored_user(user_id: str) -> dict:
    u = next((x for x in lead_manager.state.get("users", []) if x.get("id") == user_id), None)
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    return dict(u)


def _check_new_password(pw: str):
    if len(pw or "") < 10:
        raise HTTPException(status_code=400, detail="Use a new password of at least 10 characters.")
    if len(pw) > 200:
        raise HTTPException(status_code=400, detail="That password is too long.")


def _end_sessions(user_id: str, keep: Optional[str] = None):
    for tok, u in list(active_sessions.items()):
        if u.get("id") == user_id and tok != keep:
            active_sessions.pop(tok, None)


@app.post("/api/auth/change-password")
def auth_change_password(payload: ChangePasswordPayload, user: dict = Depends(get_current_user),
                         x_session_token: Optional[str] = Header(None), token: Optional[str] = None):
    """Anyone logged in changes their own password (2026-11-27). Their other logins end;
    this one stays."""
    stored = _stored_user(user["id"])
    if not verify_password(stored.get("password") or "", payload.current_password):
        raise HTTPException(status_code=400, detail="Your current password is wrong.")
    _check_new_password(payload.new_password)
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="Choose a password different from the current one.")
    stored["password"] = hash_password(payload.new_password)
    lead_manager.add_user(stored)
    _end_sessions(stored["id"], keep=x_session_token or token)
    return {"status": "success"}


@app.post("/api/users/{user_id}/password")
def set_user_password(user_id: str, payload: SetPasswordPayload, user: dict = Depends(verify_admin)):
    """The admin sets a new password for a team member who forgot theirs; that person's
    logins end. (Your own: use Change password.)"""
    if user_id == user.get("id"):
        raise HTTPException(status_code=400, detail="To change your own password, use Change password.")
    stored = _stored_user(user_id)
    _check_new_password(payload.new_password)
    stored["password"] = hash_password(payload.new_password)
    lead_manager.add_user(stored)
    _end_sessions(user_id)
    return {"status": "success", "name": stored.get("name")}


@app.get("/api/users")
def list_users(user: dict = Depends(get_current_user)):
    users = lead_manager.state.get("users", [])
    # Never echo password hashes back over the API, admin or not.
    return [{"id": u["id"], "name": u["name"], "email": u.get("email") or u.get("username"), "role": u["role"], "permissions": u.get("permissions", [])} for u in users]

@app.post("/api/users/add")
def add_user(payload: UserPayload, user: dict = Depends(verify_admin)):
    email = payload.email or payload.username
    if not email:
        raise HTTPException(status_code=400, detail="Email or username is required")
        
    users = lead_manager.state.get("users", [])
    if any((u.get("email") == email or u.get("username") == email) for u in users):
        raise HTTPException(status_code=400, detail="Email/username already exists")
        
    new_user = {
        "id": "user_" + str(uuid.uuid4())[:8],
        "name": payload.name,
        "email": email,
        "password": hash_password(payload.password),
        "role": payload.role,
        "permissions": payload.permissions or []
    }

    lead_manager.add_user(new_user)
    return {"status": "success", "user": {k: v for k, v in new_user.items() if k != "password"}}

@app.post("/api/users/delete/{user_id}")
def delete_user(user_id: str, user: dict = Depends(verify_admin)):
    if user_id == "admin_user":
        raise HTTPException(status_code=400, detail="Cannot delete default admin user")
        
    users = lead_manager.state.get("users", [])
    user_to_delete = next((u for u in users if u["id"] == user_id), None)
    if not user_to_delete:
        raise HTTPException(status_code=404, detail="User not found")
        
    lead_manager.delete_user(user_id)
    # Clear active sessions
    for tok, session_user in list(active_sessions.items()):
        if session_user["id"] == user_id:
            del active_sessions[tok]
            
    return {"status": "success"}

def _lead_campaign_id(lead_id: str) -> str:
    """The campaign a lead is in: the open campaign first, else whichever has it (Hot
    Leads lists every campaign's leads, so its buttons act on any of them)."""
    active_id = lead_manager.state.get("active_campaign_id", "default")
    if lead_manager.get_lead(lead_id, campaign_id=active_id):
        return active_id
    return lead_manager.find_campaign_id_for_lead(lead_id) or active_id


@app.get("/api/hot-leads")
def hot_leads(user: dict = Depends(get_current_user)):
    """Every positive lead (interested, sample request, MQL / SQL, with Sales) in every
    campaign -- the same people the Overview counts as Opportunities."""
    out = []
    for c in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c["id"]) or []:
            if l.get("status") in _POSITIVE_STATUSES:
                row = {k: l.get(k) for k in ("id", "name", "title", "company", "email", "status", "score", "assigned_to",
                                             "company_website", "linkedin_url", "matched_segment", "replies", "last_action_date")}
                row["history"] = [h for h in l.get("history") or [] if "reply" in str(h.get("action", "")).lower()][-3:]
                row["campaign_id"], row["campaign_name"] = c["id"], c.get("name") or c["id"]
                out.append(row)
    out.sort(key=lambda r: str(r.get("last_action_date") or ""), reverse=True)
    return {"leads": out}


_SENDER_IN_DETAILS_RE = re.compile(r"Sender:\s*([^\s)]+@[^\s)]+)", re.I)


@app.get("/api/opportunities")
def opportunities(days: int = 7, kind: str = "hot", user: dict = Depends(verify_admin)):
    """kind=replies: everyone behind the Overview's Replies number (first reply in the period).
    Otherwise the hot leads behind the Overview's Opportunities number, for the same period and by
    the same rule (a person replied, and the lead is interested / sample / MQL / SQL / with
    Sales, dated by when it turned hot): which campaign, which mailbox emailed it and that
    mailbox's provider (Google, Zoho, Brevo ...)."""
    all_time = days == 0
    days = 30 if all_time else min(max(days, 1), 90)
    # by sending night, like the Overview tile (6:30 PM IST to 6:30 PM the next day)
    opp_from = (datetime.date.fromisoformat(today_business_day_str()) - datetime.timedelta(days=days - 1)).isoformat()
    night_of = lambda t: business_day_str(t.astimezone(IST).replace(tzinfo=None))
    settings = lead_manager.get_settings()
    boxes = _mailbox_list(settings)
    box_by_id = {a["id"]: a for a in boxes}
    box_by_email = {(a.get("email") or "").lower(): a for a in boxes if a.get("email")}
    camps = {c["id"]: c for c in lead_manager.get_campaigns()}
    leads = {(cid, l["id"]): l for cid in camps for l in lead_manager.get_leads(campaign_id=cid) or []}
    latest = _lead_latest_replies()
    out = []
    for lead_id, (cid, at) in _lead_first_replies().items():
        l = leads.get((cid, lead_id))
        if not l:
            continue
        if kind == "replies":
            # the Replies tile: everyone who replied, dated by their first reply (same as its count)
            hot_at = at
        else:
            wanted = {"Nurture"} if kind == "nurture" else _POSITIVE_STATUSES
            if l.get("status") not in wanted:
                continue
            hot_at = max(at, latest.get(lead_id) or at)
        if not all_time and (night_of(hot_at) < opp_from or night_of(hot_at) > today_business_day_str()):
            continue
        history = l.get("history") or []
        box = box_by_id.get(l.get("sender_account_id"))
        if not box:   # older leads: the mailbox is written in the "Email Sent" line
            for h in history:
                m = _SENDER_IN_DETAILS_RE.search(str(h.get("details", ""))) if str(h.get("action", "")).startswith("Email Sent") else None
                if m:
                    box = box_by_email.get(m.group(1).lower()) or {"email": m.group(1)}
                    break
        box = box or {}
        kept = [r for r in (l.get("replies") or []) if isinstance(r, dict) and (r.get("body_en") or r.get("body"))]
        reply = str(kept[-1].get("body_en") or kept[-1].get("body")) if kept else next(
            (str(h.get("details") or "") for h in reversed(history) if h.get("action") == "Reply Received"), "")
        reply = re.sub(r"^\[(?:REAL|SIMULATED)\] message[^:]*: ", "", reply.strip()).strip('"')
        c = camps.get(cid) or {}
        out.append({
            "id": lead_id, "name": l.get("name") or "", "email": l.get("email") or "", "company": l.get("company") or "",
            "title": l.get("title") or "", "status": l.get("status"), "assigned_to": l.get("assigned_to") or "",
            "campaign_id": cid, "campaign_name": c.get("name") or cid,
            "mailbox": box.get("email") or "", "mailbox_name": box.get("name") or "",
            "provider": box.get("provider") or ("" if not box.get("email") else "other"),
            "hot_at": hot_at.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
            "first_reply_at": at.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
            "reply": re.sub(r"\s+", " ", reply)[:280],
        })
    out.sort(key=lambda r: r["hot_at"], reverse=True)
    return {"leads": out, "days": 0 if all_time else days}


_LOOKUP_STAGES = {"Email Sent (Initial)": "Email 1", "Email Sent (Follow-up 1)": "Follow-up 1",
                  "Email Sent (Follow-up 2)": "Follow-up 2", "Email Sent (Follow-up 3 / Close)": "Follow-up 3"}
# history lines worth showing in a lead's story (the rest is "Sending..." / draft noise)
_LOOKUP_EVENT_MARKERS = ("Email Sent", "Reply Received", "Bounced", "Junk", "Campaign Restarted", "Marked ", "Manual Update",
                         "Sales Handoff", "SDR ", "Not Interested", "Wrong Contact", "OOO", "Already", "Lead Assigned", "Ingested",
                         "Send Error", "Unsubscribe")


@app.get("/api/lead-lookup")
def lead_lookup(q: str = "", user: dict = Depends(verify_admin)):
    """Find one person across every campaign ever run (by email, name or company) and show
    everything about them: which campaign(s), the template / content each got, every email
    sent (when, which stage, from which mailbox, with what subject), replies, bounces,
    restarts, and the emails as they stand now."""
    q = (q or "").strip().lower()
    if len(q) < 3:
        return {"query": q, "total": 0, "results": [], "note": "Type at least 3 letters."}
    settings = lead_manager.get_settings()
    mailbox_of = {}

    def mailbox(account_id):
        if not account_id:
            return None
        if account_id not in mailbox_of:
            acc = get_sender_account_by_id(settings, account_id)
            mailbox_of[account_id] = acc.get("email") if acc.get("id") == account_id else None
        return mailbox_of[account_id]

    hits = []
    for c in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c["id"]) or []:
            email = (l.get("email") or "").lower()
            name = (l.get("name") or "").lower()
            company = (l.get("company") or "").lower()
            if q not in email and q not in name and q not in company:
                continue
            rank = 0 if email == q else 1 if email.startswith(q) or name.startswith(q) else 2
            hits.append((rank, c, l))
    hits.sort(key=lambda h: (h[0], -(datetime.datetime.fromisoformat(h[1]["created_at"]).timestamp() if h[1].get("created_at") else 0)))

    results = []
    for _rank, c, l in hits[:40]:
        sends, events = [], []
        for h in l.get("history") or []:
            action = str(h.get("action") or "")
            details = str(h.get("details") or "")
            if action in _LOOKUP_STAGES:
                sender = re.search(r"\(Sender: ([^)\s]+)\)", details)
                subject = re.search(r"\nSubject: (.*)", details)
                sends.append({"at": h.get("timestamp"), "stage": _LOOKUP_STAGES[action],
                              "mailbox": sender.group(1) if sender else None,
                              "subject": subject.group(1).strip() if subject else None,
                              "simulated": "[SIMULATED]" in details})
            if any(m in action for m in _LOOKUP_EVENT_MARKERS):
                events.append({"at": h.get("timestamp"), "action": action, "details": details[:600]})
        seg = l.get("matched_segment") or {}
        if isinstance(seg, str):
            try:
                seg = json.loads(seg)
            except ValueError:
                seg = {}
        drafts = l.get("email_drafts") or {}
        emails_now = [{"stage": label, "subject": (drafts.get(k) or {}).get("subject"), "body": (drafts.get(k) or {}).get("body")}
                      for k, label in (("initial_pitch", "Email 1"), ("follow_up_1", "Follow-up 1"),
                                       ("follow_up_2", "Follow-up 2"), ("follow_up_3", "Follow-up 3"))
                      if (drafts.get(k) or {}).get("body")]
        results.append({
            "lead_id": l["id"], "name": l.get("name"), "email": l.get("email"), "title": l.get("title"),
            "company": l.get("company"), "location": l.get("location"), "industry": l.get("industry"),
            "linkedin_url": l.get("linkedin_url"), "company_website": l.get("company_website"),
            "status": l.get("status"), "score": l.get("score"), "step": l.get("sequence_step"),
            "last_sent_time": l.get("last_sent_time"), "mailbox": mailbox(l.get("sender_account_id")),
            "campaign": {"id": c["id"], "name": c.get("name") or c["id"], "created_at": c.get("created_at"),
                         "state": c.get("state") or ("running" if c.get("is_running") else "stopped" if c.get("stopped") else "paused"),
                         "content_mode": c.get("content_mode") or "customized", "type": c.get("campaign_type")},
            "content": {"template": seg.get("go4db_offer"), "source": seg.get("personalization_source"),
                        "icp_fit": seg.get("icp_fit"), "pain_point": seg.get("pain_point")},
            "sends": sends, "events": events[-80:], "events_total": len(events), "emails_now": emails_now,
            "replies": [{"at": r.get("timestamp"), "subject": r.get("subject"),
                         "body": str(r.get("body") or r.get("text") or r.get("message") or "")[:3000],
                         "classification": r.get("classification") or r.get("intent")}
                        for r in (l.get("replies") or []) if isinstance(r, dict)],
        })
    return {"query": q, "total": len(hits), "results": results}


@app.post("/api/leads/assign/{lead_id}")
def assign_lead(lead_id: str, payload: AssignLeadPayload, user: dict = Depends(get_current_user)):
    active_id = _lead_campaign_id(lead_id)
    lead = lead_manager.get_lead(lead_id, campaign_id=active_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
        
    with lead_manager.lock:
        lead["assigned_to"] = payload.assigned_to
        assigned_user_name = "Unassigned"
        if payload.assigned_to:
            users = lead_manager.state.get("users", [])
            target_user = next((u for u in users if u["id"] == payload.assigned_to), None)
            if target_user:
                assigned_user_name = target_user["name"]
                
        lead["history"].append({
            "timestamp": datetime.datetime.now().isoformat(),
            "action": "Lead Assigned",
            "details": f"Lead assigned to {assigned_user_name} by {user['name']}."
        })
        lead_manager.save_state()
        
    return {"status": "success", "lead": lead}

# API Routes
@app.get("/api/settings")
def get_settings(user: dict = Depends(verify_admin)):
    return lead_manager.get_settings_redacted()

@app.post("/api/settings")
def update_settings(settings: dict, user: dict = Depends(verify_admin)):
    lead_manager.update_settings(settings)
    return {"status": "success", "settings": lead_manager.get_settings_redacted()}

@app.get("/api/usage/report")
def get_usage_report(month: Optional[str] = None, user: dict = Depends(verify_admin)):
    """Aggregated email-send and Gemini-cost usage, grouped by campaign, for one month
    (default: current month, format YYYY-MM). campaign_id null = not tied to a real
    campaign (warmup templates, one-off admin actions)."""
    if not month:
        month = datetime.datetime.now().strftime("%Y-%m")
    with lead_manager._get_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT campaign_id, event_type, is_relay, model_name,
                   COUNT(*) as count, SUM(total_tokens) as total_tokens,
                   SUM(estimated_cost_usd) as total_cost_usd
            FROM usage_events
            WHERE strftime('%Y-%m', timestamp) = ?
            GROUP BY campaign_id, event_type, is_relay, model_name
        """, (month,)).fetchall()
        campaign_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM campaigns").fetchall()}

    return {
        "month": month,
        "rows": [
            {
                "campaign_id": r["campaign_id"],
                "campaign_name": campaign_names.get(r["campaign_id"], "(not campaign-scoped)" if not r["campaign_id"] else "(deleted campaign)"),
                "event_type": r["event_type"],
                "is_relay": bool(r["is_relay"]) if r["is_relay"] is not None else None,
                "model_name": r["model_name"],
                "count": r["count"],
                "total_tokens": r["total_tokens"],
                "total_cost_usd": r["total_cost_usd"],
            }
            for r in rows
        ]
    }

@app.get("/api/leads")
def get_leads(request: Request, user: dict = Depends(get_current_user)):
    leads = lead_manager.get_leads()
    if user.get("role") == "Sales Rep":
        hot_statuses = {"Interested", "Replied", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Handed_to_Sales"}
        leads = [l for l in leads if l.get("status") in hot_statuses]
    # ETag: when nothing changed since the browser's last poll, answer 304 (no body) instead
    # of re-sending the whole list every few seconds.
    body = json.dumps(leads, default=str, separators=(",", ":")).encode()
    etag = '"' + hashlib.md5(body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)

# Statuses that mean the address is dead weight, not a real prospect: manual junk
# marks and bounces alike both land here (see lead_manager.update_lead_status calls
# tagged "Bounced (Immediate)" / "Email Bounced" — this app has no separate Bounced
# status, bounces are recorded as Junk with the reason in the log).
REFINED_EXPORT_EXCLUDED_STATUSES = set(JUNK_STATUSES)


def _junk_reason(lead: dict) -> str:
    """Why the lead is junk: the details of the last history entry (the status change)."""
    history = lead.get("history") or []
    return (history[-1].get("details") or history[-1].get("action") or "") if history else ""


# What the campaign itself adds to each row of the download
_EXPORT_CAMPAIGN_COLUMNS = ["Status", "Score", "Last Action Date"]
# Fields every lead has, for leads without their uploaded row (campaigns uploaded before the
# full rows were kept, or leads added another way)
_EXPORT_LEAD_FIELDS = [("Company", "company"), ("Name", "name"), ("Title", "title"), ("Email", "email"),
                       ("Industry", "industry"), ("Company Size", "company_size"), ("Location", "location"),
                       ("Department", "branch"), ("Notes", "notes"), ("Tags", "icp_tags")]
# uploaded column name (normalised) -> lead field, to fill a row the lead has no uploaded copy of
_EXPORT_FIELD_ALIASES = {
    "company": "company", "company_name": "company", "organization": "company",
    "name": "name", "full_name": "name", "person_name": "name", "contact_name": "name",
    "title": "title", "job_title": "title", "position": "title", "role": "title",
    "email": "email", "personal_email": "email", "email_address": "email",
    "industry": "industry", "company_size": "company_size", "size": "company_size",
    "location": "location", "branch": "branch", "department": "branch",
}


def _leads_export_rows(campaign_id: str, leads: list, only_junk: bool = False):
    """The leads download: the file as it was uploaded (every column, original names and order)
    plus the campaign's Status / Score / Last Action Date. Campaigns uploaded before the full rows
    were kept get every field the agent stored (incl. intent/remarks signal columns)."""
    columns, rows = lead_manager.get_upload_data(campaign_id)
    taken = {c.strip().lower() for c in (columns or [])}
    extra_cols = [("Campaign " + c if c.lower() in taken else c) for c in _EXPORT_CAMPAIGN_COLUMNS]
    extra_cols += ["Junk Reason"] if only_junk else []

    def campaign_values(lead):
        return [lead.get("status", ""), lead.get("score", ""), lead.get("last_action_date", "")] + \
               ([_junk_reason(lead)] if only_junk else [])

    if columns:
        norm = [c.strip().lower().replace(" ", "_").replace("/", "_") for c in columns]
        yield list(columns) + extra_cols
        for lead in leads:
            row = rows.get(lead.get("id"))
            if row is None:
                row = [lead.get(_EXPORT_FIELD_ALIASES.get(n, ""), "") if n in _EXPORT_FIELD_ALIASES else "" for n in norm]
            row = (list(row) + [""] * len(columns))[:len(columns)]
            yield row + campaign_values(lead)
        return

    # older campaign: everything that was kept
    signal_cols = []
    for lead in leads:
        for k in (lead.get("intent_data") or {}):
            if k not in signal_cols:
                signal_cols.append(k)
    yield [label for label, _ in _EXPORT_LEAD_FIELDS] + signal_cols + extra_cols
    for lead in leads:
        signals = lead.get("intent_data") or {}
        yield [lead.get(f, "") for _, f in _EXPORT_LEAD_FIELDS] + [signals.get(k, "") for k in signal_cols] + campaign_values(lead)


@app.get("/api/leads/export")
def export_refined_leads(campaign_id: Optional[str] = None, include_junk: bool = False, only_junk: bool = False,
                         user: dict = Depends(get_current_user)):
    leads = lead_manager.get_leads(campaign_id=campaign_id)
    if only_junk:
        refined = [l for l in leads if l.get("status") in JUNK_STATUSES]
    else:
        refined = leads if include_junk else [l for l in leads if l.get("status") not in REFINED_EXPORT_EXCLUDED_STATUSES]

    output = io.StringIO()
    output.write("\ufeff")   # so Excel opens accented names/companies correctly
    writer = csv.writer(output)
    for row in _leads_export_rows(campaign_id or lead_manager.state.get("active_campaign_id", "default"), refined, only_junk):
        writer.writerow(row)

    suffix = "junk_leads" if only_junk else "all_leads" if include_junk else "refined_leads"
    filename = f"{suffix}_{today_ist_str()}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@app.post("/api/leads/delete/{lead_id}")
def delete_lead(lead_id: str, user: dict = Depends(verify_admin)):
    with lead_manager.lock:
        campaign_id = lead_manager.find_campaign_id_for_lead(lead_id)
        if campaign_id:
            campaign = lead_manager.state["campaigns"][campaign_id]
            campaign["leads"] = [l for l in campaign["leads"] if l["id"] != lead_id]
            lead_manager.update_campaign_stats_unsafe(campaign_id)
            lead_manager.save_state()
            return {"status": "success"}
    raise HTTPException(status_code=404, detail="Lead not found")

@app.post("/api/leads/toggle-approve/{lead_id}")
def toggle_approve(lead_id: str, user: dict = Depends(verify_admin)):
    with lead_manager.lock:
        lead = lead_manager.get_lead(lead_id)
        if lead:
            lead["is_approved"] = not lead.get("is_approved", False)
            lead_manager.save_state()
            return {"status": "success"}
    raise HTTPException(status_code=404, detail="Lead not found")


class SetStatusPayload(BaseModel):
    status: str
    action: Optional[str] = None
    details: Optional[str] = None

@app.post("/api/leads/set-status/{lead_id}")
def set_lead_status(lead_id: str, payload: SetStatusPayload, user: dict = Depends(get_current_user)):
    active_id = _lead_campaign_id(lead_id)
    lead = lead_manager.get_lead(lead_id, campaign_id=active_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    
    status = payload.status
    action = payload.action or "Manual Update"
    details = payload.details or f"Lead status updated manually to {status}."
    
    lead_manager.update_lead_status(lead_id, status, action, details, campaign_id=active_id)
    return {"status": "success"}

_STATUS_AFTER_SEND = {"Email Sent (Initial)": "Sent", "Email Sent (Follow-up 1)": "Follow_Up_1_Sent",
                      "Email Sent (Follow-up 2)": "Follow_Up_2_Sent", "Email Sent (Follow-up 3 / Close)": "Follow_Up_3_Sent"}


@app.post("/api/leads/{lead_id}/send-anyway")
def send_lead_anyway(lead_id: str, user: dict = Depends(verify_admin)):
    """'Send anyway' on a lead held back as Already replied / Blocked (e.g. your own test
    address): it goes back into the sequence where it was, and the cross-campaign
    'already replied' / 'bounced before' checks no longer stop it -- until it replies or
    bounces again."""
    cid = _lead_campaign_id(lead_id)
    lead = lead_manager.get_lead(lead_id, campaign_id=cid)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    sent = [h.get("action") for h in lead.get("history") or [] if str(h.get("action", "")).startswith("Email Sent")]
    status = _STATUS_AFTER_SEND.get(sent[-1], "Sent") if sent else "Ready"
    who = user.get("email") or user.get("name") or "an admin"
    lead_manager.update_lead_status(lead_id, status, "Marked send anyway",
                                    f"{who} chose to email this lead even though it was {lead.get('status', '').replace('_', ' ')}.", campaign_id=cid)
    _replied_cache["at"] = 0.0
    _bad_address_cache["at"] = 0.0
    _wake_sender()
    return {"status": "success", "lead_status": status}


class CustomInstructionsPayload(BaseModel):
    custom_agent_instructions: str

@app.post("/api/leads/custom-instructions/{lead_id}")
def update_lead_custom_instructions(lead_id: str, payload: CustomInstructionsPayload, user: dict = Depends(get_current_user)):
    active_id = lead_manager.state.get("active_campaign_id", "default")
    lead = lead_manager.get_lead(lead_id, campaign_id=active_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
        
    with lead_manager.lock:
        lead["custom_agent_instructions"] = payload.custom_agent_instructions.strip()
        lead["history"].append({
            "timestamp": datetime.datetime.now().isoformat(),
            "action": "Agent Instructions Updated",
            "details": f"Hyper-personalized guidelines updated by {user['name']}."
        })
        lead_manager.save_state()
        
    return {"status": "success", "lead": lead}

@app.post("/api/leads/upload")
async def upload_leads(
    file: UploadFile = File(None),
    pasted_data: str = Form(None),
    campaign_name: str = Form(None),
    start_date: Optional[str] = Form(None),
    campaign_type: Optional[str] = Form("warmup"),
    allowed_emails: Optional[str] = Form(None),
    content_mode: Optional[str] = Form("customized"),
    selected_template_ids: Optional[str] = Form(None),
    schedule_timezone: Optional[str] = Form(None),
    schedule_from: Optional[str] = Form(None),
    schedule_to: Optional[str] = Form(None),
    schedule_days: Optional[str] = Form(None),
    schedule_instant: Optional[bool] = Form(False),
    max_leads: Optional[int] = Form(None),
    user: dict = Depends(verify_admin)
):
    if not campaign_name:
        if file:
            campaign_name = file.filename
        elif pasted_data:
            campaign_name = f"Pasted Leads - {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"
        else:
            campaign_name = "New Campaign"

    actual_start = start_date.strip() if start_date and start_date.strip() else None
    campaign_id = lead_manager.create_campaign(campaign_name, start_date=actual_start, campaign_type=campaign_type)
    lead_manager.set_active_campaign(campaign_id)
    if allowed_emails and allowed_emails.strip():
        lead_manager.set_campaign_allowed_emails(campaign_id, allowed_emails.strip())
    if SOLUTION_NAME:
        content_mode = "generic"   # solutions send from their own templates
    if content_mode in ("customized", "generic", "intent", "remarks"):
        lead_manager.set_campaign_content_mode(campaign_id, content_mode)
    if content_mode == "generic" and selected_template_ids and selected_template_ids.strip():
        template_ids = [t.strip() for t in selected_template_ids.split(",") if t.strip()]
        lead_manager.set_campaign_templates(campaign_id, template_ids)
    if schedule_timezone or schedule_from or schedule_to or schedule_days or schedule_instant:
        if schedule_instant:
            # "Instant" is an explicit flag, not an HH:MM pair -- <input type="time">
            # can't represent 24:00, and 00:00-00:00 would otherwise read as an
            # empty (always-closed) range. This is the only way to reach the
            # "open all day" state; from/to are ignored when this is set.
            from_min, to_min = 0, 24 * 60
        else:
            from_min = _parse_hhmm_to_minutes(schedule_from, default=18 * 60 + 30)
            to_min = _parse_hhmm_to_minutes(schedule_to, default=30)
        days_list = [d.strip().lower() for d in (schedule_days or "").split(",") if d.strip()] or ["mon", "tue", "wed", "thu", "fri", "sat"]
        days_list = [d for d in days_list if d in _DAY_CODES] or ["mon", "tue", "wed", "thu", "fri", "sat"]
        lead_manager.set_campaign_schedule(campaign_id, schedule_timezone or "Asia/Kolkata", from_min, to_min, days_list)
    
    leads_list = []
    upload_columns, upload_values = [], []   # the uploaded table as-is (for the leads download)
    
    # 1. Parse from file
    if file:
        content = await file.read()
        filename = file.filename.lower()
        try:
            if filename.endswith('.csv'):
                # every cell as text: phone numbers/ZIPs keep leading zeros and never become "1234.0"
                df = pd.read_csv(io.StringIO(content.decode('utf-8', errors='ignore')), dtype=str, keep_default_na=False)
            elif filename.endswith(('.xls', '.xlsx')):
                # Workbooks often lead with a Summary sheet: use the first sheet that has an email column.
                sheets = pd.read_excel(io.BytesIO(content), sheet_name=None, dtype=str)
                df = next((d for d in sheets.values()
                           if any(str(c).strip().lower() in ("email", "personal_email", "email_address", "e-mail") for c in d.columns)),
                          next(iter(sheets.values())))
            else:
                lead_manager.delete_campaign(campaign_id)
                raise HTTPException(status_code=400, detail="Unsupported file format. Please upload CSV or Excel.")
            
            # The file exactly as uploaded (column names and every row) is kept for the leads download
            upload_columns = [str(c).strip() for c in df.columns]
            # Normalize headers
            df.columns = [str(c).strip().lower().replace(' ', '_').replace('/', '_') for c in df.columns]
            
            # Replace NaN values with empty string to prevent float conversion crashes
            df = df.fillna("")
            upload_values = df.values.tolist()
            
            # Map columns to lead format
            leads_list = df.to_dict('records')
            
        except Exception as e:
            lead_manager.add_log("ERROR", f"Failed to parse uploaded file: {str(e)}", None, campaign_id)
            lead_manager.delete_campaign(campaign_id)
            raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(e)}")
            
    # 2. Parse from pasted data (CSV / TSV format)
    elif pasted_data:
        try:
            lines = [line.strip() for line in pasted_data.strip().split('\n') if line.strip()]
            if lines:
                # Detect delimiter (tab or comma)
                delimiter = '\t' if '\t' in lines[0] else ','
                upload_columns = [h.strip() for h in lines[0].split(delimiter)]
                header = [h.strip().lower().replace(' ', '_') for h in lines[0].split(delimiter)]
                
                for line in lines[1:]:
                    vals = [v.strip() for v in line.split(delimiter)]
                    # Pad list if it is shorter than headers
                    while len(vals) < len(header):
                        vals.append("")
                    lead_dict = dict(zip(header, vals))
                    leads_list.append(lead_dict)
                    upload_values.append(vals[:len(upload_columns)])
        except Exception as e:
            lead_manager.add_log("ERROR", f"Failed to parse pasted table: {str(e)}", None, campaign_id)
            lead_manager.delete_campaign(campaign_id)
            raise HTTPException(status_code=400, detail=f"Failed to parse pasted table: {str(e)}")
            
    else:
        lead_manager.delete_campaign(campaign_id)
        raise HTTPException(status_code=400, detail="No lead data provided.")

    if not leads_list:
        lead_manager.delete_campaign(campaign_id)
        raise HTTPException(status_code=400, detail="No valid lead records found.")

    # Standardize lead dictionary keys for ingestion
    _INTENT_SKIP_COLUMNS = {"email", "personal_email", "email_address", "name", "full_name", "person", "person_name",
                            "first_name", "last_name", "contact", "contact_name", "phone", "status"}
    standardized_leads = []
    invalid_format_count = 0
    invalid_format_emails = set()
    for row_no, raw in enumerate(leads_list):
        # Avoid float NaN issues by checking type and casting
        def clean_val(val):
            if val is None:
                return ""
            if isinstance(val, float):
                import math
                if math.isnan(val):
                    return ""
                # Keep float as string, strip .0 if it represents integer
                val_str = str(val)
                if val_str.endswith(".0"):
                    return val_str[:-2]
                return val_str
            return str(val).strip()

        # Extract names safely
        first_name = clean_val(raw.get("first_name"))
        last_name = clean_val(raw.get("last_name"))
        combined_name = f"{first_name} {last_name}".strip()
        name_val = clean_val(raw.get("full_name") or raw.get("person_name") or raw.get("name") or raw.get("person") or raw.get("contact") or raw.get("contact_name")) or combined_name

        # Fold extra enrichment columns (keywords, seniority, functional level, LinkedIn
        # headline) into notes so the Gemini personalization prompt actually sees them --
        # these commonly appear in scraped lead lists but had no home in the schema before
        # and were silently dropped.
        notes_parts = []
        base_notes = clean_val(raw.get("notes") or raw.get("description"))
        if base_notes:
            notes_parts.append(base_notes)
        keywords_val = clean_val(raw.get("keywords") or raw.get("keyword"))
        if keywords_val:
            notes_parts.append(f"Keywords: {keywords_val}")
        seniority_val = clean_val(raw.get("seniority_level") or raw.get("seniority"))
        if seniority_val:
            notes_parts.append(f"Seniority: {seniority_val}")
        functional_val = clean_val(raw.get("functional_level") or raw.get("functional_area"))
        if functional_val:
            notes_parts.append(f"Functional Area: {functional_val}")
        headline_val = clean_val(raw.get("headline"))
        if headline_val:
            notes_parts.append(f"Headline: {headline_val}")

        std = {
            "company": clean_val(raw.get("company_name") or raw.get("company") or raw.get("organization")),
            "name": name_val,
            "title": clean_val(raw.get("job_title") or raw.get("title") or raw.get("position") or raw.get("role") or raw.get("headline")),
            # personal_email is the real prospect address; "email" in some lists is
            # metadata about a prior outreach send, not a contact address, so it only
            # gets used as a fallback when a list has no personal_email column at all.
            "email": clean_val(raw.get("personal_email") or raw.get("email") or raw.get("email_address") or raw.get("e-mail")).lower(),
            "company_size": clean_val(raw.get("company_size") or raw.get("size")),
            "industry": clean_val(raw.get("industry") or raw.get("icp_industry") or raw.get("sector")),
            "location": clean_val(raw.get("location") or raw.get("city") or raw.get("state") or raw.get("country")),
            "branch": clean_val(raw.get("branch") or raw.get("department")),
            "notes": " | ".join(notes_parts),
            "icp_tags": clean_val(raw.get("icp_tags") or raw.get("tags") or keywords_val)
        }
        if content_mode in ("intent", "remarks"):
            # Intent-based / Remarks-based modes: keep every other column (hiring, tools, news, scores...)
            # so Gemini can read the lead's signals, whatever the file calls them.
            intent = {}
            for k, v in raw.items():
                key = str(k)
                if key in _INTENT_SKIP_COLUMNS:
                    continue
                val = clean_val(v)
                if val:
                    intent[key.replace("_", " ").strip()] = val[:800]
            std["intent_data"] = intent
        if row_no < len(upload_values):
            std["_upload_row"] = [clean_val(v) for v in upload_values[row_no]]
        if std["email"]:
            if not EMAIL_FORMAT_RE.match(std["email"]):
                # Non-empty but doesn't look like a real address (e.g. "asit65678&^@domain.com") --
                # previously these were queued for a real send attempt and only caught after the
                # fact if the receiving server happened to reject or bounce them. Still add the
                # lead (for visibility/audit trail, same as any other bounce), but mark it Junk
                # immediately instead of ever attempting a real send to it.
                invalid_format_emails.add(std["email"])
                invalid_format_count += 1
            standardized_leads.append(std)

    if not standardized_leads:
        lead_manager.delete_campaign(campaign_id)
        raise HTTPException(status_code=400, detail="No leads with valid email addresses found.")

    # "Don't import more than the chosen mailboxes can send": keep the first max_leads
    # sendable addresses, hand the rest back so they can go into a later campaign.
    over_capacity = []
    if max_leads and max_leads > 0:
        kept, within, over = [], set(), set()
        for std in standardized_leads:
            e = std["email"]
            if e in invalid_format_emails:
                kept.append(std)          # never sent to, doesn't use capacity
            elif e in within:
                kept.append(std)
            elif e in over or len(within) >= max_leads:
                if e not in over:
                    over.add(e)
                    over_capacity.append({**{k: std.get(k, "") for k in ("name", "email", "company", "title", "industry", "location")},
                                          "row": std.get("_upload_row")})
            else:
                within.add(e)
                kept.append(std)
        standardized_leads = kept

    if upload_columns:
        lead_manager.set_upload_columns(campaign_id, upload_columns)
    added = lead_manager.add_leads(standardized_leads, campaign_id=campaign_id)

    if invalid_format_emails:
        for lead in lead_manager.get_leads(campaign_id=campaign_id):
            if lead.get("email", "").strip().lower() in invalid_format_emails:
                lead_manager.update_lead_status(
                    lead["id"], "Junk", "Invalid Email Format",
                    "Email address does not look like a real, deliverable address (rejected at upload, never sent to).",
                    campaign_id=campaign_id
                )

    return {
        "status": "success",
        "added_count": added,
        "invalid_format_skipped": invalid_format_count,
        "campaign_id": campaign_id,
        "max_leads": max_leads or None,
        "over_capacity_count": len(over_capacity),
        "over_capacity": over_capacity,
        "over_capacity_columns": upload_columns,
    }


# --- Standalone Email Verification feature ---------------------------------
# Fully isolated from the leads/campaigns above (see email_verifier.py):
# separate database, separate background workers, separate per-mailbox daily
# counters. Only shares two generic, side-effect-free utilities: the plain
# SMTP send and the plain IMAP inbox scan.

class VerificationStartPayload(BaseModel):
    sender_account_ids: List[str]
    daily_limit_per_sender: int = 200
    send_delay_seconds: int = 5


@app.get("/api/verification/accounts")
def verification_list_accounts(user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    accounts = get_sendable_accounts(get_all_enabled_sender_accounts(settings))
    return [{"id": a["id"], "email": a["email"], "name": a.get("sender_name") or a.get("name")} for a in accounts]


@app.get("/api/verification/batches")
def verification_list_batches(user: dict = Depends(verify_admin)):
    return email_verifier.get_batches()


@app.post("/api/verification/upload")
async def verification_upload(
    file: UploadFile = File(None),
    pasted_data: str = Form(None),
    batch_name: str = Form(None),
    user: dict = Depends(verify_admin)
):
    def rows_from_df(df):
        # Every other column gets preserved in extra_data so the eventual
        # cleaned-list export can hand back all the original data (name,
        # company, etc.), not just the bare email address.
        df.columns = [c.strip().lower().replace(' ', '_').replace('/', '_') for c in df.columns]
        df = df.fillna("")
        email_col = None
        for candidate in ("email", "personal_email", "email_address"):
            if candidate in df.columns:
                email_col = candidate
                break
        if email_col is None and len(df.columns) == 1:
            email_col = df.columns[0]
        if email_col is None:
            raise HTTPException(status_code=400, detail="Couldn't find an email column in the uploaded file.")
        out = []
        for record in df.to_dict('records'):
            email_val = str(record.get(email_col, "")).strip()
            extra = {k: v for k, v in record.items() if k != email_col and str(v).strip()}
            out.append({"email": email_val, "extra": extra})
        return out

    rows = []

    if file:
        content = await file.read()
        filename = file.filename.lower()
        try:
            if filename.endswith('.csv'):
                df = pd.read_csv(io.StringIO(content.decode('utf-8', errors='ignore')))
            elif filename.endswith(('.xls', '.xlsx')):
                # Workbooks often lead with a Summary sheet: use the first sheet that has an email column.
                sheets = pd.read_excel(io.BytesIO(content), sheet_name=None)
                df = next((d for d in sheets.values()
                           if any(str(c).strip().lower() in ("email", "personal_email", "email_address", "e-mail") for c in d.columns)),
                          next(iter(sheets.values())))
            else:
                raise HTTPException(status_code=400, detail="Unsupported file format. Please upload CSV or Excel.")
            rows = rows_from_df(df)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to parse file: {str(e)}")
    elif pasted_data:
        lines = [ln for ln in pasted_data.strip().split('\n') if ln.strip()]
        if not lines:
            raise HTTPException(status_code=400, detail="No file or pasted data provided.")
        first_line = lines[0].strip()
        # A bare list of addresses (one per line, no header, no delimiter) --
        # nothing else to preserve as extra data.
        if "," not in first_line and "\t" not in first_line:
            rows = [{"email": ln.strip(), "extra": {}} for ln in lines]
        else:
            # Pasted a full table (comma or tab separated) -- parse it the same
            # way a file upload would, so other columns survive here too.
            delimiter = '\t' if '\t' in first_line else ','
            try:
                df = pd.read_csv(io.StringIO(pasted_data), sep=delimiter)
                rows = rows_from_df(df)
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Failed to parse pasted data: {str(e)}")
    else:
        raise HTTPException(status_code=400, detail="No file or pasted data provided.")

    valid_rows = [r for r in rows if r["email"] and EMAIL_FORMAT_RE.match(r["email"].lower())]
    if not valid_rows:
        raise HTTPException(status_code=400, detail="No syntactically valid email addresses found in the upload.")

    name = batch_name or (file.filename if file else f"Pasted List - {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")
    batch_id = email_verifier.create_batch(name, sender_account_ids=[], daily_limit_per_sender=200)
    added = email_verifier.add_emails(batch_id, valid_rows)

    return {
        "status": "success",
        "batch_id": batch_id,
        "added_count": added,
        "skipped_malformed": len(rows) - len(valid_rows)
    }


@app.post("/api/verification/{batch_id}/start")
def verification_start(batch_id: str, payload: VerificationStartPayload, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    if not payload.sender_account_ids:
        raise HTTPException(status_code=400, detail="Select at least one sender mailbox.")
    email_verifier.set_batch_config(batch_id, payload.sender_account_ids, payload.daily_limit_per_sender, payload.send_delay_seconds)
    email_verifier.set_batch_running(batch_id, True)
    return {"status": "success"}


@app.post("/api/verification/{batch_id}/stop")
def verification_stop(batch_id: str, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    email_verifier.set_batch_running(batch_id, False)
    return {"status": "success"}


@app.get("/api/verification/{batch_id}")
def verification_get_batch(batch_id: str, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    batch["counts"] = email_verifier.get_status_counts(batch_id)
    batch["emails"] = email_verifier.get_emails(batch_id)
    return batch


@app.delete("/api/verification/{batch_id}")
def verification_delete_batch(batch_id: str, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    email_verifier.delete_batch(batch_id)
    return {"status": "success"}


@app.get("/api/verification/{batch_id}/export")
def verification_export(batch_id: str, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    csv_content = email_verifier.export_cleaned_csv(batch_id)
    return StreamingResponse(
        io.StringIO(csv_content),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="verified_clean_list_{batch_id[:8]}.csv"'}
    )


@app.get("/api/verification/{batch_id}/export-junk")
def verification_export_junk(batch_id: str, user: dict = Depends(verify_admin)):
    batch = email_verifier.get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    csv_content = email_verifier.export_junk_csv(batch_id)
    return StreamingResponse(
        io.StringIO(csv_content),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="verified_junk_list_{batch_id[:8]}.csv"'}
    )


# --- Permanent Warmup Pool + fully isolated warmup sending engine ----------
# See warmup_pool.py: a warmup run no longer needs a fresh CSV upload every
# time, its content is generated a small, fixed number of times and reused
# forever, and its sending/caps/day-1-to-14 tracking are entirely separate
# from the real-campaign engine (campaign_worker_loop/process_one_campaign)
# above -- no shared global cap, no shared account rotation, so neither
# system can starve or destabilize the other.

class WarmupTemplatesPayload(BaseModel):
    count: int = 5


class WarmupRunCreatePayload(BaseModel):
    name: str
    count: int
    list_name: Optional[str] = "All Leads"


class WarmupRunStartPayload(BaseModel):
    sender_account_emails: List[str]
    send_delay_seconds: int = 5


class WarmupQuickStartPayload(BaseModel):
    sender_account_emails: List[str]
    name: Optional[str] = None
    list_name: Optional[str] = "All Leads"


class WarmupImportCampaignPayload(BaseModel):
    campaign_id: str
    list_name: Optional[str] = None


@app.get("/api/warmup-pool/lists")
def warmup_pool_lists(user: dict = Depends(verify_admin)):
    pool_lists = warmup_pool.get_pool_lists()
    campaigns = lead_manager.get_campaigns()
    campaign_lists = [
        {
            "campaign_id": c["id"],
            "name": c["name"],
            "lead_count": c.get("size", 0)
        }
        for c in campaigns if c.get("size", 0) > 0
    ]
    return {
        "pool_lists": pool_lists,
        "campaign_lists": campaign_lists
    }


@app.get("/api/warmup-pool/stats")
def warmup_pool_stats(list_name: Optional[str] = None, user: dict = Depends(verify_admin)):
    stats = warmup_pool.get_pool_stats(list_name=list_name)
    stats["variants"] = warmup_pool.get_template_variants()
    # Conservative (worst-case) leads needed to keep ONE mailbox sending at full
    # daily cap for all 14 days without running out mid-ramp -- sum of the day
    # schedule, i.e. as if every day's cap were filled by brand-new leads rather
    # than reused follow-up stages. Real consumption will be lower (a lead can
    # cover up to 4 sends across its lifecycle), so this never under-counts.
    stats["leads_per_account_full_cycle"] = sum(warmup_pool.DEFAULT_DAY_SCHEDULE.values())
    return stats


@app.post("/api/warmup-pool/ingest")
async def warmup_pool_ingest(file: UploadFile = File(...), list_name: str = Form("Default Pool"), user: dict = Depends(verify_admin)):
    content = await file.read()
    tmp_path = f"/tmp/warmup_pool_ingest_{uuid.uuid4().hex}.csv"
    with open(tmp_path, "wb") as f:
        f.write(content)
    try:
        result = warmup_pool.ingest_csv(tmp_path, list_name=list_name)
    finally:
        os.remove(tmp_path)
    return {"status": "success", **result}


@app.post("/api/warmup-pool/import-campaign")
def warmup_pool_import_campaign(payload: WarmupImportCampaignPayload, user: dict = Depends(verify_admin)):
    leads = lead_manager.get_leads(payload.campaign_id)
    if not leads:
        raise HTTPException(status_code=400, detail="No leads found in the selected campaign.")
    campaigns = lead_manager.get_campaigns()
    camp_name = next((c["name"] for c in campaigns if c["id"] == payload.campaign_id), "Campaign List")
    target_list_name = payload.list_name or f"Campaign: {camp_name}"
    result = warmup_pool.import_leads_list(leads, list_name=target_list_name)
    return {"status": "success", **result}


@app.post("/api/warmup-pool/generate-templates")
def warmup_pool_generate_templates(payload: WarmupTemplatesPayload, user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    api_key = settings.get("gemini_api_key", "")
    if not api_key:
        raise HTTPException(status_code=400, detail="No Gemini API key configured in Settings.")
    variant_ids = warmup_pool.generate_templates(api_key, count=payload.count)
    return {"status": "success", "variants_created": len(variant_ids)}


@app.get("/api/warmup-pool/runs")
def warmup_pool_list_runs(user: dict = Depends(verify_admin)):
    return warmup_pool.get_runs()


@app.post("/api/warmup-pool/runs")
def warmup_pool_create_run(payload: WarmupRunCreatePayload, user: dict = Depends(verify_admin)):
    run_id = warmup_pool.create_run(payload.name, sender_account_ids=[], list_name=payload.list_name or "All Leads")
    try:
        added = warmup_pool.populate_run_leads(run_id, payload.count, list_name=payload.list_name)
    except ValueError as e:
        warmup_pool.delete_run(run_id)
        raise HTTPException(status_code=400, detail=str(e))
    if not added:
        warmup_pool.delete_run(run_id)
        raise HTTPException(status_code=400, detail=f"No unallocated leads left in selected list ({payload.list_name or 'All Leads'}).")
    return {"status": "success", "run_id": run_id, "added_count": added}


@app.post("/api/warmup-pool/quick-start")
def warmup_pool_quick_start(payload: WarmupQuickStartPayload, user: dict = Depends(verify_admin)):
    """One-click flow: tick sender mailboxes, select lead list, hit start -- creates the run,
    pulls in up to MAX_LEADS_PER_RUN available pool leads from the chosen list, and starts the
    standard 14-day ramp at a safe, fixed pace."""
    if not payload.sender_account_emails:
        raise HTTPException(status_code=400, detail="Select at least one sender mailbox.")
    selected_list = payload.list_name or "All Leads"
    name = payload.name or f"Warmup {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"
    run_id = warmup_pool.create_run(name, sender_account_ids=[], list_name=selected_list)
    available = warmup_pool.get_pool_stats(list_name=selected_list)["available"]
    try:
        added = warmup_pool.populate_run_leads(run_id, available, list_name=selected_list)
    except ValueError as e:
        warmup_pool.delete_run(run_id)
        raise HTTPException(status_code=400, detail=str(e))
    if not added:
        warmup_pool.delete_run(run_id)
        raise HTTPException(status_code=400, detail=f"No unallocated leads left in selected lead list '{selected_list}'.")
    with warmup_pool._lock:
        conn = warmup_pool._get_conn()
        conn.execute(
            "UPDATE runs SET sender_account_ids = ?, send_delay_seconds = ? WHERE id = ?",
            (",".join(payload.sender_account_emails), 5, run_id)
        )
        conn.commit()
        conn.close()
    warmup_pool.set_run_running(run_id, True)
    return {"status": "success", "run_id": run_id, "added_count": added, "list_name": selected_list}


@app.post("/api/warmup-pool/runs/{run_id}/start")
def warmup_pool_start_run(run_id: str, payload: WarmupRunStartPayload, user: dict = Depends(verify_admin)):
    run = warmup_pool.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    if not payload.sender_account_emails:
        raise HTTPException(status_code=400, detail="Select at least one sender mailbox.")
    with warmup_pool._lock:
        conn = warmup_pool._get_conn()
        conn.execute(
            "UPDATE runs SET sender_account_ids = ?, send_delay_seconds = ? WHERE id = ?",
            (",".join(payload.sender_account_emails), payload.send_delay_seconds, run_id)
        )
        conn.commit()
        conn.close()
    warmup_pool.set_run_running(run_id, True)
    return {"status": "success"}


@app.post("/api/warmup-pool/runs/{run_id}/stop")
def warmup_pool_stop_run(run_id: str, user: dict = Depends(verify_admin)):
    run = warmup_pool.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    warmup_pool.set_run_running(run_id, False)
    return {"status": "success"}


@app.delete("/api/warmup-pool/runs/{run_id}")
def warmup_pool_delete_run(run_id: str, user: dict = Depends(verify_admin)):
    run = warmup_pool.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    warmup_pool.delete_run(run_id)
    return {"status": "success"}


@app.get("/api/warmup-pool/runs/{run_id}/progress")
def warmup_pool_run_progress(run_id: str, user: dict = Depends(verify_admin)):
    run = warmup_pool.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    progress = warmup_pool.get_progress(run_id)
    progress["counts"] = warmup_pool.get_run_status_counts(run_id)
    return progress


def _unfilled(drafts: dict) -> list:
    """The {variables} left unfilled anywhere in a lead's emails (all stages), e.g. ["Requirement"]."""
    from agent_logic import unfilled_placeholders
    found = []
    for stage in (drafts or {}).values():
        for part in ("subject", "body"):
            for name in unfilled_placeholders((stage or {}).get(part, "")):
                if name not in found:
                    found.append(name)
    return found


def _retry_template_errors(campaign_id: Optional[str] = None) -> int:
    """Leads held back because their template had a variable their row couldn't fill go back
    to Pending (drafted again) once the templates change."""
    n = 0
    for c in lead_manager.get_campaigns():
        if campaign_id and c["id"] != campaign_id:
            continue
        for l in lead_manager.get_leads(campaign_id=c["id"]):
            if l.get("status") == "Template_Error":
                lead_manager.update_lead_status(l["id"], "Pending", "Drafted again", "The templates changed.", campaign_id=c["id"])
                n += 1
    return n


# Background AI analysis task
def run_ai_analysis_background(lead_id: str, api_key: str, campaign_id: Optional[str] = None):
    lead = lead_manager.get_lead(lead_id, campaign_id=campaign_id)
    if not lead:
        return

    lead_manager.update_lead_status(lead_id, "Analyzing", "AI Analysis Started", "Preparing emails from your templates..." if SOLUTION_NAME else "Running Go4Database matching rules & copy creation...", campaign_id=campaign_id)

    try:
        # "generic" campaigns skip ICP matching/scoring entirely and rotate
        # through 5 fixed templates instead -- not just "no AI key", a
        # deliberately simpler path with zero analysis work, only for
        # campaigns explicitly set to generic content mode.
        campaign = next((c for c in lead_manager.get_campaigns() if c["id"] == campaign_id), {})
        # A General Solution always sends from its own template library: the
        # "customized" AI drafts are written around Go4Database's own offers.
        if not SOLUTION_NAME and campaign.get("content_mode") == "intent":
            # Intent-based: Gemini writes a short email around the lead's strongest signal.
            settings_now = lead_manager.get_settings()
            matched_segment, drafts, score = generate_intent_draft(
                lead, settings_now.get("gemini_api_key", ""), settings_now.get("intent_playbook") or DEFAULT_INTENT_PLAYBOOK)
        elif not SOLUTION_NAME and campaign.get("content_mode") == "remarks":
            # Remarks-based: the sequence is written around the lead's remark column
            matched_segment, drafts, score = generate_remarks_draft(lead, api_key)
        elif SOLUTION_NAME or campaign.get("content_mode") == "generic":
            custom_templates = resolve_campaign_templates(campaign.get("selected_template_ids") or [])
            if SOLUTION_NAME and not custom_templates:
                # Never fall back to the built-in Go4Database templates in a solution:
                # use all of the solution's own templates, or wait for one to exist.
                custom_templates = lead_manager.get_templates()
                if not custom_templates:
                    raise RuntimeError("No email templates yet. Add one in the template library, then start the campaign again.")
            # every column of the uploaded file can be used as a {placeholder} in a template
            lead = dict(lead, _columns=lead_manager.get_upload_values(lead_id))
            matched_segment, drafts, score = generate_generic_draft(lead, custom_templates=custom_templates)
            missing = _unfilled(drafts)
            if missing:
                lead_manager.update_lead_status(
                    lead_id, "Template_Error", "Not emailed: template variable missing",
                    f"The template uses {', '.join('{' + m + '}' for m in missing)}, but this lead's row in the uploaded file "
                    f"has no value for it, so no email was sent (it would have gone out with the raw {{...}} in it). "
                    f"Fix the template (or the file) and the lead is drafted again.", campaign_id=campaign_id)
                lead_manager.add_log("ERROR", f"Not emailing {lead.get('email')}: the template uses "
                                              f"{', '.join('{' + m + '}' for m in missing)} and the lead's row has no value for it.",
                                     lead_id, campaign_id)
                return
        else:
            # One of ten "customized" approaches: roughly 1-in-10 leads get
            # the deep-research treatment (Gemini actually researches the
            # company via Google Search before writing) instead of the
            # standard field-only personalization. Same rotation-by-lead-id
            # pattern generate_generic_draft uses, so it's stable per lead
            # rather than random each run.
            lead_id = lead.get("id") or lead.get("email") or ""
            if abs(hash(lead_id)) % 10 == 9:
                matched_segment, drafts, score = generate_deep_research_draft(lead, api_key)
            else:
                matched_segment, drafts, score = analyze_and_draft(lead, api_key)

            usage = matched_segment.pop("_gemini_usage", None)
            if usage:
                lead_manager.log_usage_event(
                    "gemini_call", campaign_id=campaign_id, model_name=usage["model_name"],
                    prompt_tokens=usage["prompt_tokens"], output_tokens=usage["output_tokens"],
                    estimated_cost_usd=estimate_gemini_cost(usage["model_name"], usage["prompt_tokens"], usage["output_tokens"]),
                    notes="lead_drafting"
                )
        if SOLUTION_NAME or campaign.get("content_mode") != "generic":
            # AI-written (or AI-fallback) emails: greeting on its own line, short paragraphs with blank
            # lines between them. Your own templates (Generic mode) are left exactly as written.
            drafts = normalize_drafts(drafts) if not SOLUTION_NAME else drafts
        lead_manager.update_lead_drafts(lead_id, drafts, matched_segment, score, campaign_id=campaign_id)
        if matched_segment.get("remark_category") == "do_not_contact":
            # the remark says they declined / asked not to be contacted: never email them
            lead_manager.update_lead_status(lead_id, "Not_Interested", "Not emailed (remark)",
                                            f"Skipped: the remark says they declined or asked not to be contacted. Remark: {matched_segment.get('pain_point', '')}",
                                            campaign_id=campaign_id)
    except Exception as e:
        lead_manager.update_lead_status(lead_id, "Pending", "AI Analysis Failed", str(e), campaign_id=campaign_id)
        lead_manager.add_log("ERROR", f"AI Agent analysis failed for lead {lead['name']}: {str(e)}", lead_id, campaign_id=campaign_id)

@app.post("/api/leads/analyze")
def trigger_analysis(background_tasks: BackgroundTasks, user: dict = Depends(verify_admin)):
    active_id = lead_manager.state.get("active_campaign_id", "default")
    leads = lead_manager.get_leads(campaign_id=active_id)
    settings = lead_manager.get_settings()
    api_key = settings.get("gemini_api_key", "")

    pending_leads = [l for l in leads if l["status"] in ["Pending", "Analyzing"]]
    
    if not pending_leads:
        return {"status": "no_pending_leads"}
        
    for lead in pending_leads:
        with lead_manager.lock:
            if lead["status"] == "Analyzing":
                continue
            lead["status"] = "Analyzing"
            
        background_tasks.add_task(run_ai_analysis_background, lead["id"], api_key, active_id)
        
    lead_manager.add_log("SYSTEM", f"Triggered AI Agent analysis pipeline for {len(pending_leads)} leads.", None, active_id)
    return {"status": "success", "count": len(pending_leads)}


@app.post("/api/leads/update-email")
def update_email_draft(payload: dict, user: dict = Depends(verify_admin)):
    lead_id = payload.get("lead_id")
    email_type = payload.get("email_type") # initial_pitch, follow_up_1, follow_up_2
    subject = payload.get("subject")
    body = payload.get("body")
    
    if not lead_id or not email_type or subject is None or body is None:
        raise HTTPException(status_code=400, detail="Missing required parameters.")
        
    lead_manager.update_lead_email_body(lead_id, email_type, subject, body)
    return {"status": "success"}


@app.post("/api/campaign/start")
def start_campaign(background_tasks: BackgroundTasks, campaign_id: Optional[str] = None, user: dict = Depends(verify_admin)):
    target_id = campaign_id or lead_manager.state.get("active_campaign_id", "default")
    lead_manager.set_campaign_running(True, campaign_id=target_id)
    lead_manager.set_campaign_start_date(target_id, None)   # started by hand: drop any schedule
    # the bounce guard counts from here (a paused campaign is not paused again for old bounces)
    emailed, bounced, _ = deliverability.bounce_rate(lead_manager.get_leads(campaign_id=target_id))
    lead_manager.set_campaign_status_fields(target_id, bounce_base=[emailed, bounced])
    _wake_sender()
    
    # Automatically trigger analysis for any Pending leads in the background
    leads = lead_manager.get_leads(campaign_id=target_id)
    settings = lead_manager.get_settings()
    api_key = settings.get("gemini_api_key", "")

    pending_leads = [l for l in leads if l["status"] in ["Pending", "Analyzing"]]
    for lead in pending_leads:
        with lead_manager.lock:
            if lead["status"] == "Analyzing":
                continue
            lead["status"] = "Analyzing"
        background_tasks.add_task(run_ai_analysis_background, lead["id"], api_key, target_id)
        
    if pending_leads:
        lead_manager.add_log("SYSTEM", f"Campaign started. Auto-triggering AI analysis for {len(pending_leads)} pending leads.", None, target_id)
        
    return {"status": "success", "campaign_status": lead_manager.get_campaign_status(campaign_id=target_id)}


_UNSUB_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Unsubscribe</title><style>body{{font-family:Arial,sans-serif;background:#f6f7f9;color:#1d2433;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}}
.c{{background:#fff;border:1px solid #e4e7ec;border-radius:12px;padding:28px 30px;max-width:420px;margin:16px;text-align:center}}
button{{background:#1d2433;color:#fff;border:0;border-radius:8px;padding:11px 22px;font-size:15px;cursor:pointer}}p{{color:#475467;line-height:1.5}}</style></head>
<body><div class="c">{inner}</div></body></html>"""


def _unsubscribe(token: str) -> Optional[dict]:
    found = deliverability.read_token(unsubscribe_secret(), token)
    if not found:
        return None
    lead_id, campaign_id = found
    lead = lead_manager.get_lead(lead_id, campaign_id=campaign_id or None)
    if not lead:
        return None
    if lead.get("status") != "Unsubscribed":
        lead_manager.update_lead_status(lead_id, "Unsubscribed", "Unsubscribed (link)",
                                        "Clicked the unsubscribe link in the email - no more emails.", campaign_id=campaign_id or None)
        lead_manager.add_log("INFO", f"{lead.get('email')} unsubscribed with the link - no more emails to them.", lead_id, campaign_id or None)
    return lead


@app.get("/api/u/{token}", response_class=HTMLResponse)
def unsubscribe_page(token: str):
    """The link in the List-Unsubscribe header. A GET only asks (mail scanners open links);
    the button, or the mail app's one-click POST, unsubscribes."""
    if not deliverability.read_token(unsubscribe_secret(), token):
        return HTMLResponse(_UNSUB_PAGE.format(inner="<h2>Link not valid</h2><p>Reply to the email with the word <b>unsubscribe</b> and we will remove you.</p>"), status_code=404)
    return HTMLResponse(_UNSUB_PAGE.format(inner=f"<h2>Unsubscribe?</h2><p>You will get no more emails from us.</p>"
                                                 f"<form method='post' action=''><button type='submit'>Yes, unsubscribe me</button></form>"))


@app.post("/api/u/{token}", response_class=HTMLResponse)
def unsubscribe_now(token: str):
    lead = _unsubscribe(token)
    if not lead:
        return HTMLResponse(_UNSUB_PAGE.format(inner="<h2>Link not valid</h2><p>Reply to the email with the word <b>unsubscribe</b> and we will remove you.</p>"), status_code=404)
    return HTMLResponse(_UNSUB_PAGE.format(inner="<h2>You are unsubscribed</h2><p>You will get no more emails from us. Sorry for the bother.</p>"))


@app.post("/api/campaign/pause")
def pause_campaign(campaign_id: Optional[str] = None, user: dict = Depends(verify_admin)):
    target_id = campaign_id or lead_manager.state.get("active_campaign_id", "default")
    lead_manager.set_campaign_running(False, campaign_id=target_id)
    # a paused campaign must not be re-started by an old scheduled start date
    lead_manager.set_campaign_start_date(target_id, None)
    return {"status": "success", "campaign_status": lead_manager.get_campaign_status(campaign_id=target_id)}


@app.post("/api/campaign/stop")
def stop_campaign(campaign_id: Optional[str] = None, user: dict = Depends(verify_admin)):
    """Ends the campaign: no more first emails or follow-ups, mailboxes released.
    Replies to what it already sent are still detected. /api/campaign/start resumes it."""
    target_id = campaign_id or lead_manager.state.get("active_campaign_id", "default")
    if target_id not in lead_manager.state.get("campaigns", {}):
        raise HTTPException(status_code=404, detail="Campaign not found")
    lead_manager.set_campaign_stopped(target_id)
    return {"status": "success", "campaign_status": lead_manager.get_campaign_status(campaign_id=target_id)}


@app.post("/api/campaign/reset")
def reset_campaign(user: dict = Depends(verify_admin)):
    active_id = lead_manager.state.get("active_campaign_id", "default")
    lead_manager.clear_all(campaign_id=active_id)
    return {"status": "success"}


@app.post("/api/campaign/reset-warmup")
def reset_campaign_warmup(user: dict = Depends(verify_admin)):
    lead_manager.reset_warmup_stats()
    return {"status": "success"}


@app.get("/api/campaign/status")
def get_campaign_status(user: dict = Depends(verify_admin)):
    active_id = lead_manager.state.get("active_campaign_id", "default")
    return lead_manager.get_campaign_status(campaign_id=active_id)


@app.get("/api/campaign/logs")
def get_campaign_logs(user: dict = Depends(verify_admin)):
    active_id = lead_manager.state.get("active_campaign_id", "default")
    return lead_manager.get_logs(limit=100, campaign_id=active_id)


def calculate_warmup_progress(state: dict) -> dict:
    import re
    import datetime
    
    progress = {}
    # Shallow copies: this runs on the send-loop thread while API requests (lead
    # uploads, campaign creation) mutate the live state on other threads. Iterating
    # the live dicts raised "dictionary changed size during iteration", which killed
    # the send loop permanently (found on the OVH VPS: no email sent for 4 days).
    campaigns = dict(state.get("campaigns", {}))
    settings = dict(state.get("settings", {}))
    
    primary_email = (settings.get("sender_email") or settings.get("smtp_user") or "primary@example.com").lower().strip()
    today_str = today_business_day_str()
    warmup_total_cap = int(settings.get("warmup_total_cap", 50))
    
    # Pre-populate with historical counts and all active accounts
    historical_send_counts = settings.get("historical_send_counts", {})
    for email, count in historical_send_counts.items():
        email_clean = email.lower().strip()
        if email_clean not in progress:
            progress[email_clean] = {
                "completed_days": 0,
                "is_completed": False,
                "dates": set(),
                "total_sent": int(count),
                "sent_today": 0
            }
            
    try:
        enabled_accounts = get_all_enabled_sender_accounts(settings)
        for acc in enabled_accounts:
            email_clean = acc.get("email", "").lower().strip()
            if email_clean and email_clean not in progress:
                progress[email_clean] = {
                    "completed_days": 0,
                    "is_completed": False,
                    "dates": set(),
                    "total_sent": int(historical_send_counts.get(email_clean, 0)),
                    "sent_today": 0
                }
    except Exception as e:
        print(f"Error in calculate_warmup_progress pre-populating accounts: {e}")
        
    for c_id, campaign in campaigns.items():
        campaign_type = campaign.get("campaign_type", "warmup")
        is_real_source = (campaign_type == "real" or "real" in campaign.get("name", "").lower() or "outreach" in campaign.get("name", "").lower())
        leads = campaign.get("leads", [])
        for lead in leads:
            history = lead.get("history", [])
            for event in history:
                action = event.get("action", "")
                details = event.get("details", "")
                ts_str = event.get("timestamp", "")

                if "Email Sent" in action:
                    match = re.search(r"\(Sender:\s*([^\s)]+)\)", details)
                    if match:
                        sender_email = match.group(1).strip().lower()
                    else:
                        acc_id = lead.get("sender_account_id")
                        if acc_id == "primary":
                            sender_email = primary_email
                        elif acc_id:
                            accounts = settings.get("sender_accounts", [])
                            acc = next((a for a in accounts if a.get("id") == acc_id), None)
                            if acc:
                                sender_email = (acc.get("email") or acc.get("smtp_user") or acc_id).lower().strip()
                            else:
                                sender_email = acc_id.lower().strip()
                        else:
                            sender_email = primary_email

                    if sender_email in {"primary@example.com", "rota@example.com", "rotb@example.com"}:
                        continue

                    if sender_email not in progress:
                        progress[sender_email] = {
                            "completed_days": 0,
                            "is_completed": False,
                            "dates": set(),
                            "total_sent": int(historical_send_counts.get(sender_email, 0)),
                            "sent_today": 0
                        }

                    try:
                        dt = datetime.datetime.fromisoformat(ts_str)
                        date_str = business_day_str(dt)
                        if date_str == today_str:
                            # Daily cap is a real mailbox constraint shared by every campaign
                            # regardless of type, so this stays unfiltered.
                            progress[sender_email]["sent_today"] += 1
                    except Exception:
                        pass

                    # Real-outreach volume must NOT count toward an account's warmup
                    # progression (day count / total_sent-vs-cap) -- otherwise a real
                    # campaign's sends can prematurely mark an account "warmup complete"
                    # or skew its Day-N schedule based on unrelated activity.
                    if not is_real_source:
                        progress[sender_email]["total_sent"] += 1
                        try:
                            dt = datetime.datetime.fromisoformat(ts_str)
                            date_str = business_day_str(dt)
                            progress[sender_email]["dates"].add(date_str)
                        except Exception:
                            pass
                        
    for sender, data in progress.items():
        sorted_dates = sorted(list(data["dates"]))
        data["dates"] = sorted_dates
        data["completed_days"] = len(sorted_dates)
        data["is_completed"] = (len(sorted_dates) >= 14 or data["total_sent"] >= warmup_total_cap)
        
    return progress


@app.get("/api/campaign/warmup")
def get_campaign_warmup(user: dict = Depends(verify_admin)):
    import re
    from collections import Counter
    
    sent_counts = Counter()
    
    campaigns = lead_manager.state.get("campaigns", {})
    settings = lead_manager.get_settings()
    
    # Add historical counts
    historical_send_counts = settings.get("historical_send_counts", {})
    for email, count in historical_send_counts.items():
        sent_counts[email.lower().strip()] += int(count)
        
    for c_id, campaign in campaigns.items():
        campaign_type = campaign.get("campaign_type", "warmup")
        is_real_source = (campaign_type == "real" or "real" in campaign.get("name", "").lower() or "outreach" in campaign.get("name", "").lower())
        if is_real_source:
            # Same rule as calculate_warmup_progress: real-outreach volume must not be
            # displayed as warmup send counts, or this report shows an inflated total
            # that has nothing to do with actual warmup activity.
            continue

        leads = campaign.get("leads", [])
        for lead in leads:
            history = lead.get("history", [])
            for event in history:
                action = event.get("action", "")
                details = event.get("details", "")

                if "Email Sent" in action:
                    match = re.search(r"\(Sender:\s*([^\s)]+)\)", details)
                    if match:
                        sender_email = match.group(1).strip()
                    else:
                        acc_id = lead.get("sender_account_id")
                        if acc_id == "primary":
                            sender_email = settings.get("sender_email") or settings.get("smtp_user") or "primary@example.com"
                        elif acc_id:
                            accounts = settings.get("sender_accounts", [])
                            acc = next((a for a in accounts if a.get("id") == acc_id), None)
                            if acc:
                                sender_email = acc.get("email") or acc.get("smtp_user") or acc_id
                            else:
                                sender_email = acc_id
                        else:
                            sender_email = settings.get("sender_email") or settings.get("smtp_user") or "primary@example.com"

                    sender_email = sender_email.lower().strip()
                    if sender_email in {"primary@example.com", "rota@example.com", "rotb@example.com"}:
                        continue
                        
                    sent_counts[sender_email] += 1
                    
    progress_map = calculate_warmup_progress(lead_manager.state)
    
    # Ensure all configured accounts are present in progress_map and sent_counts
    for account in get_all_enabled_sender_accounts(settings):
        email_clean = account["email"].lower().strip()
        if email_clean in {"primary@example.com", "rota@example.com", "rotb@example.com"}:
            continue
        if email_clean not in progress_map:
            progress_map[email_clean] = {
                "completed_days": 0,
                "is_completed": False,
                "dates": []
            }
        if email_clean not in sent_counts:
            sent_counts[email_clean] = 0
            
    # Ensure all senders in counts also exist in progress_map (fallback)
    for sender in sent_counts:
        s_lower = sender.lower().strip()
        if s_lower not in progress_map:
            progress_map[s_lower] = {
                "completed_days": 0,
                "is_completed": False,
                "dates": []
            }
            
    return {
        "counts": dict(sent_counts),
        "warmup_progress": progress_map,
        "total_sends": sum(sent_counts.values())
    }



@app.post("/api/test/reload-state")
def reload_state(user: dict = Depends(verify_admin)):
    lead_manager.load_state()
    return {"status": "success", "message": "State reloaded from disk"}


# Multi-Session Campaign Endpoints
@app.get("/api/campaigns")
def list_campaigns(user: dict = Depends(verify_admin)):
    return lead_manager.get_campaigns()


# Every lead status that still has some future action pending -- a campaign
# with zero leads left in one of these is "Finished" (nothing left to send;
# every lead either bounced, replied in some category, or ran out the full
# follow-up sequence). "Follow_Up_3_Sent" is deliberately excluded: it's the
# last stage there is, so a lead sitting there has nothing further to send.
CAMPAIGN_IN_PROGRESS_STATUSES = {
    "Pending", "Ready", "Analyzing", "Sending",
    "Sent", "Follow_Up_1_Sent", "Follow_Up_2_Sent"
}

REPLY_CATEGORY_STATUSES = {
    "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Replied", "Nurture", "Handed_to_Sales"
}

def compute_campaign_overview_row(c: dict, leads: list) -> dict:
    total = len(leads)

    initial_sent = 0
    followup1_sent = 0
    followup2_sent = 0
    followup3_sent = 0
    for lead in leads:
        for h in lead.get("history", []):
            action = h.get("action", "")
            if action == "Email Sent (Initial)":
                initial_sent += 1
            elif action == "Email Sent (Follow-up 1)":
                followup1_sent += 1
            elif action == "Email Sent (Follow-up 2)":
                followup2_sent += 1
            elif action == "Email Sent (Follow-up 3 / Close)":
                followup3_sent += 1

    junk_count = sum(1 for l in leads if l.get("status") in JUNK_STATUSES)
    reply_count = sum(1 for l in leads if l.get("status") in REPLY_CATEGORY_STATUSES)
    interested_count = sum(1 for l in leads if l.get("status") == "Interested")
    not_interested_count = sum(1 for l in leads if l.get("status") == "Not_Interested")
    in_progress_count = sum(1 for l in leads if l.get("status") in CAMPAIGN_IN_PROGRESS_STATUSES)

    return {
        "id": c["id"],
        "name": c.get("name", ""),
        "campaign_type": c.get("campaign_type", "real"),
        "is_running": bool(c.get("is_running", False)),
        "stopped": bool(c.get("stopped", False)),
        "total_leads": total,
        "initial_sent": initial_sent,
        "followup1_sent": followup1_sent,
        "followup2_sent": followup2_sent,
        "followup3_sent": followup3_sent,
        "junk_count": junk_count,
        "reply_count": reply_count,
        "interested_count": interested_count,
        "not_interested_count": not_interested_count,
        "in_progress_count": in_progress_count,
        "finished": total > 0 and in_progress_count == 0,
    }

@app.get("/api/campaigns/overview")
def campaigns_overview(user: dict = Depends(verify_admin)):
    """
    One row per campaign covering everything needed to see campaign health at a
    glance without digging through the Leads/Replies tabs per campaign: how much
    of the sequence has actually gone out (broken out by stage, not just a single
    total-sent number), how many bounced, how many replied and in what category,
    and whether the campaign has any leads left with a pending action at all.
    """
    campaigns = lead_manager.get_campaigns()
    return [
        compute_campaign_overview_row(c, lead_manager.get_leads(campaign_id=c["id"]))
        for c in campaigns
    ]

@app.get("/api/campaigns/{campaign_id}/report")
def campaign_report(campaign_id: str, user: dict = Depends(verify_admin)):
    """
    Downloadable per-campaign report: a summary block (the same numbers shown
    in the Campaign Tracker row) followed by every lead in the campaign with
    its current status -- junk included, since a report needs the full
    picture, unlike the refined-leads export which is for re-targeting.
    """
    campaigns = {c["id"]: c for c in lead_manager.get_campaigns()}
    campaign = campaigns.get(campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    leads = lead_manager.get_leads(campaign_id=campaign_id)
    stats = compute_campaign_overview_row(campaign, leads)

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow(["Campaign Report", stats["name"]])
    writer.writerow(["Generated At (IST)", datetime.datetime.now(IST).isoformat()])
    writer.writerow([])
    writer.writerow(["Type", "Status", "Total Leads", "Initial Sent", "Follow-up 1", "Follow-up 2", "Follow-up 3", "Junk", "Replies", "Interested", "Not Interested", "Still Pending", "Finished"])
    writer.writerow([
        stats["campaign_type"], "Running" if stats["is_running"] else "Paused",
        stats["total_leads"], stats["initial_sent"], stats["followup1_sent"], stats["followup2_sent"], stats["followup3_sent"],
        stats["junk_count"], stats["reply_count"], stats["interested_count"], stats["not_interested_count"],
        stats["in_progress_count"], "Yes" if stats["finished"] else "No"
    ])
    writer.writerow([])

    writer.writerow(["Company", "Name", "Title", "Email", "Industry", "Status", "Score", "Last Action Date"])
    for lead in leads:
        writer.writerow([
            lead.get("company", ""), lead.get("name", ""), lead.get("title", ""),
            lead.get("email", ""), lead.get("industry", ""), lead.get("status", ""),
            lead.get("score", ""), lead.get("last_action_date", ""),
        ])

    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", stats["name"])[:60] or campaign_id
    filename = f"campaign_report_{safe_name}_{today_ist_str()}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def estimate_campaign_remaining(campaign: dict, leads: list, settings: dict) -> tuple:
    """
    Rough ETA for "when will this campaign stop needing its mailboxes":
    returns (hours_until_last_lead_would_clear_its_sequence, total_sends_still_needed).
    Two different bottlenecks, and the real ETA is whichever is larger:
    - The delay bottleneck: each stage has a fixed wait (default 48h) before the
      next one is eligible, so even with infinite send capacity, the slowest
      lead in the sequence sets a floor on when the campaign can finish.
    - The capacity bottleneck: how many sends are still needed divided by how
      many the mailbox pool can actually get out per day.
    This only returns the delay bottleneck and the raw send count; the caller
    combines the send count with the pool's actual mailbox capacity, since
    capacity is a property of the shared pool, not of one campaign alone.
    """
    delay1 = float(settings.get("followup_delay_1_hours", 48))
    delay2 = float(settings.get("followup_delay_2_hours", 48))
    delay3 = float(settings.get("followup_delay_3_hours", 48))
    now = now_ist_naive()

    max_hours_remaining = 0.0
    sends_needed = 0

    for lead in leads:
        status = lead.get("status")
        if status in ("Pending", "Ready", "Analyzing"):
            # Nothing sent yet -- initial send is due ~now, then the full
            # follow-up chain after that.
            hours_remaining = delay1 + delay2 + delay3
            sends_needed += 4
        elif status == "Sending":
            hours_remaining = delay1 + delay2 + delay3
            sends_needed += 3
        elif status == "Sent":
            last_sent = lead.get("last_sent_time")
            elapsed = (now - datetime.datetime.fromisoformat(last_sent)).total_seconds() / 3600 if last_sent else 0
            hours_remaining = max(0, delay1 - elapsed) + delay2 + delay3
            sends_needed += 3
        elif status == "Follow_Up_1_Sent":
            last_sent = lead.get("last_sent_time")
            elapsed = (now - datetime.datetime.fromisoformat(last_sent)).total_seconds() / 3600 if last_sent else 0
            hours_remaining = max(0, delay2 - elapsed) + delay3
            sends_needed += 2
        elif status == "Follow_Up_2_Sent":
            last_sent = lead.get("last_sent_time")
            elapsed = (now - datetime.datetime.fromisoformat(last_sent)).total_seconds() / 3600 if last_sent else 0
            hours_remaining = max(0, delay3 - elapsed)
            sends_needed += 1
        else:
            continue  # terminal status (Junk/Replied/Follow_Up_3_Sent/etc.) -- nothing left to send

        max_hours_remaining = max(max_hours_remaining, hours_remaining)

    return max_hours_remaining, sends_needed


def _campaign_load_today(c: dict, leads: list, settings: dict, now: datetime.datetime) -> dict:
    """What a running campaign will actually send in its current / today's window: approved
    first emails waiting + follow-ups whose delay is over by the window's end (same rules as
    the sending engine). due_today == 0 means it won't use its mailboxes today."""
    start, end, send_day, _tz = _todays_window(c)
    delays = {1: float(settings.get("followup_delay_1_hours", 48)), 2: float(settings.get("followup_delay_2_hours", 48)),
              3: float(settings.get("followup_delay_3_hours", 48))}
    automation = bool(settings.get("automation_mode", False))
    ready = sum(1 for l in leads if l["status"] == "Ready" and (automation or l.get("is_approved")))
    due, next_due = 0, None
    for l in leads:
        stg = _STAGE_AFTER.get(l["status"])
        if not stg or l.get("sequence_step") != stg[0] or not l.get("last_sent_time"):
            continue
        try:
            t = datetime.datetime.fromisoformat(l["last_sent_time"]) + datetime.timedelta(hours=delays[stg[0]])
        except Exception:
            continue
        if t <= end:
            due += 1
        elif next_due is None or t < next_due:
            next_due = t
    active_today = send_day and now < end
    return {"due_today": (ready + due) if active_today else 0, "ready": ready, "followups_due": due,
            "next_due": next_due.isoformat() if next_due else None, "window_end": end.isoformat(),
            "window_over": now >= end, "sending_day": send_day}


@app.get("/api/senders/availability")
def senders_availability(user: dict = Depends(verify_admin)):
    """
    Answers "is this mailbox pool actually free to start a new campaign on,"
    which is not the same question as "does it have send quota left today."
    A campaign that's technically still marked is_running can be fully
    Finished (nothing left in its sequence -- see compute_campaign_overview_row)
    while still showing up as a "claimant" on the mailboxes it was given; that
    doesn't mean the pool is busy, it means nobody's told the app those
    mailboxes are free again. So each account here is checked against every
    campaign that explicitly reserves it (via allowed_emails) and separated
    into ones still mid-sequence vs. ones that have already finished --
    accounts/pools are only "still busy" because of the former.
    """
    settings = lead_manager.get_settings()
    # switched-off mailboxes are listed too (as inactive), so the page shows every mailbox
    accounts = get_sendable_accounts(_reply_check_accounts(settings))
    switched_off = {(a.get("id") or a.get("smtp_user")) for a in settings.get("sender_accounts") or [] if a.get("is_active", True) is False}
    for acc in accounts:
        # A frozen mailbox (warming up) is shown, but as not usable for a campaign.
        acc["is_active"] = acc.get("id") not in switched_off and not is_frozen(acc)
        acc["frozen_until"] = acc.get("frozen_until") if is_frozen(acc) else ""
    warmup_progress = calculate_warmup_progress(lead_manager.state)
    campaigns = lead_manager.get_campaigns()

    real_campaigns = [c for c in campaigns if c.get("campaign_type") == "real"]
    leads_by_campaign = {c["id"]: lead_manager.get_leads(campaign_id=c["id"]) for c in real_campaigns}
    campaign_finished = {
        c["id"]: compute_campaign_overview_row(c, leads_by_campaign[c["id"]])["finished"]
        for c in real_campaigns
    }
    # A campaign only actually holds a mailbox hostage while it's BOTH still
    # running AND not finished -- a paused campaign has nothing left to send
    # regardless of how many leads are still mid-sequence, so it releases its
    # mailboxes immediately on pause rather than staying "claimed" until every
    # lead's remaining follow-ups would have gone out. Finished-but-still-running
    # (nothing left to send, never explicitly paused) also releases its mailboxes,
    # per campaign_finished above.
    campaign_still_active = {
        c["id"]: bool(c.get("is_running")) and not campaign_finished[c["id"]]
        for c in real_campaigns
    }
    # (hours_until_its_slowest_lead_clears_the_sequence, sends_still_needed) per
    # campaign -- only meaningful for ones still actively in progress; feeds the
    # pool ETA below, which also factors in the pool's actual daily send capacity.
    campaign_remaining = {
        c["id"]: estimate_campaign_remaining(c, leads_by_campaign[c["id"]], settings)
        for c in real_campaigns if campaign_still_active[c["id"]]
    }
    # Of the campaigns still in progress, which ones actually send something TODAY? One whose
    # follow-ups are only due tomorrow doesn't occupy its mailboxes today (they're "free today",
    # but it will need them again when its follow-ups come due).
    _now = now_ist_naive()
    campaign_load = {c["id"]: _campaign_load_today(c, leads_by_campaign[c["id"]], settings, _now)
                     for c in real_campaigns if campaign_still_active[c["id"]]}
    unrestricted_active_count = sum(
        1 for c in real_campaigns
        if campaign_still_active[c["id"]] and not (c.get("allowed_emails") or "").strip()
    )

    # Inbox health per mailbox, from the Spam Monitor (placement tests + domain checks)
    try:
        health_by_email = {(m.get("email") or "").lower(): m for m in spam_monitor.overview()["mailboxes"]}
    except Exception as e:
        print(f"availability: spam monitor health unavailable: {e}", flush=True)
        health_by_email = {}

    rows = []
    for acc in accounts:
        email = (acc.get("email") or "").lower().strip()
        if not email:
            continue
        h = health_by_email.get(email) or {}

        prog = warmup_progress.get(email, {})
        sent_today = prog.get("sent_today", 0)
        daily_cap = int(acc.get("daily_cap", 50))
        remaining = max(0, daily_cap - sent_today)
        exhausted = is_account_exhausted_today(email)

        claimants = []
        for c in real_campaigns:
            allowed_str = c.get("allowed_emails") or ""
            if not allowed_str.strip():
                continue
            allowed_list = [e.strip().lower() for e in allowed_str.split(",") if e.strip()]
            if email not in allowed_list:
                continue
            cstate = ("stopped" if c.get("stopped") else "finished" if campaign_finished[c["id"]]
                      else "running" if c.get("is_running") else "paused")
            load = campaign_load.get(c["id"]) or {}
            if cstate == "running" and not load.get("due_today"):
                cstate = "idle_today"          # running, but nothing due in today's window
            claimants.append({"id": c["id"], "name": c.get("name", ""), "finished": not campaign_still_active[c["id"]],
                              "state": cstate, "due_today": load.get("due_today", 0), "next_due": load.get("next_due")})

        active_claimants = [cl for cl in claimants if not cl["finished"]]

        rows.append({
            "id": acc.get("id"),
            "name": acc.get("name", email),
            "email": acc.get("email"),
            "is_active": bool(acc.get("is_active", True)),
            "daily_cap": daily_cap,
            "sent_today": sent_today,
            "remaining_today": remaining,
            "exhausted": exhausted,
            "is_free_today": bool(acc.get("is_active", True)) and not exhausted and remaining > 0,
            "claimants": claimants,
            "active_claimant_names": [cl["name"] for cl in active_claimants],
            "finished_claimant_names": [cl["name"] for cl in claimants if cl["finished"]],
            "paused_claimant_names": [cl["name"] for cl in claimants if cl.get("state") == "paused"],
            "sending_today": [{"name": cl["name"], "due": cl["due_today"]} for cl in claimants if cl.get("state") == "running"],
            "idle_today": [{"name": cl["name"], "next_due": cl.get("next_due")} for cl in claimants if cl.get("state") == "idle_today"],
            # free for TODAY: no campaign using it has anything due in today's window
            "free_today": not any(cl.get("state") == "running" for cl in claimants),
            "stopped_claimant_names": [cl["name"] for cl in claimants if cl.get("state") in ("stopped", "finished")],
            # The actual answer to "can I point a new campaign at this mailbox
            # without starving something else": true only once every campaign
            # that reserved it has finished (or nothing ever reserved it).
            "pool_free_to_reuse": len(active_claimants) == 0,
            "health": {"status": h.get("status") or "not_checked", "reasons": h.get("reasons") or [],
                       "inbox": h.get("inbox", 0), "spam": h.get("spam", 0),
                       "warmup_health": h.get("warmup_health"), "checked_at": h.get("checked_at")},
        })

    # Group mailboxes that share the exact same set of currently-ACTIVE claiming
    # campaigns into one pool. Grouping by full (all-time) claimant history
    # instead would split two mailboxes that share every live campaign into
    # separate pools just because one of them was also used by an older,
    # already-finished campaign the other wasn't -- and since each pool's ETA
    # sums the *same* active campaigns' remaining sends independently, that
    # split double-counts the workload against each pool's own capacity
    # instead of combining their capacity against it once. Active-only
    # grouping is what actually answers "can I start the next 1000/550 batch":
    # mailboxes serving the same live work share one real capacity pool,
    # regardless of what they did for campaigns that are already done.
    pools = {}
    for row in rows:
        active_ids = sorted(set(cl["id"] for cl in row["claimants"] if not cl["finished"]))
        key = tuple(active_ids)
        if key not in pools:
            pools[key] = {
                "claimant_names": sorted(set(row["active_claimant_names"] + row["finished_claimant_names"])),
                "active_claimant_names": sorted(set(row["active_claimant_names"])),
                "_active_campaign_ids": active_ids,
                "mailbox_count": 0,
                "pool_daily_capacity": 0,
                "pool_free_to_reuse": row["pool_free_to_reuse"],
            }
        pools[key]["mailbox_count"] += 1
        if row["is_active"]:
            pools[key]["pool_daily_capacity"] += row["daily_cap"]

    # ETA: the pool can't be free before (a) every lead in its slowest active
    # campaign clears the follow-up delay chain, or (b) the pool has physically
    # had enough days to send everything still queued across every active
    # campaign sharing it -- whichever of those two takes longer. Estimate
    # only, not a guarantee: replies/bounces will reduce the real send count
    # as they come in, and this doesn't know about those in advance.
    for pool in pools.values():
        active_ids = pool.pop("_active_campaign_ids")
        if not active_ids:
            pool["estimated_hours_remaining"] = 0
            pool["estimated_free_at"] = None
            continue

        delay_bound_hours = max((campaign_remaining[cid][0] for cid in active_ids), default=0)
        total_sends_needed = sum(campaign_remaining[cid][1] for cid in active_ids)

        capacity = pool["pool_daily_capacity"]
        capacity_bound_hours = (total_sends_needed / capacity) * 24 if capacity > 0 else float("inf")

        hours_remaining = max(delay_bound_hours, capacity_bound_hours)
        pool["estimated_hours_remaining"] = None if hours_remaining == float("inf") else round(hours_remaining, 1)
        pool["estimated_free_at"] = (
            (now_ist_naive() + datetime.timedelta(hours=hours_remaining)).isoformat()
            if hours_remaining != float("inf") else None
        )
        # Which bound is actually binding -- tells you whether raising the daily
        # cap would help at all. If the delay chain (fixed 48h/stage waits) is
        # the larger number, more send capacity does nothing: the wait is fixed
        # per lead, not throughput-limited.
        pool["total_sends_needed"] = total_sends_needed
        pool["delay_bound_hours"] = round(delay_bound_hours, 1)
        pool["capacity_bound_hours"] = None if capacity_bound_hours == float("inf") else round(capacity_bound_hours, 1)
        pool["bottleneck"] = "capacity" if capacity_bound_hours > delay_bound_hours else "delay"

    pool_list = sorted(pools.values(), key=lambda p: -p["mailbox_count"])

    return {
        "unrestricted_active_campaigns": unrestricted_active_count,
        "pools": pool_list,
        "accounts": rows,
    }


@app.get("/api/campaigns/active")
def get_active_campaign(user: dict = Depends(verify_admin)):
    return {"active_campaign_id": lead_manager.state.get("active_campaign_id", "default")}


@app.post("/api/campaigns/active/{campaign_id}")
def set_active_campaign(campaign_id: str, user: dict = Depends(verify_admin)):
    lead_manager.set_active_campaign(campaign_id)
    return {"status": "success", "active_campaign_id": lead_manager.state.get("active_campaign_id")}


@app.get("/api/campaigns/{campaign_id}/delete-preview")
def delete_campaign_preview(campaign_id: str, user: dict = Depends(verify_admin)):
    """What deleting this campaign removes, for the confirmation."""
    c = next((x for x in lead_manager.get_campaigns() if x["id"] == campaign_id), None)
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    leads = lead_manager.get_leads(campaign_id=campaign_id) or []
    st = collections.Counter(l.get("status") for l in leads)
    replied = sum(1 for l in leads if counts_as_replied(l))
    return {
        "name": c.get("name") or campaign_id, "running": bool(c.get("is_running")),
        "leads": len(leads), "sent": int(c.get("total_sent") or 0),
        "contacted": sum(1 for l in leads if l.get("last_sent_time")),
        "replied": replied, "hot": sum(st[s] for s in _POSITIVE_STATUSES),
        "junk": sum(st[s] for s in JUNK_STATUSES),
        "waiting": sum(st[s] for s in ("Pending", "Ready", "Analyzing")),
        "remembered": sum(1 for l in leads if l.get("email") and (l.get("status") in _HUMAN_REPLY_STATUSES or l.get("status") in JUNK_STATUSES)),
    }


class DeleteCampaignPayload(BaseModel):
    confirm_name: Optional[str] = None


@app.post("/api/campaigns/delete/{campaign_id}")
def delete_campaign_session(campaign_id: str, payload: Optional[DeleteCampaignPayload] = None, user: dict = Depends(verify_admin)):
    c = next((x for x in lead_manager.get_campaigns() if x["id"] == campaign_id), None)
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    name = c.get("name") or campaign_id
    if payload is not None and payload.confirm_name is not None and payload.confirm_name.strip() != name.strip():
        raise HTTPException(status_code=400, detail="The name typed doesn't match the campaign's name.")
    if c.get("is_running"):
        lead_manager.set_campaign_running(False, campaign_id=campaign_id)   # nothing more goes out while it is removed
    lead_manager.delete_campaign(campaign_id)
    # people who replied / bounced there are now kept in remembered_contacts: rebuild the caches
    _replied_cache["at"] = 0.0
    _bad_address_cache["at"] = 0.0
    lead_manager.add_log("INFO", f"Campaign '{name}' deleted by {user.get('email') or user.get('name') or 'an admin'}. "
                                 f"People who replied or bounced in it are still never emailed again.")
    return {"status": "success"}


class UpdateAllowedEmailsPayload(BaseModel):
    allowed_emails: str

@app.post("/api/campaigns/{campaign_id}/allowed-emails")
def set_campaign_allowed_emails(campaign_id: str, payload: UpdateAllowedEmailsPayload, user: dict = Depends(verify_admin)):
    lead_manager.set_campaign_allowed_emails(campaign_id, payload.allowed_emails)
    return {"status": "success"}


class UpdateContentModePayload(BaseModel):
    content_mode: str  # "customized" (AI, costs Gemini calls) or "generic" (free templates)

@app.get("/api/intent-playbook-default")
def intent_playbook_default(user: dict = Depends(verify_admin)):
    return {"playbook": DEFAULT_INTENT_PLAYBOOK}


@app.post("/api/campaigns/{campaign_id}/content-mode")
def set_campaign_content_mode(campaign_id: str, payload: UpdateContentModePayload, user: dict = Depends(verify_admin)):
    if payload.content_mode not in ("customized", "generic", "intent", "remarks"):
        raise HTTPException(status_code=400, detail="content_mode must be 'customized', 'intent', 'remarks' or 'generic'.")
    if SOLUTION_NAME and payload.content_mode == "customized":
        raise HTTPException(status_code=400, detail="Solutions send from their own templates (generic mode).")
    lead_manager.set_campaign_content_mode(campaign_id, payload.content_mode)
    return {"status": "success"}


class UpdateCampaignTemplatesPayload(BaseModel):
    template_ids: List[str]

@app.post("/api/campaigns/{campaign_id}/templates")
def set_campaign_templates(campaign_id: str, payload: UpdateCampaignTemplatesPayload, user: dict = Depends(verify_admin)):
    lead_manager.set_campaign_templates(campaign_id, payload.template_ids)
    return {"status": "success", "redrafted": _retry_template_errors(campaign_id)}


class UpdateCampaignSchedulePayload(BaseModel):
    timezone: str
    from_time: str  # "HH:MM"
    to_time: str    # "HH:MM"
    days: List[str]  # any of _DAY_CODES
    instant: bool = False

@app.post("/api/campaigns/{campaign_id}/schedule")
def set_campaign_schedule(campaign_id: str, payload: UpdateCampaignSchedulePayload, user: dict = Depends(verify_admin)):
    days = [d.lower() for d in payload.days if d.lower() in _DAY_CODES]
    if not days:
        raise HTTPException(status_code=400, detail="Select at least one day.")
    if payload.instant:
        from_min, to_min = 0, 24 * 60
    else:
        from_min = _parse_hhmm_to_minutes(payload.from_time, default=18 * 60 + 30)
        to_min = _parse_hhmm_to_minutes(payload.to_time, default=30)
    try:
        zoneinfo.ZoneInfo(payload.timezone)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Unknown timezone: {payload.timezone}")
    if campaign_id not in lead_manager.state.get("campaigns", {}):
        raise HTTPException(status_code=404, detail="Campaign not found")
    lead_manager.set_campaign_schedule(campaign_id, payload.timezone, from_min, to_min, days)
    _wake_sender()
    fmt = lambda m: f"{(m // 60) % 24:02d}:{m % 60:02d}"
    lead_manager.add_log("INFO", f"Sending window changed: {'all day (instant)' if payload.instant else fmt(from_min) + '-' + fmt(to_min)} "
                                 f"{payload.timezone}, days: {', '.join(days)}.", None, campaign_id)
    return {"status": "success"}

class CampaignStartAtPayload(BaseModel):
    start_at: Optional[str] = None   # "YYYY-MM-DDTHH:MM", India time; empty = cancel the scheduled start


@app.post("/api/campaigns/{campaign_id}/start-at")
def set_campaign_start_at(campaign_id: str, payload: CampaignStartAtPayload, user: dict = Depends(verify_admin)):
    """Schedule a campaign to start by itself at a date and time (India time). Until then
    it waits paused; a stopped campaign is un-stopped so the start can happen. Once
    started it still only sends inside its sending hours."""
    if campaign_id not in lead_manager.state.get("campaigns", {}):
        raise HTTPException(status_code=404, detail="Campaign not found")
    raw = (payload.start_at or "").strip()
    if not raw:
        lead_manager.set_campaign_start_date(campaign_id, None)
        lead_manager.add_log("INFO", "Scheduled start cancelled.", None, campaign_id)
        return {"status": "success", "start_date": None}
    try:
        when = scheduled_start_utc(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Use a date and time like 2026-11-12T18:30.")
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    if when <= now_utc:
        raise HTTPException(status_code=400, detail="Pick a time in the future.")
    if when > now_utc + datetime.timedelta(days=90):
        raise HTTPException(status_code=400, detail="Pick a time within the next 90 days.")
    ist_text = when.astimezone(IST).strftime("%Y-%m-%dT%H:%M")
    lead_manager.set_campaign_running(False, campaign_id=campaign_id)
    lead_manager.clear_campaign_stopped(campaign_id)
    lead_manager.set_campaign_start_date(campaign_id, ist_text)
    lead_manager.add_log("INFO", f"Scheduled to start on {when.astimezone(IST).strftime('%a %d %b %Y, %I:%M %p')} (India time).", None, campaign_id)
    return {"status": "success", "start_date": ist_text}

# Restart = send the campaign again from email 1, each lead getting the same emails it
# got before (its saved email_drafts). Only leads that were emailed and never answered:
# no replies, no out-of-office, no junk / bounced / wrong contact / unsubscribed -- also
# none whose history shows a bounce, or whose address is junk in another campaign.
_RESTART_SENT = {"Sent", "Follow_Up_1_Sent", "Follow_Up_2_Sent", "Follow_Up_3_Sent"}
_RESTART_REPLIED = {"Replied", "Nurture", "Interested", "Not_Interested", "Sample_Approval", "Sample Approval", "MQL", "SQL", "Handed_to_Sales",
                    "Already_Replied"}


def _restart_plan(campaign_id: str, new_templates: bool = False) -> dict:
    leads = lead_manager.get_leads(campaign_id=campaign_id)
    bad = _bad_addresses()
    has_drafts = lambda l: bool(((l.get("email_drafts") or {}).get("initial_pitch") or {}).get("body"))
    ok, junk_hidden, no_drafts, replied_hidden = [], 0, 0, 0
    for l in leads:
        if l.get("status") not in _RESTART_SENT:
            continue
        if _history_block(l) or (l.get("email") or "").lower().strip() in bad:
            junk_hidden += 1
        elif _already_replied(l):
            replied_hidden += 1
        elif not has_drafts(l):
            no_drafts += 1
            if new_templates:
                ok.append(l)   # its emails are made fresh from the templates anyway
        else:
            ok.append(l)
    count = lambda sts: sum(1 for l in leads if l.get("status") in sts)
    return {
        "ids": {l["id"] for l in ok},
        "counts": {
            "total": len(leads),
            "resend": len(ok),
            "resend_by_step": {st: sum(1 for l in ok if l.get("status") == st) for st in sorted(_RESTART_SENT)},
            "replied": count(_RESTART_REPLIED) + replied_hidden,
            "ooo": count({"OOO"}),
            "junk": count({"Junk", "Bounced", "Unsubscribed"}) + junk_hidden,
            "wrong_contact": count({"Wrong_Contact"}),
            "no_drafts": no_drafts,
            "resend_with_templates": len(ok) + (0 if new_templates else no_drafts),
            "not_sent_yet": count({"Pending", "Analyzing", "Ready", "Sending"}),
        },
    }


@app.get("/api/campaigns/{campaign_id}/restart-preview")
def restart_preview(campaign_id: str, user: dict = Depends(verify_admin)):
    if campaign_id not in lead_manager.state.get("campaigns", {}):
        raise HTTPException(status_code=404, detail="Campaign not found")
    return _restart_plan(campaign_id)["counts"]


class CampaignRestartPayload(BaseModel):
    template_ids: List[str] = []   # empty = the same emails as last time; else new emails from these templates


@app.post("/api/campaigns/{campaign_id}/restart")
def restart_campaign(campaign_id: str, payload: Optional[CampaignRestartPayload] = None, user: dict = Depends(verify_admin)):
    """Puts every emailed-but-unanswered lead back to email 1, with the same emails as
    before -- or, when templates are picked, with new emails made from those templates
    (and the campaign uses those templates from now on). The campaign is left paused
    (and un-stopped): the caller then starts it now or schedules it."""
    if campaign_id not in lead_manager.state.get("campaigns", {}):
        raise HTTPException(status_code=404, detail="Campaign not found")
    template_ids = [str(t) for t in ((payload.template_ids if payload else None) or []) if str(t).strip()]
    templates = resolve_campaign_templates(template_ids) if template_ids else []
    if template_ids and not templates:
        raise HTTPException(status_code=400, detail="None of the picked templates exist any more. Pick again.")
    if any(c["id"] == campaign_id and c.get("is_running") for c in lead_manager.get_campaigns()):
        lead_manager.set_campaign_running(False, campaign_id=campaign_id)
    lead_manager.clear_campaign_stopped(campaign_id)
    lead_manager.set_campaign_start_date(campaign_id, None)
    ids = _restart_plan(campaign_id, new_templates=bool(templates))["ids"]
    new_drafts = None
    if templates:
        # Same rule as a Generic-mode campaign: each lead gets one of the picked templates
        # (spread across them), filled in with its own name / company / industry.
        new_drafts = {}
        held, missing = [], []
        for lead in lead_manager.get_leads(campaign_id=campaign_id):
            if lead["id"] in ids:
                segment, drafts, _score = generate_generic_draft(dict(lead, _columns=lead_manager.get_upload_values(lead["id"])),
                                                                 custom_templates=templates)
                left = _unfilled(drafts)
                if left:
                    held.append(lead["id"])   # its row can't fill the template: not sent again
                    missing += [m for m in left if m not in missing]
                    continue
                new_drafts[lead["id"]] = (drafts, segment)
        if held:
            ids = set(ids) - set(held)
            lead_manager.add_log("ERROR", f"{len(held)} lead(s) not restarted: the new template uses "
                                          f"{', '.join('{' + m + '}' for m in missing)}, and their row in the uploaded file has no value for it.",
                                 None, campaign_id)
        lead_manager.set_campaign_templates(campaign_id, [t["id"] for t in templates])
        lead_manager.set_campaign_content_mode(campaign_id, "generic")
    labels = ", ".join(t.get("label") or t["id"] for t in templates)
    n = lead_manager.restart_campaign_leads(
        campaign_id, ids,
        f"Sent again from email 1, with new emails from: {labels}." if templates else "Sent again from email 1, with the same emails as before.",
        new_drafts=new_drafts)
    lead_manager.add_log("INFO", f"Campaign restarted from email 1: {n} lead(s) "
                                 + (f"get new emails from {len(templates)} template(s): {labels}" if templates else "get the same emails again")
                                 + " (no replies, out-of-office, junk or wrong contacts).", None, campaign_id)
    return {"status": "success", "restarted": n}

@app.get("/api/timezones")
def list_timezones(user: dict = Depends(verify_admin)):
    """A curated list, not every IANA zone -- covers India/US/UK/Australia/UTC,
    which is what "India, USA, and every other" in practice means for this
    company's actual outreach targets. Labels carry the friendly name;
    values are the real IANA zone zoneinfo needs for correct DST handling."""
    return {"timezones": [
        {"value": "Asia/Kolkata", "label": "India (IST)"},
        {"value": "America/New_York", "label": "US Eastern"},
        {"value": "America/Chicago", "label": "US Central"},
        {"value": "America/Denver", "label": "US Mountain"},
        {"value": "America/Los_Angeles", "label": "US Pacific"},
        {"value": "Europe/London", "label": "UK"},
        {"value": "Australia/Sydney", "label": "Australia (Sydney)"},
        {"value": "UTC", "label": "UTC"},
    ]}


# --- Email templates (editable library for "generic" content-mode campaigns) ---
# A template is the same 4-stage unit (initial_pitch + 3 follow-ups) the
# fixed GENERIC_TEMPLATES list already uses -- this just makes that unit
# creatable/editable/labelable from the UI instead of hardcoded in Python,
# and lets each campaign pick its own subset to shuffle across instead of
# always drawing from one global fixed list.

class TemplateStagePayload(BaseModel):
    subject: str = ""
    body: str = ""

class TemplatePayload(BaseModel):
    label: str
    add_signature: bool = False   # the mailbox's name / title / phone block at the end
    add_logo: bool = True         # the Go4Database logo image (PNG) under the email
    initial_pitch: TemplateStagePayload
    follow_up_1: TemplateStagePayload
    follow_up_2: TemplateStagePayload
    follow_up_3: TemplateStagePayload

def _template_payload_to_stages(payload: TemplatePayload) -> Dict[str, Dict[str, str]]:
    return {
        "initial_pitch": payload.initial_pitch.dict(),
        "follow_up_1": payload.follow_up_1.dict(),
        "follow_up_2": payload.follow_up_2.dict(),
        "follow_up_3": payload.follow_up_3.dict(),
    }

def resolve_campaign_templates(template_ids: List[str]) -> List[Dict[str, Any]]:
    """A campaign's ticked templates, in its own order: "std:N" ids are the
    ten built-in standard emails, everything else is the user's saved library.
    Standard ids are ignored in a General Solution (its own templates only)."""
    saved = {t["id"]: t for t in lead_manager.get_templates_by_ids([t for t in template_ids if not str(t).startswith("std:")])}
    out = []
    for tid in template_ids:
        t = None if SOLUTION_NAME and str(tid).startswith("std:") else (standard_template_by_id(str(tid)) or saved.get(tid))
        if t:
            out.append(t)
    return out

@app.get("/api/templates/standard")
def list_standard_templates(user: dict = Depends(verify_admin)):
    return {"templates": [] if SOLUTION_NAME else standard_templates()}

@app.get("/api/templates")
def list_templates(user: dict = Depends(verify_admin)):
    return {"templates": lead_manager.get_templates()}

@app.post("/api/templates")
def create_template(payload: TemplatePayload, user: dict = Depends(verify_admin)):
    if not payload.label.strip():
        raise HTTPException(status_code=400, detail="Template label is required.")
    template_id = lead_manager.create_template(payload.label.strip(), _template_payload_to_stages(payload))
    lead_manager.set_template_options(template_id, payload.add_signature, payload.add_logo)
    return {"status": "success", "id": template_id}

@app.put("/api/templates/{template_id}")
def update_template(template_id: str, payload: TemplatePayload, user: dict = Depends(verify_admin)):
    if not payload.label.strip():
        raise HTTPException(status_code=400, detail="Template label is required.")
    updated = lead_manager.update_template(template_id, payload.label.strip(), _template_payload_to_stages(payload))
    if not updated:
        raise HTTPException(status_code=404, detail="Template not found.")
    lead_manager.set_template_options(template_id, payload.add_signature, payload.add_logo)
    return {"status": "success", "redrafted": _retry_template_errors()}

class TemplatePreviewPayload(BaseModel):
    initial_pitch: TemplateStagePayload
    follow_up_1: TemplateStagePayload
    follow_up_2: TemplateStagePayload
    follow_up_3: TemplateStagePayload

@app.post("/api/templates/preview")
def preview_template(payload: TemplatePreviewPayload, user: dict = Depends(verify_admin)):
    """Renders the template being edited against a REAL lead (the first one in
    the active campaign, or a sample if it has none) through the exact same
    filler the sends use, so what the user sees here is what goes out."""
    from agent_logic import build_placeholder_values, _safe_placeholder_fill
    active_id = lead_manager.state.get("active_campaign_id", "default")
    leads = lead_manager.get_leads(campaign_id=active_id)
    if leads:
        lead, source = leads[0], f"{leads[0].get('name') or leads[0].get('email')} (first lead in the active campaign)"
    else:
        lead = {"name": "Jane Smith", "company": "Acme Corp", "industry": "Software", "title": "VP of Sales", "location": "Austin, TX"}
        source = "a sample contact (the active campaign has no leads yet)"
    values = build_placeholder_values(lead)
    rendered = {
        stage: {k: _safe_placeholder_fill(v, **values) for k, v in _template_payload_to_stages(payload)[stage].items()}
        for stage in ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")
    }
    return {"preview_for": source, "values": values, "drafts": rendered}

@app.delete("/api/templates/{template_id}")
def delete_template(template_id: str, user: dict = Depends(verify_admin)):
    deleted = lead_manager.delete_template(template_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Template not found.")
    return {"status": "success"}


# --- Inbox viewer (read-only IMAP browsing, separate from the automated ---
# --- reply/bounce detection the background worker already does) ---------

def _find_inbox_account(account_id: str) -> Dict[str, Any]:
    settings = lead_manager.get_settings()
    # switched-off mailboxes too: they still receive replies to what they sent
    for acc in _reply_check_accounts(settings):
        if acc["id"] == account_id:
            return acc
    raise HTTPException(status_code=404, detail="Sender account not found (it may have been removed).")

@app.get("/api/inbox/accounts")
def inbox_list_accounts(user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    active = {(a.get("id") or a.get("smtp_user")): a.get("is_active", True) is not False for a in settings.get("sender_accounts") or []}
    out = []
    for a in _reply_check_accounts(settings):
        prov = tracking_providers.detect_provider(a)
        readable = zoho_mail_api.is_connected(a) or mail_auth.is_oauth(a) or (prov not in tracking_providers.RELAYS and prov != "microsoft")
        out.append({"id": a["id"], "name": a.get("name") or a["email"], "email": a["email"], "provider": prov,
                    "active": active.get(a["id"], True), "via": "zoho_api" if zoho_mail_api.is_connected(a) else "imap",
                    "readable": readable})
    out.sort(key=lambda x: (x["email"] or "").lower())
    return {"accounts": out}

@app.get("/api/inbox/folders")
def inbox_list_folders(account_id: str, user: dict = Depends(verify_admin)):
    account = _find_inbox_account(account_id)
    try:
        if zoho_mail_api.is_connected(account):
            return {"folders": zoho_mail_api.inbox_folders(account)}
        return {"folders": inbox_viewer.discover_folders(account)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not connect to this mailbox: {e}")

@app.get("/api/inbox/messages")
def inbox_list_messages(account_id: str, folder: str = "INBOX", page: int = 1, page_size: int = 25, q: str = "",
                        user: dict = Depends(verify_admin)):
    account = _find_inbox_account(account_id)
    try:
        if zoho_mail_api.is_connected(account):
            return zoho_mail_api.page_messages(account, folder, page=page, page_size=page_size, query=q)
        return inbox_viewer.list_messages(account, folder=folder, page=page, page_size=page_size, query=q)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not load this mailbox: {e}")

@app.get("/api/inbox/message")
def inbox_get_message(account_id: str, folder: str, message_id: str, user: dict = Depends(verify_admin)):
    account = _find_inbox_account(account_id)
    try:
        if zoho_mail_api.is_connected(account):
            return zoho_mail_api.message(account, message_id)
        return inbox_viewer.get_message(account, folder, message_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not load this message: {e}")


class UpdateCampaignTypePayload(BaseModel):
    campaign_type: str

@app.post("/api/campaigns/{campaign_id}/type")
def set_campaign_type(campaign_id: str, payload: UpdateCampaignTypePayload, user: dict = Depends(verify_admin)):
    if payload.campaign_type not in ("warmup", "real"):
        raise HTTPException(status_code=400, detail="campaign_type must be 'warmup' or 'real'")
    lead_manager.set_campaign_type(campaign_id, payload.campaign_type)
    return {"status": "success"}


class SeedAccountsPayload(BaseModel):
    seed_accounts: List[Dict[str, Any]]

@app.post("/api/deliverability/seed-accounts")
def set_seed_accounts(payload: SeedAccountsPayload, user: dict = Depends(verify_admin)):
    for seed in payload.seed_accounts:
        if not seed.get("email") or not seed.get("imap_password"):
            raise HTTPException(status_code=400, detail="Each seed account needs at least an email and IMAP password.")
    lead_manager.update_settings({"seed_accounts": payload.seed_accounts})
    return {"status": "success"}


class DeliverabilityTestPayload(BaseModel):
    subject: str = "Quick question"
    body: str = "Hi, just checking in - do you have a few minutes this week to connect?"

@app.post("/api/deliverability/test")
def run_deliverability_test(payload: DeliverabilityTestPayload, user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    seed_accounts = settings.get("seed_accounts", [])
    if not seed_accounts:
        raise HTTPException(status_code=400, detail="No seed accounts configured yet.")

    active_accounts = get_sendable_accounts(get_all_enabled_sender_accounts(settings))
    if not active_accounts:
        raise HTTPException(status_code=400, detail="No active sender accounts configured to send the test from.")
    sender_account = active_accounts[0]

    results = send_deliverability_test(payload.subject, payload.body, sender_account, seed_accounts)

    test_entry = {
        "id": str(uuid.uuid4()),
        "sent_at": datetime.datetime.now().isoformat(),
        "sender_email": sender_account.get("email"),
        "subject": payload.subject,
        "results": results
    }

    tests = settings.get("deliverability_tests", [])
    tests.append(test_entry)
    lead_manager.update_settings({"deliverability_tests": tests})

    return test_entry


@app.post("/api/deliverability/tests/{test_id}/refresh")
def refresh_deliverability_test(test_id: str, user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    tests = settings.get("deliverability_tests", [])
    seed_accounts_by_email = {s["email"].lower().strip(): s for s in settings.get("seed_accounts", [])}

    test_entry = next((t for t in tests if t["id"] == test_id), None)
    if not test_entry:
        raise HTTPException(status_code=404, detail="Deliverability test not found.")

    for result in test_entry["results"]:
        if result["folder_status"] in ("Inbox", "Spam"):
            continue  # Already resolved, no need to re-check
        seed = seed_accounts_by_email.get(result["seed_email"].lower().strip())
        if not seed:
            continue
        result["folder_status"] = check_seed_folder_placement(seed, result["message_id"])
        result["checked_at"] = datetime.datetime.now().isoformat()

    lead_manager.update_settings({"deliverability_tests": tests})
    return test_entry


def _sales_handoff(lead: dict, campaign_id: str, reply_body: str, reply_meta: Optional[dict], to_email: Optional[str]):
    """Hands an interested lead to the Full-Cycle Sales Agent, once.

    Off unless Settings has sales_handoff_enabled + URL + shared secret, so a
    copy of this agent that isn't wired to a Sales Agent (e.g. a local Mac
    instance) behaves exactly as before. The Sales Agent continues in the same
    mailbox and thread: it gets the mailbox that received the reply and the
    reply's Message-ID/References, never any password."""
    if SOLUTION_NAME:
        return   # General Solution instances aren't connected to the Sales Agent
    settings = lead_manager.get_settings()
    if not settings.get("sales_handoff_enabled"):
        return
    url = (settings.get("sales_handoff_url") or "").strip()
    secret = (settings.get("sales_handoff_secret") or "").strip()
    if not url or not secret:
        lead_manager.add_log("ERROR", "Sales hand-off is on but the URL or secret is missing in Settings.", lead["id"], campaign_id)
        return
    if lead.get("status") == "Handed_to_Sales" or any(h.get("action") == "Sales Handoff" for h in lead.get("history", [])):
        return
    import requests
    meta = reply_meta or {}
    account = get_sender_account_by_id(settings, lead.get("sender_account_id") or "primary")
    campaign = next((c for c in lead_manager.get_campaigns() if c["id"] == campaign_id), {})
    subject = meta.get("subject") or ((lead.get("email_drafts") or {}).get("initial_pitch") or {}).get("subject", "")
    recent = [f"{h.get('action')}" for h in (lead.get("history") or [])[-6:]]
    payload = {
        "name": lead.get("name") or lead.get("email"), "email": lead.get("email"), "company": lead.get("company") or "",
        "title": lead.get("title"), "industry": lead.get("industry"), "source": "email_agent",
        "source_lead_id": f"{campaign_id}:{lead['id']}", "campaign_id": campaign_id,
        "mailbox_email": (to_email if to_email and to_email != "Unknown" else account.get("email")),
        "thread_subject": subject, "reply_text": reply_body,
        "reply_message_id": meta.get("message_id"), "reply_references": meta.get("references"),
        "history_summary": f"Campaign '{campaign.get('name', campaign_id)}'. Recent: {', '.join(recent)}"[:1500],
    }
    try:
        r = requests.post(url, json=payload, headers={"X-Handoff-Secret": secret}, timeout=20)
        r.raise_for_status()
        sales_id = r.json().get("id")
        lead_manager.update_lead_status(lead["id"], "Handed_to_Sales", "Sales Handoff",
                                        f"Handed to the Sales Agent (sales lead {sales_id}). It continues this conversation from {payload['mailbox_email']}.",
                                        campaign_id=campaign_id)
        lead_manager.add_log("INFO", f"Handed {lead.get('name')} to the Sales Agent.", lead["id"], campaign_id)
    except Exception as e:
        # Left as Interested: the next interested reply tries again, and the
        # lead stays visible to a person in Hot Leads meanwhile.
        lead_manager.add_log("ERROR", f"Sales hand-off failed for {lead.get('name')}: {e}", lead["id"], campaign_id)


# The answer every interested reply gets at once (owner, 2026-11-10), editable in Settings.
MQL_AUTOREPLY_DEFAULT_TEXT = ("Hello! Thank you for reaching out to Go4Database.\n\n"
                              "We\u2019ve received your enquiry. Our team will review your requirements and get back to you "
                              "shortly with a relevant data sample for evaluation.\n\n"
                              "Looking forward to connecting!")
MQL_AUTOREPLY_DEFAULT_CC = "anna@go4database.com"
# "Tell me more" / "maybe later" replies (Nurture, owner 2026-11-19): a softer answer, same CC (the salesperson)
NURTURE_AUTOREPLY_DEFAULT_TEXT = ("Hello! Thank you for your interest in Go4Database.\n\n"
                                  "Our sales team will get back to you shortly with more details on how we can help, "
                                  "including a free data sample you can evaluate.\n\n"
                                  "Looking forward to connecting!")


_SENT_STAGE_DRAFT = {"Email Sent (Initial)": "initial_pitch", "Email Sent (Follow-up 1)": "follow_up_1",
                     "Email Sent (Follow-up 2)": "follow_up_2", "Email Sent (Follow-up 3 / Close)": "follow_up_3"}
_SENT_FROM_RE = re.compile(r"\(Sender:\s*([^)\s]+)\)")


def _earlier_thread(lead: dict, account: dict, campaign_id: str, skip_text: str = "") -> list:
    """The conversation before the lead's latest reply, newest first, as (header, text) pairs to
    quote under the auto-reply: the emails we sent them (rebuilt the way they went out) and any
    earlier replies of theirs. The people CC'd were never on those emails, so threading alone
    cannot show them -- they only see what is quoted in this one (2026-11-26)."""
    campaign = next((c for c in lead_manager.get_campaigns() if c.get("id") == campaign_id), None) or {}
    as_written = _as_written(campaign) and not _template_options(lead, campaign)[0]
    drafts = lead.get("email_drafts") or {}
    settings = lead_manager.get_settings()
    items = []   # (when, header, text)
    fmt = lambda d: d.strftime('%a, %d %b %Y at %I:%M %p')
    for h in lead.get("history") or []:
        key = _SENT_STAGE_DRAFT.get(h.get("action"))
        details = str(h.get("details") or "")
        if not key or "[SIMULATED]" in details or not (drafts.get(key) or {}).get("body"):
            continue
        try:
            when = datetime.datetime.fromisoformat(str(h.get("timestamp")))   # IST, naive
        except Exception:
            continue
        m = _SENT_FROM_RE.search(details)
        sender = account
        if m and m.group(1).lower() != (account.get("email") or "").lower():
            acc = next((a for a in settings.get("sender_accounts", []) if (a.get("email") or a.get("smtp_user") or "").lower() == m.group(1).lower()), None)
            sender = get_sender_account_by_id(settings, acc.get("id") or acc.get("smtp_user")) if acc else account
        body = apply_sender_signature(drafts[key]["body"], sender, as_written=as_written).replace(SIGNATURE_BLOCK_MARKER, "")
        body = deliverability.personal_greeting(body, lead.get("name"))
        addr = (m.group(1) if m else None) or sender.get("sender_email") or sender.get("smtp_user") or ""
        name = sender.get("sender_name") or ""
        items.append((when, f"On {fmt(when)} IST, {name + ' <' + addr + '>' if name else addr} wrote:", body.strip()))
    who = f"{lead.get('name')} <{lead['email']}>" if lead.get("name") else lead["email"]
    skip = " ".join((skip_text or "").split())
    for r in lead.get("replies") or []:
        text = clean_reply_text(r.get("body") or "", lead)
        if not text.strip() or " ".join(text.split()) == skip:
            continue   # the reply being answered now is already quoted first
        try:
            when = datetime.datetime.fromisoformat(str(r.get("timestamp"))).astimezone(IST).replace(tzinfo=None)  # server-local -> IST
        except Exception:
            continue
        items.append((when, f"On {fmt(when)} IST, {who} wrote:", text))
    items.sort(key=lambda x: x[0], reverse=True)
    return [(hd, tx) for _, hd, tx in items]


def _mql_auto_reply(lead: dict, campaign_id: str, reply_meta: Optional[dict], is_simulated: bool, reply_body: str = "",
                    kind: str = "mql"):
    """An interested reply (Interested / Sample request) gets one short answer in its own
    thread, from the mailbox that emailed them, with the team CC'd. Once per lead; on by
    default, switched off (or reworded, or another CC) in Settings.

    The lead's own message is quoted under the answer, as any mail app does: the people
    CC'd never received it (it went to the sending mailbox), so without the quote they
    only saw our answer and not what the lead wrote."""
    settings = lead_manager.get_settings()
    nurture = kind == "nurture"
    label = "Nurture Auto-Reply" if nurture else "MQL Auto-Reply"
    if is_simulated or SOLUTION_NAME or not settings.get("nurture_autoreply_enabled" if nurture else "mql_autoreply_enabled", True):
        return
    if any(h.get("action") == label for h in lead.get("history") or []):
        return
    text = ((settings.get("nurture_autoreply_text") or NURTURE_AUTOREPLY_DEFAULT_TEXT) if nurture
            else (settings.get("mql_autoreply_text") or MQL_AUTOREPLY_DEFAULT_TEXT)).strip()
    cc = [c.strip() for c in re.split(r"[,;\s]+", settings.get("mql_autoreply_cc", MQL_AUTOREPLY_DEFAULT_CC) or "") if "@" in c]
    account = get_sender_account_by_id(settings, lead.get("sender_account_id") or "primary")
    if not account.get("smtp_user") or not account.get("smtp_password"):
        lead_manager.add_log("ERROR", f"{label} to {lead.get('email')} not sent: its mailbox has no login.", lead["id"], campaign_id)
        return
    meta = reply_meta or {}
    subject = (meta.get("subject") or ((lead.get("email_drafts") or {}).get("initial_pitch") or {}).get("subject") or "Go4Database").strip()
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    their_words = clean_reply_text(reply_body or "", lead) if reply_body else ""
    who = f"{lead.get('name') or lead['email']} <{lead['email']}>" if lead.get("name") else lead["email"]
    quote = [(f"On {now_ist_naive().strftime('%a, %d %b %Y at %I:%M %p')} IST, {who} wrote:", their_words)] if their_words.strip() else []
    try:
        quote += _earlier_thread(lead, account, campaign_id, skip_text=their_words)
    except Exception as e:   # the history is a nice-to-have: never let it stop the auto-reply
        lead_manager.add_log("ERROR", f"{label}: could not add the earlier emails for {lead.get('email')}: {e}", lead["id"], campaign_id)
    try:
        send_email_via_smtp(account, lead["email"], subject, text, cc=cc,
                            in_reply_to=meta.get("message_id"), references=meta.get("references"), quote=quote)
    except Exception as e:
        lead_manager.add_log("ERROR", f"{label} to {lead.get('email')} failed: {e}", lead["id"], campaign_id)
        return
    lead_manager.add_lead_history(lead["id"], label,
                                  f"Auto-reply sent from {account.get('email')} to {lead['email']}" + (f", CC {', '.join(cc)}" if cc else "") + f"\nSubject: {subject}",
                                  campaign_id=campaign_id)
    lead_manager.add_log("INFO", f"Sent the {label.lower()} to {lead.get('name')} ({lead.get('email')})" + (f", CC {', '.join(cc)}." if cc else "."), lead["id"], campaign_id)


def handle_received_reply(lead: dict, reply_body: str, campaign_id: str, is_simulated: bool = False, to_email: Optional[str] = None,
                          reply_meta: Optional[dict] = None) -> dict:
    lead_id = lead["id"]
    translation = (reply_meta or {}).get("translation") if "translation" in (reply_meta or {}) else reply_translation(reply_body, lead)
    reply_entry = {
        "timestamp": datetime.datetime.now().isoformat(),
        "sender": lead["email"],
        "to": to_email or "Unknown",
        "body": reply_body
    }
    if translation and translation.get("text_en"):
        reply_entry.update(lang=translation["lang"], lang_name=translation["lang_name"], body_en=translation["text_en"])
    prefix = "[SIMULATED]" if is_simulated else "[REAL]"
    shown = reply_entry.get("body_en") or reply_body
    history_entry = {
        "timestamp": datetime.datetime.now().isoformat(),
        "action": "Reply Received",
        "details": f"{prefix} message{' (translated from ' + reply_entry['lang_name'] + ')' if reply_entry.get('body_en') else ''}: \"{shown[:100]}...\""
    }
    # Persists to SQL (unlike the old direct-mutation + save_state() no-op, which
    # silently lost every reply the next time the server restarted).
    lead_manager.add_lead_reply(lead_id, reply_entry, "Replied", history_entry, campaign_id=campaign_id)
    lead_manager.add_log("INFO", f"Reply received from {lead['name']} ({lead['company']}) {prefix}", lead_id, campaign_id)

    # Process reply classification using AI
    settings = lead_manager.get_settings()
    reply_campaign = next((c for c in lead_manager.get_campaigns() if c["id"] == campaign_id), {})
    # A General Solution sends from templates ("generic") but its replies are the
    # whole point of its custom prompt, so they always go to the AI when a key is set.
    api_key = "" if (reply_campaign.get("content_mode") == "generic" and not SOLUTION_NAME) else settings.get("gemini_api_key", "")

    def process_reply_logic():
        try:
            result = qualify_and_draft_reply(
                lead, 
                reply_body, 
                api_key, 
                sdr_training=settings.get("sdr_training"),
                sdr_persona=settings.get("sdr_persona"),
                profile=(settings.get("solution_profile") or DEFAULT_SOLUTION_PROFILE) if SOLUTION_NAME else None
            )
            score = result.get("qualification_score", 50)
            pain_points = result.get("pain_points", [])
            buying_intent = result.get("buying_intent", "Medium")
            next_action = result.get("next_action", "Nurture lead")
            followup_text = result.get("response_to_send", "")
            # The status comes from the dedicated intent classifier: Gemini (whenever a key
            # is set, template campaigns included) on the person's own words only.
            intent_usage = []
            intent = classify_reply_intent(lead, reply_body, settings.get("gemini_api_key", ""),
                                           subject=(reply_meta or {}).get("subject", ""), usage_sink=intent_usage,
                                           translation=translation)
            intent_status = intent["status"]
            stage = INTENT_STAGE[intent_status]
            for u in intent_usage:
                lead_manager.log_usage_event(
                    "gemini_call", campaign_id=campaign_id, model_name=u["model_name"],
                    prompt_tokens=u["prompt_tokens"], output_tokens=u["output_tokens"],
                    estimated_cost_usd=estimate_gemini_cost(u["model_name"], u["prompt_tokens"], u["output_tokens"]),
                    notes="reply_intent")
            via = "AI" if intent["source"] == "ai" else (
                f"keyword rules, Gemini failed: {intent['ai_error']}" if intent.get("ai_error") else "keyword rules, no Gemini key")
            lead_manager.add_log("AGENT", f"Classified reply from {lead['name']}: {intent_status} ({via}). {intent['reason']}", lead_id, campaign_id=campaign_id)
            # The reply feed's label follows what the AI read: out-of-office = automatic; a
            # "no longer with the company" notice = automatic; anything else a person wrote.
            if (reply_meta or {}).get("feed_id"):
                auto = stage == "OOO" or (intent_status == "Wrong_Contact" and reply_feed.is_auto_body(reply_body))
                reply_feed.set_kind(reply_meta["feed_id"], "auto_reply" if auto else "reply")

            usage = result.get("_gemini_usage")
            if usage:
                lead_manager.log_usage_event(
                    "gemini_call", campaign_id=campaign_id, model_name=usage["model_name"],
                    prompt_tokens=usage["prompt_tokens"], output_tokens=usage["output_tokens"],
                    estimated_cost_usd=estimate_gemini_cost(usage["model_name"], usage["prompt_tokens"], usage["output_tokens"]),
                    notes="reply_classification"
                )

            initial_subject = "Outreach"
            if lead.get("email_drafts") and lead["email_drafts"].get("initial_pitch"):
                initial_subject = lead["email_drafts"]["initial_pitch"].get("subject", "Outreach")

            # Map standard category outputs to state statuses. Each branch below calls
            # update_lead_status(), which persists status + history to SQL directly --
            # the previous code mutated lead["status"]/["history"] in memory and relied
            # on save_state() (a no-op for SQL) to persist it, so every classification
            # result here was silently lost on the next server restart, always
            # reverting to the generic "Replied" status set synchronously when the
            # reply first arrived. (add_lead_reply() above already had this same fix
            # applied; this function was missed.)
            if stage == "SQL":
                lead_manager.update_lead_status(
                    lead_id, "Interested", "SDR SQL Qualified",  # Treated as Hot lead in the app
                    f"Lead qualified as SQL.\nScore: {score}\nBuying Intent: {buying_intent}\nPain Points: {', '.join(pain_points)}\nNext Action: {next_action}",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("INFO", f"Lead {lead['name']} qualified as SQL (Hot).", lead_id, campaign_id=campaign_id)

            elif stage == "Sample Approval":
                lead_manager.update_lead_status(
                    lead_id, "Sample_Approval", "SDR Sample Approval Requested",
                    f"Lead qualified as Sample Approval.\nScore: {score}\nBuying Intent: {buying_intent}\nPain Points: {', '.join(pain_points)}\nNext Action: {next_action}",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("INFO", f"Lead {lead['name']} qualified for Sample Approval.", lead_id, campaign_id=campaign_id)

            elif stage == "OOO":
                lead_manager.update_lead_status(
                    lead_id, "OOO", "OOO Snooze",
                    "Out of office message received. Snoozing automated follow-ups.",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("INFO", f"Snoozing campaigns for {lead['name']} (Out of Office).", lead_id, campaign_id=campaign_id)

            elif stage == "Disqualified":
                if intent_status == "Wrong_Contact":
                    new_status = "Wrong_Contact"
                    details_text = "Lead reported wrong contact. Stopped outbound sequence." + (
                        f" Points to: {intent['redirect_to']}" if intent.get("redirect_to") else "") + f"\nWhy: {intent['reason']}"
                    action_text = "Wrong Contact / Stopped"
                    log_msg = f"Stopped campaign for {lead['name']} (Wrong Contact)."
                else:
                    new_status = "Not_Interested"
                    details_text = f"Lead marked not interested. Removed from outbound sequences.\nWhy: {intent['reason']}"
                    action_text = "Not Interested / Stopped"
                    log_msg = f"Stopped outreach for {lead['name']} (Not Interested)."

                lead_manager.update_lead_status(lead_id, new_status, action_text, details_text, campaign_id=campaign_id)
                lead_manager.add_log("INFO", log_msg, lead_id, campaign_id=campaign_id)

            elif stage == "Nurture":
                lead_manager.update_lead_status(
                    lead_id, "Nurture", "Nurture: wants to know more",
                    f"Curious but not ready yet: nurture this lead.\nWhy: {intent['reason']}\nNext Action: {next_action}",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("INFO", f"Lead {lead['name']} needs nurturing (asked to hear more / later).", lead_id, campaign_id=campaign_id)
                _mql_auto_reply(lead, campaign_id, reply_meta, is_simulated, reply_body, kind="nurture")

            else:  # MQL / other
                lead_manager.update_lead_status(
                    lead_id, "Replied", "SDR MQL Qualified",
                    f"Lead qualified as MQL.\nScore: {score}\nBuying Intent: {buying_intent}\nPain Points: {', '.join(pain_points)}\nNext Action: {next_action}",
                    campaign_id=campaign_id
                )
                lead_manager.add_log("INFO", f"Lead {lead['name']} qualified as MQL (Replied).", lead_id, campaign_id=campaign_id)

            if stage in ("SQL", "Sample Approval"):
                _mql_auto_reply(lead, campaign_id, reply_meta, is_simulated, reply_body)
                _sales_handoff(lead, campaign_id, reply_body, reply_meta, to_email)

            # If a follow-up response was generated, persist it too (same bug: this used
            # to be a direct lead["email_drafts"][...] mutation relying on the no-op
            # save_state()).
            if followup_text:
                lead_manager.update_lead_email_body(lead_id, "reply_nurture", f"Re: {initial_subject}", followup_text, campaign_id=campaign_id)
                lead_manager.add_log("INFO", f"Custom reply draft generated for {lead['name']}.", lead_id, campaign_id=campaign_id)

            # lead_stage/qualification_score/pain_points/buying_intent/next_action have
            # no dedicated SQL columns -- kept in-memory only (unchanged from before)
            # since nothing downstream currently reads them back after a restart.
            with lead_manager.lock:
                lead["lead_stage"] = stage
                lead["qualification_score"] = score
                lead["pain_points"] = pain_points
                lead["buying_intent"] = buying_intent
                lead["next_action"] = next_action

        except Exception as e:
            lead_manager.add_log("ERROR", f"Error classifying reply for {lead['name']}: {str(e)}", lead_id, campaign_id=campaign_id)
            
    threading.Thread(target=process_reply_logic, daemon=True).start()
    return lead

@app.post("/api/leads/reclassify-interested")
def reclassify_interested_leads(user: dict = Depends(verify_admin)):
    """
    One-time correction pass: re-run reply classification (using the current,
    improved classifier -- see qualify_and_draft_reply's automated-reply
    detection) against every lead currently marked "Interested", using their
    actual most recent reply text. Leads that were misclassified before that
    fix existed (e.g. an automated acknowledgment, or a plain "not interested"
    that slipped past the old keyword list) get moved to whatever their reply
    actually supports. Uses the exact same stage-to-status mapping as a live
    incoming reply (handle_received_reply above), just triggered manually
    across the existing backlog instead of on arrival.
    """
    settings = lead_manager.get_settings()
    api_key = settings.get("gemini_api_key", "")
    campaigns_by_id = {c["id"]: c for c in lead_manager.get_campaigns()}

    checked = 0
    reclassified = []
    skipped_no_reply = 0

    for campaign_id in campaigns_by_id:
        leads = lead_manager.get_leads(campaign_id=campaign_id)
        for lead in leads:
            if lead.get("status") != "Interested":
                continue

            replies = lead.get("replies") or []
            if not replies:
                skipped_no_reply += 1
                continue

            reply_body = replies[-1].get("body", "")
            if not reply_body.strip():
                skipped_no_reply += 1
                continue

            checked += 1
            campaign = campaigns_by_id.get(campaign_id, {})
            lead_api_key = "" if (campaign.get("content_mode") == "generic" and not SOLUTION_NAME) else api_key

            try:
                result = qualify_and_draft_reply(
                    lead, reply_body, lead_api_key,
                    sdr_training=settings.get("sdr_training"),
                    sdr_persona=settings.get("sdr_persona"),
                    profile=(settings.get("solution_profile") or DEFAULT_SOLUTION_PROFILE) if SOLUTION_NAME else None
                )
            except Exception as e:
                lead_manager.add_log("ERROR", f"Reclassification failed for {lead.get('name')}: {e}", lead["id"], campaign_id=campaign_id)
                continue

            usage = result.get("_gemini_usage")
            if usage:
                lead_manager.log_usage_event(
                    "gemini_call", campaign_id=campaign_id, model_name=usage["model_name"],
                    prompt_tokens=usage["prompt_tokens"], output_tokens=usage["output_tokens"],
                    estimated_cost_usd=estimate_gemini_cost(usage["model_name"], usage["prompt_tokens"], usage["output_tokens"]),
                    notes="reply_reclassification"
                )

            stage = result.get("lead_stage", "MQL")
            next_action = result.get("next_action", "")
            followup_text = result.get("response_to_send", "")

            if stage == "SQL":
                new_status = "Interested"
            elif stage == "Sample Approval":
                new_status = "Sample_Approval"
            elif stage == "OOO":
                new_status = "OOO"
            elif stage == "Disqualified":
                new_status = "Wrong_Contact" if ("wrong" in next_action.lower() or "wrong" in followup_text.lower()) else "Not_Interested"
            else:  # MQL / other
                new_status = "Replied"

            if new_status == "Interested":
                continue  # re-verified as correctly Interested, nothing to change

            lead_manager.update_lead_status(
                lead["id"], new_status, "Reclassified (manual reverification pass)",
                f"Re-checked against the improved reply classifier and moved from Interested to {new_status}. "
                f"Original reply: \"{reply_body[:200]}\"",
                campaign_id=campaign_id
            )
            lead_manager.add_log(
                "INFO",
                f"Reclassified {lead.get('name')} from Interested to {new_status} on reverification.",
                lead["id"], campaign_id=campaign_id
            )
            reclassified.append({
                "lead_id": lead["id"],
                "name": lead.get("name"),
                "campaign_id": campaign_id,
                "campaign_name": campaign.get("name"),
                "new_status": new_status,
                "reply_excerpt": reply_body[:150]
            })

    return {
        "checked": checked,
        "skipped_no_reply": skipped_no_reply,
        "reclassified_count": len(reclassified),
        "reclassified": reclassified
    }

@app.post("/api/campaign/simulate-reply")
async def simulate_reply(payload: dict, user: dict = Depends(verify_admin)):
    lead_id = payload.get("lead_id")
    reply_body = payload.get("reply_body")
    
    if not lead_id or not reply_body:
        raise HTTPException(status_code=400, detail="Missing lead_id or reply_body")
        
    campaign_id = lead_manager.find_campaign_id_for_lead(lead_id)
    if not campaign_id:
        raise HTTPException(status_code=404, detail="Campaign not found for lead")
        
    lead = lead_manager.get_lead(lead_id, campaign_id=campaign_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")

    settings = lead_manager.get_settings()
    sender_account = get_sender_account_by_id(settings, lead.get("sender_account_id"))
    to_email = sender_account.get("email") if sender_account else None

    handle_received_reply(lead, reply_body, campaign_id, is_simulated=True, to_email=to_email)
    return {"status": "success", "message": "Reply injection started"}

# Serve Frontend
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")

# ===========================================================================
# Mailboxes & Tracking: every sender account grouped by provider, with tests
# for sending, receiving (where its replies really land) and the provider's
# tracking API; delivery events from relays (SMTP2GO, SendGrid, Brevo,
# Mailgun, SES) stop bounced / unsubscribed leads and can be downloaded.
# ===========================================================================
import imaplib
import tracking_providers
import zoho_mail_api

_MAILBOX_SECRETS = ("smtp_password", "tracking_api_key", "aws_secret_access_key", "zoho_client_secret", "zoho_refresh_token",
                    "oauth_refresh_token")
_REPLIED_STATUSES = {"Replied", "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Handed_to_Sales"}
_tests_lock = threading.Lock()


def _mailbox_list(settings: dict) -> list:
    """Raw accounts as configured (primary + rotation), each with its provider."""
    out = []
    if settings.get("smtp_user"):
        out.append({
            "id": "primary", "is_primary": True, "name": settings.get("sender_name") or "Primary Sender",
            "email": settings.get("sender_email") or settings.get("smtp_user"), "smtp_user": settings.get("smtp_user"),
            "smtp_password": settings.get("smtp_password") or "", "smtp_server": settings.get("smtp_server") or "smtp.gmail.com",
            "smtp_port": int(settings.get("smtp_port") or 587), "imap_server": settings.get("imap_server") or "",
            "imap_port": int(settings.get("imap_port") or 993), "daily_cap": int(settings.get("daily_cap") or 50),
            "reply_to": settings.get("reply_to") or "", "receive_only": False, "is_active": True,
            "provider": settings.get("provider") or "",
        })
    for acc in settings.get("sender_accounts") or []:
        a = dict(acc)
        a["id"] = acc.get("id") or acc.get("smtp_user")
        a["email"] = acc.get("email") or acc.get("smtp_user")
        a["is_active"] = acc.get("is_active", True) is not False
        out.append(a)
    for a in out:
        a["provider"] = tracking_providers.detect_provider(a)
    return out


def _mailbox(settings: dict, mailbox_id: str) -> dict:
    for a in _mailbox_list(settings):
        if a["id"] == mailbox_id:
            return a
    raise HTTPException(status_code=404, detail="Mailbox not found")


def _public_mailbox(a: dict) -> dict:
    out = {k: v for k, v in a.items() if k not in _MAILBOX_SECRETS}
    out["has_password"] = bool(a.get("smtp_password"))
    out["has_tracking_key"] = bool(a.get("tracking_api_key") or a.get("aws_secret_access_key"))
    out["tracking_ready"] = tracking_providers.has_credentials(a)
    out["is_relay"] = a["provider"] in tracking_providers.RELAYS
    out["provider_label"] = tracking_providers.PROVIDER_LABELS.get(a["provider"], a["provider"])
    out["zoho_api_connected"] = zoho_mail_api.is_connected(a)
    out["oauth_connected"] = mail_auth.is_oauth(a)
    return out


def _smtp_open(acc: dict):
    """Connects and logs in the same way sending does (port 465 = SSL, else STARTTLS)."""
    host, port = acc.get("smtp_server") or "smtp.gmail.com", int(acc.get("smtp_port") or 587)
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.starttls()
    server.login(acc.get("smtp_user"), acc.get("smtp_password"))
    return server


_AUTH_HINTS = {
    "google": "Google needs an App Password (Google Account > Security > 2-Step Verification > App passwords), not the normal password.",
    "microsoft": "Microsoft 365 needs 'Authenticated SMTP' turned on for this mailbox (admin centre > user > Mail > Manage email apps).",
    "zoho": "Zoho needs an app-specific password, and the server must match the account's region (smtp.zoho.com / .in / .eu).",
    "smtp2go": "Use the SMTP user's username and password from SMTP2GO > Sending > SMTP Users (not the API key).",
    "sendgrid": "SendGrid's SMTP username is literally 'apikey' and the password is the API key.",
    "brevo": "Use the SMTP login and SMTP key from Brevo > SMTP & API (not the account password).",
    "mailgun": "Use the domain's SMTP credentials from Mailgun > Sending > Domain settings.",
    "ses": "Use SES SMTP credentials (created in SES > SMTP settings), not your AWS access keys.",
}


def _save_test(mailbox_id: str, kind: str, ok: bool, message: str) -> dict:
    with _tests_lock:
        tests = dict(lead_manager.get_settings().get("mailbox_tests") or {})
        entry = dict(tests.get(mailbox_id) or {})
        entry[kind] = {"ok": bool(ok), "message": message[:400], "at": datetime.datetime.utcnow().isoformat() + "Z"}
        tests[mailbox_id] = entry
        lead_manager.update_settings({"mailbox_tests": tests})
    return {"ok": bool(ok), "message": message}


def _test_smtp(acc: dict) -> dict:
    if acc.get("receive_only"):
        return _save_test(acc["id"], "smtp", True, "Receive-only mailbox: it doesn't send campaigns.")
    t0 = time.time()
    try:
        server = _smtp_open(acc)
        server.quit()
        return _save_test(acc["id"], "smtp", True, f"SMTP login OK ({time.time() - t0:.1f} s). Nothing was sent.")
    except smtplib.SMTPAuthenticationError as e:
        hint = _AUTH_HINTS.get(acc["provider"], "")
        return _save_test(acc["id"], "smtp", False, f"Login refused ({e.smtp_code}). {hint}".strip())
    except Exception as e:
        return _save_test(acc["id"], "smtp", False, f"Couldn't connect to {acc.get('smtp_server')}:{acc.get('smtp_port')}: {e}")


def _receiver_for(settings: dict, acc: dict):
    """The mailbox whose inbox actually gets this account's replies."""
    own = (acc.get("email") or "").strip().lower()
    target = (acc.get("reply_to") or "").strip().lower() or own
    is_relay = acc["provider"] in tracking_providers.RELAYS
    if target == own and not is_relay:
        return acc, ""
    # A relay can't receive: its replies land in the real mailbox with that
    # address (often the same address, added here as a Google / Zoho account).
    for a in _mailbox_list(settings):
        if a["id"] == acc["id"] or a["provider"] in tracking_providers.RELAYS:
            continue
        if (a.get("email") or "").lower() == target or (a.get("smtp_user") or "").lower() == target:
            return a, target
    if is_relay and not (acc.get("reply_to") or "").strip():
        return acc, ""
    return None, target


def _test_receive(settings: dict, acc: dict) -> dict:
    recv, target = _receiver_for(settings, acc)
    if recv is None:
        return _save_test(acc["id"], "receive", False,
                          f"Replies go to {target}, but that mailbox isn't added here, so nobody reads them. "
                          "Add it as a Receive-only mailbox with its IMAP password.")
    if recv["provider"] in tracking_providers.RELAYS and recv is acc:
        return _save_test(acc["id"], "receive", False,
                          f"{tracking_providers.PROVIDER_LABELS[acc['provider']]} can only send. Set a Reply-To mailbox "
                          "(a real Google / Zoho inbox added here) so replies can be read.")
    if recv["provider"] == "microsoft" and not mail_auth.is_oauth(recv):
        return _save_test(acc["id"], "receive", False,
                          "Microsoft 365 blocks password (Basic Auth) IMAP logins, so the agent can't read this inbox. "
                          "Route replies with Reply-To to a Google or Zoho mailbox added here.")
    host = recv.get("imap_server") or get_imap_server_from_smtp(recv.get("smtp_server") or "smtp.gmail.com")
    port = int(recv.get("imap_port") or 993)
    via = f" (replies routed to {recv.get('email')})" if recv is not acc else ""
    if zoho_mail_api.is_connected(recv):
        try:
            return _save_test(acc["id"], "receive", True, f"Read through the Zoho Mail API: {zoho_mail_api.inbox_count(recv)}{via}.")
        except Exception as e:
            return _save_test(acc["id"], "receive", False, f"Zoho Mail API{via}: {e}")
    try:
        m = imaplib.IMAP4_SSL(host, port, timeout=20)
        m.login(recv.get("smtp_user"), recv.get("smtp_password"))
        typ, data = m.select("INBOX", readonly=True)
        count = data[0].decode() if typ == "OK" and data and data[0] else "?"
        m.logout()
        return _save_test(acc["id"], "receive", True, f"Inbox readable: {count} messages in INBOX{via}.")
    except imaplib.IMAP4.error as e:
        hint = _AUTH_HINTS.get(recv["provider"], "")
        if recv["provider"] == "microsoft":   # reading needs IMAP, not "Authenticated SMTP" (that one is for sending)
            hint = ("Outlook.com: turn on IMAP in Outlook.com > Settings > Mail > Forwarding and IMAP > "
                    "'Let devices and apps use IMAP'." if (recv.get("smtp_server") or "").startswith("smtp-mail.outlook")
                    else "Microsoft 365: tick 'IMAP' for this mailbox (admin centre > Users > the user > Mail > Manage email apps).")
        return _save_test(acc["id"], "receive", False, f"IMAP login refused at {host}{via}: {e}. {hint}".strip())
    except Exception as e:
        return _save_test(acc["id"], "receive", False, f"Couldn't reach {host}:{port}{via}: {e}")


def _test_tracking(acc: dict) -> dict:
    try:
        return _save_test(acc["id"], "tracking", True, tracking_providers.check(acc))
    except tracking_providers.TrackingError as e:
        return _save_test(acc["id"], "tracking", False, str(e))
    except Exception as e:
        return _save_test(acc["id"], "tracking", False, f"Tracking check failed: {e}")


@app.get("/api/mailboxes")
def mailboxes_list(user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    counts = lead_manager.provider_event_counts(30)
    rows = []
    try:
        wn_stats, wn_checks = warmup_network.stats(7), warmup_network.latest_checks()
    except Exception:
        wn_stats, wn_checks = {}, {}
    for a in _mailbox_list(settings):
        row = _public_mailbox(a)
        row["events_30d"] = counts.get(a["id"], {})
        row["warmup_health"] = (wn_stats.get(a["id"]) or {}).get("health")
        chk = wn_checks.get(a["id"])
        row["health_check"] = {"status": chk.get("status"), "started_at": chk.get("started_at")} if chk else None
        rows.append(row)
    return {"mailboxes": rows, "tests": settings.get("mailbox_tests") or {},
            "providers": [{"id": k, "label": v, "relay": k in tracking_providers.RELAYS}
                          for k, v in tracking_providers.PROVIDER_LABELS.items()],
            "test_all": dict(_test_all_state)}


class MailboxTestPayload(BaseModel):
    to: Optional[str] = None


@app.post("/api/mailboxes/{mailbox_id}/test/{kind}")
def mailbox_test(mailbox_id: str, kind: str, payload: Optional[MailboxTestPayload] = None,
                 user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    acc = _mailbox(settings, mailbox_id)
    if kind == "smtp":
        return _test_smtp(acc)
    if kind == "receive":
        return _test_receive(settings, acc)
    if kind == "tracking":
        return _test_tracking(acc)
    if kind == "send":
        to = ((payload.to if payload else "") or user.get("email") or "").strip()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", to):
            raise HTTPException(status_code=400, detail="Enter the address to send the test email to.")
        sender = get_sender_account_by_id(settings, mailbox_id)
        name = SOLUTION_NAME or "the Email Agent"
        try:
            ok = send_email_via_smtp(sender, to, f"Test email from {name}",
                                     f"Hi,\n\nThis is a test email sent through {acc.get('email')} "
                                     f"({tracking_providers.PROVIDER_LABELS.get(acc['provider'], acc['provider'])}).\n\n"
                                     "If it reached your inbox (not spam), this mailbox is ready to send.")
            if not ok:
                return _save_test(mailbox_id, "send", False, "This mailbox has no SMTP username / password saved.")
            return _save_test(mailbox_id, "send", True, f"Test email sent to {to}. Check it arrived in the inbox, not spam.")
        except Exception as e:
            return _save_test(mailbox_id, "send", False, f"Sending failed: {e}")
    raise HTTPException(status_code=404, detail="Unknown test")


class ZohoApiConnectPayload(BaseModel):
    client_id: str
    client_secret: str
    code: str


def _update_sender_account(mailbox_id: str, fields: dict, drop: tuple = ()):
    settings = lead_manager.get_settings()
    accounts = [dict(a) for a in settings.get("sender_accounts") or []]
    for a in accounts:
        if (a.get("id") or a.get("smtp_user")) == mailbox_id:
            a.update(fields)
            for k in drop:
                a.pop(k, None)
            lead_manager.update_settings({"sender_accounts": accounts})
            return a
    raise HTTPException(status_code=400, detail="Only mailboxes in the rotation list can be connected to the Zoho Mail API.")


class DailyCapsPayload(BaseModel):
    ids: List[str]
    cap: int = 50
    mode: str = "at_least"     # at_least: raise to cap (never lower) | exact: set to cap | left_today: cap = sent today + cap


@app.post("/api/mailboxes/daily-caps")
def mailboxes_daily_caps(payload: DailyCapsPayload, user: dict = Depends(verify_admin)):
    """Bulk daily-limit change from Mailbox Availability."""
    cap = int(payload.cap)
    if not 1 <= cap <= 2000:
        raise HTTPException(status_code=400, detail="The daily limit must be between 1 and 2000.")
    if payload.mode not in ("at_least", "exact", "left_today"):
        raise HTTPException(status_code=400, detail="Unknown mode.")
    settings = lead_manager.get_settings()
    progress = calculate_warmup_progress(lead_manager.state)
    wanted = set(payload.ids)
    accounts = [dict(a) for a in settings.get("sender_accounts") or []]
    changes, primary_cap = [], None

    def new_cap(old, email):
        sent = int((progress.get((email or "").lower().strip()) or {}).get("sent_today", 0))
        if payload.mode == "exact":
            return cap
        if payload.mode == "left_today":
            return max(old, sent + cap)
        return max(old, cap)

    for a in accounts:
        aid = a.get("id") or a.get("smtp_user")
        if aid in wanted:
            old = int(a.get("daily_cap") or 50)
            nc = new_cap(old, a.get("email") or a.get("smtp_user"))
            if nc != old:
                a["daily_cap"] = nc
                changes.append({"email": a.get("email") or a.get("smtp_user"), "from": old, "to": nc})
    if "primary" in wanted and settings.get("smtp_user"):
        old = int(settings.get("daily_cap") or 50)
        primary_cap = new_cap(old, settings.get("sender_email") or settings.get("smtp_user"))
        if primary_cap != old:
            changes.append({"email": settings.get("sender_email") or settings.get("smtp_user"), "from": old, "to": primary_cap})
    if changes:
        upd = {"sender_accounts": accounts}
        if primary_cap is not None:
            upd["daily_cap"] = primary_cap
        lead_manager.update_settings(upd)
        lead_manager.add_log("INFO", f"Daily limits changed for {len(changes)} mailbox(es): " +
                             ", ".join(f"{c['email']} {c['from']}->{c['to']}" for c in changes[:20]) +
                             (" ..." if len(changes) > 20 else ""))
    return {"changed": changes, "unchanged": len(wanted) - len(changes)}


@app.post("/api/mailboxes/{mailbox_id}/zoho-api")
def mailbox_zoho_api_connect(mailbox_id: str, payload: ZohoApiConnectPayload, user: dict = Depends(verify_admin)):
    """Reads this Zoho mailbox through the Zoho Mail API instead of IMAP (for orgs that keep IMAP off)."""
    acc = _mailbox(lead_manager.get_settings(), mailbox_id)
    if acc["provider"] != "zoho":
        raise HTTPException(status_code=400, detail="This is not a Zoho mailbox.")
    try:
        fields = zoho_mail_api.connect(acc, payload.client_id, payload.client_secret, payload.code)
    except zoho_mail_api.ZohoApiError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except zoho_mail_api.requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Couldn't reach Zoho: {e}")
    # Zoho only takes the login at the account's own region: the API just told us
    # which one it is, so a mailbox saved on another region's servers is moved to it
    # (two mailboxes added on smtp.zoho.com for .in accounts got "Login refused (535)").
    dc = fields.get("zoho_dc")
    if dc and re.search(r"(^|\.)zoho\.[a-z.]+$", (acc.get("smtp_server") or "").lower()) \
            and (acc.get("smtp_server") or "").lower() != f"smtp.zoho.{dc}":
        fields = dict(fields, smtp_server=f"smtp.zoho.{dc}", imap_server=f"imap.zoho.{dc}")
        lead_manager.add_log("INFO", f"{acc.get('email')}: moved to Zoho's .{dc} servers (smtp.zoho.{dc}), "
                                     f"the region its Zoho account is on.")
    saved = _update_sender_account(mailbox_id, fields)
    result = _test_receive(lead_manager.get_settings(), _mailbox(lead_manager.get_settings(), mailbox_id))
    lead_manager.add_log("INFO", f"{saved.get('email')} connected to the Zoho Mail API (replies read without IMAP).")
    return {"status": "success", "test": result}


@app.delete("/api/mailboxes/{mailbox_id}/zoho-api")
def mailbox_zoho_api_disconnect(mailbox_id: str, user: dict = Depends(verify_admin)):
    _update_sender_account(mailbox_id, {}, drop=ZOHO_API_FIELDS)
    return {"status": "success"}


# ---------------------------------------------------------------------------
# "Sign in with Google / Microsoft" mailboxes (OAuth, 2026-11-27): no app passwords.
# Setup once: Settings > Email Accounts > "Sign-in apps" takes each provider's Client ID
# and secret; the redirect URI to register there is shown on the same card.
# ---------------------------------------------------------------------------

def _oauth_find_account(email: str):
    email = (email or "").strip().lower()
    for a in _mailbox_list(lead_manager.get_settings()):
        if (a.get("smtp_user") or a.get("email") or "").strip().lower() == email and mail_auth.is_oauth(a):
            return a
    return None


def _oauth_save_refresh_token(email: str, token: str):
    email = (email or "").strip().lower()
    settings = lead_manager.get_settings()
    accounts = [dict(a) for a in settings.get("sender_accounts") or []]
    for a in accounts:
        if (a.get("smtp_user") or a.get("email") or "").strip().lower() == email and a.get("auth_type") == "oauth":
            a["oauth_refresh_token"] = token
            lead_manager.update_settings({"sender_accounts": accounts})
            return


def _oauth_redirect_uri(request: Request, provider: str) -> str:
    """Where Google / Microsoft send the browser back. The same address must be registered in
    their app settings: Settings shows it. Behind the web server, X-Forwarded-* give the real host."""
    shared = os.getenv("OAUTH_REDIRECT_BASE", "").rstrip("/")
    if shared:   # a workspace of the email platform: one return address for every workspace
        return f"{shared}/api/oauth/{provider}/callback"
    base = (lead_manager.get_settings().get("oauth_public_base") or "").rstrip("/")
    if not base:
        proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
        host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
        base = f"{proto}://{host}"
    return f"{base}{URL_PREFIX}/api/oauth/{provider}/callback"


class OAuthAppPayload(BaseModel):
    provider: str
    client_id: str = ""
    client_secret: str = ""          # empty = keep the saved one
    public_base: Optional[str] = None


@app.get("/api/oauth/status")
def oauth_status(request: Request, user: dict = Depends(verify_admin)):
    out = {}
    for prov in mail_auth.PROVIDERS:
        cid, sec = mail_auth.client(prov)
        managed = mail_auth.managed_by_platform(prov)
        out[prov] = {"label": mail_auth.PROVIDERS[prov]["label"], "configured": bool(cid and sec), "managed": managed,
                     "client_id": "" if managed else cid, "has_secret": bool(sec), "redirect_uri": _oauth_redirect_uri(request, prov)}
    return {"providers": out, "public_base": lead_manager.get_settings().get("oauth_public_base") or "",
            "platform": bool(os.getenv("PLATFORM_URL"))}


@app.post("/api/oauth/app")
def oauth_save_app(payload: OAuthAppPayload, user: dict = Depends(verify_admin)):
    if payload.provider not in mail_auth.PROVIDERS:
        raise HTTPException(status_code=400, detail="Unknown provider")
    if os.getenv("PLATFORM_URL"):   # a customer workspace: the platform provides the sign-in apps
        raise HTTPException(status_code=403, detail="Sign-in apps are managed by the platform.")
    cid_key, sec_key = mail_auth.SETTING_KEYS[payload.provider]
    upd = {cid_key: payload.client_id.strip()}
    if payload.client_secret.strip():
        upd[sec_key] = payload.client_secret.strip()
    if payload.public_base is not None:
        upd["oauth_public_base"] = payload.public_base.strip().rstrip("/")
    lead_manager.update_settings(upd)
    return {"status": "success", "configured": mail_auth.is_configured(payload.provider)}


@app.get("/api/oauth/{provider}/start")
def oauth_start(provider: str, request: Request, login_hint: str = "", user: dict = Depends(verify_admin)):
    """The address of the provider's sign-in page; the browser goes there, the person signs in."""
    try:
        # "w": which workspace started it, so the platform's shared return address can hand the
        # browser back to it (the workspace then checks the signature itself)
        url = mail_auth.authorize_url(provider, _oauth_redirect_uri(request, provider),
                                      {"u": user.get("id"), "w": os.getenv("WORKSPACE_SLUG", "")},
                                      unsubscribe_secret(), login_hint.strip())
    except mail_auth.OAuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"url": url}


def _oauth_back(ok: bool, message: str) -> RedirectResponse:
    q = urllib.parse.urlencode({"oauth": "ok" if ok else "error", "msg": message[:300]})
    return RedirectResponse(f"{URL_PREFIX}/?{q}#mailboxes", status_code=302)


@app.get("/api/oauth/{provider}/callback")
def oauth_callback(provider: str, request: Request, code: str = "", state: str = "", error: str = "",
                   error_description: str = ""):
    """Google / Microsoft send the browser here after sign-in. The signed `state` proves an admin of
    this agent started it; the mailbox is added (or reconnected) and the browser goes back to Email Accounts."""
    if error:
        return _oauth_back(False, "Sign-in was cancelled." if error == "access_denied" else f"{error}: {error_description}")
    try:
        st = mail_auth.read_state(state, unsubscribe_secret())
        if st.get("p") != provider or provider not in mail_auth.PROVIDERS:
            raise mail_auth.OAuthError("The sign-in link doesn't match this provider. Start again.")
        info = mail_auth.exchange_code(provider, code, _oauth_redirect_uri(request, provider))
    except mail_auth.OAuthError as e:
        return _oauth_back(False, str(e))
    except requests.RequestException as e:
        return _oauth_back(False, f"Couldn't reach {mail_auth.PROVIDERS.get(provider, {}).get('label', provider)}: {e}")
    fields = mail_auth.account_fields(provider, info["email"], info["name"], info["refresh_token"], info.get("personal", False))
    settings = lead_manager.get_settings()
    accounts = [dict(a) for a in settings.get("sender_accounts") or []]
    existing = next((a for a in accounts if (a.get("smtp_user") or a.get("email") or "").strip().lower() == info["email"]), None)
    if existing:   # reconnect: keep its id, limits, name and settings; only the login changes
        keep_name = existing.get("name")
        existing.update(fields)
        if keep_name:
            existing["name"] = keep_name
        verb = "reconnected"
    else:
        accounts.append(dict(fields, id=f"rot_{int(time.time() * 1000)}_{uuid.uuid4().hex[:5]}", daily_cap=50,
                             is_active=True, title="", reply_to=""))
        verb = "added"
    lead_manager.update_settings({"sender_accounts": accounts})
    lead_manager.add_log("INFO", f"{info['email']} {verb} with {mail_auth.PROVIDERS[provider]['label']} sign-in (no app password).")
    return _oauth_back(True, f"{info['email']} {verb} with {mail_auth.PROVIDERS[provider]['label']} sign-in.")


# ---------------------------------------------------------------------------
# Customers (2026-11-30): this agent's admin is the Super Admin of the email platform
# (go4database.in/email). The platform does the work (sign-up, workspaces); this agent shows its
# accounts and approvals and acts on them through the platform's admin API, on the same server,
# with a shared key. Only set on the main Email Agent:
#   PLATFORM_ADMIN_API   e.g. http://127.0.0.1:5009/email
#   PLATFORM_ADMIN_KEY   the same value as the platform's PLATFORM_ADMIN_KEY
#   PLATFORM_PUBLIC_ORIGIN  e.g. https://go4database.in  ("log in as" opens the workspace there)
# ---------------------------------------------------------------------------
PLATFORM_ADMIN_API = os.getenv("PLATFORM_ADMIN_API", "").rstrip("/")
PLATFORM_ADMIN_KEY = os.getenv("PLATFORM_ADMIN_KEY", "")
PLATFORM_PUBLIC_ORIGIN = os.getenv("PLATFORM_PUBLIC_ORIGIN", "https://go4database.in").rstrip("/")
_PLATFORM_ACTIONS = ("approve", "reject", "suspend", "resume", "open", "note", "reset-link")


def _platform_enabled() -> bool:
    return bool(PLATFORM_ADMIN_API and PLATFORM_ADMIN_KEY and not SOLUTION_NAME)


def _platform_call(method: str, path: str, user: dict, params: Optional[dict] = None, body: Optional[dict] = None):
    if not _platform_enabled():
        raise HTTPException(status_code=404, detail="The email platform isn't connected to this agent.")
    try:
        r = requests.request(method, f"{PLATFORM_ADMIN_API}{path}", params=params, json=body, timeout=60,
                             headers={"X-Platform-Key": PLATFORM_ADMIN_KEY,
                                      "X-Platform-Actor": (user.get("email") or user.get("name") or "admin")})
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="The email platform isn't answering right now. Try again in a minute.")
    try:
        data = r.json()
    except ValueError:
        data = {"detail": r.text[:200]}
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=data.get("detail") if isinstance(data, dict) else str(data))
    return data


@app.get("/api/platform/enabled")
def platform_enabled(user: dict = Depends(verify_admin)):
    return {"enabled": _platform_enabled()}


@app.get("/api/platform/summary")
def platform_summary(user: dict = Depends(verify_admin)):
    return _platform_call("GET", "/api/admin/summary", user)


@app.get("/api/platform/accounts")
def platform_accounts(status: str = "", user: dict = Depends(verify_admin)):
    data = _platform_call("GET", "/api/admin/accounts", user, params={"status": status} if status else None)
    for a in data.get("accounts", []):   # workspace links open on the public site
        w = a.get("workspace") or {}
        if w.get("url", "").startswith("/"):
            w["url"] = PLATFORM_PUBLIC_ORIGIN + w["url"]
    return data


@app.get("/api/platform/events")
def platform_events(limit: int = 200, account_id: str = "", user: dict = Depends(verify_admin)):
    params = {"limit": limit}
    if account_id:
        params["account_id"] = account_id
    return _platform_call("GET", "/api/admin/events", user, params=params)


@app.get("/api/platform/pool")
def platform_pool(user: dict = Depends(verify_admin)):
    return _platform_call("GET", "/api/admin/pool", user)


@app.post("/api/platform/pool/{member_id}/{action}")
def platform_pool_action(member_id: str, action: str, user: dict = Depends(verify_admin)):
    if action not in ("remove", "restore") or not re.match(r"^pm_[a-f0-9]{16}$", member_id):
        raise HTTPException(status_code=404, detail="Not found")
    return _platform_call("POST", f"/api/admin/pool/{member_id}/{action}", user)


@app.post("/api/platform/accounts/{account_id}/{action}")
def platform_account_action(account_id: str, action: str, body: dict = None, user: dict = Depends(verify_admin)):
    if action not in _PLATFORM_ACTIONS or not re.match(r"^acc_[a-f0-9]{8,32}$", account_id):
        raise HTTPException(status_code=404, detail="Not found")
    data = _platform_call("POST", f"/api/admin/accounts/{account_id}/{action}", user, body=body or {})
    if action == "open" and str(data.get("url", "")).startswith("/"):
        data["url"] = PLATFORM_PUBLIC_ORIGIN + data["url"]
    return data


_test_all_state = {"running": False, "done": 0, "total": 0, "finished_at": None}


def _run_test_all():
    settings = lead_manager.get_settings()
    boxes = [a for a in _mailbox_list(settings) if a.get("is_active", True)]
    _test_all_state.update(running=True, done=0, total=len(boxes), finished_at=None)
    try:
        for a in boxes:
            try:
                _test_smtp(a)
                _test_receive(settings, a)
                if tracking_providers.has_credentials(a):
                    _test_tracking(a)
            except Exception as e:
                print(f"test-all failed for {a.get('email')}: {e}", flush=True)
            _test_all_state["done"] += 1
    finally:
        _test_all_state.update(running=False, finished_at=datetime.datetime.utcnow().isoformat() + "Z")


class RemoveMailboxesPayload(BaseModel):
    ids: List[str] = []        # mailbox ids
    domains: List[str] = []    # every mailbox on these domains
    dry_run: bool = False      # only say what would happen


@app.post("/api/mailboxes/remove")
def remove_mailboxes(payload: RemoveMailboxesPayload, user: dict = Depends(verify_admin)):
    """Removes mailboxes -- picked one by one, or every mailbox of a domain. They also
    leave each campaign's mailbox list. A campaign left with none of its mailboxes is
    paused and keeps its old list (an empty list would mean "use every mailbox")."""
    settings = lead_manager.get_settings()
    accounts = list(settings.get("sender_accounts") or [])
    ids = {str(i) for i in payload.ids if str(i).strip()}
    domains = {d.strip().lower().lstrip("@") for d in payload.domains if d.strip()}
    acc_id = lambda a: str(a.get("id") or a.get("smtp_user") or "")
    acc_email = lambda a: (a.get("email") or a.get("smtp_user") or "").lower().strip()
    targets = [a for a in accounts if acc_id(a) in ids or acc_email(a).split("@")[-1] in domains]
    if not targets:
        raise HTTPException(status_code=400, detail="None of those mailboxes exist (the main sender in Settings can't be removed here).")
    gone = {acc_email(a) for a in targets}

    changes = []
    for c in lead_manager.get_campaigns():
        allowed = [e.strip().lower() for e in (c.get("allowed_emails") or "").split(",") if e.strip()]
        hit = [e for e in allowed if e in gone]
        if not hit:
            continue
        left = [e for e in allowed if e not in gone]
        changes.append({"id": c["id"], "name": c.get("name"), "running": bool(c.get("is_running")),
                        "removed": len(hit), "left": len(left), "paused": not left})

    result = {"mailboxes": sorted(gone), "count": len(targets), "campaigns": changes}
    if payload.dry_run:
        return result

    lead_manager.update_settings({"sender_accounts": [a for a in accounts if a not in targets]})
    for ch in changes:
        c = next(x for x in lead_manager.get_campaigns() if x["id"] == ch["id"])
        allowed = [e.strip() for e in (c.get("allowed_emails") or "").split(",") if e.strip()]
        if ch["left"]:
            lead_manager.set_campaign_allowed_emails(ch["id"], ",".join(e for e in allowed if e.lower() not in gone))
        else:
            if c.get("is_running"):
                lead_manager.set_campaign_running(False, campaign_id=ch["id"])
            lead_manager.add_log("SYSTEM", "All of this campaign's mailboxes were removed, so it is paused. "
                                           "Pick new mailboxes in its Settings, then press Start.", None, ch["id"])
        lead_manager.add_log("INFO", f"{ch['removed']} mailbox(es) removed from this campaign: "
                                     f"{', '.join(e for e in allowed if e.lower() in gone)}.", None, ch["id"])
    what = f"domain(s) {', '.join(sorted(domains))}" if domains and not ids else f"{len(targets)} mailbox(es)"
    lead_manager.add_log("INFO", f"Removed {what}: {', '.join(sorted(gone))}.")
    return {"status": "success", **result}


@app.post("/api/mailboxes/test-all")
def mailboxes_test_all(user: dict = Depends(verify_admin)):
    if _test_all_state["running"]:
        return {"started": False, **_test_all_state}
    threading.Thread(target=_run_test_all, daemon=True).start()
    return {"started": True}


# ---------------- Provider tracking ----------------

_tracking_state = {"running": False, "last_started": None, "last_finished": None, "new_events": 0,
                   "leads_stopped": 0, "errors": {}}
_tracking_lock = threading.Lock()
_summary_cache = {}


def _lead_index() -> dict:
    """email -> [(lead, campaign_id)] for every lead we've already emailed."""
    idx = {}
    for c in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c["id"]):
            if l.get("email") and l.get("last_sent_time"):
                idx.setdefault(l["email"].lower().strip(), []).append((l, c["id"]))
    return idx


def _apply_provider_event(ev: dict, idx: dict) -> int:
    """Hard bounce / reject -> Bounced; spam / unsubscribe -> Unsubscribed (both
    stop follow-ups, like an inbox bounce). Other events are only recorded."""
    matches = idx.get(ev["recipient"]) or []
    label = tracking_providers.PROVIDER_LABELS.get(ev.get("provider"), ev.get("provider") or "")
    detail = (ev.get("detail") or "").strip()
    changed, first = 0, (matches[0] if matches else (None, None))
    for lead, campaign_id in matches:
        status = lead.get("status")
        if status in _REPLIED_STATUSES or status in JUNK_STATUSES:
            continue
        if ev["event"] in ("hard_bounce", "rejected"):
            what = "Hard bounce" if ev["event"] == "hard_bounce" else "Rejected"
            lead_manager.update_lead_status(lead["id"], "Bounced", f"{what} ({label})",
                                            f"{what} ({label}): {detail}" if detail else f"{what} ({label})",
                                            campaign_id=campaign_id)
            lead_manager.add_log("ERROR", f"{label} reported a {what.lower()} for {lead.get('email')}. Marked Bounced, follow-ups stopped.",
                                 lead["id"], campaign_id)
            lead["status"] = "Bounced"
            changed += 1
        elif ev["event"] in ("spam", "unsubscribe"):
            what = "Spam complaint" if ev["event"] == "spam" else "Unsubscribed"
            lead_manager.update_lead_status(lead["id"], "Unsubscribed", f"{what} ({label})",
                                            f"{what} ({label})" + (f": {detail}" if detail else ""), campaign_id=campaign_id)
            lead_manager.add_log("WARNING", f"{label}: {what.lower()} from {lead.get('email')}. Follow-ups stopped.",
                                 lead["id"], campaign_id)
            lead["status"] = "Unsubscribed"
            changed += 1
    lead, campaign_id = first
    lead_manager.mark_provider_event(ev["row_id"], lead.get("id") if lead else None, campaign_id, 1 if changed else 0)
    return changed


def run_tracking_sync(trigger: str = "auto") -> bool:
    if not _tracking_lock.acquire(blocking=False):
        return False
    _tracking_state.update(running=True, new_events=0, leads_stopped=0, errors={},
                           last_started=datetime.datetime.utcnow().isoformat() + "Z")
    try:
        settings = lead_manager.get_settings()
        last = dict(settings.get("tracking_last_sync") or {})
        idx = None
        for acc in _mailbox_list(settings):
            if not tracking_providers.has_credentials(acc):
                continue
            prev = last.get(acc["id"])
            days = 7
            if prev:
                try:
                    hours = (datetime.datetime.utcnow() - datetime.datetime.fromisoformat(prev.rstrip("Z"))).total_seconds() / 3600
                    days = max(1, min(30, int(hours // 24) + 2))
                except ValueError:
                    pass
            try:
                new = lead_manager.add_provider_events(tracking_providers.events(acc, days))
            except Exception as e:
                _tracking_state["errors"][acc.get("email") or acc["id"]] = str(e)[:300]
                continue
            last[acc["id"]] = datetime.datetime.utcnow().isoformat() + "Z"
            _tracking_state["new_events"] += len(new)
            if new and idx is None:
                idx = _lead_index()
            for ev in new:
                _tracking_state["leads_stopped"] += _apply_provider_event(ev, idx or {})
        lead_manager.update_settings({"tracking_last_sync": last})
    finally:
        _tracking_state.update(running=False, last_finished=datetime.datetime.utcnow().isoformat() + "Z")
        _tracking_lock.release()
    return True


def tracking_sync_loop():
    time.sleep(60)
    while worker_running:
        try:
            run_tracking_sync()
        except Exception as e:
            print(f"Tracking sync failed: {e}", flush=True)
        time.sleep(600)


@app.get("/api/tracking/overview")
def tracking_overview(user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    counts = lead_manager.provider_event_counts(30)
    out = []
    for acc in _mailbox_list(settings):
        if acc["provider"] not in tracking_providers.RELAYS:
            continue
        row = {"mailbox": _public_mailbox(acc), "local_counts": counts.get(acc["id"], {})}
        if tracking_providers.has_credentials(acc):
            ck = (acc["id"], acc.get("tracking_api_key") or acc.get("aws_access_key_id"))
            hit = _summary_cache.get(ck)
            if hit and time.time() - hit[0] < 120:
                row["summary"] = hit[1]
            else:
                try:
                    row["summary"] = tracking_providers.summary(acc)
                    _summary_cache[ck] = (time.time(), row["summary"])
                except Exception as e:
                    row["error"] = str(e)[:300]
        else:
            row["error"] = "Add this mailbox's tracking API key (Edit) to see its delivery numbers."
        out.append(row)
    return {"accounts": out, "sync": _tracking_state}


def _events_rows(event: Optional[str], days: int, search: str) -> list:
    rows = lead_manager.list_provider_events(event or None, max(1, min(days, 365)), (search or "").strip())
    names = {}
    camps = {c["id"]: c.get("name") for c in lead_manager.get_campaigns()}
    boxes = {a["id"]: a.get("email") for a in _mailbox_list(lead_manager.get_settings())}
    for r in rows:
        if r.get("lead_id") and r["lead_id"] not in names:
            l = lead_manager.get_lead(r["lead_id"]) if hasattr(lead_manager, "get_lead") else None
            names[r["lead_id"]] = l or {}
        lead = names.get(r.get("lead_id")) or {}
        r["lead_name"] = lead.get("name", "")
        r["lead_company"] = lead.get("company", "")
        r["lead_status"] = lead.get("status", "")
        r["campaign_name"] = camps.get(r.get("campaign_id"), "")
        r["mailbox"] = boxes.get(r.get("account_id"), r.get("account_id"))
    return rows


@app.get("/api/tracking/events")
def tracking_events(event: Optional[str] = None, days: int = 30, search: str = "", user: dict = Depends(verify_admin)):
    return _events_rows(event, days, search)


@app.get("/api/tracking/events.csv")
def tracking_events_csv(event: Optional[str] = None, days: int = 30, search: str = "", user: dict = Depends(get_current_user)):
    rows = _events_rows(event, days, search)
    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["Date (UTC)", "Event", "Email", "Lead Name", "Company", "Lead Status", "Campaign", "Subject", "Detail", "Mailbox", "Provider"])
    for r in rows:
        w.writerow([r.get("ts", ""), r.get("event", ""), r.get("recipient", ""), r.get("lead_name", ""), r.get("lead_company", ""),
                    r.get("lead_status", ""), r.get("campaign_name", ""), r.get("subject", ""), r.get("detail", ""),
                    r.get("mailbox", ""), tracking_providers.PROVIDER_LABELS.get(r.get("provider"), r.get("provider", ""))])
    output.seek(0)
    name = f"{event or 'all'}_events_{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename={name}"})


def _ist_text(ts: str) -> str:
    """Relay time (UTC ISO) -> 'YYYY-MM-DD HH:MM' IST."""
    try:
        dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T")[:32])
    except ValueError:
        return str(ts or "")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M")


@app.get("/api/tracking/openers.csv")
def tracking_openers_csv(days: int = 30, search: str = "", user: dict = Depends(get_current_user)):
    """Everyone who opened (one row per person, not per open): who they are,
    their campaign, the mailbox that emailed them, how often and when they
    opened, whether they clicked or replied. From the relays' open tracking
    (SMTP2GO, Brevo, SendGrid, Mailgun, SES); plain SMTP mailboxes can't see opens."""
    days = max(1, min(int(days or 30), 365))
    events = lead_manager.list_provider_events(None, days, (search or "").strip(), 1000000)
    camps = {c["id"]: c.get("name") or c["id"] for c in lead_manager.get_campaigns()}
    boxes = {a["id"]: (a.get("email") or a.get("smtp_user") or "") for a in _mailbox_list(lead_manager.get_settings())}
    lead_ix, email_ix = {}, {}
    with lead_manager.lock:
        for cid, camp in lead_manager.state.get("campaigns", {}).items():
            for l in camp.get("leads") or []:
                lead_ix[l.get("id")] = (l, cid)
                email_ix.setdefault((l.get("email") or "").lower().strip(), (l, cid))

    people = {}
    clicked = set()
    for r in events:
        email_addr = (r.get("recipient") or "").lower().strip()
        if not email_addr:
            continue
        if r.get("event") == "clicked":
            clicked.add(email_addr)
            continue
        if r.get("event") != "opened":
            continue
        p = people.setdefault(email_addr, {"opens": 0, "first": r.get("ts"), "last": r.get("ts"), "row": r})
        p["opens"] += 1
        if (r.get("ts") or "") < (p["first"] or ""):
            p["first"] = r.get("ts")
        if (r.get("ts") or "") > (p["last"] or ""):
            p["last"], p["row"] = r.get("ts"), r

    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(["Email", "Name", "Company", "Lead Status", "Replied", "Clicked", "Opens", "First Opened (IST)",
                "Last Opened (IST)", "Campaign", "Last Subject", "Sent From Mailbox", "Provider"])
    for email_addr, p in sorted(people.items(), key=lambda kv: kv[1]["last"] or "", reverse=True):
        r = p["row"]
        lead, cid = lead_ix.get(r.get("lead_id")) or email_ix.get(email_addr) or ({}, None)
        status = lead.get("status", "")
        w.writerow([email_addr, lead.get("name", ""), lead.get("company", ""), status,
                    "Yes" if status in _REPLIED_STATUSES else "No", "Yes" if email_addr in clicked else "No",
                    p["opens"], _ist_text(p["first"]), _ist_text(p["last"]),
                    camps.get(r.get("campaign_id") or cid, ""), r.get("subject", ""),
                    boxes.get(r.get("account_id"), r.get("account_id") or ""),
                    tracking_providers.PROVIDER_LABELS.get(r.get("provider"), r.get("provider", ""))])
    output.seek(0)
    name = f"openers_last_{days}_days_{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename={name}"})


# ---------------- Tracking report: opens / bounces / complaints / junk per mailbox, day, campaign ----------------

_JUNK_ACTIONS = {"Email Bounced": ("hard_bounce", "inbox"), "Bounced (Immediate)": ("hard_bounce", "smtp"),
                 "Invalid Email Format": ("invalid", "import")}


def _ist_day(ts: str) -> Optional[str]:
    """Event time (UTC ISO from the relays, or IST-naive from lead history) -> IST calendar date."""
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T")[:32])
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(IST).replace(tzinfo=None)
    return dt.date().isoformat()


@app.get("/api/tracking/report")
def tracking_report(days: int = 30, user: dict = Depends(verify_admin)):
    """Every tracked outcome as one row per person and event, plus sends per day/mailbox/campaign,
    so the page can group by mailbox, day or campaign and list exactly who opened / bounced:
    - relay events (opened, clicked, hard/soft bounce, rejected, spam complaint, unsubscribe);
    - bounces the reply checker found in the inbox, and addresses the mail server refused at send;
    - leads now marked Junk / Bounced / Unsubscribed / Wrong contact (any reason)."""
    days = max(1, min(int(days or 30), 365))
    since_day = (now_ist_naive() - datetime.timedelta(days=days - 1)).date().isoformat()
    settings = lead_manager.get_settings()
    boxes = _mailbox_list(settings)
    by_id = {a["id"]: (a.get("email") or a.get("smtp_user") or "").lower() for a in boxes}
    meta = {(a.get("email") or a.get("smtp_user") or "").lower(): {
        "name": a.get("name") or "", "provider": a.get("provider") or "other",
        "relay": a.get("provider") in tracking_providers.RELAYS, "active": a.get("is_active", True) is not False}
        for a in boxes if a.get("email") or a.get("smtp_user")}
    camps = {c["id"]: {"name": c.get("name") or c["id"], "state": c.get("state")} for c in lead_manager.get_campaigns()}
    lead_ix, email_ix = {}, {}
    with lead_manager.lock:
        for cid, camp in lead_manager.state.get("campaigns", {}).items():
            for l in camp.get("leads") or []:
                lead_ix[l.get("id")] = (l, cid)
                email_ix.setdefault((l.get("email") or "").lower(), (l, cid))
    facts = []

    def add(event, day, mailbox, cid, lead, email_addr, ts, detail, source):
        if not day or day < since_day:
            return
        facts.append({"event": event, "day": day, "mailbox": mailbox or "unknown", "campaign_id": cid or "",
                      "email": (email_addr or (lead or {}).get("email") or "").lower(), "name": (lead or {}).get("name", ""),
                      "company": (lead or {}).get("company", ""), "ts": ts, "detail": (detail or "")[:200], "source": source})

    # 1) relay events
    for r in lead_manager.list_provider_events(None, days + 1, "", 200000):
        lead, cid = lead_ix.get(r.get("lead_id")) or email_ix.get((r.get("recipient") or "").lower()) or (None, None)
        ev = "hard_bounce" if r.get("event") == "rejected" else r.get("event")
        if ev in ("delivered", "deferred"):
            continue
        add(ev, _ist_day(r.get("ts")), by_id.get(r.get("account_id"), r.get("account_id")), r.get("campaign_id") or cid,
            lead, r.get("recipient"), r.get("ts"), r.get("detail") or r.get("subject"), "relay")
    # 2) inbox bounces / refused at send / invalid, and 3) leads now junk
    junk_statuses = set(JUNK_STATUSES)
    for lid, (lead, cid) in list(lead_ix.items()):
        hist = lead.get("history") or []
        mailbox = by_id.get(lead.get("sender_account_id") or "", "")
        if not mailbox:   # older leads: the sending mailbox is in their send history ("(Sender: x)")
            for h in reversed(hist):
                m_ = _SENDER_IN_DETAILS.search(h.get("details") or "") if str(h.get("action", "")).startswith("Email Sent") else None
                if m_:
                    mailbox = m_.group(1).strip().lower()
                    break
        for h in hist:
            hit = _JUNK_ACTIONS.get(h.get("action"))
            if hit:
                add(hit[0], _ist_day(h.get("timestamp")), mailbox, cid, lead, None, h.get("timestamp"), h.get("details"), hit[1])
        if lead.get("status") in junk_statuses and hist:
            last = hist[-1]
            add("junk", _ist_day(last.get("timestamp")), mailbox, cid, lead, None, last.get("timestamp"),
                f"{lead.get('status')}: {last.get('action', '')}", "status")
    sent = [{"day": d, "campaign_id": c, "mailbox": m, "count": n}
            for (d, c, m, st), n in _send_counts("calendar").items() if d >= since_day]
    return {"days": days, "since": since_day, "today": now_ist_naive().date().isoformat(),
            "facts": facts, "sent": sent, "campaigns": camps, "mailboxes": meta}


@app.post("/api/tracking/sync-now")
def tracking_sync_now(user: dict = Depends(verify_admin)):
    if _tracking_state["running"]:
        return {"started": False, "state": _tracking_state}
    threading.Thread(target=run_tracking_sync, args=("manual",), daemon=True).start()
    return {"started": True}


@app.get("/api/tracking/status")
def tracking_status(user: dict = Depends(verify_admin)):
    return _tracking_state


# ---------------- Replies: Check now ----------------

@app.post("/api/replies/check-now")
def replies_check_now(user: dict = Depends(get_current_user)):
    if _reply_check_state["running"]:
        return {"started": False, "state": _reply_check_state}
    threading.Thread(target=lambda: run_reply_check_pass("manual"), daemon=True).start()
    return {"started": True}


@app.get("/api/replies/check-status")
def replies_check_status(user: dict = Depends(get_current_user)):
    return _reply_check_state


# ---------------- Send report: emails sent per day / campaign / mailbox / stage ----------------

_SEND_STAGE = {"Email Sent (Initial)": "initial", "Email Sent (Follow-up 1)": "fu1",
               "Email Sent (Follow-up 2)": "fu2", "Email Sent (Follow-up 3 / Close)": "fu3"}
_SENDER_IN_DETAILS = re.compile(r"\(Sender:\s*([^\s)]+)\)")
_send_report_cache = {"key": None, "at": 0.0, "counts": None}


def _send_counts(mode: str) -> dict:
    """{(day, campaign_id, mailbox_email, stage): count} from every lead's send history --
    the same history the daily caps are counted from, so the numbers match. Simulated
    sends ([SIMULATED], no SMTP login) are left out. Cached for 60 s."""
    now = time.time()
    if _send_report_cache["key"] == mode and now - _send_report_cache["at"] < 60:
        return _send_report_cache["counts"]
    settings = dict(lead_manager.state.get("settings", {}))
    by_id = {}
    for a in settings.get("sender_accounts") or []:
        by_id[a.get("id") or a.get("smtp_user")] = (a.get("email") or a.get("smtp_user") or "").lower().strip()
    by_id["primary"] = (settings.get("sender_email") or settings.get("smtp_user") or "").lower().strip()
    counts = collections.Counter()
    for cid, camp in list(lead_manager.state.get("campaigns", {}).items()):
        for lead in list(camp.get("leads") or []):
            for h in list(lead.get("history") or []):
                stage = _SEND_STAGE.get(h.get("action", ""))
                if not stage and str(h.get("action", "")).startswith("Email Sent"):
                    stage = "other"
                if not stage:
                    continue
                details = h.get("details") or ""
                if "[SIMULATED]" in details:
                    continue
                m = _SENDER_IN_DETAILS.search(details)
                mailbox = m.group(1).strip().lower() if m else by_id.get(lead.get("sender_account_id") or "", "") or "unknown"
                try:
                    dt = datetime.datetime.fromisoformat(h.get("timestamp", ""))
                    if dt.tzinfo is not None:
                        dt = dt.astimezone(IST).replace(tzinfo=None)
                except Exception:
                    continue
                day = business_day_str(dt) if mode == "night" else dt.date().isoformat()
                counts[(day, cid, mailbox, stage)] += 1
    _send_report_cache.update(key=mode, at=now, counts=counts)
    return counts


@app.get("/api/send-report")
def send_report(date_from: str = "", date_to: str = "", campaign_id: str = "", mailbox: str = "", provider: str = "",
                mode: str = "night", user: dict = Depends(verify_admin)):
    mode = "calendar" if mode == "calendar" else "night"
    today = today_business_day_str() if mode == "night" else today_ist_str()
    date_to = (date_to or today)[:10]
    date_from = (date_from or (datetime.date.fromisoformat(date_to) - datetime.timedelta(days=6)).isoformat())[:10]
    settings = lead_manager.get_settings()
    meta = {}
    for a in _mailbox_list(settings):
        e = (a.get("email") or a.get("smtp_user") or "").lower().strip()
        if e:
            meta[e] = {"name": a.get("name") or "", "provider": a.get("provider") or "other",
                       "active": a.get("is_active", True) is not False}
    names = {c["id"]: {"name": c.get("name") or c["id"], "state": c.get("state") or ("running" if c.get("is_running") else "paused")}
             for c in lead_manager.get_campaigns()}
    mb = mailbox.lower().strip()
    rows = []
    for (day, cid, mail, stage), n in _send_counts(mode).items():
        if day < date_from or day > date_to:
            continue
        if campaign_id and cid != campaign_id:
            continue
        if mb and mail != mb:
            continue
        if provider and (meta.get(mail) or {}).get("provider", "other") != provider:
            continue
        rows.append({"day": day, "campaign_id": cid, "mailbox": mail, "stage": stage, "count": n})
    return {"rows": rows, "date_from": date_from, "date_to": date_to, "mode": mode, "today": today,
            "campaigns": names, "mailboxes": meta}


# ---------------- Dashboard: the numbers, the trend and every campaign in one call ----------------

_HUMAN_REPLY_STATUSES = set(HUMAN_REPLY_STATUSES)
# what reply NUMBERS count: every reply, automatic ones too (lead_manager.counts_as_replied)
_REPLY_COUNT_STATUSES = set(REPLY_COUNT_STATUSES)
_POSITIVE_STATUSES = {"Interested", "Sample_Approval", "Sample Approval", "MQL", "SQL", "Handed_to_Sales"}


def _feed_time(v):
    """Reply-log times are UTC: "...Z", "...+00:00", or with no zone at all."""
    try:
        dt = datetime.datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


_first_replies_cache = {"at": 0.0, "data": {}}


def _lead_first_replies() -> dict:
    """{lead_id: (campaign_id, first reply time UTC)} for every lead a person really
    replied to -- the one rule behind every reply count (Overview, Unibox tiles):
    - its status says a human replied (the AI read the message; out-of-office, bounces
      and junk don't count), and it counts once however many times it wrote back;
    - dated by its first reply in the reply log, or, when the log missed it, by the
      lead's own record of a real (not simulated) reply.
    Counting reply-log rows instead (as before) both over- and under-counted: the log
    calls a message a reply or auto-reply from the subject line alone."""
    if time.time() - _first_replies_cache["at"] < 60:
        return _first_replies_cache["data"]
    import reply_feed
    first = {}
    try:
        with reply_feed._conn() as c:
            for received, lead_id in c.execute("SELECT received_at, lead_id FROM reply_events WHERE kind IN ('reply','auto_reply') AND lead_id IS NOT NULL"):
                at = _feed_time(received) if received else None
                if at and (lead_id not in first or at < first[lead_id]):
                    first[lead_id] = at
    except Exception:
        pass
    out = {}
    for c_ in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c_["id"]) or []:
            if not counts_as_replied(l):
                continue
            at = first.get(l["id"])
            if at is None:
                real = any(str(h.get("action")) == "Reply Received" and "[SIMULATED]" not in str(h.get("details", ""))
                           for h in l.get("history") or [])
                stamps = [t for t in (parse_dt_to_utc(r.get("timestamp")) for r in l.get("replies") or [] if r.get("timestamp")) if t]
                at = min(stamps) if real and stamps else None
            if at is None:
                # marked by hand (or replied before replies were kept): dated by that change,
                # so every lead the campaign rows count is in every total too
                marks = [t for t in (_hist_utc(h) for h in l.get("history") or []
                                     if str(h.get("action", "")).startswith(_BLOCK_RESET_ACTIONS[1:]) or h.get("action") == "Sales Handoff") if t]
                at = min(marks) if marks else parse_dt_to_utc(str(l.get("last_action_date") or "")) or datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
            out[l["id"]] = (c_["id"], at)
    _first_replies_cache.update(at=time.time(), data=out)
    return out


_latest_replies_cache = {"at": 0.0, "data": {}}


def _lead_latest_replies() -> dict:
    """{lead_id: latest real reply time UTC}: the reply that set a lead's current status,
    so the moment a hot lead became hot (the first reply can be days older, or an
    out-of-office). From the reply log's replies and the lead's own kept replies."""
    if time.time() - _latest_replies_cache["at"] < 60:
        return _latest_replies_cache["data"]
    import reply_feed
    last = {}
    try:
        with reply_feed._conn() as c:
            for received, lead_id in c.execute("SELECT received_at, lead_id FROM reply_events WHERE kind = 'reply' AND lead_id IS NOT NULL"):
                at = _feed_time(received) if received else None
                if at and (lead_id not in last or at > last[lead_id]):
                    last[lead_id] = at
    except Exception:
        pass
    for c_ in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c_["id"]) or []:
            if l.get("status") not in _POSITIVE_STATUSES:
                continue
            for r in l.get("replies") or []:
                t = parse_dt_to_utc(r.get("timestamp")) if r.get("timestamp") else None
                if t and (l["id"] not in last or t > last[l["id"]]):
                    last[l["id"]] = t
    _latest_replies_cache.update(at=time.time(), data=last)
    return last


def _feed_counts() -> dict:
    """The reply log's counts, with "replies today / 7 days" by the same rule and the same
    days as the Overview: people who replied, since 6:30 PM / over the last 7 nights."""
    import reply_feed
    counts = reply_feed.counts()
    night = datetime.datetime.fromisoformat(today_business_day_str()) + datetime.timedelta(hours=18, minutes=30)
    to_utc = lambda d: d.replace(tzinfo=IST).astimezone(datetime.timezone.utc)
    today_from, week_from = to_utc(night), to_utc(night - datetime.timedelta(days=6))
    firsts = [at for _cid, at in _lead_first_replies().values()]
    counts["replies_today"] = sum(1 for at in firsts if at >= today_from)
    counts["replies_7d"] = sum(1 for at in firsts if at >= week_from)
    return counts


def _hist_utc(h: dict):
    """A lead-history time as UTC. Sends are written in India time without a zone; most
    other entries in the server's own time; restarts carry their offset."""
    ts = str(h.get("timestamp") or "")
    if not ts:
        return None
    if str(h.get("action", "")).startswith("Email Sent"):
        return parse_ist_to_utc(ts)
    return parse_dt_to_utc(ts)


@app.get("/api/restarts/bounced.csv")
def restart_bounced_csv(campaign_id: str, key: str, user: dict = Depends(verify_admin)):
    """The leads of one restart (campaign + its "Campaign Restarted" time) that bounced or
    were junked after it -- the same leads the Restarted tab counts as Bounced."""
    import csv, io
    camp = next((c for c in lead_manager.get_campaigns() if c["id"] == campaign_id), None)
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Name", "Email", "Company", "Title", "Status", "Bounced at (IST)", "Reason",
                "Sent after restart", "Bounced before (this lead)", "Bounce notices on file before restart", "Junk in other campaigns"])
    # every address that is junk / bounced / unsubscribed / wrong contact in another campaign
    elsewhere = {}
    for c_ in lead_manager.get_campaigns():
        if c_["id"] == campaign_id:
            continue
        for o in lead_manager.get_leads(campaign_id=c_["id"]) or []:
            if o.get("status") in JUNK_STATUSES and o.get("email"):
                elsewhere.setdefault(o["email"].lower().strip(), []).append(f"{c_.get('name') or c_['id']} ({o['status']})")
    import reply_feed
    for l in lead_manager.get_leads(campaign_id=campaign_id) or []:
        hist = l.get("history") or []
        starts = sorted((t, h.get("timestamp")) for h in hist if h.get("action") == "Campaign Restarted" for t in [_hist_utc(h)] if t)
        mine = next((t for t, ts in starts if ts == key), None)
        if mine is None:
            continue
        nxt = next((t for t, ts in starts if t > mine), None)
        for h in hist:
            action = str(h.get("action", ""))
            t = _hist_utc(h)
            if t and t >= mine and (nxt is None or t < nxt) and action != "Campaign Restarted" \
                    and any(m in action for m in _BLOCK_HISTORY_MARKERS):
                # Was this address already known to be bad before the restart? (If so the
                # agent should not have emailed it again.)
                sent_after = [str(x.get("action", "")).replace("Email Sent (", "").rstrip(")") for x in hist
                              if str(x.get("action", "")).startswith("Email Sent") and (_hist_utc(x) or mine) >= mine
                              and (_hist_utc(x) or mine) <= t]
                before = [str(x.get("action", "")) for x in hist if (_hist_utc(x) or mine) < mine
                          and any(m in str(x.get("action", "")) for m in _BLOCK_HISTORY_MARKERS)]
                try:
                    with reply_feed._conn() as rc:
                        notices = rc.execute("SELECT COUNT(*) FROM reply_events WHERE kind = 'bounce' AND lower(lead_email) = ? AND received_at < ?",
                                             ((l.get("email") or "").lower(), mine.strftime("%Y-%m-%dT%H:%M:%S"))).fetchone()[0]
                except Exception:
                    notices = ""
                w.writerow([l.get("name") or "", l.get("email") or "", l.get("company") or "", l.get("title") or "",
                            str(l.get("status") or "").replace("_", " "),
                            t.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
                            f"{action}: {str(h.get('details') or '')[:300]}".replace("\n", " "),
                            ", ".join(sent_after) or "nothing",
                            ", ".join(before) or "no",
                            notices,
                            "; ".join(elsewhere.get((l.get("email") or "").lower().strip(), [])) or "no"])
                break
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", camp.get("name") or "campaign")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}_restart_bounced.csv"'})


@app.get("/api/restarts")
def restarts_report(user: dict = Depends(verify_admin)):
    """One row per campaign restart: its leads, what was sent to them since, and what
    came back. Each lead's later events count for the latest restart before them."""
    rows = {}
    for c in lead_manager.get_campaigns():
        for l in lead_manager.get_leads(campaign_id=c["id"]) or []:
            hist = l.get("history") or []
            starts = [(h, _hist_utc(h)) for h in hist if h.get("action") == "Campaign Restarted"]
            starts = [(h, t) for h, t in starts if t]
            if not starts:
                continue
            starts.sort(key=lambda x: x[1])
            for h, t in starts:
                key = (c["id"], h.get("timestamp"))
                r = rows.setdefault(key, {"campaign_id": c["id"], "key": h.get("timestamp"), "campaign": c.get("name") or c["id"],
                                          "campaign_state": c.get("state"), "at": t.isoformat(), "emails": h.get("details", ""),
                                          "leads": 0, "first_sent": 0, "followups_sent": 0, "waiting": 0, "replied": 0,
                                          "positive": 0, "bounced": 0, "finished": 0})
                r["leads"] += 1
            def bucket(t):
                own = [h for h, st in starts if st <= t]
                return (c["id"], own[-1].get("timestamp")) if own else None
            replied_in, bounced_in = set(), set()
            for h in hist:
                action = str(h.get("action", ""))
                if action == "Campaign Restarted":
                    continue
                t = _hist_utc(h)
                k = bucket(t) if t else None
                if not k:
                    continue
                if action.startswith("Email Sent") and "[SIMULATED]" not in str(h.get("details", "")):
                    rows[k]["first_sent" if action == "Email Sent (Initial)" else "followups_sent"] += 1
                elif action == "Reply Received" and "[SIMULATED]" not in str(h.get("details", "")):
                    replied_in.add(k)
                elif any(m in action for m in _BLOCK_HISTORY_MARKERS):
                    bounced_in.add(k)
            latest = (c["id"], starts[-1][0].get("timestamp"))
            status = l.get("status")
            for k in replied_in:
                # every reply counts, out-of-office included
                if status in _REPLY_COUNT_STATUSES or k != latest:
                    rows[k]["replied"] += 1
                    if status in _POSITIVE_STATUSES and k == latest:
                        rows[k]["positive"] += 1
            for k in bounced_in:
                rows[k]["bounced"] += 1
            if status == "Ready":
                rows[latest]["waiting"] += 1
            elif status == "Follow_Up_3_Sent":
                rows[latest]["finished"] += 1
    out = sorted(rows.values(), key=lambda r: r["at"], reverse=True)
    for r in out:
        r["reply_rate"] = round(100 * r["replied"] / r["first_sent"], 1) if r["first_sent"] else 0.0
    return {"restarts": out}


@app.get("/api/dashboard")
def dashboard(days: int = 7, user: dict = Depends(verify_admin)):
    """Headline numbers, emails sent and replies per sending day, and one row per campaign.
    Days are sending nights (6:30 PM to 6:30 PM IST), the same days the caps count."""
    import reply_feed
    all_time = days == 0
    days = 30 if all_time else min(max(days, 1), 90)
    today = today_business_day_str()
    day_list = [(datetime.date.fromisoformat(today) - datetime.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    first_day = day_list[0]
    trend = {d: {"day": d, "first": 0, "followups": 0, "replies": 0, "bounces": 0} for d in day_list}
    for (day, _cid, _mail, stage), n in _send_counts("night").items():
        if day in trend:
            trend[day]["first" if stage == "initial" else "followups"] += n

    since_utc = (datetime.datetime.fromisoformat(first_day) + datetime.timedelta(hours=18, minutes=30)
                 - datetime.timedelta(hours=5, minutes=30)).isoformat()
    utc_to_day = lambda at: business_day_str(at.astimezone(IST).replace(tzinfo=None))

    since_dt = datetime.datetime.fromisoformat(since_utc).replace(tzinfo=datetime.timezone.utc)
    try:
        with reply_feed._conn() as c:
            bounces = c.execute("SELECT received_at FROM reply_events WHERE kind = 'bounce'").fetchall()
    except Exception:
        bounces = []
    for (received,) in bounces:
        at = _feed_time(received)
        if at and at >= since_dt:
            day = utc_to_day(at)
            if day in trend:
                trend[day]["bounces"] += 1
    status_of = {l["id"]: l.get("status") for c_ in lead_manager.get_campaigns() for l in lead_manager.get_leads(campaign_id=c_["id"]) or []}
    replied_in_period = collections.Counter()
    # Opportunities are dated by when the lead became hot (its latest real reply, not its
    # first), by sending night like every other tile (2026-11-26): "Today" = since 6:30 PM
    # IST. A night runs to 6:30 PM the next day, so a lead who turned hot this afternoon is
    # still today's. (On calendar days, two sample requests at 9 and 10:30 PM showed under
    # Replies but not under Opportunities the next morning.)
    latest_reply = _lead_latest_replies()
    opp_from = first_day
    positive_in_period = 0
    nurture_in_period = 0
    for lead_id, (cid, at) in _lead_first_replies().items():
        day = utc_to_day(at)
        if day in trend:
            trend[day]["replies"] += 1
        if day in trend or all_time:
            replied_in_period[cid] += 1
        if status_of.get(lead_id) in _POSITIVE_STATUSES:
            hot_at = max(at, latest_reply.get(lead_id) or at)
            positive_in_period += all_time or utc_to_day(hot_at) >= opp_from
        elif status_of.get(lead_id) == "Nurture":
            warm_at = max(at, latest_reply.get(lead_id) or at)
            nurture_in_period += all_time or utc_to_day(warm_at) >= opp_from

    campaigns = []
    for c in lead_manager.get_campaigns():
        leads = lead_manager.get_leads(campaign_id=c["id"]) or []
        statuses = collections.Counter(l.get("status") for l in leads)
        contacted = sum(1 for l in leads if l.get("last_sent_time"))
        replied = sum(1 for l in leads if counts_as_replied(l))
        state = c.get("state") or ("running" if c.get("is_running") else "paused")
        campaigns.append({
            "id": c["id"], "name": c.get("name") or c["id"], "state": state, "created_at": c.get("created_at"),
            "leads": len(leads), "contacted": contacted,
            "sent": int(c.get("total_sent") or 0), "replied": replied, "replied_in_period": replied_in_period[c["id"]],
            "positive": sum(statuses[s] for s in _POSITIVE_STATUSES),
            "bounced": statuses["Bounced"] + statuses["Junk"], "auto_replies": statuses["OOO"],
        })
    campaigns.sort(key=lambda r: (r["state"] != "running", -(datetime.datetime.fromisoformat(r["created_at"]).timestamp()
                                                              if r["created_at"] else 0)))

    rows = [trend[d] for d in day_list]
    sent = sum(r["first"] + r["followups"] for r in rows)
    first = sum(r["first"] for r in rows)
    replies = sum(r["replies"] for r in rows)
    bounces = sum(r["bounces"] for r in rows)
    if all_time:
        # totals over everything; the chart still shows the last 30 nights
        counts = _send_counts("night")
        sent = sum(counts.values())
        first = sum(n for (_d, _c, _m, stage), n in counts.items() if stage == "initial")
        replies = len(_lead_first_replies())
        try:
            with reply_feed._conn() as c:
                bounces = c.execute("SELECT COUNT(*) FROM reply_events WHERE kind = 'bounce'").fetchone()[0]
        except Exception:
            pass
    return {
        "today": today, "days": 0 if all_time else days, "all_time": all_time,
        "totals": {"sent": sent, "first": first, "followups": sent - first, "replies": replies, "bounces": bounces,
                   "reply_rate": round(100 * replies / first, 1) if first else 0.0,
                   "bounce_rate": round(100 * bounces / sent, 1) if sent else 0.0,
                   # people whose reply in this period made them a hot lead (all time = the Hot Leads tab)
                   "positive": positive_in_period,
                   "nurture": nurture_in_period,   # curious, not ready yet ("tell me more", "maybe later")
                   "running": sum(1 for r in campaigns if r["state"] == "running")},
        "trend": rows,
        "campaigns": campaigns,
    }


# ---------------- Today's plan: what each campaign will send today ----------------

_STAGE_AFTER = {"Sent": (1, "fu1"), "Follow_Up_1_Sent": (2, "fu2"), "Follow_Up_2_Sent": (3, "fu3")}


def _todays_window(c: dict):
    """(window_start, window_end) as IST-naive datetimes for the campaign's current sending day
    (the window that is open now, or today's if it hasn't opened / has closed), and whether
    that day is one of its sending days. Same rules as _campaign_window_open."""
    tz_name = c.get("schedule_timezone") or "Asia/Kolkata"
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        tz = IST
    now_local = datetime.datetime.now(tz)
    f = c.get("schedule_from_minutes")
    t = c.get("schedule_to_minutes")
    f = 18 * 60 + 30 if f is None else f
    t = 30 if t is None else t
    mins = now_local.hour * 60 + now_local.minute
    day = now_local.date()
    if f > t and mins < t:            # crosses midnight and we're in the after-midnight part
        day = day - datetime.timedelta(days=1)
    start = datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(minutes=f)
    end = datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(minutes=t)
    if end <= start:
        end += datetime.timedelta(days=1)
    to_ist = lambda d: d.replace(tzinfo=tz).astimezone(IST).replace(tzinfo=None)
    days = c.get("schedule_days") or ["mon", "tue", "wed", "thu", "fri", "sat"]
    # the worker checks the CURRENT weekday, so an after-midnight tail on a non-sending day is closed
    return to_ist(start), to_ist(end), _DAY_CODES[day.weekday()] in days, tz_name


@app.get("/api/today-plan")
def today_plan(user: dict = Depends(verify_admin)):
    settings = lead_manager.get_settings()
    now = now_ist_naive()
    delays = {1: float(settings.get("followup_delay_1_hours", 48)), 2: float(settings.get("followup_delay_2_hours", 48)),
              3: float(settings.get("followup_delay_3_hours", 48))}
    automation = bool(settings.get("automation_mode", False))
    progress = calculate_warmup_progress(lead_manager.state)
    accounts = get_sendable_accounts(_reply_check_accounts(settings))
    switched_off = {(a.get("id") or a.get("smtp_user")) for a in settings.get("sender_accounts") or [] if a.get("is_active", True) is False}

    def refused(a):   # its password was refused at the last inbox check (see check_imap_replies)
        f = _IMAP_AUTH_FAILED.get((a.get("smtp_user") or "").lower())
        return bool(f and f[1] == hash(a.get("smtp_password") or ""))

    def usable(a):
        return (a.get("id") not in switched_off and a.get("smtp_user") and a.get("smtp_password") and not is_frozen(a)
                and not refused(a) and not is_account_exhausted_today((a.get("email") or "").lower()))

    def left(a):
        e = (a.get("email") or "").lower().strip()
        return max(0, int(a.get("daily_cap") or 50) - int((progress.get(e) or {}).get("sent_today", 0)))

    # Before 6:30 PM India time every mailbox still shows what last night left over;
    # at 6:30 PM it gets its full daily cap again. "Tonight" = that full cap, for
    # every switched-on mailbox with a password (a mailbox benched for errors today
    # is back at the reset too).
    reset_at = now.replace(hour=18, minute=30, second=0, microsecond=0)   # same boundary as business_day_str
    reset_pending = now < reset_at

    def switched_on(a):
        return (a.get("id") not in switched_off and a.get("smtp_user") and a.get("smtp_password") and not is_frozen(a)
                and not refused(a))

    def full(a):
        return int(a.get("daily_cap") or 50)

    today = today_business_day_str()
    all_campaigns = lead_manager.get_campaigns()
    campaigns = [c for c in all_campaigns if c.get("campaign_type") == "real" or c.get("is_running")]
    # Two engine-wide gates (same code as _campaign_worker_loop_inner / process_one_campaign):
    # 1) global daily limit: every send of today (calendar date), all campaigns together
    global_limit = int(settings.get("daily_limit", 50))
    global_sent = sum(1 for c_ in all_campaigns for l in lead_manager.get_leads(campaign_id=c_["id"])
                      for h in l.get("history", []) if h.get("action", "").startswith("Email Sent")
                      and str(h.get("timestamp", "")).startswith(now.date().isoformat()))
    global_limit_hit = global_sent >= global_limit
    # 2) follow-ups pause while ANY running real campaign has an approved first email waiting
    held_by = [c_["name"] for c_ in all_campaigns if c_.get("is_running") and c_.get("campaign_type") == "real"
               and _campaign_window_open(c_) and _campaign_has_room(c_, settings, progress)
               and any(l["status"] == "Ready" and (automation or l.get("is_approved")) for l in lead_manager.get_leads(campaign_id=c_["id"]))]
    rows, first_waiting_running = [], bool(held_by)
    for c in campaigns:
        leads = lead_manager.get_leads(campaign_id=c["id"])
        start, end, send_day, tz_name = _todays_window(c)
        ready = sum(1 for l in leads if l["status"] == "Ready" and (automation or l.get("is_approved")))
        unapproved = sum(1 for l in leads if l["status"] == "Ready" and not (automation or l.get("is_approved")))
        drafting = sum(1 for l in leads if l["status"] in ("Pending", "Analyzing"))
        due = {"fu1": 0, "fu2": 0, "fu3": 0}
        overdue, upcoming = 0, collections.Counter()
        next_due = None
        first_due_tonight = None
        sent_today = 0
        for l in leads:
            for h in l.get("history") or []:
                if str(h.get("action", "")).startswith("Email Sent") and "[SIMULATED]" not in (h.get("details") or ""):
                    try:
                        if business_day_str(datetime.datetime.fromisoformat(h["timestamp"])) == today:
                            sent_today += 1
                    except Exception:
                        pass
            st = _STAGE_AFTER.get(l["status"])
            if not st or l.get("sequence_step") != st[0] or not l.get("last_sent_time"):
                continue
            try:
                due_at = datetime.datetime.fromisoformat(l["last_sent_time"]) + datetime.timedelta(hours=delays[st[0]])
            except Exception:
                continue
            if due_at <= end:
                due[st[1]] += 1
                if due_at <= now:
                    overdue += 1
                elif first_due_tonight is None or due_at < first_due_tonight:
                    first_due_tonight = due_at
            else:
                upcoming[due_at.date().isoformat()] += 1
                next_due = due_at if next_due is None or due_at < next_due else next_due
        fu_total = sum(due.values())
        allowed = [e.strip().lower() for e in (c.get("allowed_emails") or "").split(",") if e.strip()]
        boxes = [a for a in accounts if not allowed or (a.get("email") or "").lower() in allowed]
        good = [a for a in boxes if usable(a)]
        capacity = sum(left(a) for a in good)
        running, stopped = bool(c.get("is_running")), bool(c.get("stopped"))
        if stopped:
            status = "stopped"
        elif not running:
            status = "paused"
        elif not send_day:
            status = "not_a_sending_day"
        elif now >= end:
            status = "window_closed"
        elif not (ready or fu_total):
            status = "nothing_due"
        elif global_limit_hit:
            status = "global_limit"          # nothing at all goes out until tomorrow
        elif not good:
            status = "no_mailbox"
        elif capacity <= 0 and now >= start:
            status = "mailboxes_full"        # inside its hours, but every mailbox it may use hit today's limit
        elif held_by and not ready:
            status = "followups_on_hold"     # only follow-ups left, and they wait for first emails elsewhere
        elif now < start:
            status = "waiting_for_window"
        elif not ready and not overdue:
            status = "due_later"            # in the window, but no follow-up has reached its delay yet
        else:
            status = "sending"
        # when this campaign actually starts sending today (or its next window)
        starts_at, starts_now, starts_note = None, False, ""
        if status in ("sending",):
            starts_now = True
        elif status == "waiting_for_window":
            if ready or (first_due_tonight and first_due_tonight <= start) or overdue:
                starts_at = start
            elif first_due_tonight:
                starts_at = max(start, first_due_tonight)
            else:
                starts_at = start
        elif status == "due_later":
            starts_at = first_due_tonight
        elif status == "followups_on_hold":
            starts_note = "after the first emails of " + ", ".join(held_by)
        next_window = None
        if status in ("window_closed", "nothing_due", "not_a_sending_day") and running:
            days = c.get("schedule_days") or ["mon", "tue", "wed", "thu", "fri", "sat"]
            for k in range(1, 8):
                cand = start + datetime.timedelta(days=k)
                if _DAY_CODES[cand.weekday()] in days:
                    next_window = cand
                    break
        rows.append({
            "id": c["id"], "name": c.get("name"), "state": c.get("state"), "status": status,
            "starts_at": starts_at.isoformat() if starts_at else None, "starts_now": starts_now, "starts_note": starts_note,
            "next_window": next_window.isoformat() if next_window else None,
            "schedule": {"timezone": tz_name, "from_minutes": c.get("schedule_from_minutes"), "to_minutes": c.get("schedule_to_minutes"),
                         "days": c.get("schedule_days") or ["mon", "tue", "wed", "thu", "fri", "sat"]},
            "window_start": start.isoformat(), "window_end": end.isoformat(), "timezone": tz_name, "sending_day": send_day,
            "first_ready": ready, "first_unapproved": unapproved, "drafting": drafting,
            "followups_due": due, "followups_due_total": fu_total, "overdue": overdue,
            "planned": ready + fu_total, "sent_today": sent_today,
            "mailboxes": len(boxes), "mailboxes_usable": len(good), "capacity_left": capacity,
            "capacity_tonight": sum(full(a) for a in boxes if switched_on(a)),
            "start_date": c.get("start_date"),
            # held back on purpose: replied in another campaign / their server refused our mailbox
            "held_replied": sum(1 for l in leads if l["status"] == "Already_Replied"),
            "held_blocked": sum(1 for l in leads if l["status"] == "Blocked"),
            "short_by": max(0, ready + fu_total - capacity) if good else ready + fu_total,
            "next_followup": next_due.isoformat() if next_due else None,
            "first_due_tonight": first_due_tonight.isoformat() if first_due_tonight else None,
            "upcoming": dict(sorted(upcoming.items())[:7]),
            "mailbox_list": [{"email": a.get("email"), "left": left(a), "usable": bool(usable(a)),
                              "why": "" if usable(a) else ("switched off" if a.get("id") in switched_off else
                                                           "no password" if not a.get("smtp_password") else
                                                           f"frozen until {a.get('frozen_until')}" if is_frozen(a) else "blocked today")}
                             for a in boxes],
        })
    order = {"sending": 0, "due_later": 1, "waiting_for_window": 1, "followups_on_hold": 2, "global_limit": 2, "no_mailbox": 2,
             "mailboxes_full": 2, "window_closed": 3, "nothing_due": 4, "not_a_sending_day": 5, "paused": 6, "stopped": 7}
    rows.sort(key=lambda r: (order.get(r["status"], 9), -r["planned"]))
    active = [r for r in rows if r["status"] in ("sending", "due_later", "waiting_for_window", "no_mailbox", "followups_on_hold", "global_limit", "mailboxes_full")]
    all_usable = [a for a in accounts if usable(a)]

    # Per mailbox: what it can still send today, how much of that the campaigns already
    # sending today will take (each campaign's first emails + follow-ups due, shared out
    # over its usable mailboxes by their room), and what is free for a new campaign.
    room = (lambda a: full(a)) if reset_pending else left
    planned_on = collections.defaultdict(float)
    planned_now_on = collections.defaultdict(float)   # only campaigns sending right now, on what is left now
    used_by = collections.defaultdict(list)
    for r in rows:
        allowed_r = [e.strip().lower() for e in (next((c_ for c_ in campaigns if c_["id"] == r["id"]), {}).get("allowed_emails") or "").split(",") if e.strip()]
        boxes_r = [a for a in accounts if (not allowed_r or (a.get("email") or "").lower() in allowed_r)]
        if r["status"] in ("stopped",):
            continue
        for a in boxes_r:
            used_by[(a.get("email") or "").lower()].append(r["name"])
        if r not in active or not r["planned"]:
            continue
        good_r = [a for a in boxes_r if (switched_on(a) if reset_pending else usable(a))]
        total = sum(room(a) for a in good_r)
        for a in good_r:
            if total:
                planned_on[(a.get("email") or "").lower()] += r["planned"] * room(a) / total
        try:
            inside_hours = datetime.datetime.fromisoformat(r["window_start"]) <= now
        except Exception:
            inside_hours = r["status"] == "sending"
        if inside_hours:   # sending now (or due later tonight inside its hours): it uses what is left now
            good_now = [a for a in boxes_r if usable(a)]
            total_now = sum(left(a) for a in good_now)
            for a in good_now:
                if total_now:
                    planned_now_on[(a.get("email") or "").lower()] += r["planned"] * left(a) / total_now
    mailboxes = []
    for a in accounts:
        e = (a.get("email") or "").lower()
        ok = bool(switched_on(a) if reset_pending else usable(a))
        can = room(a) if ok else 0
        planned = min(can, round(planned_on.get(e, 0)))
        mailboxes.append({
            "email": a.get("email"), "name": a.get("name") or "", "provider": tracking_providers.detect_provider(a),
            "daily_cap": full(a), "sent_today": int((progress.get(e) or {}).get("sent_today", 0)),
            "left": can, "planned": planned, "free": max(0, can - planned), "usable": ok,
            # right now (before 6:30 PM: what last night's limit still has left)
            "left_now": left(a) if usable(a) else 0,
            "free_now": max(0, (left(a) if usable(a) else 0) - round(planned_now_on.get(e, 0))),
            "usable_now": bool(usable(a)),
            "why": "" if ok else ("switched off" if a.get("id") in switched_off else "no password" if not a.get("smtp_password")
                                  else f"frozen until {a.get('frozen_until')}" if is_frozen(a)
                                  else "password refused: re-enter it in Mailboxes" if refused(a) else "blocked today (errors or provider limit)"),
            "campaigns": sorted(set(used_by.get(e, []))),
        })
    mailboxes.sort(key=lambda m: (not m["usable"], -m["free"], m["email"] or ""))
    can_total = sum(m["left"] for m in mailboxes)
    can_now = sum(m["left_now"] for m in mailboxes)
    if global_limit:
        can_now = min(can_now, max(0, global_limit - global_sent))
    planned_total = sum(r["planned"] for r in active)
    # the global daily limit (Settings) caps everything together
    can_send = can_total
    if global_limit:
        can_send = min(can_total, global_limit if reset_pending else max(0, global_limit - global_sent))
    return {
        "now": now.isoformat(), "today": today, "automation_mode": automation,
        "delays_hours": {"fu1": delays[1], "fu2": delays[2], "fu3": delays[3]},
        "followups_held": first_waiting_running,
        "held_by": held_by,
        "global_limit": global_limit, "global_sent_today": global_sent, "global_limit_hit": global_limit_hit,
        "summary": {
            "campaigns_sending_today": len(active),
            "first_emails_today": sum(r["first_ready"] for r in active),
            "followups_today": sum(r["followups_due_total"] for r in active),
            "sent_today": sum(r["sent_today"] for r in rows),
            "capacity_left": sum(left(a) for a in all_usable),
            "capacity_tonight": sum(full(a) for a in accounts if switched_on(a)),
            "mailboxes_tonight": sum(1 for a in accounts if switched_on(a)),
            # the budget: what all mailboxes can still send today (from 6:30 PM: their full
            # limit), what the campaigns already sending will use, and what is left for new ones
            "can_send": can_send,
            "planned": planned_total,
            "free": max(0, can_send - planned_total),
            "can_send_now": can_now,
            "free_now": sum(m["free_now"] for m in mailboxes),
            "mailboxes_free_now": sum(1 for m in mailboxes if m["free_now"] > 0),
            "mailboxes_with_room": sum(1 for m in mailboxes if m["free"] > 0),
        },
        "mailboxes": mailboxes,
        "reset_pending": reset_pending, "reset_at": reset_at.isoformat(),
        "campaigns": rows,
    }


# ---------------- Reply feed (Replies & Alerts tab + notifications) ----------------
import reply_feed


def _feed_rows(rows: list) -> list:
    """Adds each lead's live status (the AI classification lands after the event) and
    whether its campaign is still running."""
    with lead_manager.lock:
        camps = lead_manager.state.get("campaigns", {})
        out = []
        for r in rows:
            camp = camps.get(r.get("campaign_id")) or {}
            lead = next((l for l in camp.get("leads") or [] if l.get("id") == r.get("lead_id")), None) or {}
            r = dict(r)
            r["lead_status"] = lead.get("status") or ""
            r["lead_stage"] = lead.get("lead_stage") or ""
            r["lead_title"] = lead.get("title") or ""
            r["campaign_running"] = bool((camp.get("campaign_status") or {}).get("is_running"))
            r["campaign_exists"] = bool(camp)
            out.append(r)
    return out


@app.get("/api/reply-feed")
def reply_feed_list(kind: str = "replies", campaign_id: str = "", unseen: bool = False, q: str = "", days: int = 0,
                    limit: int = 300, user: dict = Depends(get_current_user)):
    rows = reply_feed.list_events(kind=kind, campaign_id=campaign_id, unseen_only=unseen, q=q.strip(),
                                  days=max(0, days), limit=min(max(limit, 1), 2000))
    camps = sorted(({"id": c["id"], "name": c.get("name"), "is_running": c.get("is_running")}
                    for c in lead_manager.get_campaigns()), key=lambda c: (c["name"] or "").lower())
    return {"events": _feed_rows(rows), "counts": _feed_counts(), "campaigns": camps,
            "live": _reply_check_state, "deep": _deep_scan_state}


@app.get("/api/reply-feed/new")
def reply_feed_new(after_id: int = -1, user: dict = Depends(get_current_user)):
    """For the notification poller. after_id=-1 returns just the current max id (the baseline)."""
    if after_id < 0:
        return {"max_id": reply_feed.max_id(), "events": [], "counts": _feed_counts()}
    rows = _feed_rows(reply_feed.since_id(after_id))
    return {"max_id": max([after_id] + [r["id"] for r in rows]), "events": rows, "counts": _feed_counts()}


class ReplyFeedSeenPayload(BaseModel):
    ids: List[int] = []
    all: bool = False
    kind: str = ""


@app.post("/api/reply-feed/seen")
def reply_feed_seen(payload: ReplyFeedSeenPayload, user: dict = Depends(get_current_user)):
    reply_feed.mark_seen(payload.ids, payload.all, payload.kind)
    return {"counts": _feed_counts()}


class DeepScanPayload(BaseModel):
    days: int = 14


@app.post("/api/reply-feed/deep-scan")
def reply_feed_deep_scan(payload: DeepScanPayload, user: dict = Depends(get_current_user)):
    days = min(max(int(payload.days or 14), 1), 60)
    if _deep_scan_state["running"]:
        return {"started": False, "state": _deep_scan_state}
    threading.Thread(target=run_deep_reply_scan, args=(days,), daemon=True).start()
    return {"started": True}


@app.get("/api/reply-feed/deep-scan")
def reply_feed_deep_scan_status(user: dict = Depends(get_current_user)):
    return _deep_scan_state


# ---------------- Re-check reply intents: run the AI classifier over replies already received ----------------
_INTENT_RECHECK_STATUSES = {"Replied", "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval"}
_intent_recheck_lock = threading.Lock()
_intent_recheck_state = {"running": False, "applied": 0, "done": 0, "total": 0, "changes": [], "errors": 0,
                         "used_ai": 0, "started_at": None, "finished_at": None, "error": None}


def _status_set_by_hand(lead: dict) -> bool:
    """A status a person chose after the reply arrived is never overwritten."""
    history = lead.get("history") or []
    last_reply = max((i for i, h in enumerate(history) if h.get("action") == "Reply Received"), default=-1)
    for h in history[last_reply + 1:]:
        action, details = str(h.get("action") or ""), str(h.get("details") or "").lower()
        if action.startswith("Draft Edited"):
            continue   # saving a reply draft (the agent does it too, logged as "manually updated") isn't a status choice
        if action == "Manual Update" or action.startswith("Marked ") or (
                "manually" in details and "reverification" not in details):
            return True
    return False


def _intent_recheck_candidates() -> list:
    out = []
    for c in lead_manager.get_campaigns():
        for lead in lead_manager.get_leads(campaign_id=c["id"]):
            if lead.get("status") not in _INTENT_RECHECK_STATUSES or not (lead.get("replies") or []):
                continue
            if not (lead["replies"][-1].get("body") or "").strip() or _status_set_by_hand(lead):
                continue
            out.append((c, lead))
    return out


def run_intent_recheck():
    """Preview: asks Gemini (or, without a working key, the keyword rules) about every reply and
    lists the statuses that would change. Nothing is written here; never sends, never hands off."""
    if not _intent_recheck_lock.acquire(blocking=False):
        return
    st = _intent_recheck_state
    st.update(running=True, applied=0, done=0, total=0, changes=[], errors=0, used_ai=0,
              started_at=datetime.datetime.utcnow().isoformat() + "Z", finished_at=None, error=None)
    try:
        api_key = lead_manager.get_settings().get("gemini_api_key", "")
        cands = _intent_recheck_candidates()
        st["total"] = len(cands)
        for c, lead in cands:
            st["done"] += 1
            reply = lead["replies"][-1]
            usage = []
            intent = classify_reply_intent(lead, reply.get("body") or "", api_key, usage_sink=usage)
            for u in usage:
                lead_manager.log_usage_event(
                    "gemini_call", campaign_id=c["id"], model_name=u["model_name"], prompt_tokens=u["prompt_tokens"],
                    output_tokens=u["output_tokens"], notes="reply_intent_recheck",
                    estimated_cost_usd=estimate_gemini_cost(u["model_name"], u["prompt_tokens"], u["output_tokens"]))
            if intent["source"] == "ai":
                st["used_ai"] += 1
            else:
                st["errors"] += 1   # decided by the keyword rules (no key / Gemini failed); the row says so
                st["last_ai_error"] = intent.get("ai_error") or st.get("last_ai_error") or "no Gemini key in Settings"
                if st["errors"] >= 3 and not st["used_ai"]:
                    api_key = ""   # Gemini is down: stop waiting on it for every reply
            new, old = intent["status"], lead.get("status")
            if new == old:
                continue
            st["changes"].append({"lead_id": lead["id"], "campaign_id": c["id"], "campaign": c.get("name"), "by": intent["source"],
                                  "name": lead.get("name"), "email": lead.get("email"), "from": old, "to": new,
                                  "reason": intent["reason"], "redirect_to": intent.get("redirect_to", ""),
                                  "reply": clean_reply_text(reply.get("body") or "", lead)[:300],
                                  "reply_en": ((intent.get("translation") or {}).get("text_en") or "")[:300],
                                  "lang_name": (intent.get("translation") or {}).get("lang_name", "")})
    except Exception as e:
        st["error"] = str(e)[:300]
    finally:
        st.update(running=False, finished_at=datetime.datetime.utcnow().isoformat() + "Z")
        _intent_recheck_lock.release()


class IntentApplyPayload(BaseModel):
    lead_ids: List[str]   # the preview rows the user kept ticked


@app.post("/api/replies/intent-recheck")
def replies_intent_recheck(user: dict = Depends(verify_admin)):
    if _intent_recheck_state["running"]:
        return {"started": False, "state": _intent_recheck_state}
    threading.Thread(target=run_intent_recheck, daemon=True).start()
    return {"started": True}


@app.post("/api/replies/intent-recheck/apply")
def replies_intent_recheck_apply(payload: IntentApplyPayload, user: dict = Depends(verify_admin)):
    """Writes the previewed changes. A lead whose status changed since the preview is left alone."""
    st = _intent_recheck_state
    if st["running"]:
        raise HTTPException(status_code=409, detail="The check is still running.")
    want, applied = set(payload.lead_ids), 0
    for ch in st["changes"]:
        if ch["lead_id"] not in want or ch.get("applied"):
            continue
        lead = lead_manager.get_lead(ch["lead_id"], campaign_id=ch["campaign_id"])
        if not lead or lead.get("status") != ch["from"]:
            continue
        by = "AI" if ch.get("by") == "ai" else "Keyword-rule"
        details = f"{by} re-check moved this lead from {ch['from']} to {ch['to']}. Why: {ch['reason']}"
        if ch.get("redirect_to"):
            details += f" Points to: {ch['redirect_to']}"
        lead_manager.update_lead_status(ch["lead_id"], ch["to"], f"Reply intent re-checked ({by})", details,
                                        campaign_id=ch["campaign_id"])
        ch["applied"] = True
        applied += 1
    st["applied"] = st.get("applied", 0) + applied
    if applied:
        lead_manager.add_log("INFO", f"Reply intent re-check: corrected {applied} lead status(es).")
    return {"applied": applied}


def _translation_backfill_pass() -> bool:
    """Translates replies stored before translation existed (feed rows and the leads' own reply
    records), once each. False when no translation service answered: try again later."""
    for ev in reply_feed.untranslated(300):
        t = reply_translation(ev.get("body") or "")
        if not t:
            reply_feed.set_translation(ev["id"], "en")
            continue
        if not t.get("text_en"):
            return False
        reply_feed.set_translation(ev["id"], t["lang"], t["text_en"])
        time.sleep(0.5)
    for c in lead_manager.get_campaigns():
        for lead in lead_manager.get_leads(campaign_id=c["id"]):
            for i, rep in enumerate(lead.get("replies") or []):
                if "lang" in rep:
                    continue
                t = reply_translation(rep.get("body") or "", lead)
                if not t:
                    lead_manager.set_reply_translation(lead["id"], c["id"], i, {"lang": "en"})
                    continue
                if not t.get("text_en"):
                    return False
                lead_manager.set_reply_translation(lead["id"], c["id"], i, {"lang": t["lang"], "lang_name": t["lang_name"],
                                                                            "body_en": t["text_en"]})
                time.sleep(0.5)
    return not reply_feed.untranslated(1)


def translation_backfill_loop():
    time.sleep(45)   # let startup and the first reply check go first
    while worker_running:
        try:
            done = _translation_backfill_pass()
        except Exception as e:
            print(f"Translation backfill failed: {e}", flush=True)
            done = False
        time.sleep(1800 if done else 300)


class TranslatePayload(BaseModel):
    text: str


@app.post("/api/replies/translate")
def replies_translate(payload: TranslatePayload, user: dict = Depends(get_current_user)):
    """English version of an older reply (its own words only). {"lang": "en"} when it already is English."""
    t = reply_translation(payload.text[:20000])
    if not t:
        return {"lang": "en", "text_en": ""}
    if not t.get("text_en"):
        raise HTTPException(status_code=503, detail="No translation service could be reached right now. Try again later.")
    return t


@app.get("/api/replies/intent-recheck")
def replies_intent_recheck_status(user: dict = Depends(get_current_user)):
    return _intent_recheck_state


# ---------------- Reply delivery test: which mailboxes don't get their replies ----------------
import reply_test


def _reply_test_health() -> dict:
    try:
        return {m["id"]: m.get("status") for m in spam_monitor.overview()["mailboxes"]}
    except Exception:
        return {}


reply_test.configure(lambda: _mailbox_list(lead_manager.get_settings()),
                     lambda acc: _receiver_for(lead_manager.get_settings(), acc),
                     _reply_test_health)


@app.post("/api/reply-test/start")
def reply_test_start(user: dict = Depends(verify_admin)):
    if reply_test.state()["running"]:
        return {"started": False, "state": reply_test.state()}
    threading.Thread(target=reply_test.run, daemon=True).start()
    return {"started": True}


@app.get("/api/reply-test")
def reply_test_status(user: dict = Depends(verify_admin)):
    return {"state": reply_test.state(), "last": reply_test.last_result()}



# ---------------- Warmup network (mailbox-to-mailbox) & health checks ----------------
import warmup_network
import pool_client

WARMUP_ROLE_LABELS = {"send_receive": "Sends + receives", "send_only": "Sends only (inbox not readable)",
                      "receive_only": "Receives only", "excluded": "Not used (relay)", "no_login": "Not used (no login saved)"}


class WarmupSettingsPayload(BaseModel):
    master_enabled: Optional[bool] = None
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    timezone: Optional[str] = None
    weekend_factor: Optional[float] = None
    # outside test inboxes: [{email, password (empty = keep the saved one), imap_server}]
    seeds: Optional[List[dict]] = None
    pool_enabled: Optional[bool] = None      # the shared warmup pool (pool_client.py)
    pool_share: Optional[int] = None


class WarmupMailboxPayload(BaseModel):
    enabled: Optional[bool] = None
    start_daily: Optional[int] = None
    increment: Optional[int] = None
    max_daily: Optional[int] = None
    reply_rate: Optional[int] = None


class WarmupBulkPayload(BaseModel):
    action: str                      # enable | disable | defaults
    providers: Optional[List[str]] = None
    ids: Optional[List[str]] = None


@app.get("/api/warmup/overview")
def warmup_overview(user: dict = Depends(verify_admin)):
    settings = warmup_network.get_settings()
    local = warmup_network._local_now(settings)
    st7 = warmup_network.stats(7)
    checks = warmup_network.latest_checks()
    rows = []
    for acc, r in warmup_network.mailbox_rows():
        role = warmup_network.role_of(acc)
        s = st7.get(acc["id"], {})
        sending_today = r["sent_today"] if r["last_send_day"] == local.date().isoformat() else 0
        chk = checks.get(acc["id"])
        rows.append({
            "id": acc["id"], "email": acc.get("email"), "name": acc.get("name"), "provider": acc["provider"],
            "provider_label": tracking_providers.PROVIDER_LABELS.get(acc["provider"], acc["provider"]),
            "role": role, "role_label": WARMUP_ROLE_LABELS[role], "enabled": bool(r["enabled"]) and role not in ("excluded", "no_login"),
            "start_daily": r["start_daily"], "increment": r["increment"], "max_daily": r["max_daily"], "reply_rate": r["reply_rate"],
            "ramp_day": r["ramp_day"], "target_today": warmup_network.target_today(r, settings, local) if role in ("send_receive", "send_only") else 0,
            "sent_today": sending_today, "campaign_cap": acc.get("daily_cap"), "health": s.get("health"),
            "inbox": s.get("inbox", 0), "spam": s.get("spam", 0), "missing": s.get("missing", 0), "rescued": s.get("rescued", 0),
            "received": s.get("received", 0), "replies_received": s.get("replies_received", 0),
            "paused_reason": r["paused_reason"], "last_error": r["last_error"], "engage_error": r["engage_error"],
            "check": {k: chk.get(k) for k in ("status", "started_at", "reasons")} if chk else None,
            "pool": pool_client.member(acc["id"]),
        })
    pool = {k: v for k, v in pool_client.status().items() if k != "members"}
    return {"settings": warmup_network.public_settings(), "totals": warmup_network.totals(local.date().isoformat()), "mailboxes": rows,
            "state": warmup_network.state(), "local_time": local.strftime("%a %H:%M"), "pool": pool}


@app.post("/api/warmup/settings")
def warmup_settings(payload: WarmupSettingsPayload, user: dict = Depends(verify_admin)):
    new = {k: v for k, v in payload.dict().items() if v is not None}
    for k in ("window_start", "window_end"):
        if k in new and not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", new[k]):
            raise HTTPException(status_code=400, detail="Times must look like 07:00.")
    if "weekend_factor" in new:
        new["weekend_factor"] = max(0.0, min(1.0, float(new["weekend_factor"])))
    if "pool_share" in new:
        new["pool_share"] = max(0, min(100, int(new["pool_share"])))
    seeds = new.pop("seeds", None)
    if seeds is not None:
        warmup_network.save_seeds(seeds)
    warmup_network.save_settings(new)
    return warmup_network.public_settings()


@app.post("/api/warmup/mailboxes/{mailbox_id}")
def warmup_mailbox(mailbox_id: str, payload: WarmupMailboxPayload, user: dict = Depends(verify_admin)):
    fields = {k: v for k, v in payload.dict().items() if v is not None}
    if "enabled" in fields:
        fields["enabled"] = 1 if fields["enabled"] else 0
    for k, lo, hi in (("start_daily", 1, 50), ("increment", 0, 20), ("max_daily", 1, 100), ("reply_rate", 0, 100)):
        if k in fields:
            fields[k] = max(lo, min(hi, int(fields[k])))
    warmup_network.mailbox_rows()   # make sure the row exists
    warmup_network.update_mailbox(mailbox_id, **fields)
    return {"ok": True}


@app.post("/api/warmup/bulk")
def warmup_bulk(payload: WarmupBulkPayload, user: dict = Depends(verify_admin)):
    n = 0
    for acc, r in warmup_network.mailbox_rows():
        if payload.ids and acc["id"] not in payload.ids:
            continue
        if payload.providers and acc["provider"] not in payload.providers:
            continue
        if warmup_network.role_of(acc) in ("excluded", "no_login"):
            continue
        if payload.action == "enable":
            warmup_network.update_mailbox(acc["id"], enabled=1)
        elif payload.action == "disable":
            warmup_network.update_mailbox(acc["id"], enabled=0)
        elif payload.action == "defaults":
            warmup_network.update_mailbox(acc["id"], **{k: v for k, v in warmup_network.DEFAULTS.items()})
        else:
            raise HTTPException(status_code=400, detail="Unknown action")
        n += 1
    return {"updated": n}


@app.get("/api/warmup/mailboxes/{mailbox_id}/history")
def warmup_history(mailbox_id: str, days: int = 14, user: dict = Depends(verify_admin)):
    return warmup_network.history(mailbox_id, max(1, min(days, 90)))


@app.post("/api/warmup/engage-now")
def warmup_engage_now(user: dict = Depends(verify_admin)):
    if warmup_network.state()["engage"]["running"]:
        return {"started": False}
    threading.Thread(target=warmup_network.engage_pass, args=("manual",), daemon=True).start()
    return {"started": True}


def _start_health_check(ids: List[str]):
    if warmup_network.state()["check"]["running"]:
        return {"started": False, "state": warmup_network.state()["check"]}
    threading.Thread(target=warmup_network.health_check, args=(ids,), daemon=True).start()
    return {"started": True}


@app.post("/api/warmup/health-check-all")
def warmup_health_check_all(user: dict = Depends(verify_admin)):
    ids = [a["id"] for a, r in warmup_network.mailbox_rows() if warmup_network.role_of(a) in ("send_receive", "send_only")]
    return _start_health_check(ids)


@app.get("/api/warmup/health-check-status")
def warmup_health_check_status(user: dict = Depends(verify_admin)):
    return warmup_network.state()["check"]


@app.post("/api/warmup/health-check/{mailbox_id}")
def warmup_health_check(mailbox_id: str, user: dict = Depends(verify_admin)):
    return _start_health_check([mailbox_id])


@app.get("/api/warmup/health-check/{mailbox_id}")
def warmup_health_check_result(mailbox_id: str, user: dict = Depends(verify_admin)):
    return warmup_network.check_history(mailbox_id)


# ---------------- Inbox test: every mailbox -> the owner's outside test inboxes (inbox_test.py) ----------------

import inbox_test


def _inbox_test_send(acc: dict, to_email: str, subject: str, body: str, message_id: str):
    """A test email goes out exactly like a campaign email (plain text when campaigns are)."""
    plain = lead_manager.get_settings().get("plain_text_emails", True) is not False
    if not send_email_via_smtp(acc, to_email, subject, body, message_id=message_id, include_logo=not plain, plain_only=plain):
        raise RuntimeError("This mailbox has no SMTP login saved.")


class InboxTestSeedPayload(BaseModel):
    email: str
    password: Optional[str] = ""
    imap_server: Optional[str] = ""


class InboxTestRunPayload(BaseModel):
    mailbox_ids: Optional[List[str]] = None
    seeds: Optional[List[str]] = None
    subject: Optional[str] = ""
    body: Optional[str] = ""
    rescue: bool = True


class InboxTestMarkPayload(BaseModel):
    placement: str


@app.get("/api/inbox-test")
def inbox_test_overview(user: dict = Depends(verify_admin)):
    boxes = inbox_test.sending_mailboxes()
    return {"seeds": inbox_test.seeds(), "runs": inbox_test.runs(), "state": inbox_test.state(),
            "mailboxes": [{"id": a["id"], "email": a.get("email") or a.get("smtp_user"), "provider": a.get("provider") or "other",
                           "provider_label": tracking_providers.PROVIDER_LABELS.get(a.get("provider"), a.get("provider") or "Other")}
                          for a in boxes]}


@app.post("/api/inbox-test/seeds/upload")
async def inbox_test_upload(file: UploadFile = File(...), user: dict = Depends(verify_admin)):
    data = await file.read()
    if len(data) > 2_000_000:
        raise HTTPException(status_code=400, detail="That file is too big for a list of test inboxes.")
    try:
        rows = inbox_test.parse_upload(file.filename or "", data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Couldn't read the file: {str(e)[:200]}")
    if not rows:
        raise HTTPException(status_code=400, detail="No email addresses found. Put them in the first column (or a column named Email).")
    return {**inbox_test.add_seeds(rows), "found": len(rows)}


@app.post("/api/inbox-test/seeds")
def inbox_test_add_seed(payload: InboxTestSeedPayload, user: dict = Depends(verify_admin)):
    res = inbox_test.add_seeds([payload.dict()])
    if not (res["added"] or res["updated"]):
        raise HTTPException(status_code=400, detail=f"Not a valid email, or the list is full ({inbox_test.MAX_SEEDS}).")
    return res


@app.delete("/api/inbox-test/seeds/{email}")
def inbox_test_remove_seed(email: str, user: dict = Depends(verify_admin)):
    inbox_test.remove_seed(email)
    return {"seeds": inbox_test.seeds()}


@app.post("/api/inbox-test/seeds/{email}/check")
def inbox_test_check_seed(email: str, user: dict = Depends(verify_admin)):
    return inbox_test.check_seed_login(email)


@app.post("/api/inbox-test/run")
def inbox_test_run(payload: InboxTestRunPayload, user: dict = Depends(verify_admin)):
    try:
        run_id = inbox_test.start(payload.mailbox_ids, payload.seeds, payload.subject or "", payload.body or "", payload.rescue)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    lead_manager.add_log("INFO", f"Inbox test {run_id} started: {inbox_test.state()['total']} test emails.")
    return {"run_id": run_id, "state": inbox_test.state()}


@app.post("/api/inbox-test/stop")
def inbox_test_stop(user: dict = Depends(verify_admin)):
    inbox_test.stop()
    return inbox_test.state()


@app.get("/api/inbox-test/runs/{run_id}")
def inbox_test_report(run_id: str, user: dict = Depends(verify_admin)):
    rep = inbox_test.report(run_id)
    if not rep:
        raise HTTPException(status_code=404, detail="Test not found")
    return {**rep, "state": inbox_test.state()}


@app.post("/api/inbox-test/results/{result_id}")
def inbox_test_mark(result_id: int, payload: InboxTestMarkPayload, user: dict = Depends(verify_admin)):
    try:
        inbox_test.mark(result_id, payload.placement)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.get("/api/inbox-test/runs/{run_id}/export.xlsx")
def inbox_test_export(run_id: str, user: dict = Depends(verify_admin)):
    if not inbox_test.report(run_id):
        raise HTTPException(status_code=404, detail="Test not found")
    data = inbox_test.export_xlsx(run_id)
    return StreamingResponse(iter([data]), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename=inbox_test_{run_id}.xlsx"})


# ---------------------------------------------------------------- Spam Monitor
import spam_monitor


@app.get("/api/spam-monitor")
def spam_monitor_overview(user: dict = Depends(verify_admin)):
    return spam_monitor.overview()


@app.post("/api/spam-monitor/check-domains")
def spam_monitor_check_domains(user: dict = Depends(verify_admin)):
    if spam_monitor.state()["domains"]["running"]:
        return {"started": False}
    threading.Thread(target=spam_monitor.check_domains, daemon=True).start()
    return {"started": True}


@app.post("/api/spam-monitor/check-mailboxes")
def spam_monitor_check_mailboxes(user: dict = Depends(verify_admin)):
    return warmup_health_check_all(user)


@app.get("/api/spam-monitor/status")
def spam_monitor_status(user: dict = Depends(verify_admin)):
    return spam_monitor.state()


@app.get("/api/spam-monitor/report.xlsx")
def spam_monitor_report(user: dict = Depends(verify_admin)):
    name = f"spam-report-{datetime.datetime.utcnow():%Y-%m-%d}.xlsx"
    return StreamingResponse(io.BytesIO(spam_monitor.report_xlsx()),
                             media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# Fallback to public_html if frontend dir doesn't exist (production standard)
if not os.path.isdir(FRONTEND_DIR):
    public_html_dir = os.path.join(BASE_DIR, "public_html")
    if os.path.isdir(public_html_dir):
        FRONTEND_DIR = public_html_dir
    else:
        # If still not found, create a dummy directory to avoid uvicorn start crash
        os.makedirs(FRONTEND_DIR, exist_ok=True)

@app.get("/")
def read_root():
    index_path = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(index_path):
        # Inject window.API_BASE so app.js's fetch patch (see top of app.js) knows
        # what prefix to prepend to its absolute "/api/..." calls when this app is
        # reverse-proxied under a subpath in production -- see PrefixMiddleware below.
        with open(index_path, "r", encoding="utf-8") as f:
            html = f.read()
        injection = (f'<script>window.API_BASE = "{URL_PREFIX}"; '
                     f'window.SOLUTION_NAME = {json.dumps(SOLUTION_NAME)}; '
                     # a customer workspace of the email platform: logging out / an expired
                     # session goes back to the platform's own login page
                     f'window.PLATFORM_URL = {json.dumps(os.getenv("PLATFORM_URL", ""))};</script>')
        html = html.replace("<head>", f"<head>\n    {injection}", 1)
        if SOLUTION_NAME:
            import html as _html
            html = html.replace("<title>Go4Database AI Outreach</title>", f"<title>{_html.escape(SOLUTION_NAME)}</title>", 1)
        return HTMLResponse(html)
    return {"message": "Go4Database Outreach API Backend is Running"}

app.mount("/", StaticFiles(directory=FRONTEND_DIR), name="frontend")

# URL_PREFIX lets this app be reverse-proxied under a clean top-level subpath
# (e.g. go4database.in/AI-email-automation-agent/) instead of living at its own
# domain root. Mirrors seo_agent's PrefixMiddleware: the proxy
# forwards the prefix intact (not stripped), and this middleware moves it from
# scope["path"] into scope["root_path"], so routing sees the same bare paths
# ("/", "/api/...") regardless of what subpath the browser is actually on.
URL_PREFIX = os.getenv("URL_PREFIX", "").rstrip("/")


class PrefixMiddleware:
    def __init__(self, asgi_app, prefix=""):
        self.asgi_app = asgi_app
        self.prefix = prefix

    async def __call__(self, scope, receive, send):
        if self.prefix and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path.startswith(self.prefix):
                scope["path"] = path[len(self.prefix):] or "/"
                scope["root_path"] = self.prefix
        await self.asgi_app(scope, receive, send)


if URL_PREFIX:
    app = PrefixMiddleware(app, prefix=URL_PREFIX)


