"""Inbox test: where do our emails land in an OUTSIDE inbox? (2026-11-25)

Why: the warmup health said 100% while prospects found our emails in Spam. Warmup
and its health check mostly use our own mailboxes, which trust each other. This
test sends one email from every chosen mailbox to every test inbox the owner
added (an Excel / CSV list: a personal Gmail, Yahoo, Outlook ... that is NOT ours)
and reports, per mailbox and per test inbox: Inbox, Promotions / Updates, Spam,
or not arrived.

- A test inbox with an app password is read by the agent (IMAP): the placement is
  found by itself, and (when "rescue" is on) every test email in Spam is moved back
  to the inbox -- for Gmail / Yahoo / Zoho that is "Report not spam" -- then marked
  read and important. Without a password the email is only sent: the owner looks,
  and can mark the result by hand on the screen.
- The test email goes out exactly like a campaign email (main's sender: plain text
  when campaigns are plain text), so the result is what a prospect would see.
- Sends are spread out (a few seconds apart, test inbox by test inbox) so no
  mailbox fires a burst.

Storage: its own tables in warmup_network.db (it_seeds, it_runs, it_results).
"""
import csv
import datetime
import io
import json
import random
import re
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional

import warmup_content as wc
import warmup_network as wn

_lock = threading.RLock()
_run_lock = threading.Lock()
_get_mailboxes: Callable[[], List[dict]] = lambda: []
_send: Optional[Callable] = None
_state = {"running": False, "run_id": None, "phase": "", "sent": 0, "total": 0, "checked": 0, "to_check": 0,
          "stop": False, "finished_at": None}
MAX_SEEDS = 25
SEND_GAP = (3.0, 7.0)                    # seconds between two sends
CHECK_AT = (120, 240, 420, 720, 1200)    # seconds after the last send: when the test inboxes are read
EMAIL_RE = re.compile(r"^[^@\s,;|]+@[^@\s,;|]+\.[a-z]{2,}$", re.I)
PLACEMENTS = ("inbox", "promotions", "spam", "not_found", "sent", "failed", "unreadable")


def configure(get_mailboxes: Callable[[], List[dict]], send: Callable):
    """send(account, to_email, subject, body, message_id) -> raises on failure."""
    global _get_mailboxes, _send
    _get_mailboxes, _send = get_mailboxes, send


def _conn():
    return wn._conn()


def _iso(dt: Optional[datetime.datetime] = None) -> str:
    return (dt or datetime.datetime.utcnow()).replace(microsecond=0).isoformat() + "Z"


