"""Bulk-update mailbox app passwords after a rotation.

Usage (stop the agent first -- a running process keeps its own in-memory copy of
settings and overwrites direct DB edits on its next save):

    python import_sender_passwords.py <path/to/campaign_state.db> <new_passwords.csv>

CSV needs a header row with an "email" column and a "password" (or "app_password")
column. Spaces in Google's "abcd efgh ijkl mnop" format are stripped. Matching is
case-insensitive on the account's smtp_user. Passwords are never printed.
"""
import csv
import json
import sqlite3
import sys


def main(db_path, csv_path):
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit("CSV has no data rows")
    cols = {c.strip().lower(): c for c in rows[0].keys()}
    email_col = cols.get("email")
    pw_col = cols.get("password") or cols.get("app_password") or cols.get("app password")
    if not email_col or not pw_col:
        sys.exit(f"CSV needs 'email' and 'password' columns; found: {list(rows[0].keys())}")

    new_pw = {}
    for r in rows:
        email = (r.get(email_col) or "").strip().lower()
        pw = (r.get(pw_col) or "").replace(" ", "").strip()
        if email and pw:
            new_pw[email] = pw

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key='sender_accounts'")
    row = cur.fetchone()
    if not row:
        sys.exit("No sender_accounts setting found in this database")
    accounts = json.loads(row[0])

    updated, unchanged, missing = [], [], []
    seen = set()
    for acct in accounts:
        email = (acct.get("smtp_user") or "").strip().lower()
        if email in new_pw:
            seen.add(email)
            if acct.get("smtp_password") == new_pw[email]:
                unchanged.append(email)
            else:
                acct["smtp_password"] = new_pw[email]
                updated.append(email)
        else:
            missing.append(email)
    not_in_db = sorted(set(new_pw) - seen)

    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('sender_accounts', ?)", (json.dumps(accounts),))
    conn.commit()
    conn.close()

    print(f"accounts in DB: {len(accounts)} | CSV rows: {len(new_pw)}")
    print(f"updated: {len(updated)} | already current: {len(unchanged)}")
    if missing:
        print(f"WARNING {len(missing)} DB accounts had NO new password in the CSV (still on old password):")
        for e in missing:
            print("   ", e)
    if not_in_db:
        print(f"NOTE {len(not_in_db)} CSV emails are not in this DB: {', '.join(not_in_db)}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
