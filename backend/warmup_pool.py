"""Permanent warmup lead pool + reusable content cache + fully isolated
warmup sending engine.

Solves three things the user asked for directly:
1. A warmup run no longer needs a fresh CSV upload every time -- leads live
   here permanently (ingested once from a refined-leads export) and get
   allocated out to new warmup runs as needed.
2. Email content is generated a small, fixed number of times (a handful of
   reusable 4-stage template variants) and cached forever, so starting -- or
   scaling up -- a warmup run never costs another Gemini call.
3. Warmup sending, its daily/per-account caps, and its day-1-to-14 progress
   tracking are entirely separate from the real-campaign engine in main.py
   (campaign_worker_loop/process_one_campaign) -- own database, own
   background sender loop, own counters. A warmup run can't be starved by
   (or accidentally drain the global cap shared by) real cold-outreach
   campaigns, and vice versa. Only two generic, side-effect-free utilities
   are reused from main.py: send_email_via_smtp() and
   get_all_enabled_sender_accounts() -- neither touches lead_manager or
   campaign state.
"""

import os
import sqlite3
import threading
import uuid
import datetime
import time
import csv
import json

base_dir = os.path.dirname(os.path.abspath(__file__))
db_dir = os.getenv("DATA_DIR") or os.path.join(base_dir, "..", "db")   # DATA_DIR: General Solution instance
os.makedirs(db_dir, exist_ok=True)
DB_PATH = os.path.join(db_dir, "warmup_pool.db")

_lock = threading.RLock()

TEMPLATE_STAGES = ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")
NEXT_STAGE = {
    "initial_pitch": "follow_up_1",
    "follow_up_1": "follow_up_2",
    "follow_up_2": "follow_up_3",
    "follow_up_3": None,  # completed after this
}
STAGE_DELAY_HOURS = 48  # gap before each follow-up, independent of the real-campaign setting

# Ceiling on how many pool leads a single warmup run can claim at once, even if
# more are unallocated. Without this, one quick-start click on a large shared
# pool (e.g. a 2000-lead reserve meant to serve multiple future warmup efforts)
# would allocate the entire pool to one run, leaving nothing for anyone else.
MAX_LEADS_PER_RUN = 200

# Default progressive per-account daily cap by "day number" within a run (day 1
# is that account's first-ever send in this specific run) -- same shape as the
# real-campaign warmup schedule, but tracked entirely independently here.
DEFAULT_DAY_SCHEDULE = {
    1: 5, 2: 8, 3: 10, 4: 12, 5: 15, 6: 18, 7: 20,
    8: 25, 9: 30, 10: 35, 11: 40, 12: 45, 13: 50, 14: 50
}


