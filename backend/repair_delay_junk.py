"""One-off repair (2026-11-19): leads marked Junk by a "Delivery Status Notification
(Delay)" -- the receiving server was still trying, it was not a bounce -- or by a
rejection of OUR sending mailbox (Gmail "Message blocked", 5.7.x, DMARC ...). Each goes back
to the status its last sent email gave it (a block on our mailbox: "Blocked"; never
emailed: Pending, so it is written again), with a
history line that clears the block. Copies of the same address that were blocked in
other campaigns only because of it ("This address is Junk in campaign ...") come back
too. A lead that also got a real failure notice stays Junk.

Run with the agent STOPPED (it caches leads in memory):
    python repair_delay_junk.py <campaign_state.db>          # dry run, changes nothing
    python repair_delay_junk.py <campaign_state.db> --apply
"""
import datetime
import json
import re
import sqlite3
import sys

DELAY_RE = re.compile(r"\bdelay(ed)?\b|will (be )?retr|still trying|warning: could not send", re.I)
# same rules as main.py's _is_sender_block: the receiving server refused OUR mailbox, not the address
DEAD_RE = re.compile(
    r"user unknown|unknown user|no such user|does not exist|doesn'?t exist|address not found|"
    r"mailbox (?:not found|unavailable|does not exist)|invalid (?:recipient|address|mailbox)|"
    r"recipient (?:address )?rejected: (?:user|unknown|undeliverable)|account (?:has been )?disabled|"
    r"5\.1\.[0-9]|5\.2\.1|5\.4\.1|recipient address rejected: access denied|mailbox is disabled|no mailbox here", re.I)
BLOCK_RE = re.compile(
    r"message (?:blocked|rejected)|blocked (?:because|due|by|for)|\bspam\b|reputation|unauthenticated|"
    r"not authenticated|authentication (?:failed|required)|dmarc|\bspf\b|\bdkim\b|polic(?:y|ies)|"
    r"black ?list|block ?list|spamhaus|\bdenied\b|5\.7\.[0-9]+|"
    r"support\.google\.com/mail/(?:\?p=|answer/)(?:69585|81126|188131|UnsolicitedMessageError|UnsolicitedRateLimitError)", re.I)


def not_a_bounce(entry):
    """A delay notice, or a rejection of our sending mailbox: the address itself is fine."""
    d = str(entry.get("details", ""))
    return bool(DELAY_RE.search(subject_of(entry))) or (bool(BLOCK_RE.search(d)) and not DEAD_RE.search(d))
AFTER_SENT = {"Email Sent (Initial)": ("Sent", 1), "Email Sent (Follow-up 1)": ("Follow_Up_1_Sent", 2),
              "Email Sent (Follow-up 2)": ("Follow_Up_2_Sent", 3), "Email Sent (Follow-up 3 / Close)": ("Follow_Up_3_Sent", 4)}


def subject_of(entry):
    return str(entry.get("details", "")).split("\n")[0]


def back_to(hist):
    sent = [h.get("action") for h in hist if str(h.get("action", "")).startswith("Email Sent")]
    return AFTER_SENT.get(sent[-1], ("Sent", 1))[0] if sent else "Pending"   # never emailed: written again


def main(path, apply):
    c = sqlite3.connect(path)
    camps = dict(c.execute("SELECT id, name FROM campaigns"))
    now = datetime.datetime.now().isoformat()
    fixed, emails = [], set()
    rows = c.execute("SELECT id, campaign_id, email, history FROM leads WHERE status = 'Junk'").fetchall()
    for lid, cid, email, h in rows:
        hist = json.loads(h or "[]")
        bounces = [x for x in hist if x.get("action") == "Email Bounced"]
        if not bounces or not all(not_a_bounce(b) for b in bounces):
            continue   # no bounce notice, or a real failure among them: it stays Junk
        why = ("a Delay notice (the server was still trying), not a bounce" if DELAY_RE.search(subject_of(bounces[-1]))
               else "the receiving server blocking our sending mailbox, not a bad address")
        # a delay notice: back to where it was; our mailbox blocked: "Blocked" (no more emails in this
        # campaign -- they would bounce again -- but not Junk, so other campaigns can reach them)
        fixed.append((lid, cid, email, back_to(hist) if why.startswith("a Delay") else "Blocked", hist, why))
        emails.add((email or "").lower().strip())
    for lid, cid, email, h in rows:
        if (email or "").lower().strip() not in emails or any(f[0] == lid for f in fixed):
            continue
        hist = json.loads(h or "[]")
        last = next((x for x in reversed(hist) if x.get("action") == "Not emailed: bounced / junk before"), None)
        if last and "is Junk in campaign" in str(last.get("details", "")):
            fixed.append((lid, cid, email, back_to(hist), hist, "blocked only because of that address's notice in another campaign"))
    print(f"{len(fixed)} lead(s) to restore")
    by = {}
    for f in fixed:
        by[camps.get(f[1], f[1])] = by.get(camps.get(f[1], f[1]), 0) + 1
    print(sorted(by.items(), key=lambda x: -x[1]))
    for f in fixed[:5]:
        print(" ", f[2], "->", f[3], "|", f[5])
    if not apply:
        print("dry run: nothing changed (add --apply)")
        return
    for lid, cid, email, status, hist, why in fixed:
        hist.append({"timestamp": now, "action": "Marked not bounced", "details": f"Was marked Junk by {why}. Back to {status}."})
        c.execute("UPDATE leads SET status = ?, history = ? WHERE id = ? AND campaign_id = ?", (status, json.dumps(hist), lid, cid))
    c.commit()
    print("applied")


if __name__ == "__main__":
    main(sys.argv[1], "--apply" in sys.argv)