def init_db():
    with _lock, _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS it_seeds (email TEXT PRIMARY KEY, password TEXT, imap_server TEXT, added_at TEXT);
        CREATE TABLE IF NOT EXISTS it_runs (id TEXT PRIMARY KEY, created_at TEXT, finished_at TEXT, status TEXT,
            mailboxes INTEGER, seeds INTEGER, subject TEXT, custom INTEGER, rescue INTEGER, note TEXT);
        CREATE TABLE IF NOT EXISTS it_results (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, mailbox_id TEXT,
            mailbox_email TEXT, provider TEXT, seed_email TEXT, token TEXT, message_id TEXT, sent_at TEXT,
            placement TEXT, folder TEXT, rescued INTEGER DEFAULT 0, detail TEXT, checked_at TEXT, by_hand INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_it_results_run ON it_results(run_id);
        """)


# ---------------------------------------------------------------- test inboxes

def _imap_for(email_: str, given: str = "") -> tuple:
    host, label = wn.SEED_IMAP.get(wn._domain(email_), ("", wn._domain(email_)))
    return (given or host), label


def seeds(with_passwords: bool = False) -> List[dict]:
    with _conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM it_seeds ORDER BY added_at, email")]
    out = []
    for r in rows:
        host, label = _imap_for(r["email"], r.get("imap_server") or "")
        d = {"email": r["email"], "label": label, "imap_server": host, "has_password": bool(r.get("password")),
             "auto": bool(r.get("password") and host), "added_at": r["added_at"]}
        if with_passwords:
            d["password"] = r.get("password") or ""
        out.append(d)
    return out


def _header_index(cells: List[str]) -> Optional[Dict[str, int]]:
    """Column positions from a header row (email / app password / imap), or None."""
    names = [re.sub(r"[^a-z]", "", (c or "").lower()) for c in cells]
    idx = {}
    for i, n in enumerate(names):
        if "email" in n or n in ("mail", "address", "inbox"):
            idx.setdefault("email", i)
        elif "pass" in n or n in ("apppw", "pw", "key"):
            idx.setdefault("password", i)
        elif "imap" in n or "server" in n or "host" in n:
            idx.setdefault("imap_server", i)
    return idx if "email" in idx else None


def parse_upload(filename: str, data: bytes) -> List[dict]:
    """Rows from an Excel (.xlsx) or CSV / text file. A header row (Email, App password,
    IMAP server) is optional: without one, the 1st column is the email and the 2nd the password."""
    rows: List[List[str]] = []
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for r in wb.worksheets[0].iter_rows(values_only=True):
            rows.append(["" if v is None else str(v).strip() for v in r])
    elif name.endswith(".xls"):
        raise ValueError("Old .xls files can't be read: save it as .xlsx or .csv.")
    else:
        text = data.decode("utf-8-sig", errors="replace")
        delim = "\t" if "\t" in text else ("|" if "|" in text else (";" if text.count(";") > text.count(",") else ","))
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim)]
    rows = [r for r in rows if any(c for c in r)]
    if not rows:
        return []
    idx = _header_index(rows[0])
    body = rows[1:] if idx else rows
    idx = idx or {"email": 0, "password": 1, "imap_server": 2}
    out, seen = [], set()
    for r in body:
        get = lambda k: (r[idx[k]] if k in idx and idx[k] < len(r) else "").strip()
        email_ = get("email").lower()
        if not EMAIL_RE.match(email_) or email_ in seen:
            continue
        seen.add(email_)
        out.append({"email": email_, "password": re.sub(r"\s+", "", get("password")), "imap_server": get("imap_server")})
    return out


def add_seeds(rows: List[dict]) -> dict:
    """Adds / updates test inboxes. An empty password keeps a saved one."""
    added = updated = 0
    with _lock, _conn() as c:
        have = {r["email"]: dict(r) for r in c.execute("SELECT * FROM it_seeds")}
        for r in rows:
            email_ = (r.get("email") or "").strip().lower()
            if not EMAIL_RE.match(email_):
                continue
            if email_ not in have and len(have) >= MAX_SEEDS:
                break
            pw = re.sub(r"\s+", "", r.get("password") or "") or (have.get(email_) or {}).get("password") or ""
            imap = (r.get("imap_server") or "").strip() or (have.get(email_) or {}).get("imap_server") or ""
            if email_ in have:
                c.execute("UPDATE it_seeds SET password=?, imap_server=? WHERE email=?", (pw, imap, email_))
                updated += 1
            else:
                c.execute("INSERT INTO it_seeds(email, password, imap_server, added_at) VALUES(?,?,?,?)", (email_, pw, imap, _iso()))
                have[email_] = {"email": email_}
                added += 1
    return {"added": added, "updated": updated, "seeds": seeds()}


def remove_seed(email_: str):
    with _lock, _conn() as c:
        c.execute("DELETE FROM it_seeds WHERE email=?", ((email_ or "").strip().lower(),))


def check_seed_login(email_: str) -> dict:
    s = next((x for x in seeds(True) if x["email"] == (email_ or "").lower()), None)
    if not s:
        return {"ok": False, "message": "Not in the list."}
    if not s["password"]:
        return {"ok": None, "message": "No app password: emails are sent, you check this inbox yourself."}
    if not s["imap_server"]:
        return {"ok": False, "message": "Unknown provider: add its IMAP server in the file (3rd column)."}
    try:
        m = wn._imap_connect(_seed_account(s))
        m.logout()
        return {"ok": True, "message": "The agent can read this inbox."}
    except Exception as e:
        return {"ok": False, "message": f"Can't log in: {str(e)[:160]}. Gmail / Yahoo need an app password (2-Step on)."}


def _seed_account(s: dict) -> dict:
    return {"id": "seed:" + s["email"], "email": s["email"], "smtp_user": s["email"], "smtp_password": s.get("password") or "",
            "imap_server": s.get("imap_server") or "", "imap_port": 993}


# ---------------------------------------------------------------- mailboxes

def sending_mailboxes() -> List[dict]:
    """Every mailbox that sends campaign email (switched-off and receive-only ones left out)."""
    out = []
    for a in _get_mailboxes():
        if a.get("receive_only") or a.get("is_active", True) is False or not a.get("smtp_password"):
            continue
        out.append(a)
    return out


# ---------------------------------------------------------------- a run

def start(mailbox_ids: Optional[List[str]], seed_emails: Optional[List[str]], subject: str = "", body: str = "",
          rescue: bool = True) -> str:
    if _state["running"]:
        raise RuntimeError("A test is already running.")
    boxes = [a for a in sending_mailboxes() if not mailbox_ids or a["id"] in mailbox_ids]
    tests = [s for s in seeds(True) if not seed_emails or s["email"] in seed_emails]
    if not boxes:
        raise ValueError("No sending mailboxes chosen.")
    if not tests:
        raise ValueError("Add at least one test inbox first.")
    run_id = datetime.datetime.utcnow().strftime("%Y%m%d%H%M") + "-" + uuid.uuid4().hex[:6]
    custom = bool((subject or "").strip() and (body or "").strip())
    with _lock, _conn() as c:
        c.execute("INSERT INTO it_runs(id, created_at, status, mailboxes, seeds, subject, custom, rescue) VALUES(?,?,?,?,?,?,?,?)",
                  (run_id, _iso(), "running", len(boxes), len(tests), (subject or "").strip()[:200], 1 if custom else 0,
                   1 if rescue else 0))
    _state.update(running=True, run_id=run_id, phase="sending", sent=0, total=len(boxes) * len(tests), checked=0,
                  to_check=0, stop=False, finished_at=None)
    threading.Thread(target=_run, args=(run_id, boxes, tests, subject.strip(), body.strip(), rescue), daemon=True).start()
    return run_id


def stop():
    _state["stop"] = True


def _content(acc: dict, token: str, subject: str, body: str) -> dict:
    if subject and body:
        sig = (acc.get("name") or "").strip()
        text = body.replace("{sender_name}", sig).replace("{first_name}", "there")
        return {"subject": subject, "body": text.rstrip() + "\n\n" + token}
    return wc.new_message(acc.get("name") or "", "", token)


def _run(run_id: str, boxes: List[dict], tests: List[dict], subject: str, body: str, rescue: bool):
    st = _state
    try:
        # 1. send: test inbox by test inbox, so each mailbox's emails are minutes apart
        random.shuffle(boxes)
        dead = {}
        for s in tests:
            for acc in boxes:
                if st["stop"]:
                    break
                token = "ref" + uuid.uuid4().hex[:10]
                mid = wn._new_mid(acc)
                place, detail = "sent", ""
                if acc["id"] in dead:
                    place, detail = "failed", dead[acc["id"]]
                else:
                    c_ = _content(acc, token, subject, body)
                    try:
                        _send(acc, s["email"], c_["subject"], c_["body"], mid)
                    except Exception as e:
                        place, detail = "failed", str(e)[:300]
                        if re.search(r"auth|login|password|credential|535|534", detail, re.I):
                            dead[acc["id"]] = "Login refused: " + detail
                with _lock, _conn() as c:
                    c.execute("INSERT INTO it_results(run_id, mailbox_id, mailbox_email, provider, seed_email, token, message_id, "
                              "sent_at, placement, detail) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (run_id, acc["id"], (acc.get("email") or acc.get("smtp_user") or "").lower(), acc.get("provider") or "",
                               s["email"], token, mid, _iso(), place, detail))
                st["sent"] += 1
                if place == "sent":
                    time.sleep(random.uniform(*SEND_GAP))
        # 2. read the test inboxes we can log in to, a few times over ~20 minutes
        readable = {s["email"]: s for s in tests if s.get("password") and s.get("imap_server")}
        with _conn() as c:
            st["to_check"] = c.execute("SELECT COUNT(*) FROM it_results WHERE run_id=? AND placement='sent'",
                                       (run_id,)).fetchone()[0] if readable else 0
        last_sent = time.time()
        for i, at in enumerate(CHECK_AT):
            if not readable or st["stop"]:
                break
            st["phase"] = f"reading the test inboxes ({i + 1}/{len(CHECK_AT)})"
            while time.time() - last_sent < at and not st["stop"]:
                time.sleep(5)
            if not _check(run_id, readable, rescue):
                break
        with _lock, _conn() as c:
            if readable:
                # the agent never got into that test inbox: unknown, not "missing"
                c.execute("UPDATE it_results SET placement='unreadable', checked_at=? WHERE run_id=? AND placement='sent' "
                          "AND detail LIKE 'Can''t read%'", (_iso(), run_id))
            if readable:   # still nowhere after ~20 minutes: blocked, bounced, or very late
                c.execute("UPDATE it_results SET placement='not_found', checked_at=? WHERE run_id=? AND placement='sent' "
                          "AND seed_email IN (%s)" % ",".join("?" * len(readable)), [_iso(), run_id, *readable])
            c.execute("UPDATE it_runs SET status=?, finished_at=? WHERE id=?", ("stopped" if st["stop"] else "done", _iso(), run_id))
    except Exception as e:
        with _lock, _conn() as c:
            c.execute("UPDATE it_runs SET status='error', note=?, finished_at=? WHERE id=?", (str(e)[:300], _iso(), run_id))
    finally:
        st.update(running=False, phase="", finished_at=_iso())


def _gmail_tab(m, token: str) -> Optional[str]:
    """Gmail only: is it in Promotions / Updates / Social rather than Primary?"""
    for cat in ("promotions", "updates", "social", "forums"):
        try:
            typ, data = m.uid("SEARCH", "X-GM-RAW", wn._q(f"category:{cat} {token}"))
            if typ == "OK" and data and (data[0] or b"").split():
                return cat
        except Exception:
            return None
    return None


def _check(run_id: str, readable: Dict[str, dict], rescue: bool) -> bool:
    """One look into every readable test inbox. False when nothing is left to find."""
    with _conn() as c:
        pending = [dict(r) for r in c.execute("SELECT id, seed_email, token FROM it_results WHERE run_id=? AND placement='sent'",
                                              (run_id,))]
    pending = [p for p in pending if p["seed_email"] in readable]
    if not pending:
        return False
    by_seed: Dict[str, list] = {}
    for p in pending:
        by_seed.setdefault(p["seed_email"], []).append(p)
    for seed_email, items in by_seed.items():
        try:
            m = wn._imap_connect(_seed_account(readable[seed_email]))
        except Exception as e:
            with _lock, _conn() as c:
                c.executemany("UPDATE it_results SET detail=? WHERE id=?", [(f"Can't read this inbox: {str(e)[:150]}", p["id"]) for p in items])
            continue
        try:
            info = wn._folders(m)
            for p in items:
                hit = wn._find_check(m, info, p["token"])
                if not hit:
                    continue
                where, folder, uid = hit
                place = where
                rescued = 0
                if where == "inbox" and info.get("gmail"):
                    m.select("INBOX")
                    tab = _gmail_tab(m, p["token"])
                    if tab:
                        place, folder = "promotions", f"Gmail {tab.title()} tab"
                elif where == "inbox" and folder != "INBOX":
                    place = "promotions"   # a side folder: Notifications / Newsletters / Bulk
                if rescue:
                    try:
                        rescued = 1 if wn.mark_not_spam(m, info, folder if where == "spam" else "INBOX", uid, where, p["token"]) else 0
                    except Exception:
                        rescued = 0
                with _lock, _conn() as c:
                    c.execute("UPDATE it_results SET placement=?, folder=?, rescued=?, checked_at=?, detail=NULL WHERE id=?",
                              (place, folder, rescued, _iso(), p["id"]))
                _state["checked"] += 1
        finally:
            try:
                m.logout()
            except Exception:
                pass
    return True


# ---------------------------------------------------------------- reading results

def runs(limit: int = 15) -> List[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM it_runs ORDER BY created_at DESC LIMIT ?", (limit,))]


def mark(result_id: int, placement: str):
    if placement not in ("inbox", "promotions", "spam", "not_found", "sent"):
        raise ValueError("Unknown placement")
    with _lock, _conn() as c:
        c.execute("UPDATE it_results SET placement=?, by_hand=1, checked_at=? WHERE id=?", (placement, _iso(), int(result_id)))


def report(run_id: str) -> dict:
    with _conn() as c:
        run = c.execute("SELECT * FROM it_runs WHERE id=?", (run_id,)).fetchone()
        rows = [dict(r) for r in c.execute("SELECT * FROM it_results WHERE run_id=? ORDER BY mailbox_email, seed_email", (run_id,))]
    if not run:
        return {}
    def tally(items):
        t = {k: 0 for k in PLACEMENTS}
        for r in items:
            t[r["placement"]] = t.get(r["placement"], 0) + 1
        landed = t["inbox"] + t["promotions"] + t["spam"]
        t["inbox_pct"] = round((t["inbox"] + t["promotions"]) * 100 / landed) if landed else None
        t["rescued"] = sum(1 for r in items if r.get("rescued"))
        return t
    mailboxes: Dict[str, dict] = {}
    for r in rows:
        mb = mailboxes.setdefault(r["mailbox_email"], {"email": r["mailbox_email"], "provider": r["provider"], "cells": {}, "items": []})
        mb["cells"][r["seed_email"]] = {k: r[k] for k in ("id", "placement", "folder", "rescued", "detail", "by_hand")}
        mb["items"].append(r)
    mb_list = []
    for mb in mailboxes.values():
        mb["total"] = tally(mb.pop("items"))
        mb_list.append(mb)
    # worst first: most spam, then fewest in the inbox
    mb_list.sort(key=lambda m: (-(m["total"]["spam"] + m["total"]["not_found"] + m["total"]["failed"]), m["total"]["inbox_pct"] or 0))
    seeds_seen = sorted({r["seed_email"] for r in rows})
    per_seed = {s: tally([r for r in rows if r["seed_email"] == s]) for s in seeds_seen}
    return {"run": dict(run), "total": tally(rows), "seeds": seeds_seen, "per_seed": per_seed, "mailboxes": mb_list,
            "labels": {s["email"]: s["label"] for s in seeds()}}


PLACE_LABEL = {"inbox": "Inbox", "promotions": "Promotions / other tab", "spam": "Spam", "not_found": "Not arrived",
               "sent": "Sent (check by hand)", "failed": "Not sent", "unreadable": "Couldn't read"}


def export_xlsx(run_id: str) -> bytes:
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    rep = report(run_id)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "By mailbox"
    head = ["Mailbox", "Provider", "Inbox", "Promotions", "Spam", "Not arrived", "Not sent", "Check by hand", "Inbox %", "Rescued from spam"]
    head += [f"→ {s}" for s in rep["seeds"]]
    ws.append(head)
    fills = {"inbox": "DCFAE6", "promotions": "FEF0C7", "spam": "FEE4E2", "not_found": "F2F4F7", "failed": "F2F4F7"}
    for mb in rep["mailboxes"]:
        t = mb["total"]
        row = [mb["email"], mb["provider"], t["inbox"], t["promotions"], t["spam"], t["not_found"], t["failed"], t["sent"],
               "" if t["inbox_pct"] is None else t["inbox_pct"], t["rescued"]]
        row += [PLACE_LABEL.get((mb["cells"].get(s) or {}).get("placement"), "") for s in rep["seeds"]]
        ws.append(row)
        for j, s in enumerate(rep["seeds"]):
            p = (mb["cells"].get(s) or {}).get("placement")
            if p in fills:
                ws.cell(row=ws.max_row, column=len(head) - len(rep["seeds"]) + j + 1).fill = PatternFill("solid", fgColor=fills[p])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "B2"
    ws.column_dimensions["A"].width = 36
    ws2 = wb.create_sheet("All emails")
    ws2.append(["Mailbox", "Provider", "Test inbox", "Result", "Where", "Rescued from spam", "Marked by hand", "Detail"])
    for mb in rep["mailboxes"]:
        for s in rep["seeds"]:
            cell = mb["cells"].get(s) or {}
            ws2.append([mb["email"], mb["provider"], s, PLACE_LABEL.get(cell.get("placement"), cell.get("placement") or ""),
                        cell.get("folder") or "", "yes" if cell.get("rescued") else "", "yes" if cell.get("by_hand") else "",
                        cell.get("detail") or ""])
    for cell in ws2[1]:
        cell.font = Font(bold=True)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def state() -> dict:
    return dict(_state)