def _get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = _get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pool_leads (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE,
                name TEXT,
                company TEXT,
                title TEXT,
                industry TEXT,
                company_size TEXT,
                location TEXT,
                allocated INTEGER DEFAULT 0,
                allocated_at TEXT,
                created_at TEXT,
                list_name TEXT DEFAULT 'Default Pool'
            )
        """)
        cursor = conn.execute("PRAGMA table_info(pool_leads)")
        pool_cols = [col[1] for col in cursor.fetchall()]
        if "list_name" not in pool_cols:
            conn.execute("ALTER TABLE pool_leads ADD COLUMN list_name TEXT DEFAULT 'Default Pool'")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS templates (
                id TEXT PRIMARY KEY,
                variant_id TEXT,
                stage TEXT,
                subject TEXT,
                body TEXT,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                name TEXT,
                sender_account_ids TEXT,
                daily_cap_schedule TEXT,
                send_delay_seconds INTEGER DEFAULT 5,
                is_running INTEGER DEFAULT 0,
                created_at TEXT,
                rotation_index INTEGER DEFAULT 0,
                list_name TEXT DEFAULT 'All Leads'
            )
        """)
        cursor = conn.execute("PRAGMA table_info(runs)")
        run_cols = [col[1] for col in cursor.fetchall()]
        if "rotation_index" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN rotation_index INTEGER DEFAULT 0")
        if "list_name" not in run_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN list_name TEXT DEFAULT 'All Leads'")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS run_leads (
                id TEXT PRIMARY KEY,
                run_id TEXT,
                pool_lead_id TEXT,
                email TEXT,
                name TEXT,
                company TEXT,
                stage TEXT DEFAULT 'initial_pitch',
                status TEXT DEFAULT 'Pending',
                reason TEXT,
                drafts TEXT,
                assigned_account TEXT,
                last_sent_at TEXT,
                next_eligible_at TEXT,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS run_sends (
                id TEXT PRIMARY KEY,
                run_id TEXT,
                run_lead_id TEXT,
                account_email TEXT,
                stage TEXT,
                sent_at TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_allocated ON pool_leads(allocated)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_list_name ON pool_leads(list_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_list_alloc ON pool_leads(list_name, allocated)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_templates_variant ON templates(variant_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_leads_run ON run_leads(run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_leads_status ON run_leads(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_sends_run_account ON run_sends(run_id, account_email)")
        conn.commit()
        conn.close()


# --- Permanent lead pool ----------------------------------------------------

def ingest_csv(csv_path, list_name="Default Pool"):
    """Idempotent: existing emails are skipped, so re-running this later with
    an updated refined-leads export just adds whatever's new."""
    if not list_name or not list_name.strip():
        list_name = "Default Pool"
    list_name = list_name.strip()
    added = 0
    skipped = 0
    with _lock:
        conn = _get_conn()
        with open(csv_path, newline='', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            now = datetime.datetime.now().isoformat()
            for row in reader:
                email = (row.get("Email") or row.get("email") or "").strip().lower()
                if not email:
                    continue
                existing = conn.execute("SELECT id FROM pool_leads WHERE email = ?", (email,)).fetchone()
                if existing:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO pool_leads (id, email, name, company, title, industry, company_size, location, allocated, created_at, list_name) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        str(uuid.uuid4()), email,
                        (row.get("Name") or row.get("name") or "").strip(),
                        (row.get("Company") or row.get("company") or "").strip(),
                        (row.get("Title") or row.get("title") or "").strip(),
                        (row.get("Industry") or row.get("industry") or "").strip(),
                        (row.get("Company Size") or row.get("company_size") or "").strip(),
                        (row.get("Location") or row.get("location") or "").strip(),
                        now,
                        list_name
                    )
                )
                added += 1
        conn.commit()
        conn.close()
    return {"added": added, "skipped": skipped, "list_name": list_name}


def import_leads_list(leads_list, list_name="Imported List"):
    if not list_name or not list_name.strip():
        list_name = "Imported List"
    list_name = list_name.strip()
    added = 0
    skipped = 0
    with _lock:
        conn = _get_conn()
        now = datetime.datetime.now().isoformat()
        for row in leads_list:
            email = (row.get("Email") or row.get("email") or "").strip().lower()
            if not email:
                continue
            existing = conn.execute("SELECT id FROM pool_leads WHERE email = ?", (email,)).fetchone()
            if existing:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO pool_leads (id, email, name, company, title, industry, company_size, location, allocated, created_at, list_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    str(uuid.uuid4()), email,
                    (row.get("Name") or row.get("name") or "").strip(),
                    (row.get("Company") or row.get("company") or "").strip(),
                    (row.get("Title") or row.get("title") or "").strip(),
                    (row.get("Industry") or row.get("industry") or "").strip(),
                    (row.get("Company Size") or row.get("company_size") or "").strip(),
                    (row.get("Location") or row.get("location") or "").strip(),
                    now,
                    list_name
                )
            )
            added += 1
        conn.commit()
        conn.close()
    return {"added": added, "skipped": skipped, "list_name": list_name}


def get_pool_lists():
    with _lock:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT 
                COALESCE(NULLIF(list_name, ''), 'Default Pool') as list_name,
                COUNT(*) as total,
                SUM(CASE WHEN allocated = 0 THEN 1 ELSE 0 END) as available,
                SUM(CASE WHEN allocated = 1 THEN 1 ELSE 0 END) as allocated
            FROM pool_leads
            GROUP BY list_name
            ORDER BY list_name ASC
        """).fetchall()
        conn.close()
    return [dict(r) for r in rows]


def get_pool_stats(list_name=None):
    with _lock:
        conn = _get_conn()
        if list_name and list_name != "All Leads":
            total = conn.execute("SELECT COUNT(*) as c FROM pool_leads WHERE list_name = ?", (list_name,)).fetchone()["c"]
            allocated = conn.execute("SELECT COUNT(*) as c FROM pool_leads WHERE allocated = 1 AND list_name = ?", (list_name,)).fetchone()["c"]
        else:
            total = conn.execute("SELECT COUNT(*) as c FROM pool_leads").fetchone()["c"]
            allocated = conn.execute("SELECT COUNT(*) as c FROM pool_leads WHERE allocated = 1").fetchone()["c"]
        variant_count = conn.execute("SELECT COUNT(DISTINCT variant_id) as c FROM templates").fetchone()["c"]
        conn.close()
    return {
        "total": total,
        "allocated": allocated,
        "available": total - allocated,
        "template_variants": variant_count,
        "selected_list": list_name or "All Leads"
    }


# --- Reusable content cache --------------------------------------------------

def get_template_variants():
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM templates ORDER BY created_at").fetchall()]
        conn.close()
    variants = {}
    for r in rows:
        v = variants.setdefault(r["variant_id"], {})
        v[r["stage"]] = {"subject": r["subject"], "body": r["body"]}
    return list(variants.values())


def generate_templates(api_key, count=5):
    """Calls Gemini `count` times -- a small, fixed, one-off cost -- to create
    diverse, generic, natural-sounding warmup email sequences. Never tied to a
    specific company/pitch, since warmup exists purely to build sender
    reputation, not to convert. Safe to call again later to add more variety:
    it only ever appends new variants, never regenerates or deletes existing
    ones, so nothing already cached (and already reused) gets invalidated.
    """
    from agent_logic import generate_content_no_thinking

    created_variant_ids = []
    for i in range(count):
        prompt = f"""
        Write a short 4-part email sequence (variant #{i + 1} of {count} -- must read distinctly
        different in tone, opening, and structure from a typical templated sequence) meant purely
        to warm up a new sending mailbox's reputation. This is NOT a sales pitch: never reference
        any specific product, company offering, or a call-to-action to buy anything. Each part
        should read like a genuine, brief, professional check-in a real person might send -- a light
        "just checking in", a quick question, a brief personal-sounding remark -- something a
        recipient would plausibly open and maybe reply to, with no spam-filter red flags (no
        urgency language, no links, no attachments mentioned).

        CRITICAL: every sentence must be fully finished, concrete, real prose -- never a
        placeholder, bracket, or fill-in-later marker of any kind. Do NOT write things like
        "[industry trend]", "[a relevant topic]", "[insert X]", or any bracketed text meant to be
        filled in afterward -- there is no second pass, whatever you write is sent exactly as-is.
        If you don't have a specific real topic to reference, do NOT gesture at one vaguely --
        instead keep the email about something that needs no specific topic at all (e.g. a plain
        "hope you're doing well" check-in, a short question about their week, a one-line personal
        remark), so nothing needs to be filled in later.

        Use exactly these two placeholders (and ONLY these two -- no others) wherever they
        naturally fit: {{{{name}}}} for the recipient's first name and {{{{company}}}} for their
        company name. Each part under 60 words. The 4 parts (initial_pitch, follow_up_1,
        follow_up_2, follow_up_3) should read as a believable, escalating-brevity short thread, not
        4 unrelated emails.

        Do NOT write any closing sign-off, name, or signature line at the end (no "Best,", no
        "Regards,", no "[Your Name]", nothing) -- the real sender's name and signature block are
        appended separately by the sending system after your text, so your body must simply end
        after its last sentence with no closing line of any kind.
        Output ONLY compact JSON, no markdown, in exactly this shape:
        {{
          "initial_pitch": {{"subject": "string", "body": "string"}},
          "follow_up_1": {{"subject": "string", "body": "string"}},
          "follow_up_2": {{"subject": "string", "body": "string"}},
          "follow_up_3": {{"subject": "string", "body": "string"}}
        }}
        """
        text = None
        last_err = None
        for attempt in range(3):
            try:
                text = generate_content_no_thinking("gemini-2.5-flash", prompt, api_key).strip()
                break
            except Exception as e:
                last_err = e
                if attempt < 2:
                    time.sleep(5 * (attempt + 1))
        if text is None:
            raise last_err

        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
        text = text.strip()
        data = json.loads(text)

        variant_id = str(uuid.uuid4())
        with _lock:
            conn = _get_conn()
            now = datetime.datetime.now().isoformat()
            for stage in TEMPLATE_STAGES:
                conn.execute(
                    "INSERT INTO templates (id, variant_id, stage, subject, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), variant_id, stage, data[stage]["subject"], data[stage]["body"], now)
                )
            conn.commit()
            conn.close()
        created_variant_ids.append(variant_id)
        time.sleep(3)  # pace requests to avoid tripping Gemini's rate limit on a big batch
    return created_variant_ids


def _render_stage(stage_draft, lead):
    # Same tolerant filler the campaign templates use, so a model that writes
    # {{first_name}} or {name} instead of the requested {{name}} still gets the
    # real name instead of the raw placeholder going out in a warmup email.
    from agent_logic import build_placeholder_values, _safe_placeholder_fill
    values = build_placeholder_values(lead)
    return {
        "subject": _safe_placeholder_fill(stage_draft["subject"], **values),
        "body": _safe_placeholder_fill(stage_draft["body"], **values),
    }


# --- Isolated warmup runs (fully separate from lead_manager/campaign_state) -

def create_run(name, sender_account_ids, send_delay_seconds=5, day_schedule=None, list_name="All Leads"):
    with _lock:
        run_id = str(uuid.uuid4())
        conn = _get_conn()
        conn.execute(
            "INSERT INTO runs (id, name, sender_account_ids, daily_cap_schedule, send_delay_seconds, is_running, created_at, list_name) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (run_id, name, ",".join(sender_account_ids), json.dumps(day_schedule or DEFAULT_DAY_SCHEDULE),
             int(send_delay_seconds), datetime.datetime.now().isoformat(), list_name or "All Leads")
        )
        conn.commit()
        conn.close()
        return run_id


def populate_run_leads(run_id, count, list_name=None):
    """Pulls up to `count` not-yet-allocated pool leads into this run (hard-capped
    at MAX_LEADS_PER_RUN regardless of what's requested, so one run can't claim a
    shared pool meant to serve multiple future warmup efforts), with all 4 stages'
    content already rendered from the cached templates (plain string substitution
    -- zero API calls). Raises if no templates exist yet."""
    variants = get_template_variants()
    if not variants:
        raise ValueError("No cached templates exist yet -- call generate_templates() first.")

    count = min(count, MAX_LEADS_PER_RUN)
    with _lock:
        conn = _get_conn()
        if not list_name or list_name == "All Leads":
            rows = conn.execute("SELECT * FROM pool_leads WHERE allocated = 0 LIMIT ?", (count,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM pool_leads WHERE allocated = 0 AND list_name = ? LIMIT ?", (list_name, count)).fetchall()
        now = datetime.datetime.now().isoformat()
        added = 0
        for i, row in enumerate(rows):
            lead = dict(row)
            variant = variants[i % len(variants)]
            drafts = {stage: _render_stage(draft, lead) for stage, draft in variant.items()}
            conn.execute(
                "INSERT INTO run_leads (id, run_id, pool_lead_id, email, name, company, stage, status, drafts, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'initial_pitch', 'Pending', ?, ?)",
                (str(uuid.uuid4()), run_id, lead["id"], lead["email"], lead["name"], lead["company"], json.dumps(drafts), now)
            )
            conn.execute("UPDATE pool_leads SET allocated = 1, allocated_at = ? WHERE id = ?", (now, lead["id"]))
            added += 1
        conn.commit()
        conn.close()
    return added


def set_run_running(run_id, running):
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE runs SET is_running = ? WHERE id = ?", (1 if running else 0, run_id))
        conn.commit()
        conn.close()


def get_runs():
    with _lock:
        conn = _get_conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()]
        conn.close()
    for r in rows:
        r["sender_account_ids"] = [x for x in r["sender_account_ids"].split(",") if x]
        r["daily_cap_schedule"] = json.loads(r["daily_cap_schedule"])
        r["is_running"] = bool(r["is_running"])
        r["list_name"] = r.get("list_name") or "All Leads"
        r["counts"] = get_run_status_counts(r["id"])
    return rows


def get_run(run_id):
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        conn.close()
    if not row:
        return None
    r = dict(row)
    r["sender_account_ids"] = [x for x in r["sender_account_ids"].split(",") if x]
    r["daily_cap_schedule"] = json.loads(r["daily_cap_schedule"])
    r["is_running"] = bool(r["is_running"])
    r["list_name"] = r.get("list_name") or "All Leads"
    return r


def delete_run(run_id):
    with _lock:
        conn = _get_conn()
        # Release these leads back to the pool as available -- otherwise a
        # deleted/mistaken run would permanently strand them as "allocated"
        # with nothing actually using them.
        lead_ids = [r["pool_lead_id"] for r in conn.execute(
            "SELECT pool_lead_id FROM run_leads WHERE run_id = ?", (run_id,)
        ).fetchall()]
        for lid in lead_ids:
            conn.execute("UPDATE pool_leads SET allocated = 0, allocated_at = NULL WHERE id = ?", (lid,))
        conn.execute("DELETE FROM run_sends WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM run_leads WHERE run_id = ?", (run_id,))
        conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
        conn.commit()
        conn.close()


def get_run_status_counts(run_id):
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT status, COUNT(*) as c FROM run_leads WHERE run_id = ? GROUP BY status", (run_id,)).fetchall()
        total = conn.execute("SELECT COUNT(*) as c FROM run_leads WHERE run_id = ?", (run_id,)).fetchone()["c"]
        # A lead that already got its initial_pitch (or a follow-up) sent still shows
        # as "Pending" -- it's just waiting on its *next* stage's delay -- so that
        # status alone looks identical to "never touched" and was the actual source
        # of confusion here. total_sends (from the real send-event log) makes actual
        # activity visible regardless of where each lead currently sits in its stage.
        total_sends = conn.execute("SELECT COUNT(*) as c FROM run_sends WHERE run_id = ?", (run_id,)).fetchone()["c"]
        conn.close()
    counts = {"Pending": 0, "Sent": 0, "Junk": 0, "Completed": 0, "total": total, "total_sends": total_sends}
    for r in rows:
        counts[r["status"]] = r["c"]
    return counts


def get_pending_run_leads(run_id, limit=25):
    """Leads eligible for their next stage right now: still Pending status,
    not yet completed, and (for follow-ups) past their scheduled delay."""
    now = datetime.datetime.now().isoformat()
    with _lock:
        conn = _get_conn()
        rows = conn.execute(
            "SELECT * FROM run_leads WHERE run_id = ? AND status = 'Pending' AND stage IS NOT NULL "
            "AND (next_eligible_at IS NULL OR next_eligible_at <= ?) LIMIT ?",
            (run_id, now, limit)
        ).fetchall()
        conn.close()
    return [dict(r) for r in rows]


def get_account_day_number(run_id, account_email):
    """Day 1 = the calendar date of that account's first-ever send in this
    run. Entirely independent of any real-campaign day tracking."""
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            "SELECT MIN(sent_at) as first_sent FROM run_sends WHERE run_id = ? AND account_email = ?",
            (run_id, account_email)
        ).fetchone()
        conn.close()
    if not row or not row["first_sent"]:
        return 1
    first_date = datetime.datetime.fromisoformat(row["first_sent"]).date()
    today = datetime.date.today()
    return (today - first_date).days + 1


def get_account_sent_today(run_id, account_email):
    today = datetime.date.today().isoformat()
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            "SELECT COUNT(*) as c FROM run_sends WHERE run_id = ? AND account_email = ? AND sent_at LIKE ?",
            (run_id, account_email, f"{today}%")
        ).fetchone()
        conn.close()
    return row["c"] if row else 0


def set_run_rotation_index(run_id, rotation_index):
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE runs SET rotation_index = ? WHERE id = ?", (rotation_index, run_id))
        conn.commit()
        conn.close()


def record_send(run_id, run_lead, account_email, stage):
    now = datetime.datetime.now().isoformat()
    next_stage = NEXT_STAGE.get(stage)
    with _lock:
        conn = _get_conn()
        conn.execute(
            "INSERT INTO run_sends (id, run_id, run_lead_id, account_email, stage, sent_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), run_id, run_lead["id"], account_email, stage, now)
        )
        if next_stage:
            next_eligible = (datetime.datetime.now() + datetime.timedelta(hours=STAGE_DELAY_HOURS)).isoformat()
            conn.execute(
                "UPDATE run_leads SET stage = ?, status = 'Pending', assigned_account = ?, last_sent_at = ?, next_eligible_at = ? WHERE id = ?",
                (next_stage, account_email, now, next_eligible, run_lead["id"])
            )
        else:
            conn.execute(
                "UPDATE run_leads SET stage = NULL, status = 'Completed', assigned_account = ?, last_sent_at = ? WHERE id = ?",
                (account_email, now, run_lead["id"])
            )
        conn.commit()
        conn.close()


def mark_run_lead_junk(run_lead_id, reason):
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE run_leads SET status = 'Junk', reason = ? WHERE id = ?", (reason, run_lead_id))
        conn.commit()
        conn.close()


def get_progress(run_id):
    """Day 1-14 breakdown: how many sends happened on each account's Nth day
    in this run, aggregated across all its accounts. Independent of calendar
    date -- an account started 3 days after another is still on its own day 1
    for its first send."""
    with _lock:
        conn = _get_conn()
        rows = conn.execute("SELECT account_email, sent_at FROM run_sends WHERE run_id = ?", (run_id,)).fetchall()
        conn.close()

    first_date_by_account = {}
    for r in rows:
        d = datetime.datetime.fromisoformat(r["sent_at"]).date()
        acc = r["account_email"]
        if acc not in first_date_by_account or d < first_date_by_account[acc]:
            first_date_by_account[acc] = d

    day_counts = {d: 0 for d in range(1, 15)}
    overflow = 0
    for r in rows:
        acc = r["account_email"]
        d = datetime.datetime.fromisoformat(r["sent_at"]).date()
        day_num = (d - first_date_by_account[acc]).days + 1
        if 1 <= day_num <= 14:
            day_counts[day_num] += 1
        else:
            overflow += 1

    return {
        "by_day": [{"day": d, "sent": day_counts[d]} for d in range(1, 15)],
        "total_sent": len(rows),
        "beyond_day_14": overflow
    }
