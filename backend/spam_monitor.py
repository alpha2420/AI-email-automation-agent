"""Spam Monitor: one place to see which sending domains and mailboxes are in spam.

Domains: blocklists (Spamhaus DBL / SURBL / URIBL) + SPF / DKIM / DMARC, checked
in the background every DOMAIN_EVERY seconds and on demand ("Check domains").
Results are kept in spam_monitor.db (history, newest wins).

Mailboxes: the latest warmup_network health check (a real test email sent to a
few of our own inboxes, Inbox vs Spam) combined with its domain's result.

Statuses, worst first: spammed, not_working, warning, healthy, not_checked.
"""
import datetime
import io
import json
import os
import re
import sqlite3
import threading
import time
from typing import Callable, Dict, List

import warmup_network as wn

DB_DIR = os.getenv("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "db")
DB_PATH = os.path.join(DB_DIR, "spam_monitor.db")
DOMAIN_EVERY = 6 * 3600
ORDER = ["spammed", "not_working", "warning", "healthy", "not_checked"]
LABELS = {"spammed": "Spammed", "not_working": "Not working", "warning": "Warning", "healthy": "Healthy",
          "not_checked": "Not checked"}

_lock = threading.Lock()
_state = {"domains": {"running": False, "done": 0, "total": 0, "finished_at": None}}
_get_mailboxes: Callable[[], List[dict]] = lambda: []


def configure(get_mailboxes: Callable[[], List[dict]]):
    """get_mailboxes: main._mailbox_list(settings) -- every mailbox with id/email/provider/is_active."""
    global _get_mailboxes
    _get_mailboxes = get_mailboxes
    with _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS sm_domain_checks (domain TEXT, checked_at TEXT, status TEXT, result TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sm_dom ON sm_domain_checks(domain, checked_at)")


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _now() -> str:
    return datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _domain(email: str) -> str:
    return (email or "").rsplit("@", 1)[-1].lower().strip()


def worst(*statuses: str) -> str:
    present = [s for s in statuses if s]
    return min(present, key=ORDER.index) if present else "not_checked"


# ---------------------------------------------------------------- domains

def _auth_resolver(domain: str):
    """A resolver that asks the domain's OWN nameservers (no cache): a record changed a
    minute ago shows up at once, instead of after the server's cached copy expires
    (often 4 hours)."""
    import dns.resolver
    ips = []
    for ns in wn._resolve(domain, "NS"):
        try:
            ips += [r.address for r in wn._resolve(str(ns.target), "A")]
        except Exception:
            continue
    if not ips:
        return None
    r = dns.resolver.Resolver(configure=False)
    r.nameservers = ips[:4]
    return r


def _auth_records(domain: str, provider: str) -> dict:
    """SPF / DMARC / DKIM / MX straight from the domain's nameservers."""
    import dns.resolver
    res = _auth_resolver(domain)
    if res is None:
        raise RuntimeError("no nameservers")

    def txt(name):
        try:
            return [b"".join(x.strings).decode(errors="replace") for x in res.resolve(name, "TXT", lifetime=8)]
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []

    def exists(name):
        """A DKIM selector is published as a TXT key or as a CNAME to the provider's key."""
        for rtype in ("CNAME", "TXT"):
            try:
                ans = res.resolve(name, rtype, lifetime=8)
                if rtype == "CNAME" or any(b"p=" in b"".join(x.strings) for x in ans):
                    return True
            except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
                continue
            except Exception:
                continue
        return False

    spf = [t for t in txt(domain) if t.lower().startswith("v=spf1")]
    dmarc = [t for t in txt("_dmarc." + domain) if t.lower().startswith("v=dmarc1")]
    sels = wn.DKIM_SELECTORS.get(provider, []) + [x for x in wn.DKIM_SELECTORS["other"] if x not in wn.DKIM_SELECTORS.get(provider, [])]
    dkim = next((sel for sel in sels if exists(f"{sel}._domainkey.{domain}")), None)
    try:
        mx = sorted(str(r.exchange).rstrip(".") for r in res.resolve(domain, "MX", lifetime=8))
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        mx = []
    pol = re.search(r"\bp=(\w+)", dmarc[0], re.I).group(1).lower() if dmarc and re.search(r"\bp=(\w+)", dmarc[0], re.I) else ""
    return {"spf": spf, "dmarc": dmarc[0] if dmarc else "", "dmarc_policy": pol, "dkim_selector": dkim, "mx": mx}


# What a domain's SPF must include for each provider that sends with the domain as its
# envelope sender. Relays (Brevo, SendGrid, Mailgun...) use their own return-path, so
# SPF there is optional (DKIM carries them) and they're not checked here.
SPF_INCLUDES = {
    "google": ("_spf.google.com",),
    "zoho": ("zoho.in", "zoho.com", "zohomail.com", "zoho.eu", "zohomail.in", "zoho.com.au"),
    "microsoft": ("spf.protection.outlook.com",),
    "hostinger": ("_spf.mail.hostinger.com", "hostinger.com"),
}


def spf_gaps(spf_records: List[str], providers) -> List[str]:
    """Providers sending for this domain that its SPF record doesn't authorise."""
    if len(spf_records) != 1:
        return []          # none / several records are reported on their own
    rec = spf_records[0].lower()
    return [p for p in sorted(set(providers or [])) if p in SPF_INCLUDES and not any(inc in rec for inc in SPF_INCLUDES[p])]


def check_domain(domain: str, provider: str, providers=None) -> dict:
    rep = wn.dns_report(domain, provider or "other")    # blocklists (and a cached-DNS fallback)
    try:
        auth = _auth_records(domain, provider or "other")
        spf_all, mx = auth["spf"], auth["mx"]
        rep.update({k: auth[k] for k in ("dmarc", "dmarc_policy", "dkim_selector")})
    except Exception:
        spf_all = [t for t in wn._txt(domain) if t.lower().startswith("v=spf1")]
        mx = []
        try:
            mx = sorted(str(r.exchange).rstrip(".") for r in wn._resolve(domain, "MX"))
        except Exception:
            pass
    listed = [b["list"] for b in rep["blocklists"] if b["status"] == "listed"]
    issues = []
    if listed:
        issues.append("On blocklist: " + ", ".join(listed))
    if not spf_all:
        issues.append("No SPF record")
    elif len(spf_all) > 1:
        issues.append(f"{len(spf_all)} SPF records: SPF fails (keep only one)")
    for p in spf_gaps(spf_all, providers or [provider]):
        issues.append(f"SPF doesn't include {p.title()} ({SPF_INCLUDES[p][0]}): mail sent through {p.title()} fails SPF")
    if not rep["dkim_selector"]:
        issues.append("DKIM not found")
    if not rep["dmarc"]:
        issues.append("No DMARC record")
    elif rep["dmarc_policy"] == "none":
        issues.append("DMARC policy is p=none (weak)")
    if not mx:
        issues.append("No MX record: can't receive replies")
    hard = [i for i in issues if not i.startswith(("On blocklist", "DMARC policy"))]
    status = "spammed" if listed else ("warning" if hard else "healthy")
    return {"domain": domain, "status": status, "issues": issues, "blocklists": rep["blocklists"],
            "spf": spf_all, "dkim_selector": rep["dkim_selector"], "dmarc": rep["dmarc"],
            "dmarc_policy": rep["dmarc_policy"], "mx": mx, "checked_at": _now()}


def domains_of(boxes: List[dict]) -> Dict[str, dict]:
    out = {}
    for b in boxes:
        d = _domain(b.get("email"))
        if not d:
            continue
        e = out.setdefault(d, {"domain": d, "providers": set(), "mailboxes": []})
        prov = b.get("provider") or "other"
        if prov == "other" and "hostinger" in (b.get("smtp_server") or "").lower():
            prov = "hostinger"     # Hostinger mail: its SPF include is checked too
        e["providers"].add(prov)
        e["mailboxes"].append(b.get("email"))
    return out


def check_domains(domains: List[str] = None) -> bool:
    if not _lock.acquire(blocking=False):
        return False
    st = _state["domains"]
    try:
        doms = domains_of(_get_mailboxes())
        todo = [d for d in (domains or sorted(doms)) if d in doms]
        st.update(running=True, done=0, total=len(todo), finished_at=None)
        for d in todo:
            prov = sorted(doms[d]["providers"])[0]
            try:
                res = check_domain(d, prov, doms[d]["providers"])
            except Exception as e:
                res = {"domain": d, "status": "not_checked", "issues": [f"Check failed: {e}"[:200]], "checked_at": _now()}
            with _conn() as c:
                c.execute("INSERT INTO sm_domain_checks(domain, checked_at, status, result) VALUES(?,?,?,?)",
                          (d, res["checked_at"], res["status"], json.dumps(res)))
            st["done"] += 1
    finally:
        st.update(running=False, finished_at=_now())
        _lock.release()
    return True


def latest_domains() -> Dict[str, dict]:
    with _conn() as c:
        rows = c.execute("""SELECT d.* FROM sm_domain_checks d JOIN (SELECT domain, MAX(checked_at) m FROM sm_domain_checks
                            GROUP BY domain) l ON l.domain = d.domain AND l.m = d.checked_at""").fetchall()
    return {r["domain"]: json.loads(r["result"]) for r in rows}


def _loop():
    time.sleep(90)    # let startup settle
    while True:
        try:
            last = max((v.get("checked_at") or "" for v in latest_domains().values()), default="")
            age = (datetime.datetime.utcnow() - datetime.datetime.fromisoformat(last.rstrip("Z"))).total_seconds() if last else 1e9
            if age >= DOMAIN_EVERY:
                check_domains()
        except Exception as e:
            print(f"spam monitor: domain check failed: {e}", flush=True)
        time.sleep(600)


def start():
    threading.Thread(target=_loop, daemon=True, name="spam-monitor").start()


def state() -> dict:
    return {"domains": dict(_state["domains"]), "mailboxes": wn.state()["check"]}


# ---------------------------------------------------------------- overview

MAILBOX_STATUS = {"in_spam": "spammed", "not_working": "not_working", "warning": "warning", "healthy": "healthy"}


def overview() -> dict:
    # every mailbox, switched-off ones too (warming up, or taken out of campaigns): they're
    # listed with active=False; the summary counts only the active ones
    boxes = list(_get_mailboxes())
    active_emails = {(b.get("email") or "").lower() for b in boxes if b.get("is_active", True) is not False}
    doms = domains_of(boxes)
    dlatest = latest_domains()
    checks = wn.latest_checks()
    try:
        wstats = wn.stats(7)
    except Exception:
        wstats = {}

    domain_rows = []
    for d, info in sorted(doms.items()):
        r = dlatest.get(d) or {}
        domain_rows.append({
            "domain": d, "providers": sorted(info["providers"]), "mailbox_count": len(info["mailboxes"]),
            "status": r.get("status") or "not_checked", "issues": r.get("issues") or [],
            "blocklists": r.get("blocklists") or [], "spf": bool(r.get("spf")), "spf_count": len(r.get("spf") or []),
            "dkim": bool(r.get("dkim_selector")), "dmarc": r.get("dmarc_policy") or ("" if not r.get("dmarc") else "?"),
            "mx": bool(r.get("mx")), "checked_at": r.get("checked_at")})
    dom_status = {r["domain"]: r for r in domain_rows}

    mailbox_rows = []
    for b in boxes:
        chk = checks.get(b["id"]) or {}
        d = _domain(b.get("email"))
        own = MAILBOX_STATUS.get(chk.get("status")) if chk else None
        dom = dom_status.get(d, {})
        status = worst(own or "not_checked", "spammed" if dom.get("status") == "spammed" else None)
        if not chk and dom.get("status") == "spammed":
            status = "spammed"
        reasons = list(chk.get("reasons") or [])
        if dom.get("status") == "spammed" and not any("blocklist" in x for x in reasons):
            reasons.insert(0, f"Domain {d} is on a blocklist.")
        if not chk:
            reasons.append("No inbox-placement test yet: click 'Check mailboxes'.")
        placements = [{"to": t.get("label") or t.get("email"), "placement": t.get("placement") or "?"}
                      for t in chk.get("targets") or []]
        mailbox_rows.append({
            "id": b["id"], "email": b.get("email"), "name": b.get("name"), "domain": d, "provider": b.get("provider"),
            "status": status, "test_status": own or "not_checked", "domain_status": dom.get("status") or "not_checked",
            "inbox": sum(p["placement"] == "inbox" for p in placements),
            "spam": sum(p["placement"] == "spam" for p in placements),
            "placements": placements, "reasons": reasons,
            "warmup_health": (wstats.get(b["id"]) or {}).get("health"),
            "active": (b.get("email") or "").lower() in active_emails,
            "checked_at": chk.get("started_at")})
    mailbox_rows.sort(key=lambda r: (ORDER.index(r["status"]), r["domain"], r["email"] or ""))
    domain_rows.sort(key=lambda r: (ORDER.index(r["status"]), r["domain"]))

    def count(rows):
        out = {s: sum(r["status"] == s for r in rows) for s in ORDER}
        out["total"] = len(rows)
        checked = out["total"] - out["not_checked"]
        out["spam_rate"] = round(100 * out["spammed"] / checked, 1) if checked else None
        return out

    last_dom = max((r["checked_at"] or "" for r in domain_rows), default="") or None
    last_box = max((r["checked_at"] or "" for r in mailbox_rows), default="") or None
    active_doms = {_domain(e) for e in active_emails}
    for r in domain_rows:
        r["active"] = r["domain"] in active_doms
    return {"summary": {"domains": count([r for r in domain_rows if r["active"]]),
                        "mailboxes": count([r for r in mailbox_rows if r["active"]])},
            "last_checked": {"domains": last_dom, "mailboxes": last_box},
            "domains": domain_rows, "mailboxes": mailbox_rows, "state": state(), "labels": LABELS}


# ---------------------------------------------------------------- xlsx report

FILLS = {"spammed": "F8D7DA", "not_working": "FDE2C8", "warning": "FFF3CD", "healthy": "D4EDDA", "not_checked": "EEEEEE"}


def report_xlsx(data: dict = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    data = data or overview()
    wb = Workbook()
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="1F2937")
    head_font = Font(bold=True, color="FFFFFF")

    def sheet(ws, headers, rows, status_col=None, widths=None):
        ws.append(headers)
        for i in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=i)
            c.fill, c.font = head_fill, head_font
        for r in rows:
            ws.append(r)
        if status_col is not None:
            inv = {v: k for k, v in LABELS.items()}
            for row in ws.iter_rows(min_row=2, min_col=status_col, max_col=status_col):
                for c in row:
                    key = inv.get(c.value)
                    if key:
                        c.fill = PatternFill("solid", fgColor=FILLS[key])
                        c.font = bold
        for i, w in enumerate(widths or [], 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(vertical="top", wrap_text=True)
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Summary"
    ws.append(["Spam Monitor report", datetime.datetime.utcnow().strftime("%d %b %Y %H:%M UTC")])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([])
    ws.append(["", "Total", "Spammed", "Spam rate %", "Not working", "Warning", "Healthy", "Not checked", "Last checked"])
    for i in range(1, 10):
        ws.cell(row=3, column=i).font = bold
    for key, label in (("domains", "Domains"), ("mailboxes", "Mailboxes")):
        s = data["summary"][key]
        ws.append([label, s["total"], s["spammed"], s["spam_rate"] if s["spam_rate"] is not None else "-",
                   s["not_working"], s["warning"], s["healthy"], s["not_checked"], data["last_checked"][key] or "never"])
    for col, w in zip("ABCDEFGHI", (14, 8, 10, 12, 12, 10, 10, 12, 24)):
        ws.column_dimensions[col].width = w

    yn = lambda v: "Yes" if v else "No"
    sheet(wb.create_sheet("Domains"),
          ["Domain", "Status", "Mailboxes", "Provider", "Blocklisted on", "SPF", "DKIM", "DMARC", "MX", "Problems", "Last checked"],
          [[r["domain"], LABELS[r["status"]], r["mailbox_count"], ", ".join(r["providers"]),
            ", ".join(b["list"] for b in r["blocklists"] if b["status"] == "listed") or ("-" if r["checked_at"] else ""),
            ("Yes" if r["spf_count"] == 1 else (f"{r['spf_count']} records (broken)" if r["spf_count"] > 1 else "No")) if r["checked_at"] else "",
            yn(r["dkim"]) if r["checked_at"] else "", r["dmarc"] or ("No" if r["checked_at"] else ""),
            yn(r["mx"]) if r["checked_at"] else "", "\n".join(r["issues"]), r["checked_at"] or "never"]
           for r in data["domains"]],
          status_col=2, widths=[26, 13, 11, 12, 18, 18, 7, 12, 6, 50, 22])
    sheet(wb.create_sheet("Mailboxes"),
          ["Mailbox", "Name", "Domain", "Provider", "Status", "Inbox test", "Domain", "Inbox", "Spam", "Where it landed",
           "Warmup health %", "Why", "Last tested"],
          [[r["email"], r["name"], r["domain"], r["provider"], LABELS[r["status"]], LABELS[r["test_status"]],
            LABELS[r["domain_status"]], r["inbox"], r["spam"],
            "\n".join(f"{p['to']}: {p['placement']}" for p in r["placements"]),
            r["warmup_health"] if r["warmup_health"] is not None else "", "\n".join(r["reasons"]), r["checked_at"] or "never"]
           for r in data["mailboxes"]],
          status_col=5, widths=[34, 22, 24, 10, 13, 13, 13, 7, 7, 34, 10, 60, 22])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
