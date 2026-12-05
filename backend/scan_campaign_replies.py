"""Read-only reply scan for one campaign.

    python3 scan_campaign_replies.py "<campaign name or id>" [--db PATH] [--csv OUT]
    python3 scan_campaign_replies.py all [--days 14]    (every campaign, each mailbox read once)

The live reply checker only looks at unread mail plus the newest 50 messages per
folder, and skips Microsoft 365 mailboxes. This script looks at everything since
the campaign started instead: for every mailbox the campaign sent from (or the
Reply-To inbox a relay mailbox hands its replies to), it scans INBOX, Spam/Junk
and Gmail's All Mail, and lists every message from one of the campaign's leads,
plus bounce notices naming one. Each is marked RECORDED (the lead's status
already shows a reply / bounce) or MISSED.

Nothing is changed: the database is opened read-only and mail is fetched with
BODY.PEEK, so no message is marked as read.
"""
import argparse
import csv
import datetime
import email
import email.header
import email.utils
import imaplib
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import warmup_network  # noqa: E402  (our own records say which mail is warmup)

REPLIED = {"Replied", "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Handed_to_Sales"}
BOUNCE_FROM = ("mailer-daemon", "postmaster", "bounce", "mail-noreply", "noreply")
# "Delivery delayed / will retry" notices are not bounces: the mail may still arrive
_DELAY_RE = re.compile(r"\bdelay(ed)?\b|will (be )?retr|still trying|warning: could not send", re.I)
DEFAULT_DB = os.path.join(os.getenv("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "db"), "campaign_state.db")


def imap_host(acc):
    if acc.get("imap_server"):
        return acc["imap_server"]
    s = (acc.get("smtp_server") or "").lower()
    if "gmail" in s or "google" in s:
        return "imap.gmail.com"
    if "zoho.in" in s:
        return "imap.zoho.in"
    if "zoho" in s:
        return "imap.zoho.com"
    return s.replace("smtp", "imap", 1)


def is_microsoft(acc):
    s = ((acc.get("smtp_server") or "") + " " + (acc.get("imap_server") or "")).lower()
    return "office365" in s or "outlook" in s


def folders_to_scan(mail):
    """INBOX, every Spam/Junk folder and Gmail's All Mail (archived replies)."""
    out = ["INBOX"]
    status, rows = mail.list()
    for raw in rows or []:
        line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
        if not m:
            continue
        flags, name = m.group("flags").lower(), m.group("name").strip().strip('"')
        low = name.lower()
        if "\\junk" in flags or "\\all" in flags or "spam" in low or "junk" in low:
            if name not in out:
                out.append(name)
    return out


def scan_mailbox_api(acc, lead_emails, since):
    """Same as scan_mailbox, through the Zoho Mail API (mailbox connected in Mailboxes & Tracking)."""
    import zoho_mail_api
    hits = []
    msgs = zoho_mail_api.list_messages(acc, since, max_per_folder=5000)
    for m in msgs:
        sender = m["from"]
        date = m["date"].strftime("%a, %d %b %Y %H:%M:%S") if m["date"] else ""
        if sender in lead_emails:
            hits.append({"kind": "reply", "lead": sender, "folder": m["folder"], "date": date, "subject": m["subject"]})
        elif any(x in sender for x in BOUNCE_FROM) and not _DELAY_RE.search(m["subject"]):
            text = (m["subject"] + " " + zoho_mail_api.content_text(acc, m["folder_id"], m["zoho_id"])).lower()
            lead = next((le for le in lead_emails if le in text), None)
            if lead:
                hits.append({"kind": "bounce", "lead": lead, "folder": m["folder"], "date": date, "subject": m["subject"]})
    return hits, sorted({m["folder"] for m in msgs}) or ["Inbox", "Spam"]


def scan_mailbox(acc, lead_emails, since):
    """Returns (hits, scanned_folders). Raises on login failure."""
    if acc.get("zoho_refresh_token"):
        return scan_mailbox_api(acc, lead_emails, since)
    mail = imaplib.IMAP4_SSL(imap_host(acc), int(acc.get("imap_port") or 993), timeout=90)
    try:
        mail.login(acc["smtp_user"], acc["smtp_password"])
        hits, scanned, seen_ids = [], [], set()
        for folder in folders_to_scan(mail):
            if mail.select(f'"{folder}"', readonly=True)[0] != "OK":
                continue
            scanned.append(folder)
            st, data = mail.search(None, "SINCE", since.strftime("%d-%b-%Y"))
            ids = data[0].split() if st == "OK" and data and data[0] else []
            for i in range(0, len(ids), 200):
                chunk = b",".join(ids[i:i + 200])
                st, rows = mail.fetch(chunk, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE X-WARMUP-ID IN-REPLY-TO REFERENCES)])")
                if st != "OK":
                    continue
                for part in rows:
                    if not isinstance(part, tuple):
                        continue
                    num = part[0].split()[0]
                    h = email.message_from_bytes(part[1])
                    if warmup_network.is_warmup(h):
                        continue
                    mid = (h.get("Message-ID") or "").strip()
                    if mid and mid in seen_ids:
                        continue  # same message in INBOX and All Mail
                    sender = email.utils.parseaddr(h.get("From", ""))[1].lower().strip()
                    subject = str(email.header.make_header(email.header.decode_header(h.get("Subject", ""))))
                    date = h.get("Date", "")
                    if sender in lead_emails:
                        seen_ids.add(mid)
                        hits.append({"kind": "reply", "lead": sender, "folder": folder, "date": date, "subject": subject})
                    elif any(x in sender for x in BOUNCE_FROM) and not _DELAY_RE.search(subject):
                        st2, body = mail.fetch(num, "(BODY.PEEK[TEXT]<0.6000>)")
                        text = b"".join(p[1] for p in body if isinstance(p, tuple)).decode(errors="replace").lower() if st2 == "OK" else ""
                        text += " " + subject.lower()
                        for lead in lead_emails:
                            if lead in text:
                                seen_ids.add(mid)
                                hits.append({"kind": "bounce", "lead": lead, "folder": folder, "date": date, "subject": subject})
                                break
        return hits, scanned
    finally:
        try:
            mail.logout()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("campaign")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--csv", default="")
    ap.add_argument("--mailbox", default="", help="only scan this mailbox (its address)")
    ap.add_argument("--days", type=int, default=14, help="with 'all': how many days back to look")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{os.path.abspath(args.db)}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    camps = conn.execute("SELECT id, name, created_at, start_date, allowed_emails FROM campaigns").fetchall()
    if args.campaign.lower() == "latest":   # the newest campaign
        camps = sorted(camps, key=lambda c: c["created_at"] or "", reverse=True)[:1]
        args.campaign = camps[0]["id"] if camps else ""
    scan_all = args.campaign.lower() == "all"
    if scan_all:
        camp = {"id": "all", "name": f"ALL campaigns (last {args.days} days)", "allowed_emails": ",".join(c["allowed_emails"] or "" for c in camps)}
    else:
        camp = next((c for c in camps if c["id"] == args.campaign or c["name"] == args.campaign), None) \
            or next((c for c in camps if args.campaign.lower() in (c["name"] or "").lower()), None)
    if not camp:
        print("Campaign not found. Campaigns:\n  " + "\n  ".join(sorted(c["name"] or c["id"] for c in camps)))
        sys.exit(1)

    names = {c["id"]: c["name"] or c["id"] for c in camps}
    q = "SELECT email, name, status, sender_account_id, last_sent_time, campaign_id FROM leads"
    leads = conn.execute(q) if scan_all else conn.execute(q + " WHERE campaign_id=?", (camp["id"],))
    leads = [l for l in leads.fetchall() if not scan_all or l["last_sent_time"]]
    by_email = {}
    for l in leads:   # one address can be in several campaigns: prefer the record that shows a reply
        e = (l["email"] or "").lower().strip()
        if e and (e not in by_email or l["status"] in REPLIED):
            by_email[e] = l
    accounts = json.loads(conn.execute("SELECT value FROM settings WHERE key='sender_accounts'").fetchone()[0] or "[]")
    acc_by_id = {a.get("id"): a for a in accounts}
    acc_by_email = {(a.get("email") or a.get("smtp_user") or "").lower(): a for a in accounts}

    used = {acc_by_id[l["sender_account_id"]]["id"] for l in leads if l["sender_account_id"] in acc_by_id}
    for e in (camp["allowed_emails"] or "").split(","):
        if e.strip().lower() in acc_by_email:
            used.add(acc_by_email[e.strip().lower()]["id"])

    # Relay mailboxes hand replies to their Reply-To inbox: scan that instead.
    targets, notes = {}, []
    for aid in used:
        a = acc_by_id[aid]
        name = a.get("email") or a.get("smtp_user")
        if a.get("reply_to"):
            t = acc_by_email.get(a["reply_to"].lower())
            if t:
                targets[t.get("id")] = t
                notes.append(f"{name}: relay, replies go to {a['reply_to']} (scanned)")
            else:
                notes.append(f"{name}: relay, replies go to {a['reply_to']} which isn't a mailbox in the agent (NOT scanned)")
        elif is_microsoft(a):
            notes.append(f"{name}: Microsoft 365, IMAP blocked and no Reply-To set (NOT scanned; replies to it are invisible to the agent)")
        else:
            targets[aid] = a

    if args.mailbox:
        want = args.mailbox.lower().strip()
        targets = {k: v for k, v in targets.items() if (v.get("email") or v.get("smtp_user") or "").lower() == want}
        notes = [n for n in notes if n.lower().startswith(want)]
        if not targets:
            sys.exit(f"{args.mailbox} isn't a readable mailbox of this campaign.")

    started = "" if scan_all else (camp["start_date"] or camp["created_at"] or "")
    try:
        since = datetime.datetime.fromisoformat(started[:19]) - datetime.timedelta(days=1)
    except ValueError:
        since = datetime.datetime.utcnow() - datetime.timedelta(days=args.days if scan_all else 60)

    sent = sum(1 for l in leads if l["last_sent_time"])
    print(f"Campaign: {camp['name']}  ({camp['id']})")
    print(f"Leads: {len(leads)} | contacted: {sent} | already marked replied: {sum(1 for l in leads if l['status'] in REPLIED)} | junk: {sum(1 for l in leads if l['status'] == 'Junk')}")
    print(f"Scanning {len(targets)} mailbox(es) for mail since {since:%d %b %Y}...\n")

    rows = []
    for a in sorted(targets.values(), key=lambda x: (x.get("email") or "")):
        name = a.get("email") or a.get("smtp_user")
        try:
            try:
                hits, scanned = scan_mailbox(a, set(by_email), since)
            except (OSError, imaplib.IMAP4.abort):
                hits, scanned = scan_mailbox(a, set(by_email), since)  # one retry on a timeout
        except Exception as e:
            notes.append(f"{name}: could not read mailbox ({str(e)[:120]})")
            print(f"  {name}: ERROR {str(e)[:120]}")
            continue
        print(f"  {name}: {len(hits)} found in {', '.join(scanned)}")
        for h in hits:
            lead = by_email[h["lead"]]
            recorded = lead["status"] in REPLIED if h["kind"] == "reply" else lead["status"] in REPLIED | {"Junk"}
            rows.append(dict(h, mailbox=name, name=lead["name"] or "", status=lead["status"] or "",
                             campaign=names.get(lead["campaign_id"], ""), result="RECORDED" if recorded else "MISSED"))

    replies = [r for r in rows if r["kind"] == "reply"]
    missed = [r for r in replies if r["result"] == "MISSED"]
    print(f"\n=== REPLIES: {len(replies)} messages from {len({r['lead'] for r in replies})} leads | MISSED by the agent: {len({r['lead'] for r in missed})} leads ===")
    for r in sorted(replies, key=lambda r: (r["result"] != "MISSED", r["lead"])):
        print(f"  [{r['result']:8}] {r['lead']} ({r['name']}) [{r['campaign']}] -> {r['mailbox']} [{r['folder']}] {r['date'][:25]} | status: {r['status']} | {r['subject'][:70]}")
    bounces = [r for r in rows if r["kind"] == "bounce"]
    print(f"\n=== BOUNCES: {len({r['lead'] for r in bounces})} leads | not marked Junk: {len({r['lead'] for r in bounces if r['result'] == 'MISSED'})} ===")
    for r in bounces:
        if r["result"] == "MISSED":
            print(f"  [MISSED  ] {r['lead']} -> {r['mailbox']} [{r['folder']}] {r['subject'][:70]}")
    if notes:
        print("\n=== NOTES ===")
        for n in notes:
            print("  " + n)

    if args.csv:
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["result", "kind", "lead", "name", "status", "campaign", "mailbox", "folder", "date", "subject"])
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in w.fieldnames})
        print(f"\nCSV written: {args.csv}")


if __name__ == "__main__":
    main()
