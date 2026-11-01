"""Read-only: why is a lead marked Interested / Sample request? Shows each one's own words (in
English), who set the status and when, and what the classifier says about it today.

    python3 explain_replies.py 2410A                 # leads marked Interested / Sample_Approval
    python3 explain_replies.py 2410A --all           # every lead with a reply
    python3 explain_replies.py 2410A --ai            # also ask Gemini (uses the key in Settings)

Changes nothing. To correct statuses use Replies & Alerts -> Re-check reply intents.
"""
import argparse
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DB = os.path.join(os.getenv("DATA_DIR") or os.path.join(HERE, "..", "db"), "campaign_state.db")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("campaign", help="campaign name or part of it")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--ai", action="store_true")
    args = ap.parse_args()
    import agent_logic as al

    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    camps = [r for r in c.execute("SELECT id, name FROM campaigns") if args.campaign.lower() in (r[1] or "").lower()]
    if not camps:
        sys.exit(f"No campaign matches '{args.campaign}'.")
    key = ""
    if args.ai:
        row = c.execute("SELECT value FROM settings WHERE key='gemini_api_key'").fetchone()
        key = json.loads(row[0]) if row and row[0] else ""
    for cid, cname in camps:
        sql = "SELECT name, email, status, replies, history, email_drafts FROM leads WHERE campaign_id=? AND replies NOT IN ('', '[]')"
        if not args.all:
            sql += " AND status IN ('Interested', 'Sample_Approval')"
        rows = c.execute(sql, (cid,)).fetchall()
        print(f"\n######## {cname}: {len(rows)} lead(s)")
        for name, email, status, replies, history, drafts in rows:
            reps = json.loads(replies or "[]")
            last = reps[-1] if reps else {}
            lead = {"email_drafts": json.loads(drafts or "{}")}
            hist = json.loads(history or "[]")
            setter = next((h for h in reversed(hist) if not str(h.get("action", "")).startswith("Draft Edited")), {})
            own = al._own_words(al.clean_reply_text(last.get("body") or "", lead))
            verdict = al.classify_reply_intent(lead, last.get("body") or "", key)
            tr = verdict.get("translation") or {}
            print(f"\n== {name} <{email}>   status: {status}")
            print(f"   set by: {setter.get('action')} ({str(setter.get('timestamp', ''))[:16]}) {str(setter.get('details', ''))[:150]!r}")
            print(f"   their words{' (translated from ' + tr['lang_name'] + ')' if tr.get('text_en') else ''}:")
            print("     " + (tr.get("text_en") or own or "(empty)")[:600].replace("\n", "\n     "))
            print(f"   classifier today: {verdict['status']} ({verdict['source']}) - {verdict['reason']}")


if __name__ == "__main__":
    main()
