"""Give campaigns free, healthy mailboxes of one provider (default Zoho).

    python3 assign_free_mailboxes.py med553 boomerang                 # dry run: shows the plan
    python3 assign_free_mailboxes.py med553 boomerang --apply         # stops the agent, saves, starts it

For each named campaign (name match, case-insensitive), its new sender list is:
  - the mailboxes it already has that can still send (active, login saved, healthy, not on a
    blocklisted domain) and that no OTHER running campaign uses, plus
  - free mailboxes of the chosen provider, split evenly between the campaigns.
"Free" = active, login saved, not receive-only, healthy (or not tested yet), domain not
blocklisted, and not in any other running campaign's sender list.

Writing needs the agent stopped (it keeps campaigns in memory and would overwrite the change),
so --apply runs `systemctl stop go4-email-agent`, saves, then `systemctl start go4-email-agent`.
"""
import argparse
import json
import os
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DB_DIR = os.getenv("DATA_DIR") or os.path.join(HERE, "..", "db")
BAD_HEALTH = {"in_spam", "not_working"}


def ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def provider_of(a):
    host = f"{a.get('smtp_server', '')} {a.get('imap_server', '')}".lower()
    for key, name in (("zoho", "zoho"), ("gmail", "google"), ("google", "google"), ("office365", "microsoft"),
                      ("outlook", "microsoft"), ("brevo", "brevo"), ("sendgrid", "sendgrid"), ("mailgun", "mailgun"),
                      ("smtp2go", "smtp2go"), ("hostinger", "hostinger")):
        if key in host:
            return name
    return "other"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("campaigns", nargs="+", help="campaign names (or part of them)")
    ap.add_argument("--provider", default="zoho")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    c = ro(os.path.join(DB_DIR, "campaign_state.db"))
    accounts = json.loads(c.execute("SELECT value FROM settings WHERE key='sender_accounts'").fetchone()[0] or "[]")
    by_email = {(a.get("email") or a.get("smtp_user") or "").lower(): a for a in accounts}

    health = {}
    try:
        w = ro(os.path.join(DB_DIR, "warmup_network.db"))
        for r in w.execute("""SELECT h.account_id, h.status FROM wn_health_checks h JOIN (SELECT account_id, MAX(started_at) s
                              FROM wn_health_checks GROUP BY account_id) l ON l.account_id=h.account_id AND l.s=h.started_at"""):
            health[r["account_id"]] = r["status"]
    except Exception:
        pass
    bad_domains = set()
    try:
        s = ro(os.path.join(DB_DIR, "spam_monitor.db"))
        for r in s.execute("""SELECT d.domain, d.status FROM sm_domain_checks d JOIN (SELECT domain, MAX(checked_at) m
                              FROM sm_domain_checks GROUP BY domain) l ON l.domain=d.domain AND l.m=d.checked_at"""):
            if r["status"] == "spammed":
                bad_domains.add(r["domain"])
    except Exception:
        pass

    camps = []
    for r in c.execute("SELECT id, name, campaign_status, allowed_emails FROM campaigns"):
        st = json.loads(r["campaign_status"] or "{}")
        camps.append({"id": r["id"], "name": r["name"] or "", "running": bool(st.get("is_running")),
                      "allowed": [e.strip().lower() for e in (r["allowed_emails"] or "").split(",") if e.strip()]})

    targets = []
    for want in args.campaigns:
        hit = [x for x in camps if want.lower() in x["name"].lower()]
        if len(hit) != 1:
            sys.exit(f"'{want}' matches {len(hit)} campaigns: {[x['name'] for x in hit]}. Use a more exact name.")
        targets.append(hit[0])
    target_ids = {t["id"] for t in targets}

    claimed = {}   # email -> running campaigns (other than the targets) that use it
    for x in camps:
        if x["running"] and x["id"] not in target_ids:
            for e in x["allowed"]:
                claimed.setdefault(e, []).append(x["name"])

    def usable(email):
        a = by_email.get(email)
        if not a:
            return False, "not in the mailbox list"
        if a.get("is_active", True) is False:
            return False, "switched off"
        if a.get("receive_only"):
            return False, "receive-only"
        if not (a.get("smtp_user") and a.get("smtp_password")):
            return False, "no login saved"
        if health.get(a.get("id") or a.get("smtp_user")) in BAD_HEALTH:
            return False, f"health: {health.get(a.get('id'))}"
        if email.rsplit("@", 1)[-1] in bad_domains:
            return False, "domain on a blocklist"
        if email in claimed:
            return False, "used by running campaign(s): " + ", ".join(claimed[email])
        return True, ""

    free = []
    for email, a in sorted(by_email.items()):
        if provider_of(a) != args.provider:
            continue
        ok, why = usable(email)
        if ok:
            free.append(email)

    print(f"Free, healthy {args.provider} mailboxes: {len(free)}")
    for e in free:
        print("   ", e, f"(health: {health.get(by_email[e].get('id'), 'not tested')})")

    plans = {}
    for t in targets:
        keep, drop = [], []
        for e in t["allowed"]:
            ok, why = usable(e)
            (keep if ok else drop).append((e, why))
        plans[t["id"]] = {"keep": [e for e, _ in keep], "drop": drop, "add": []}
    # split the free mailboxes round-robin; a mailbox a target already keeps stays with it
    kept = {e for p in plans.values() for e in p["keep"]}
    pool = [e for e in free if e not in kept]
    for i, e in enumerate(pool):
        plans[targets[i % len(targets)]["id"]]["add"].append(e)

    for t in targets:
        p = plans[t["id"]]
        final = p["keep"] + p["add"]
        print(f"\n===== {t['name']}  (running: {t['running']})")
        print(f"  keep ({len(p['keep'])}):", ", ".join(p["keep"]) or "-")
        print(f"  add  ({len(p['add'])}):", ", ".join(p["add"]) or "-")
        print(f"  remove ({len(p['drop'])}):")
        for e, why in p["drop"]:
            print(f"     {e}  <- {why}")
        cap = sum(int(by_email[e].get("daily_cap") or 50) for e in final)
        print(f"  => {len(final)} mailboxes, about {cap} emails/day")
        if not final:
            print("  !! no usable mailbox for this campaign: its follow-ups will keep waiting")

    if not args.apply:
        print("\nDry run, nothing changed. Run again with --apply to save this.")
        return
    if any(not (plans[t["id"]]["keep"] + plans[t["id"]]["add"]) for t in targets):
        sys.exit("Not applying: a campaign would end up with no mailbox.")

    print("\nStopping the Email Agent...")
    subprocess.run(["systemctl", "stop", "go4-email-agent"], check=True)
    try:
        sys.path.insert(0, HERE)
        from lead_manager import LeadManager
        lm = LeadManager()
        for t in targets:
            p = plans[t["id"]]
            lm.set_campaign_allowed_emails(t["id"], ",".join(p["keep"] + p["add"]))
            print(f"Saved {t['name']}: {len(p['keep']) + len(p['add'])} mailboxes")
    finally:
        print("Starting the Email Agent...")
        subprocess.run(["systemctl", "start", "go4-email-agent"], check=False)
    print("Done.")


if __name__ == "__main__":
    main()
