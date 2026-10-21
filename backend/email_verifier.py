"""Standalone email verification/bounce-testing module.

Deliberately isolated from lead_manager.py and the real-campaign sending
pipeline in main.py: its own SQLite database file, its own tables, its own
per-mailbox daily counters. It reuses two things from main.py because they
are generic, side-effect-free utilities rather than campaign-specific logic:
send_email_via_smtp() (a plain SMTP send) and check_imap_replies() (a plain
IMAP inbox scan that takes a set of addresses to look for and returns
matches) -- neither one touches campaigns, leads, or their daily-limit
counters, so nothing here can affect a real campaign that's currently running.
"""

import os
import sqlite3
import threading
import uuid
import datetime
import io
import csv
import json

base_dir = os.path.dirname(os.path.abspath(__file__))
db_dir = os.getenv("DATA_DIR") or os.path.join(base_dir, "..", "db")   # DATA_DIR: General Solution instance
os.makedirs(db_dir, exist_ok=True)
DB_PATH = os.path.join(db_dir, "email_verifier.db")

_lock = threading.RLock()

VERIFY_SUBJECT = "Quick mailbox check"
VERIFY_BODY = (
    "This is an automated mailbox verification message sent as part of routine list "
    "hygiene. No action is needed -- please disregard."
)

# In-process cache so a batch full of the same common domains (gmail.com etc.)
# doesn't re-run the same DNS lookup for every single row.
_mx_cache = {}
_mx_cache_lock = threading.Lock()


def has_mail_server(domain):
    """True if the domain has an MX record, or (per RFC 5321 fallback) an A
    record to deliver mail to directly. False only when neither exists --
    i.e. the domain could never receive mail, so there's no point wasting a
    real send attempt (or a mailbox's daily quota) on it."""
    import dns.resolver

    domain = (domain or "").strip().lower()
    if not domain:
        return False

    with _mx_cache_lock:
        if domain in _mx_cache:
            return _mx_cache[domain]

    result = True  # default to "proceed with the real send" on anything inconclusive
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=5)
        result = len(answers) > 0
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        try:
            dns.resolver.resolve(domain, "A", lifetime=5)
            result = True
        except dns.resolver.NXDOMAIN:
            result = False
        except Exception:
            # Transient resolver hiccup on the fallback check -- don't punish
            # the address for that, let the real send attempt decide instead.
            result = True
    except Exception:
        result = True

    with _mx_cache_lock:
        _mx_cache[domain] = result
    return result


def _get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = _get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                name TEXT,
                created_at TEXT,
                sender_account_ids TEXT,
                daily_limit_per_sender INTEGER DEFAULT 200,
                send_delay_seconds INTEGER DEFAULT 5,
                is_running INTEGER DEFAULT 0
            )
        """)
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(batches)").fetchall()}
        if "send_delay_seconds" not in existing_cols:
            conn.execute("ALTER TABLE batches ADD COLUMN send_delay_seconds INTEGER DEFAULT 5")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS emails (
                id TEXT PRIMARY KEY,
                batch_id TEXT,
                email TEXT,
                status TEXT DEFAULT 'Pending',
                reason TEXT,
                sent_via_account TEXT,
                message_id TEXT,
                sent_at TEXT,
                created_at TEXT,
                extra_data TEXT
            )
        """)
        existing_email_cols = {r["name"] for r in conn.execute("PRAGMA table_info(emails)").fetchall()}
        if "extra_data" not in existing_email_cols:
            conn.execute("ALTER TABLE emails ADD COLUMN extra_data TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_batch ON emails(batch_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_status ON emails(status)")
        conn.commit()
        conn.close()


def create_batch(name, sender_account_ids, daily_limit_per_sender, send_delay_seconds=5):
    with _lock:
        batch_id = str(uuid.uuid4())
        conn = _get_conn()
        conn.execute(
            "INSERT INTO batches (id, name, created_at, sender_account_ids, daily_limit_per_sender, send_delay_seconds, is_running) VALUES (?, ?, ?, ?, ?, ?, 0)",
            (batch_id, name, datetime.datetime.now().isoformat(), ",".join(sender_account_ids), int(daily_limit_per_sender), int(send_delay_seconds))
        )
        conn.commit()
        conn.close()
        return batch_id


def add_emails(batch_id, rows):
    """rows: each item is either a plain email string, or a dict
    {"email": str, "extra": {other original columns from the upload}}.
    The extra columns are preserved so the cleaned-list export can include
    everything the original file had, not just the email address."""
    with _lock:
        conn = _get_conn()
        now = datetime.datetime.now().isoformat()
        added = 0
        seen = set()
        for r in rows:
            if isinstance(r, dict):
                e = (r.get("email") or "").strip().lower()
                extra = r.get("extra") or {}
            else:
                e = (r or "").strip().lower()
                extra = {}
            if not e or e in seen:
                continue
            seen.add(e)
            conn.execute(
                "INSERT INTO emails (id, batch_id, email, status, extra_data, created_at) VALUES (?, ?, ?, 'Pending', ?, ?)",
                (str(uuid.uuid4()), batch_id, e, json.dumps(extra), now)
            )
            added += 1
        conn.commit()
        conn.close()
        return added


