"""Apply a scan_campaign_replies.py CSV to the campaign's leads.

    python3 apply_scan_results.py "<campaign name or id>" <scan.csv>            # dry run: shows what would change
    python3 apply_scan_results.py "<campaign name or id>" <scan.csv> --apply    # writes it
    python3 apply_scan_results.py all <scan.csv> [--apply]    # a CSV from "scan_campaign_replies.py all":
                                                             # every campaign the lead is in

Only rows marked MISSED are used:
  - bounce                      -> Junk  ("Email Bounced"), so no more follow-ups go to a dead address
  - automatic / out-of-office   -> OOO
  - any other reply             -> Replied (open it in the inbox and answer by hand)

Run it while the Email Agent is STOPPED: the running agent keeps the leads in
memory and would write its old copy back over these changes. The script
refuses to run when something answers on the agent's port.
"""
import argparse
import csv
import re
import socket
import sys

AUTO_REPLY_RE = re.compile(r"^\s*(\(?auto[- ]?response\)?|automatic reply|auto[- ]?reply|autoreply|out of (the )?office|ooo\b|abwesenheit|absence|"
                           r"r[ée]ponse automatique|respuesta autom[áa]tica|i am (currently )?out|on (annual )?leave)", re.I)


DONE = {"Replied", "Interested", "Not_Interested", "OOO", "Wrong_Contact", "Sample_Approval", "Handed_to_Sales", "Junk"}


def agent_running(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("campaign")
    ap.add_argument("csv")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--port", type=int, default=8080, help="the Email Agent's port (must be stopped)")
    args = ap.parse_args()

    if args.apply and agent_running(args.port):
        sys.exit(f"The Email Agent is still running on port {args.port}. Stop it first, then run this again.")

    from lead_manager import LeadManager
    lm = LeadManager()
    camps = lm.get_campaigns()
    if args.campaign.lower() == "latest":
        camps = sorted(camps, key=lambda c: c.get("created_at") or "", reverse=True)[:1]
        args.campaign = camps[0]["id"] if camps else ""
    if args.campaign.lower() == "all":
        targets = camps
    else:
        targets = [c for c in camps if c["id"] == args.campaign or c["name"] == args.campaign][:1]
    if not targets:
        sys.exit("Campaign not found.")
    # lead email -> [(lead, campaign)]; with "all" one address can be in several campaigns
    leads = {}
    for c in targets:
        for l in lm.get_leads(campaign_id=c["id"]):
            leads.setdefault((l.get("email") or "").lower().strip(), []).append((l, c))

    plan = {}   # lead email -> (status, action, details); a reply outranks a bounce
    rank = {"Replied": 3, "OOO": 2, "Junk": 1}
    for row in csv.DictReader(open(args.csv, newline="")):
        if row["result"] != "MISSED":
            continue
        email = row["lead"].lower().strip()
        if email not in leads:
            continue
        where = f"{row['mailbox']} [{row['folder']}] {row['date']}"
        if row["kind"] == "bounce":
            step = ("Junk", "Email Bounced", f"Bounce found by reply scan: {row['subject']} ({where})")
        elif AUTO_REPLY_RE.search(row["subject"] or ""):
            step = ("OOO", "Auto-Reply Received", f"Automatic reply found by reply scan: {row['subject']} ({where})")
        else:
            step = ("Replied", "Reply Received", f"Reply found by reply scan, not processed by the agent: {row['subject']} ({where})")
        if email not in plan or rank[step[0]] > rank[plan[email][0]]:
            plan[email] = step

    label = "ALL campaigns" if len(targets) > 1 else targets[0]["name"]
    changes = []
    for email, (status, action, details) in sorted(plan.items(), key=lambda x: x[1][0]):
        for lead, c in leads[email]:
            # never downgrade: a lead already marked replied / junk (or higher) keeps its status
            if lead.get("status") in DONE and rank.get(lead.get("status"), 9) >= rank[status]:
                continue
            changes.append((lead, c, status, action, details))
    print(f"{label} -- {len(plan)} lead address(es), {len(changes)} lead record(s) to update{'' if args.apply else ' (dry run)'}")
    for lead, c, status, action, details in changes:
        print(f"  {lead.get('status')!s:>16} -> {status:<8} {lead.get('email')}  [{c['name']}]")
        if args.apply:
            lm.update_lead_status(lead["id"], status, action, details, campaign_id=c["id"])
    if not args.apply:
        print("\nNothing changed. Stop the Email Agent and add --apply to write these.")
    else:
        print("\nDone. Start the Email Agent again.")


if __name__ == "__main__":
    main()
