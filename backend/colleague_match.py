"""Replies that come from someone other than the lead we emailed.

A lead's colleague (the person was forwarded our mail, the lead retired, a shared
inbox answered ...) replies from their own address, so matching the From address
against the lead list misses it. Relay senders (Brevo, SendGrid ...) make it worse:
the relay rewrites our Message-ID, so the reply can't be tied back by thread either.

What still ties it back: the reply comes from the lead's company domain, and it
usually quotes our email ("To: lead@company.com") or keeps our subject. Matching
needs one of those, so a random email from a big company's domain is never taken
for a reply to us.
"""
import re
from typing import Dict, Iterable, List, Optional, Tuple

# Webmail domains: two people on gmail.com are not colleagues.
FREE_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in", "yahoo.fr", "yahoo.de", "ymail.com",
    "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.de", "outlook.com", "live.com", "msn.com", "icloud.com",
    "me.com", "mac.com", "aol.com", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "proton.me", "protonmail.com",
    "zoho.com", "zohomail.com", "yandex.com", "yandex.ru", "mail.ru", "rediffmail.com", "qq.com", "163.com", "126.com",
    "libero.it", "orange.fr", "free.fr", "t-online.de", "btinternet.com", "comcast.net", "verizon.net", "att.net",
    "sbcglobal.net", "bellsouth.net", "cox.net", "rocketmail.com", "wp.pl", "o2.pl", "seznam.cz", "naver.com",
}

# Robots: ticket systems, no-reply senders. Their mail isn't a person answering us.
ROBOT_RE = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer[-_.]?daemon|postmaster|bounces?|"
                      r"notifications?|notify|alerts?|auto[-_.]?(reply|responder)|ticket(s|ing)?|helpdesk|"
                      r"system|daemon|robot)([-_.+@]|$)", re.I)

_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|aw|wg|sv|vs|antw|tr|rif|r|ref|odp|vb|res)\s*(\[\d+\])?\s*[:：]\s*)+", re.I)
_TICKET_RE = re.compile(r"[\[{(][^\]})]*[\]})]")

_index_cache: Dict[str, object] = {"key": None, "index": {}}


def domain_of(addr: str) -> str:
    return (addr or "").rsplit("@", 1)[-1].lower().strip() if "@" in (addr or "") else ""


def lead_domain_index(lead_emails: Iterable[str]) -> Dict[str, List[str]]:
    """{company domain: [lead emails]}, free webmail domains left out. Cached on the
    set's identity + size: the reply checker passes the same set to every mailbox."""
    key = (id(lead_emails), len(lead_emails) if hasattr(lead_emails, "__len__") else None)
    if _index_cache["key"] == key:
        return _index_cache["index"]
    index: Dict[str, List[str]] = {}
    for e in lead_emails:
        d = domain_of(e)
        if d and d not in FREE_DOMAINS:
            index.setdefault(d, []).append(e.lower().strip())
    _index_cache.update(key=key, index=index)
    return index


def may_be_colleague(sender: str, lead_emails, own_domains: Iterable[str] = ()) -> bool:
    """Cheap header-only test: worth downloading this message's body?"""
    sender = (sender or "").lower().strip()
    if not sender or sender in lead_emails or ROBOT_RE.match(sender):
        return False
    d = domain_of(sender)
    return bool(d) and d not in set(own_domains) and d in lead_domain_index(lead_emails)


def candidates(sender: str, body: str, lead_emails, own_domains: Iterable[str] = ()) -> Tuple[List[str], bool]:
    """(lead emails this reply may answer, quoted). quoted=True when the body names
    them (the quoted "To:" of our email): strong evidence on its own. Otherwise every
    lead at the sender's company, which the caller must narrow by our subject."""
    if not may_be_colleague(sender, lead_emails, own_domains):
        return [], False
    at_company = lead_domain_index(lead_emails).get(domain_of(sender), [])
    text = (body or "").lower()
    quoted = [e for e in at_company if e in text]
    if quoted:
        return quoted, True
    return at_company[:200], False


def norm_subject(subject: str) -> str:
    s = _PREFIX_RE.sub("", subject or "")
    s = _TICKET_RE.sub(" ", s)
    s = _PREFIX_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def sent_subjects(lead: dict) -> set:
    """Normalised subjects of every email we sent this lead (from its history)."""
    out = set()
    for h in lead.get("history") or []:
        if not str(h.get("action", "")).startswith("Email Sent"):
            continue
        m = re.search(r"Subject:\s*(.+)", h.get("details") or "")
        if m:
            out.add(norm_subject(m.group(1)))
    return out


def pick_lead(leads: List[dict], reply: dict) -> Optional[dict]:
    """The one lead (in one campaign's lead list) a colleague's reply answers, or None
    when it can't be told apart from another lead at the same company."""
    cands = set(reply.get("colleague_candidates") or [])
    pool = [l for l in leads if (l.get("email") or "").lower().strip() in cands and l.get("last_sent_time")]
    if not pool:
        return None
    subj = norm_subject(reply.get("subject") or "")
    by_subject = [l for l in pool if subj and subj in sent_subjects(l)] if subj else []
    if reply.get("colleague_quoted"):
        # the body names the lead: take it, using the subject only to break a tie
        if len(pool) == 1:
            return pool[0]
        return by_subject[0] if len(by_subject) == 1 else None
    # only the company matches: our subject must too, and point at exactly one lead
    return by_subject[0] if len(by_subject) == 1 else None


def note(from_email: str, lead_email: str) -> str:
    return f"(This reply came from {from_email}, not from {lead_email} whom we emailed: a colleague or someone they forwarded it to.)\n\n"
