"""One-off (2026-11-19): Nurture is new, so replies that came in before it ("tell me more",
"please share more details", "we are still in development") sit under Replied / Sample.
This re-reads each such lead's last reply with the current classifier and moves the ones
it calls Nurture. No auto-reply is sent (they replied days ago).

Run with the agent STOPPED (it caches leads in memory), from the backend folder:
    python reclassify_nurture.py            # dry run
    python reclassify_nurture.py --apply
"""
import sys

import main
from agent_logic import classify_reply_intent

APPLY = "--apply" in sys.argv
lm = main.lead_manager
key = lm.get_settings().get("gemini_api_key", "")
moved = []
for c in lm.get_campaigns():
    for l in lm.get_leads(campaign_id=c["id"]):
        if l.get("status") not in ("Replied", "Sample_Approval", "Sample Approval"):
            continue
        replies = [r for r in (l.get("replies") or []) if isinstance(r, dict) and r.get("body")]
        if not replies:
            continue
        res = classify_reply_intent(l, replies[-1]["body"], key)
        if res["status"] != "Nurture":
            continue
        moved.append((c.get("name"), l.get("email"), l.get("status")))
        if APPLY:
            lm.update_lead_status(l["id"], "Nurture", "Reclassified: Nurture",
                                  f"Was {l.get('status')}; the reply asks to know more / later. Why: {res.get('reason', '')}",
                                  campaign_id=c["id"])
for m in moved:
    print("Nurture:", *m)
print(f"{len(moved)} lead(s) {'moved' if APPLY else 'would move'} to Nurture")
