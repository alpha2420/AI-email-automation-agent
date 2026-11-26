"""Deliverability rules for campaign emails (2026-11-24).

Why: every domain showed "Healthy" (DNS + blocklists), yet 13,981 emails in 14
days got 40 replies and many landed in spam. The causes found on the live
agent, and what this module does about each:

  * subjects with template junk ("Test our Facebook world Consumer Email
    Database Consumer data ...") and "Email Database" wording
      -> clean_subject(): tidy, drop repeated words, plainer words, a safe
         subject when it is still broken
  * every email opened "Hello," with no name
      -> personal_greeting(): "Hi <first name>," when the lead has a real name
  * no way to unsubscribe but "Report spam"
      -> list_unsubscribe_headers(): a mailto + a one-click https link
         (RFC 8058), and unsub_token()/read_token() for the link
  * lists with 3-7% bounces kept sending
      -> bounce_rate(): the campaign worker pauses a campaign above the limit

Nothing here sends anything; main.py calls it.
"""
import base64
import hashlib
import hmac
import re
from typing import Dict, Iterable, Optional, Tuple

# Words spam filters watch for in a cold subject, and plainer ones.
_SUBJECT_SWAPS = [
    (re.compile(r"\bbusiness email databases?\b", re.I), "business contacts"),
    (re.compile(r"\bconsumer email databases?\b", re.I), "consumer contacts"),
    (re.compile(r"\bemail databases?\b", re.I), "contacts"),
    (re.compile(r"\bemail lists?\b", re.I), "contacts"),
    (re.compile(r"\band other information\b", re.I), ""),
]
_MAX_SUBJECT = 70
_GREETING_RE = re.compile(r"^\s*(hello|hi|hey|dear|greetings)( there| sir/madam| sir or madam| team| all)?[ \t]*[,!.:-]?[ \t]*\n", re.I)
_NAME_BAD = re.compile(r"[\d@_/\\|<>{}\[\]]")


def first_name(full: Optional[str]) -> str:
    """A real first name from the lead's name, or ''. 'Info', 'Sales', 'N/A' and
    initials are not names."""
    word = (full or "").strip().split()[0] if (full or "").strip() else ""
    word = word.strip(",.;:-'\"()")
    if len(word) < 2 or _NAME_BAD.search(word) or word.lower() in {
        "info", "sales", "admin", "contact", "hello", "support", "team", "office", "n/a", "na", "none", "unknown", "mr", "mrs", "ms", "dr"}:
        return ""
    return word[:1].upper() + word[1:].lower() if word.isupper() or word.islower() else word


def personal_greeting(body: str, name: Optional[str]) -> str:
    """'Hello,' / 'Hi there,' at the top becomes 'Hi Priya,' when we know who it is."""
    first = first_name(name)
    if not first or not body:
        return body
    m = _GREETING_RE.match(body)
    if m:
        return f"Hi {first},\n" + body[m.end():]
    return body


def clean_subject(subject: str, company: Optional[str] = None) -> Tuple[str, bool]:
    """(the subject to send, whether it was repaired). Tidies spacing, plainer
    wording, a word repeated is said once, and a subject that is still broken
    (too long, or 3+ capitalised words in a row from a filled-in list name)
    becomes a short safe one."""
    original = subject or ""
    s = re.sub(r"\s+", " ", original).strip()
    for pattern, plain in _SUBJECT_SWAPS:
        s = pattern.sub(plain, s)
    s = re.sub(r"\s+", " ", s).strip(" -/|,")

    # A content word said twice ("Consumer Email Database Consumer data"): keep the first.
    seen, words = set(), []
    for w in s.split(" "):
        key = re.sub(r"\W", "", w.lower())
        if len(key) > 3 and key in seen:
            continue
        seen.add(key)
        words.append(w)
    s = " ".join(words)
    s = re.sub(r"\b(\w+) \1\b", r"\1", s, flags=re.I)

    caps_run = max((len(m.group(0).split()) for m in re.finditer(r"(?:\b[A-Z][\w&-]*\b ?){4,}", s)), default=0)
    broken = not s or len(s) > _MAX_SUBJECT or caps_run >= 6
    if broken:
        s = f"A quick question for {company.strip()}" if (company or "").strip() and len(company.strip()) <= 40 else "A quick question"
    return s, s != re.sub(r"\s+", " ", original).strip()


# ---------------------------------------------------------------- unsubscribe

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unsub_token(secret: str, lead_id: str, campaign_id: str) -> str:
    payload = f"{lead_id}|{campaign_id}".encode()
    sig = hmac.new(secret.encode(), payload, hashlib.sha256).digest()[:12]
    return _b64(payload) + "." + _b64(sig)


def read_token(secret: str, token: str) -> Optional[Tuple[str, str]]:
    """(lead_id, campaign_id) of a genuine token, else None."""
    try:
        p, s = token.split(".", 1)
        payload = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))
        sig = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except Exception:
        return None
    good = hmac.new(secret.encode(), payload, hashlib.sha256).digest()[:12]
    if not hmac.compare_digest(good, sig):
        return None
    lead_id, _, campaign_id = payload.decode(errors="replace").partition("|")
    return (lead_id, campaign_id) if lead_id else None


def list_unsubscribe_headers(reply_address: str, url: str) -> Dict[str, str]:
    """RFC 2369 + RFC 8058: Gmail and Yahoo show an 'Unsubscribe' link and send
    a one-click POST to the URL - instead of the person pressing 'Report spam'."""
    return {
        "List-Unsubscribe": f"<mailto:{reply_address}?subject=unsubscribe>, <{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


UNSUBSCRIBE_REPLY = re.compile(r"^\s*(unsubscribe|remove me|stop|opt[ -]?out)\s*[.!]?\s*$", re.I)


def is_unsubscribe_reply(subject: str, body: str) -> bool:
    """The mailto: unsubscribe (subject 'unsubscribe'), or a reply that only says so."""
    first_line = next((ln for ln in (body or "").splitlines() if ln.strip()), "")
    return bool(UNSUBSCRIBE_REPLY.match(subject or "") or UNSUBSCRIBE_REPLY.match(first_line))


# ------------------------------------------------------------------ bounces

BOUNCED_STATUSES = {"Junk", "Bounced", "Blocked"}


def bounce_rate(leads: Iterable[dict]) -> Tuple[int, int, float]:
    """(emailed, bounced, percent) for a campaign's leads. Emailed = got at least
    one email; bounced = marked Junk / Bounced / Blocked after an email."""
    emailed = bounced = 0
    for lead in leads:
        if int(lead.get("sequence_step") or 0) < 1 and not lead.get("last_sent_time"):
            continue
        emailed += 1
        if lead.get("status") in BOUNCED_STATUSES:
            bounced += 1
    return emailed, bounced, (bounced * 100.0 / emailed) if emailed else 0.0