def get_batches():
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM batches ORDER BY created_at DESC").fetchall()]
        conn.close()
    for b in rows:
        b["sender_account_ids"] = [x for x in b["sender_account_ids"].split(",") if x]
        b["is_running"] = bool(b["is_running"])
        counts = get_status_counts(b["id"])
        b["counts"] = counts
    return rows


def get_batch(batch_id):
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        conn.close()
    if not row:
        return None
    b = dict(row)
    b["sender_account_ids"] = [x for x in b["sender_account_ids"].split(",") if x]
    b["is_running"] = bool(b["is_running"])
    return b


def set_batch_config(batch_id, sender_account_ids, daily_limit_per_sender, send_delay_seconds=5):
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE batches SET sender_account_ids = ?, daily_limit_per_sender = ?, send_delay_seconds = ? WHERE id = ?",
            (",".join(sender_account_ids), int(daily_limit_per_sender), int(send_delay_seconds), batch_id)
        )
        conn.commit()
        conn.close()


def set_batch_running(batch_id, running):
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE batches SET is_running = ? WHERE id = ?", (1 if running else 0, batch_id))
        conn.commit()
        conn.close()


def delete_batch(batch_id):
    with _lock:
        conn = _get_conn()
        conn.execute("DELETE FROM emails WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
        conn.commit()
        conn.close()


def get_emails(batch_id):
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM emails WHERE batch_id = ? ORDER BY created_at", (batch_id,)).fetchall()]
        conn.close()
    return rows


def get_pending_emails(batch_id, limit=50):
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM emails WHERE batch_id = ? AND status = 'Pending' LIMIT ?", (batch_id, limit)
        ).fetchall()]
        conn.close()
    return rows


def get_status_counts(batch_id):
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT status, COUNT(*) as c FROM emails WHERE batch_id = ? GROUP BY status", (batch_id,)).fetchall()
        total = conn.execute("SELECT COUNT(*) as c FROM emails WHERE batch_id = ?", (batch_id,)).fetchone()["c"]
        conn.close()
    counts = {"Pending": 0, "Sending": 0, "Valid": 0, "Junk": 0, "total": total}
    for r in rows:
        counts[r["status"]] = r["c"]
    return counts


def update_email_status(email_id, status, reason=None, sent_via_account=None, message_id=None, mark_sent=False):
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE emails SET status = ?, reason = COALESCE(?, reason), sent_via_account = COALESCE(?, sent_via_account), "
            "message_id = COALESCE(?, message_id), sent_at = ? WHERE id = ?",
            (status, reason, sent_via_account, message_id,
             datetime.datetime.now().isoformat() if mark_sent else None, email_id)
        )
        conn.commit()
        conn.close()


def get_sent_count_today(account_email):
    """Independent per-mailbox daily counter for verification sends only --
    never shares state with the real campaigns' 50/day cap."""
    today = datetime.date.today().isoformat()
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            "SELECT COUNT(*) as c FROM emails WHERE sent_via_account = ? AND sent_at LIKE ?",
            (account_email, f"{today}%")
        ).fetchone()
        conn.close()
    return row["c"] if row else 0


def get_valid_emails_awaiting_bounce():
    """All emails across every batch currently marked Valid (i.e. sent, no
    immediate rejection) -- these are the ones a bounce notification could
    still flip to Junk asynchronously."""
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM emails WHERE status = 'Valid'").fetchall()]
        conn.close()
    return rows


def mark_bounced_by_email(email_addr, reason):
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE emails SET status = 'Junk', reason = ? WHERE email = ? AND status = 'Valid'",
            (reason, email_addr)
        )
        conn.commit()
        conn.close()


def _rows_to_csv(rows, include_reason=False):
    parsed_extras = []
    extra_keys = []
    seen_keys = set()
    for r in rows:
        try:
            extra = json.loads(r.get("extra_data") or "{}")
        except (TypeError, ValueError):
            extra = {}
        parsed_extras.append(extra)
        for k in extra.keys():
            if k not in seen_keys:
                seen_keys.add(k)
                extra_keys.append(k)

    output = io.StringIO()
    writer = csv.writer(output)
    header = ["email"] + extra_keys + (["reason"] if include_reason else [])
    writer.writerow(header)
    for r, extra in zip(rows, parsed_extras):
        row = [r["email"]] + [extra.get(k, "") for k in extra_keys]
        if include_reason:
            row.append(r.get("reason") or "")
        writer.writerow(row)
    return output.getvalue()


def export_cleaned_csv(batch_id):
    """Only fully-confirmed Valid addresses (not Pending, not Junk), with every
    other column the original upload had for that row."""
    rows = get_emails(batch_id)
    valid_rows = [r for r in rows if r["status"] == "Valid"]
    return _rows_to_csv(valid_rows)


def export_junk_csv(batch_id):
    """Every address marked Junk, with the rejection/bounce reason and every
    other original column -- so the rejected list is still actionable (manual
    review, feeding back to whoever supplied the list, etc.), not just a
    write-off."""
    rows = get_emails(batch_id)
    junk_rows = [r for r in rows if r["status"] == "Junk"]
    return _rows_to_csv(junk_rows, include_reason=True)
