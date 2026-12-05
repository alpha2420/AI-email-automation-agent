import os
import json
import uuid
import datetime
import threading
import time
import sqlite3
import secrets
import bcrypt
from typing import List, Dict, Any, Optional

# Resolve absolute paths based on project root
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# DATA_DIR: a General Solution instance keeps all of its data in its own folder
# (see general_solution/). Unset = the main Email Agent's own db/ as always.
DATA_DIR = os.getenv("DATA_DIR") or ""
DB_DIR = DATA_DIR or os.path.join(BASE_DIR, "db")
os.makedirs(DB_DIR, exist_ok=True)
DB_FILE = os.path.join(DB_DIR, "campaign_state.db")

# One definition of "junk" for the Junk Mails card, the Campaign Tracker, and
# every export -- they used to disagree (the card counted Bounced and
# Wrong_Contact, the tracker and the refined export only "Junk").
# "Unsubscribed" = a sending provider (SMTP2GO, SendGrid...) reported a spam
# complaint or unsubscribe for the address: never email it again.
JUNK_STATUSES = ("Junk", "Bounced", "Wrong_Contact", "Unsubscribed")
# A person (not an out-of-office) replied. The one list behind every reply count:
# campaign rows, Overview, Unibox tiles.
HUMAN_REPLY_STATUSES = ("Replied", "Nurture", "Interested", "Not_Interested", "Wrong_Contact", "Sample_Approval", "Sample Approval",
                        "MQL", "SQL", "Handed_to_Sales")
# What reply NUMBERS count (campaign rows, Overview, tracker, restarts): EVERY reply,
# automatic ones too -- out-of-office, "no longer with the company", unsubscribe by email
# (owner, 2026-11-24). The breakdown (out of office / wrong contact) is shown beside it.
REPLY_COUNT_STATUSES = HUMAN_REPLY_STATUSES + ("OOO",)


def counts_as_replied(lead: dict) -> bool:
    """Any answer from them: a reply status, or a reply stored on the lead (e.g. one who
    replied and was later unsubscribed)."""
    return lead.get("status") in REPLY_COUNT_STATUSES or bool(lead.get("replies"))
STATE_FILE = os.path.join(DATA_DIR or BASE_DIR, "campaign_state.json")

# Sentinel written back to the client in place of an actual secret value.
# GET /api/settings never returns real smtp_password/imap_password/gemini_api_key
# values; the settings-save flow treats this exact string as "leave unchanged"
# so the existing frontend (which round-trips whatever GET returned) keeps
# working without any frontend changes, and can no longer silently wipe a
# password just by loading and re-saving the settings page.
SECRET_SENTINEL = "__UNCHANGED__"
_SECRET_KEYS = ("smtp_password", "imap_password", "gemini_api_key", "sales_handoff_secret",
                "google_oauth_client_secret", "microsoft_oauth_client_secret")

class LeadManager:
    def __init__(self):
        self.lock = threading.RLock()
        from agent_logic import DEFAULT_SDR_PERSONA
        # The default admin used to be the literal password "admin123", and the
        # "database has no campaigns" seeding path re-inserted it (INSERT OR
        # REPLACE) on every restart -- silently resetting a rotated password to a
        # publicly known one. Now: ADMIN_INITIAL_PASSWORD from the environment, or a
        # random one-time password printed to the log only when a seed actually happens.
        self._initial_admin_password_plain = os.getenv("ADMIN_INITIAL_PASSWORD") or secrets.token_urlsafe(18)
        self._initial_admin_password_from_env = bool(os.getenv("ADMIN_INITIAL_PASSWORD"))
        self._initial_admin_password_hash = bcrypt.hashpw(self._initial_admin_password_plain.encode(), bcrypt.gensalt()).decode()
        # A customer workspace of the email platform starts with the password the customer
        # chose at sign-up: the platform passes its bcrypt hash, never the password itself.
        _seed_hash = os.getenv("ADMIN_INITIAL_PASSWORD_HASH", "")
        if _seed_hash.startswith(("$2a$", "$2b$", "$2y$")):
            self._initial_admin_password_hash = _seed_hash
            self._initial_admin_password_from_env = True
        self.state = {
            "active_campaign_id": "default",
            "users": [
                {
                    "id": "admin_user",
                    "name": "Admin User",
                    # ADMIN_EMAIL: a General Solution instance's own login name.
                    "email": os.getenv("ADMIN_EMAIL") or "admin@admin.com",
                    "password": self._initial_admin_password_hash,
                    "role": "Admin"
                }
            ],
            "settings": {
                "gemini_api_key": os.getenv("GEMINI_API_KEY", ""),
                "sdr_persona": DEFAULT_SDR_PERSONA,
                "smtp_server": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_user": "",
                "smtp_password": "",
                "imap_server": "",
                "imap_port": 993,
                "sender_name": os.getenv("SOLUTION_NAME") or "Go4Database Sales Team",
                "sender_email": "",
                "daily_limit": 50,
                "min_delay": 5,  # seconds
                "max_delay": 15, # seconds
                "auto_followup_delay_days": 24,
                "automation_mode": False,
                "warmup_total_cap": 50,
                "allow_duplicate_leads": True,
                "pause_on_warmup_complete": False,
                "warmup_schedule": {
                    "1": 5, "2": 8, "3": 10, "4": 12, "5": 15, "6": 18, "7": 20,
                    "8": 25, "9": 30, "10": 35, "11": 40, "12": 45, "13": 50, "14": 50
                },
                "sdr_training": {
                    "customer_to_mql": "Understand the prospect's situation, their role, and company fit. Communicate naturally, professionally, and conversationally. Answer introductory questions, explore initial interest, and offer to prepare a custom sample list.",
                    "mql_to_sql": "Explore pain points (e.g. low conversions, outdated contacts, gatekeepers) and current outbound tools/workflow. Qualify on need and authority. Recommend a sales discussion / book a meeting.",
                    "sql_to_sample_approval": "Identify if the prospect asks for custom data samples (e.g. 'send me a sample list'). Ask clarifying questions about their target filters (industries, location, size) to compile the sample. Guide them to sample approval."
                }
            },
            "campaigns": {
                "default": {
                    "id": "default",
                    "name": "Default Session",
                    "created_at": datetime.datetime.now().isoformat(),
                    "leads": [],
                    "logs": [],
                    "campaign_status": {
                        "is_running": False,
                        "total_sent": 0,
                        "total_replies": 0,
                        "total_interested": 0,
                        "total_not_interested": 0,
                        "total_leads": 0
                    }
                }
            }
        }
        self.load_state()

    def _get_conn(self):
        return sqlite3.connect(DB_FILE)

    def _init_db(self):
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    email TEXT,
                    password TEXT,
                    role TEXT,
                    permissions TEXT
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS campaigns (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    created_at TEXT,
                    campaign_status TEXT,
                    start_date TEXT,
                    campaign_type TEXT DEFAULT 'warmup',
                    allowed_emails TEXT,
                    content_mode TEXT DEFAULT 'customized'
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS leads (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT,
                    company TEXT,
                    name TEXT,
                    title TEXT,
                    email TEXT,
                    company_size TEXT,
                    industry TEXT,
                    location TEXT,
                    branch TEXT,
                    notes TEXT,
                    icp_tags TEXT,
                    status TEXT,
                    score INTEGER,
                    matched_segment TEXT,
                    email_drafts TEXT,
                    sequence_step INTEGER,
                    last_sent_time TEXT,
                    is_approved INTEGER,
                    custom_agent_instructions TEXT,
                    history TEXT,
                    replies TEXT,
                    last_action_date TEXT,
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT,
                    timestamp TEXT,
                    level TEXT,
                    message TEXT,
                    lead_id TEXT,
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    sender_account_id TEXT,
                    sender_email TEXT,
                    is_relay INTEGER,
                    recipient_email TEXT,
                    model_name TEXT,
                    prompt_tokens INTEGER,
                    output_tokens INTEGER,
                    total_tokens INTEGER,
                    estimated_cost_usd REAL,
                    notes TEXT,
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
            """)
            # Delivery events reported by sending providers (SMTP2GO, SendGrid,
            # Brevo, Mailgun, SES): one row per event, `key` keeps repeated
            # syncs from counting the same event twice.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS provider_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT UNIQUE,
                    account_id TEXT,
                    provider TEXT,
                    event TEXT,
                    recipient TEXT,
                    subject TEXT,
                    ts TEXT,
                    detail TEXT,
                    campaign_id TEXT,
                    lead_id TEXT,
                    applied INTEGER DEFAULT 0,
                    created_at TEXT
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_provider_events_event ON provider_events(event, ts)")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS email_templates (
                    id TEXT PRIMARY KEY,
                    label TEXT,
                    created_at TEXT,
                    initial_subject TEXT,
                    initial_body TEXT,
                    followup1_subject TEXT,
                    followup1_body TEXT,
                    followup2_subject TEXT,
                    followup2_body TEXT,
                    followup3_subject TEXT,
                    followup3_body TEXT
                )
            """)

            # Per template: add the mailbox's signature block (name, title, phone) and/or the
            # Go4Database logo image to its emails. Ticked in the template editor.
            tcols = [r[1] for r in cursor.execute("PRAGMA table_info(email_templates)")]
            if "add_signature" not in tcols:
                cursor.execute("ALTER TABLE email_templates ADD COLUMN add_signature INTEGER DEFAULT 0")
            if "add_logo" not in tcols:
                cursor.execute("ALTER TABLE email_templates ADD COLUMN add_logo INTEGER DEFAULT 1")

            # The uploaded file's full rows (every column, original names and order), kept apart from
            # the in-memory leads so the dashboard's lead list stays light; used by the leads download.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS lead_upload_rows (
                    lead_id TEXT PRIMARY KEY,
                    campaign_id TEXT,
                    row_json TEXT
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_lead_upload_rows_campaign ON lead_upload_rows(campaign_id)")
            # People from DELETED campaigns who replied or bounced / unsubscribed: kept so the
            # "already replied" and "bounced before" protections still cover them in every
            # other campaign after their campaign (and its leads) are gone.
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS remembered_contacts (
                    email TEXT,
                    status TEXT,
                    kind TEXT,
                    campaign_name TEXT,
                    deleted_at TEXT
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_remembered_email ON remembered_contacts(email)")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS campaign_upload_columns (
                    campaign_id TEXT PRIMARY KEY,
                    columns_json TEXT
                )
            """)

            # Safe Schema Migration Check
            try:
                cursor.execute("PRAGMA table_info(users)")
                user_cols = [col[1] for col in cursor.fetchall()]
                if "permissions" not in user_cols:
                    cursor.execute("ALTER TABLE users ADD COLUMN permissions TEXT")
            except Exception as e:
                print(f"Migration error (users table): {e}")

            try:
                cursor.execute("PRAGMA table_info(campaigns)")
                camp_cols = [col[1] for col in cursor.fetchall()]
                if "start_date" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN start_date TEXT")
                if "campaign_type" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN campaign_type TEXT DEFAULT 'warmup'")
                if "allowed_emails" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN allowed_emails TEXT")
                if "content_mode" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN content_mode TEXT DEFAULT 'customized'")
                if "selected_template_ids" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN selected_template_ids TEXT DEFAULT '[]'")
                # Per-campaign send schedule. Defaults reproduce the exact old
                # global rule (Asia/Kolkata, 18:30-00:30, Mon-Sat) so every
                # campaign that predates this feature keeps behaving exactly
                # as it did before -- see _campaign_window_open in main.py.
                if "schedule_timezone" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN schedule_timezone TEXT DEFAULT 'Asia/Kolkata'")
                if "schedule_from_minutes" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN schedule_from_minutes INTEGER DEFAULT 1110")
                if "schedule_to_minutes" not in camp_cols:
                    cursor.execute("ALTER TABLE campaigns ADD COLUMN schedule_to_minutes INTEGER DEFAULT 30")
                if "schedule_days" not in camp_cols:
                    cursor.execute('ALTER TABLE campaigns ADD COLUMN schedule_days TEXT DEFAULT \'["mon","tue","wed","thu","fri","sat"]\'')
            except Exception as e:
                print(f"Migration error (campaigns table): {e}")

            try:
                cursor.execute("PRAGMA table_info(leads)")
                lead_cols = [col[1] for col in cursor.fetchall()]
                if "sender_account_id" not in lead_cols:
                    cursor.execute("ALTER TABLE leads ADD COLUMN sender_account_id TEXT")
                if "intent_data" not in lead_cols:
                    # Intent-based campaigns keep the uploaded row's signal columns (JSON)
                    cursor.execute("ALTER TABLE leads ADD COLUMN intent_data TEXT")
            except Exception as e:
                print(f"Migration error (leads table): {e}")

            conn.commit()

    def _load_from_db(self) -> dict:
        state = {
            "active_campaign_id": "default",
            "users": [],
            "settings": {},
            "campaigns": {}
        }
        with self._get_conn() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            
            # Load active_campaign_id
            cursor.execute("SELECT value FROM settings WHERE key = 'active_campaign_id'")
            row = cursor.fetchone()
            if row:
                state["active_campaign_id"] = json.loads(row["value"])
            
            # Load settings
            cursor.execute("SELECT key, value FROM settings WHERE key != 'active_campaign_id'")
            for r in cursor.fetchall():
                state["settings"][r["key"]] = json.loads(r["value"])
                
            # Load users
            cursor.execute("SELECT id, name, email, password, role, permissions FROM users")
            for r in cursor.fetchall():
                perms = []
                if r["permissions"]:
                    try:
                        perms = json.loads(r["permissions"])
                    except Exception:
                        perms = [p.strip() for p in r["permissions"].split(",") if p.strip()]
                state["users"].append({
                    "id": r["id"],
                    "name": r["name"],
                    "email": r["email"],
                    "password": r["password"],
                    "role": r["role"],
                    "permissions": perms
                })
                
            # Load campaigns
            cursor.execute("SELECT id, name, created_at, campaign_status, start_date, campaign_type, allowed_emails, content_mode, selected_template_ids, schedule_timezone, schedule_from_minutes, schedule_to_minutes, schedule_days FROM campaigns")
            for r in cursor.fetchall():
                c_id = r["id"]
                try:
                    c_type = r["campaign_type"] or "warmup"
                except Exception:
                    c_type = "warmup"
                try:
                    content_mode = r["content_mode"] or "customized"
                except Exception:
                    content_mode = "customized"
                try:
                    selected_template_ids = json.loads(r["selected_template_ids"]) if r["selected_template_ids"] else []
                except Exception:
                    selected_template_ids = []
                try:
                    schedule_days = json.loads(r["schedule_days"]) if r["schedule_days"] else ["mon", "tue", "wed", "thu", "fri", "sat"]
                except Exception:
                    schedule_days = ["mon", "tue", "wed", "thu", "fri", "sat"]
                state["campaigns"][c_id] = {
                    "id": c_id,
                    "name": r["name"],
                    "created_at": r["created_at"],
                    "campaign_status": json.loads(r["campaign_status"]) if r["campaign_status"] else {},
                    "start_date": r["start_date"],
                    "campaign_type": c_type,
                    "allowed_emails": r["allowed_emails"] or "" if "allowed_emails" in r.keys() else "",
                    "content_mode": content_mode,
                    "selected_template_ids": selected_template_ids,
                    "schedule_timezone": r["schedule_timezone"] or "Asia/Kolkata",
                    "schedule_from_minutes": r["schedule_from_minutes"] if r["schedule_from_minutes"] is not None else 1110,
                    "schedule_to_minutes": r["schedule_to_minutes"] if r["schedule_to_minutes"] is not None else 30,
                    "schedule_days": schedule_days,
                    "leads": [],
                    "logs": []
                }
                
            # Load leads
            cursor.execute("""
                SELECT id, campaign_id, company, name, title, email, company_size, industry, location, branch, notes, icp_tags, 
                       status, score, matched_segment, email_drafts, sequence_step, last_sent_time, is_approved, 
                       custom_agent_instructions, history, replies, last_action_date, sender_account_id, intent_data
                FROM leads
            """)
            for r in cursor.fetchall():
                c_id = r["campaign_id"]
                if c_id in state["campaigns"]:
                    state["campaigns"][c_id]["leads"].append({
                        "id": r["id"],
                        "company": r["company"],
                        "name": r["name"],
                        "title": r["title"],
                        "email": r["email"],
                        "company_size": r["company_size"],
                        "industry": r["industry"],
                        "location": r["location"],
                        "branch": r["branch"],
                        "notes": r["notes"],
                        "icp_tags": r["icp_tags"],
                        "status": r["status"],
                        "score": r["score"],
                        "matched_segment": json.loads(r["matched_segment"]) if r["matched_segment"] else None,
                        "email_drafts": json.loads(r["email_drafts"]) if r["email_drafts"] else None,
                        "sequence_step": r["sequence_step"],
                        "last_sent_time": r["last_sent_time"],
                        "is_approved": bool(r["is_approved"]),
                        "custom_agent_instructions": r["custom_agent_instructions"],
                        "history": json.loads(r["history"]) if r["history"] else [],
                        "replies": json.loads(r["replies"]) if r["replies"] else [],
                        "last_action_date": r["last_action_date"],
                        "sender_account_id": r["sender_account_id"] if "sender_account_id" in r.keys() and r["sender_account_id"] else "primary",
                        "intent_data": json.loads(r["intent_data"]) if r["intent_data"] else None
                    })
                    
            # Load logs (limit to 1000 per campaign)
            cursor.execute("SELECT campaign_id, timestamp, level, message, lead_id FROM logs ORDER BY id ASC")
            for r in cursor.fetchall():
                c_id = r["campaign_id"]
                if c_id in state["campaigns"]:
                    logs_list = state["campaigns"][c_id]["logs"]
                    logs_list.append({
                        "timestamp": r["timestamp"],
                        "level": r["level"],
                        "message": r["message"],
                        "lead_id": r["lead_id"]
                    })
                    if len(logs_list) > 1000:
                        state["campaigns"][c_id]["logs"] = logs_list[-1000:]
                        
        return state

    def load_state(self):
        with self.lock:
            self._init_db()
            
            # Check if database is empty by counting campaigns
            is_db_empty = False
            with self._get_conn() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM campaigns")
                count = cursor.fetchone()[0]
                if count == 0:
                    is_db_empty = True
                    
            if is_db_empty:
                if not self._initial_admin_password_from_env:
                    print(f"[SECURITY] Empty database: seeding {os.getenv('ADMIN_EMAIL') or 'admin@admin.com'} (only if that user does not already exist) with one-time password: {self._initial_admin_password_plain}", flush=True)
                # DB is empty, try to migrate from json if it exists
                if os.path.exists(STATE_FILE):
                    try:
                        with open(STATE_FILE, "r") as f:
                            saved_state = json.load(f)
                            
                        # Load settings if present
                        if "settings" in saved_state:
                            self.state["settings"].update(saved_state["settings"])
                        
                        # Load users
                        if "users" in saved_state:
                            self.state["users"] = saved_state["users"]
                            # Migration from username to email
                            for u in self.state["users"]:
                                if "username" in u and "email" not in u:
                                    if u["username"] == "admin":
                                        u["email"] = "admin@admin.com"
                                    else:
                                        u["email"] = f"{u['username']}@example.com"
                                    del u["username"]
                        
                        # Load campaigns (including legacy format migration)
                        if "leads" in saved_state:
                            default_campaign = {
                                "id": "default",
                                "name": "Default Session",
                                "created_at": datetime.datetime.now().isoformat(),
                                "leads": saved_state["leads"],
                                "logs": saved_state.get("logs", []),
                                "campaign_status": {
                                    "is_running": False,
                                    "total_sent": 0,
                                    "total_replies": 0,
                                    "total_interested": 0,
                                    "total_not_interested": 0,
                                    "total_leads": 0
                                }
                            }
                            if "campaign_status" in saved_state:
                                default_campaign["campaign_status"].update(saved_state["campaign_status"])
                            self.state["campaigns"] = {"default": default_campaign}
                            self.state["active_campaign_id"] = "default"
                        else:
                            if "active_campaign_id" in saved_state:
                                self.state["active_campaign_id"] = saved_state["active_campaign_id"]
                            if "campaigns" in saved_state:
                                self.state["campaigns"] = saved_state["campaigns"]
                                
                        # Write all to SQLite database
                        with self._get_conn() as conn:
                            # 1. Save active_campaign_id
                            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_campaign_id', ?)", 
                                         (json.dumps(self.state["active_campaign_id"]),))
                            
                            # 2. Save settings
                            for k, v in self.state["settings"].items():
                                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", 
                                             (k, json.dumps(v)))
                                
                            # 3. Save users
                            for u in self.state["users"]:
                                conn.execute("INSERT OR IGNORE INTO users (id, name, email, password, role, permissions) VALUES (?, ?, ?, ?, ?, ?)", 
                                             (u["id"], u["name"], u.get("email", ""), u.get("password", ""), u.get("role", ""), json.dumps(u.get("permissions", []))))
                                
                            # 4. Save campaigns, leads, logs
                            for c_id, campaign in self.state["campaigns"].items():
                                conn.execute("INSERT OR REPLACE INTO campaigns (id, name, created_at, campaign_status, start_date, campaign_type) VALUES (?, ?, ?, ?, ?, ?)", 
                                             (c_id, campaign["name"], campaign["created_at"], json.dumps(campaign.get("campaign_status", {})), campaign.get("start_date"), campaign.get("campaign_type", "warmup")))
                                
                                for lead in campaign.get("leads", []):
                                    conn.execute("""
                                        INSERT OR REPLACE INTO leads (id, campaign_id, company, name, title, email, company_size, industry, location, branch, 
                                                           notes, icp_tags, status, score, matched_segment, email_drafts, sequence_step, 
                                                           last_sent_time, is_approved, custom_agent_instructions, history, replies, last_action_date, sender_account_id)
                                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """, (
                                        lead["id"], c_id, lead.get("company", ""), lead.get("name", ""), lead.get("title", ""), lead.get("email", ""), 
                                        lead.get("company_size", ""), lead.get("industry", ""), lead.get("location", ""), lead.get("branch", ""), lead.get("notes", ""), lead.get("icp_tags", ""), 
                                        lead.get("status", "Pending"), lead.get("score", 0), json.dumps(lead.get("matched_segment")), json.dumps(lead.get("email_drafts")), 
                                        lead.get("sequence_step", 0), lead.get("last_sent_time"), int(lead.get("is_approved", False)), lead.get("custom_agent_instructions", ""), 
                                        json.dumps(lead.get("history", [])), json.dumps(lead.get("replies", [])), lead.get("last_action_date"), lead.get("sender_account_id", "primary")
                                    ))
                                
                                for log in campaign.get("logs", []):
                                    conn.execute("""
                                        INSERT INTO logs (campaign_id, timestamp, level, message, lead_id)
                                        VALUES (?, ?, ?, ?, ?)
                                    """, (c_id, log["timestamp"], log["level"], log["message"], log.get("lead_id")))
                            conn.commit()
                            
                        # Backup and delete legacy file
                        try:
                            os.rename(STATE_FILE, STATE_FILE + ".bak")
                            print(f"[MIGRATION SUCCESS] Migrated JSON to SQLite. Backup created at {STATE_FILE}.bak")
                        except Exception as backup_err:
                            print(f"[MIGRATION WARNING] Failed to rename JSON file: {backup_err}")
                            
                    except Exception as e:
                        print(f"Failed to migrate JSON state: {str(e)}")
                else:
                    # No JSON and empty DB, write initial default state to DB
                    with self._get_conn() as conn:
                        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_campaign_id', ?)", 
                                     (json.dumps(self.state["active_campaign_id"]),))
                        for k, v in self.state["settings"].items():
                            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", 
                                         (k, json.dumps(v)))
                        for u in self.state["users"]:
                            conn.execute("INSERT OR IGNORE INTO users (id, name, email, password, role, permissions) VALUES (?, ?, ?, ?, ?, ?)", 
                                         (u["id"], u["name"], u["email"], u["password"], u["role"], json.dumps(u.get("permissions", []))))
                            
                        # Default campaign
                        campaign = self.state["campaigns"]["default"]
                        conn.execute("INSERT OR REPLACE INTO campaigns (id, name, created_at, campaign_status, start_date, campaign_type) VALUES (?, ?, ?, ?, ?, ?)", 
                                     ("default", campaign["name"], campaign["created_at"], json.dumps(campaign["campaign_status"]), campaign.get("start_date"), campaign.get("campaign_type", "warmup")))
                        conn.commit()
                        
            # Finally, load everything from DB to memory
            self.state = self._load_from_db()
            self._migrate_go4database_domain_in_drafts()

    def _migrate_go4database_domain_in_drafts(self):
        try:
            with self._get_conn() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id, email_drafts FROM leads")
                rows = cursor.fetchall()
                for row in rows:
                    lead_id = row[0]
                    drafts_str = row[1]
                    if drafts_str and "go4database.com" in drafts_str.lower():
                        try:
                            drafts = json.loads(drafts_str)
                            changed = False
                            for step_key, step_data in drafts.items():
                                if isinstance(step_data, dict):
                                    body = step_data.get("body", "")
                                    if "go4database.com" in body.lower():
                                        # Replace case insensitively
                                        body_updated = body.replace("go4database.com", "Go4Database").replace("Go4database.com", "Go4Database")
                                        step_data["body"] = body_updated
                                        changed = True
                            if changed:
                                cursor.execute("UPDATE leads SET email_drafts = ? WHERE id = ?", (json.dumps(drafts), lead_id))
                        except Exception as parse_err:
                            print(f"Error parsing/migrating drafts for lead {lead_id}: {parse_err}")
                conn.commit()
            # Reload from DB so self.state contains the updated drafts
            self.state = self._load_from_db()
        except Exception as e:
            print(f"Error during go4database.com domain migration: {e}")

    def save_state(self):
        # State is written incrementally in mutators, so save_state is a no-op fallback
        pass

    def add_user(self, user: dict):
        with self.lock:
            if "users" not in self.state:
                self.state["users"] = []
            self.state["users"] = [u for u in self.state["users"] if u["id"] != user["id"]]
            self.state["users"].append(user)
            with self._get_conn() as conn:
                conn.execute("""
                    INSERT OR REPLACE INTO users (id, name, email, password, role, permissions)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (user["id"], user["name"], user["email"], user["password"], user["role"], json.dumps(user.get("permissions", []))))
                conn.commit()

    def delete_user(self, user_id: str):
        with self.lock:
            self.state["users"] = [u for u in self.state.get("users", []) if u["id"] != user_id]
            with self._get_conn() as conn:
                conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
                conn.commit()

    def add_log_unsafe(self, level: str, message: str, lead_id: Optional[str] = None, campaign_id: Optional[str] = None):
        if not campaign_id:
            campaign_id = self.state.get("active_campaign_id", "default")
        
        if campaign_id not in self.state["campaigns"]:
            if self.state["campaigns"]:
                campaign_id = next(iter(self.state["campaigns"].keys()))
            else:
                print(f"[{level}] {message}")
                return
        
        campaign = self.state["campaigns"][campaign_id]
        if "logs" not in campaign:
            campaign["logs"] = []
            
        ts = datetime.datetime.now().isoformat()
        log_entry = {
            "timestamp": ts,
            "level": level,
            "message": message,
            "lead_id": lead_id
        }
        campaign["logs"].append(log_entry)
        if len(campaign["logs"]) > 1000:
            campaign["logs"] = campaign["logs"][-1000:]

        with self._get_conn() as conn:
            conn.execute("""
                INSERT INTO logs (campaign_id, timestamp, level, message, lead_id)
                VALUES (?, ?, ?, ?, ?)
            """, (campaign_id, ts, level, message, lead_id))
            conn.commit()

    def add_log(self, level: str, message: str, lead_id: Optional[str] = None, campaign_id: Optional[str] = None):
        with self.lock:
            self.add_log_unsafe(level, message, lead_id, campaign_id)

    def log_usage_event(self, event_type: str, campaign_id: Optional[str] = None,
                         sender_account_id: Optional[str] = None, sender_email: Optional[str] = None,
                         is_relay: Optional[bool] = None, recipient_email: Optional[str] = None,
                         model_name: Optional[str] = None, prompt_tokens: Optional[int] = None,
                         output_tokens: Optional[int] = None, estimated_cost_usd: Optional[float] = None,
                         notes: Optional[str] = None):
        # Best-effort usage/cost tracking -- must never block or break a real
        # send or Gemini call, so every failure is swallowed here.
        try:
            total_tokens = None
            if prompt_tokens is not None or output_tokens is not None:
                total_tokens = (prompt_tokens or 0) + (output_tokens or 0)
            with self._get_conn() as conn:
                conn.execute("""
                    INSERT INTO usage_events (
                        campaign_id, timestamp, event_type, sender_account_id, sender_email,
                        is_relay, recipient_email, model_name, prompt_tokens, output_tokens,
                        total_tokens, estimated_cost_usd, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    campaign_id, datetime.datetime.now().isoformat(), event_type, sender_account_id,
                    sender_email, int(is_relay) if is_relay is not None else None, recipient_email,
                    model_name, prompt_tokens, output_tokens, total_tokens, estimated_cost_usd, notes
                ))
                conn.commit()
        except Exception as e:
            print(f"[usage_events] Failed to log {event_type}: {e}")

    def get_logs(self, limit: int = 100, campaign_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id in self.state["campaigns"]:
                return self.state["campaigns"][campaign_id].get("logs", [])[-limit:]
            return []

    def get_settings(self) -> Dict[str, Any]:
        with self.lock:
            return self.state["settings"]

    # (list_key, id_field, secret_field) for every settings list that carries
    # per-entry credentials -- sender rotation accounts and deliverability seed
    # inboxes both need the same redact-on-read / merge-on-write treatment.
    _SECRET_LISTS = [
        ("sender_accounts", "id", ("smtp_password", "tracking_api_key", "aws_secret_access_key",
                                    "zoho_client_secret", "zoho_refresh_token", "oauth_refresh_token")),
        ("seed_accounts", "email", ("imap_password",)),
    ]

    def get_settings_redacted(self) -> Dict[str, Any]:
        """Same as get_settings(), but every secret value (top-level SMTP/IMAP/
        Gemini credentials, plus each sender_accounts[*].smtp_password and
        seed_accounts[*].imap_password) is replaced with SECRET_SENTINEL when
        set, so it's never returned to an API caller."""
        with self.lock:
            settings = json.loads(json.dumps(self.state["settings"]))
        for key in _SECRET_KEYS:
            if settings.get(key):
                settings[key] = SECRET_SENTINEL
        for list_key, _id_field, secret_fields in self._SECRET_LISTS:
            for entry in settings.get(list_key, []) or []:
                for secret_field in secret_fields:
                    if entry.get(secret_field):
                        entry[secret_field] = SECRET_SENTINEL
        return settings

    def update_settings(self, new_settings: Dict[str, Any]):
        with self.lock:
            new_settings = dict(new_settings)  # don't mutate the caller's dict

            # A secret field left at the sentinel means the client never touched
            # it (it just echoed back what GET returned) -- keep the real stored
            # value instead of overwriting it with the placeholder.
            existing = self.state["settings"]
            for key in _SECRET_KEYS:
                if new_settings.get(key) == SECRET_SENTINEL:
                    new_settings.pop(key)

            for list_key, id_field, secret_fields in self._SECRET_LISTS:
                if list_key not in new_settings:
                    continue
                existing_by_id = {e.get(id_field): e for e in existing.get(list_key, []) or []}
                merged = []
                for entry in new_settings[list_key]:
                    entry = dict(entry)
                    prior = existing_by_id.get(entry.get(id_field))
                    for secret_field in secret_fields:
                        if entry.get(secret_field) == SECRET_SENTINEL:
                            entry[secret_field] = prior.get(secret_field, "") if prior else ""
                    merged.append(entry)
                new_settings[list_key] = merged

            self.state["settings"].update(new_settings)
            if "gemini_api_key" in new_settings:
                os.environ["GEMINI_API_KEY"] = new_settings["gemini_api_key"]
            # Internal bookkeeping (send rotation index, tracking sync time, test results) is
            # saved through here too; logging it buried real changes in the activity log
            # ("Campaign settings updated." every few minutes).
            _quiet = ("tracking_last_sync", "mailbox_tests", "deliverability_tests", "seed_accounts")
            if not all(k in _quiet or k.startswith("rotation_index") or k.startswith("last_rotation") for k in new_settings):
                self.add_log_unsafe("INFO", "Campaign settings updated.", None, self.state.get("active_campaign_id"))

            with self._get_conn() as conn:
                for key, val in new_settings.items():
                    conn.execute("""
                        INSERT INTO settings (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """, (key, json.dumps(val)))
                conn.commit()

    def get_leads(self, campaign_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id in self.state["campaigns"]:
                return self.state["campaigns"][campaign_id].get("leads", [])
            return []

    def get_lead(self, lead_id: str, campaign_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self.lock:
            if campaign_id:
                if campaign_id in self.state["campaigns"]:
                    for lead in self.state["campaigns"][campaign_id].get("leads", []):
                        if lead["id"] == lead_id:
                            return lead
                return None
            
            active_id = self.state.get("active_campaign_id")
            if active_id and active_id in self.state["campaigns"]:
                for lead in self.state["campaigns"][active_id].get("leads", []):
                    if lead["id"] == lead_id:
                        return lead
            
            for cid, campaign in self.state["campaigns"].items():
                if cid == active_id:
                    continue
                for lead in campaign.get("leads", []):
                    if lead["id"] == lead_id:
                        return lead
        return None

    def find_campaign_id_for_lead(self, lead_id: str) -> Optional[str]:
        with self.lock:
            active_id = self.state.get("active_campaign_id")
            if active_id and active_id in self.state["campaigns"]:
                for lead in self.state["campaigns"][active_id].get("leads", []):
                    if lead["id"] == lead_id:
                        return active_id
            for cid, campaign in self.state["campaigns"].items():
                if cid == active_id:
                    continue
                for lead in campaign.get("leads", []):
                    if lead["id"] == lead_id:
                        return cid
        return None

    def add_leads(self, leads_list: List[Dict[str, Any]], campaign_id: Optional[str] = None) -> int:
        added_count = 0
        new_leads_to_add = []
        upload_rows = []
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id not in self.state["campaigns"]:
                self.create_campaign_unsafe(f"Campaign {campaign_id}", campaign_id)
            
            campaign = self.state["campaigns"][campaign_id]
            
            for lead in leads_list:
                email = lead.get("email", "").strip().lower()
                if not email:
                    continue
                
                allow_duplicates = self.state["settings"].get("allow_duplicate_leads", True)
                if not allow_duplicates:
                    duplicate = False
                    for existing in campaign.get("leads", []):
                        if existing.get("email", "").strip().lower() == email:
                            duplicate = True
                            break
                    if duplicate:
                        continue
                
                new_lead = {
                    "id": str(uuid.uuid4()),
                    "company": lead.get("company", "Unknown Company").strip(),
                    "name": lead.get("name", "Unknown Contact").strip(),
                    "title": lead.get("title", "Contact").strip(),
                    "email": email,
                    "company_size": lead.get("company_size", "Unknown").strip(),
                    "industry": lead.get("industry", "Unknown").strip(),
                    "location": lead.get("location", "Unknown").strip(),
                    "branch": lead.get("branch", "Unknown").strip(),
                    "notes": lead.get("notes", "").strip(),
                    "icp_tags": lead.get("icp_tags", "").strip(),
                    # Callers can pre-populate status/score/matched_segment/email_drafts (e.g.
                    # the warmup pool assigning cached content) to skip the normal
                    # Pending -> Analyzing -> AI-draft pipeline entirely; default behavior
                    # for every other caller is unchanged.
                    "status": lead.get("status") or "Pending",
                    "score": lead.get("score", 0),
                    "matched_segment": lead.get("matched_segment"),
                    "email_drafts": lead.get("email_drafts"),
                    "sequence_step": 0,
                    "last_sent_time": None,
                    "is_approved": False,
                    "custom_agent_instructions": lead.get("custom_agent_instructions", "").strip(),
                    "intent_data": lead.get("intent_data") or None,
                    "history": [{
                        "timestamp": datetime.datetime.now().isoformat(),
                        "action": "Ingested",
                        "details": "Lead added to outreach queue"
                    }],
                    "replies": []
                }
                campaign["leads"].append(new_lead)
                new_leads_to_add.append(new_lead)
                if lead.get("_upload_row") is not None:
                    upload_rows.append((new_lead["id"], campaign_id, json.dumps(lead["_upload_row"], ensure_ascii=False)))
                added_count += 1
            
            if new_leads_to_add:
                with self._get_conn() as conn:
                    if upload_rows:
                        conn.executemany("INSERT OR REPLACE INTO lead_upload_rows (lead_id, campaign_id, row_json) VALUES (?, ?, ?)", upload_rows)
                    for lead in new_leads_to_add:
                        conn.execute("""
                            INSERT INTO leads (id, campaign_id, company, name, title, email, company_size, industry, location, branch, 
                                               notes, icp_tags, status, score, matched_segment, email_drafts, sequence_step, 
                                               last_sent_time, is_approved, custom_agent_instructions, history, replies, last_action_date, sender_account_id,
                                               intent_data)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            lead["id"], campaign_id, lead["company"], lead["name"], lead["title"], lead["email"], 
                            lead["company_size"], lead["industry"], lead["location"], lead["branch"], lead["notes"], lead["icp_tags"], 
                            lead["status"], lead["score"], json.dumps(lead["matched_segment"]), json.dumps(lead["email_drafts"]), 
                            lead["sequence_step"], lead["last_sent_time"], int(lead["is_approved"]), lead["custom_agent_instructions"], 
                            json.dumps(lead["history"]), json.dumps(lead["replies"]), lead.get("last_action_date"), lead.get("sender_account_id", "primary"),
                            json.dumps(lead["intent_data"]) if lead.get("intent_data") else None
                        ))
                    conn.commit()

            self.add_log_unsafe("INFO", f"Ingested {added_count} new leads.", None, campaign_id)
            self.update_campaign_stats_unsafe(campaign_id)
            
        return added_count

    def set_upload_columns(self, campaign_id: str, columns: List[str]) -> None:
        """The uploaded file's column names, in order (the leads download writes them back)."""
        with self._get_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO campaign_upload_columns (campaign_id, columns_json) VALUES (?, ?)",
                         (campaign_id, json.dumps(list(columns), ensure_ascii=False)))
            conn.commit()

    def get_upload_values(self, lead_id: str) -> Dict[str, Any]:
        """One lead's row of the uploaded file as {column name: value} ({} if not kept)."""
        try:
            with self._get_conn() as conn:
                r = conn.execute("SELECT campaign_id, row_json FROM lead_upload_rows WHERE lead_id = ?", (lead_id,)).fetchone()
                if not r:
                    return {}
                c = conn.execute("SELECT columns_json FROM campaign_upload_columns WHERE campaign_id = ?", (r[0],)).fetchone()
            if not c:
                return {}
            return dict(zip(json.loads(c[0]), json.loads(r[1])))
        except Exception:
            return {}

    def get_upload_data(self, campaign_id: str):
        """(columns or None, {lead_id: [values]}) as uploaded. None for campaigns uploaded before this was kept."""
        with self._get_conn() as conn:
            r = conn.execute("SELECT columns_json FROM campaign_upload_columns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if not r:
                return None, {}
            rows = {lid: json.loads(rj) for lid, rj in
                    conn.execute("SELECT lead_id, row_json FROM lead_upload_rows WHERE campaign_id = ?", (campaign_id,))}
        return json.loads(r[0]), rows

    def update_lead_status(self, lead_id: str, status: str, action: str, details: str, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return
            
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    lead["status"] = status
                    lead["history"].append({
                        "timestamp": datetime.datetime.now().isoformat(),
                        "action": action,
                        "details": details
                    })
                    lead["last_action_date"] = datetime.datetime.now().isoformat()
                    self.add_log_unsafe("INFO", f"Lead {lead['name']} ({lead['company']}) status changed to {status}: {details}", lead_id, campaign_id)
                    
                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads
                            SET status = ?, history = ?, last_action_date = ?
                            WHERE id = ?
                        """, (status, json.dumps(lead["history"]), lead["last_action_date"], lead_id))
                        conn.commit()
                    break
            self.update_campaign_stats_unsafe(campaign_id)

    def add_lead_history(self, lead_id: str, action: str, details: str, campaign_id: Optional[str] = None):
        """One entry on a lead's history, written to disk, its status left as it is
        (e.g. the MQL auto-reply, which must be remembered across restarts)."""
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            campaign = self.state["campaigns"].get(campaign_id) if campaign_id else None
            if not campaign:
                return
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    lead.setdefault("history", []).append({
                        "timestamp": datetime.datetime.now().isoformat(), "action": action, "details": details,
                    })
                    with self._get_conn() as conn:
                        conn.execute("UPDATE leads SET history = ? WHERE id = ?", (json.dumps(lead["history"]), lead_id))
                        conn.commit()
                    break

    def add_lead_reply(self, lead_id: str, reply_entry: dict, status: str, history_entry: dict, campaign_id: Optional[str] = None):
        """
        Persists an inbound reply to disk. handle_received_reply previously mutated
        lead["replies"]/["status"]/["history"] directly in memory and called
        save_state(), which is a no-op -- meaning every reply was silently lost the
        next time the server restarted, reverting the lead back to whatever was
        last actually written to SQL (its pre-reply status).
        """
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return

            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return

            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    if "replies" not in lead or lead["replies"] is None:
                        lead["replies"] = []
                    lead["replies"].append(reply_entry)
                    lead["status"] = status
                    lead["history"].append(history_entry)
                    lead["last_action_date"] = datetime.datetime.now().isoformat()

                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads
                            SET status = ?, replies = ?, history = ?, last_action_date = ?
                            WHERE id = ?
                        """, (status, json.dumps(lead["replies"]), json.dumps(lead["history"]), lead["last_action_date"], lead_id))
                        conn.commit()
                    break
            self.update_campaign_stats_unsafe(campaign_id)

    def set_reply_translation(self, lead_id: str, campaign_id: str, index: int, fields: dict) -> bool:
        """Adds lang / lang_name / body_en to one stored reply (memory and SQL together, so the
        running agent never overwrites it with its cached copy)."""
        with self.lock:
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return False
            for lead in campaign.get("leads", []):
                if lead["id"] != lead_id:
                    continue
                replies = lead.get("replies") or []
                if not (0 <= index < len(replies)):
                    return False
                replies[index].update(fields)
                with self._get_conn() as conn:
                    conn.execute("UPDATE leads SET replies = ? WHERE id = ?", (json.dumps(replies), lead_id))
                    conn.commit()
                return True
        return False

    def update_lead_sent_state(self, lead_id: str, status: str, last_sent_time: str, sequence_step: int, history: list, sender_account_id: Optional[str] = None, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return
            
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    lead["status"] = status
                    lead["last_sent_time"] = last_sent_time
                    lead["sequence_step"] = sequence_step
                    lead["history"] = history
                    lead["last_action_date"] = datetime.datetime.now().isoformat()
                    if sender_account_id:
                        lead["sender_account_id"] = sender_account_id
                    
                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads 
                            SET status = ?, last_sent_time = ?, sequence_step = ?, history = ?, last_action_date = ?, sender_account_id = ?
                            WHERE id = ?
                        """, (status, last_sent_time, sequence_step, json.dumps(history), lead["last_action_date"], lead.get("sender_account_id", "primary"), lead_id))
                        conn.commit()
                    break
            self.update_campaign_stats_unsafe(campaign_id)

    def update_lead_drafts(self, lead_id: str, drafts: Dict[str, Any], matched_segment: Dict[str, Any], score: int, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return
            
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    lead["email_drafts"] = drafts
                    lead["matched_segment"] = matched_segment
                    lead["score"] = score
                    lead["is_approved"] = score >= 80
                    lead["status"] = "Ready" if lead["status"] in ["Pending", "Analyzing", "Matched", "Drafting"] else lead["status"]
                    lead["history"].append({
                        "timestamp": datetime.datetime.now().isoformat(),
                        "action": "AI Analysis Completed",
                        "details": f"Matched Offer: {matched_segment.get('go4db_offer')}. Email drafts generated (Score: {score})."
                    })
                    
                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads 
                            SET email_drafts = ?, matched_segment = ?, score = ?, is_approved = ?, status = ?, history = ?
                            WHERE id = ?
                        """, (
                            json.dumps(drafts), json.dumps(matched_segment), score, int(lead["is_approved"]), lead["status"], 
                            json.dumps(lead["history"]), lead_id
                        ))
                        conn.commit()
                    break

    def update_lead_email_body(self, lead_id: str, email_type: str, subject: str, body: str, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return
            
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    if lead["email_drafts"] is None:
                        lead["email_drafts"] = {}
                    lead["email_drafts"][email_type] = {
                        "subject": subject,
                        "body": body
                    }
                    lead["history"].append({
                        "timestamp": datetime.datetime.now().isoformat(),
                        "action": f"Draft Edited ({email_type})",
                        "details": f"Subject/body manually updated."
                    })
                    
                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads 
                            SET email_drafts = ?, history = ?
                            WHERE id = ?
                        """, (json.dumps(lead["email_drafts"]), json.dumps(lead["history"]), lead_id))
                        conn.commit()
                    break

    def clear_all(self, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id in self.state["campaigns"]:
                campaign = self.state["campaigns"][campaign_id]
                self.preserve_historical_sends_before_clear_unsafe([campaign])
                campaign["leads"] = []
                campaign["logs"] = []
                campaign["campaign_status"] = {
                    "is_running": False,
                    "total_sent": 0,
                    "total_replies": 0,
                    "total_interested": 0,
                    "total_not_interested": 0,
                    "total_leads": 0,
                    "total_junk": 0
                }
                self.add_log_unsafe("INFO", "All lead data and logs cleared.", None, campaign_id)
                
                with self._get_conn() as conn:
                    conn.execute("DELETE FROM leads WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("DELETE FROM lead_upload_rows WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("DELETE FROM logs WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("""
                        UPDATE campaigns 
                        SET campaign_status = ? 
                        WHERE id = ?
                    """, (json.dumps(campaign["campaign_status"]), campaign_id))
                    conn.commit()

    def get_campaign_status(self, campaign_id: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id in self.state["campaigns"]:
                self.update_campaign_stats_unsafe(campaign_id)
                return self.state["campaigns"][campaign_id]["campaign_status"]
            
            return {
                "is_running": False,
                "total_sent": 0,
                "total_replies": 0,
                "total_interested": 0,
                "total_not_interested": 0,
                "total_leads": 0
            }

    def set_campaign_running(self, running: bool, campaign_id: Optional[str] = None):
        with self.lock:
            if not campaign_id:
                campaign_id = self.state.get("active_campaign_id", "default")
            
            if campaign_id in self.state["campaigns"]:
                campaign = self.state["campaigns"][campaign_id]
                st = campaign["campaign_status"]
                st["is_running"] = running
                now = datetime.datetime.now().isoformat()
                if running:
                    st.pop("stopped", None)          # starting again un-stops it
                    st.pop("stopped_at", None)
                    st["started_at"] = now
                else:
                    st["paused_at"] = now
                status_str = "started" if running else "paused"
                self.add_log_unsafe("INFO", f"Campaign {status_str}.", None, campaign_id)
                
                with self._get_conn() as conn:
                    conn.execute("""
                        UPDATE campaigns 
                        SET campaign_status = ? 
                        WHERE id = ?
                    """, (json.dumps(campaign["campaign_status"]), campaign_id))
                    conn.commit()

    def set_campaign_status_fields(self, campaign_id: str, **fields):
        """Saves extra fields in a campaign's status (e.g. bounce_base, 2026-11-24)."""
        with self.lock:
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            campaign["campaign_status"].update(fields)
            with self._get_conn() as conn:
                conn.execute("UPDATE campaigns SET campaign_status = ? WHERE id = ?", (json.dumps(campaign["campaign_status"]), campaign_id))
                conn.commit()

    def restart_campaign_leads(self, campaign_id: str, lead_ids: set, note: str, new_drafts: Optional[dict] = None) -> int:
        """Send the campaign again from email 1: every lead in `lead_ids` (picked by the
        caller) goes back to Ready / step 0, approved, with its own email_drafts untouched, so
        it gets exactly the same emails it got before -- or, with `new_drafts`
        ({lead_id: (drafts, matched_segment)}), with those new emails instead. History is
        kept (a line is added) so reports and reply matching still see the earlier sends."""
        # India time with its offset, so the Restarted analytics can compare it exactly
        # with the sends (India time) and replies (server time) that follow
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))).replace(microsecond=0).isoformat()
        rows = []
        with self.lock:
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return 0
            for lead in campaign.get("leads", []):
                if lead.get("id") not in lead_ids:
                    continue
                if new_drafts and lead["id"] in new_drafts:
                    lead["email_drafts"], lead["matched_segment"] = new_drafts[lead["id"]]
                if not (((lead.get("email_drafts") or {}).get("initial_pitch") or {}).get("body")):
                    continue   # nothing saved to resend
                lead["status"] = "Ready"
                lead["sequence_step"] = 0
                lead["last_sent_time"] = None
                lead["is_approved"] = True
                lead["history"] = list(lead.get("history") or []) + [{"timestamp": now, "action": "Campaign Restarted", "details": note}]
                lead["last_action_date"] = now
                rows.append(("Ready", 0, None, 1, json.dumps(lead["history"]), now,
                             json.dumps(lead.get("email_drafts")), json.dumps(lead.get("matched_segment")), lead["id"]))
            if rows:
                with self._get_conn() as conn:
                    conn.executemany("""
                        UPDATE leads SET status = ?, sequence_step = ?, last_sent_time = ?, is_approved = ?, history = ?, last_action_date = ?,
                                         email_drafts = ?, matched_segment = ?
                        WHERE id = ?
                    """, rows)
                    conn.commit()
                self.update_campaign_stats_unsafe(campaign_id)
        return len(rows)

    def clear_campaign_stopped(self, campaign_id: str):
        """Un-stop without starting: a stopped campaign given a scheduled start must be
        allowed to start by itself (the worker skips stopped campaigns)."""
        with self.lock:
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            st = campaign["campaign_status"]
            if not st.pop("stopped", None):
                return
            st.pop("stopped_at", None)
            with self._get_conn() as conn:
                conn.execute("UPDATE campaigns SET campaign_status = ? WHERE id = ?", (json.dumps(st), campaign_id))
                conn.commit()

    def set_campaign_stopped(self, campaign_id: str):
        """Stop = end the campaign: nothing more is sent (no first emails, no follow-ups),
        its scheduled start is cancelled and its mailboxes count as free again. Replies
        to what it already sent are still detected. Start un-stops it."""
        with self.lock:
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return
            st = campaign["campaign_status"]
            st["is_running"] = False
            st["stopped"] = True
            st["stopped_at"] = datetime.datetime.now().isoformat()
            campaign["start_date"] = None
            self.add_log_unsafe("INFO", "Campaign stopped: no more emails will be sent; its mailboxes are free.", None, campaign_id)
            with self._get_conn() as conn:
                conn.execute("UPDATE campaigns SET campaign_status = ?, start_date = NULL WHERE id = ?",
                             (json.dumps(st), campaign_id))
                conn.commit()

    def update_campaign_stats_unsafe(self, campaign_id: str):
        if campaign_id not in self.state["campaigns"]:
            return
        
        campaign = self.state["campaigns"][campaign_id]
        campaign["_stats_at"] = time.monotonic()
        leads = campaign.get("leads", [])
        total = len(leads)
        
        # Recalculate sent emails count by counting actual "sent" history items
        sent = sum(sum(1 for h in l.get("history", []) if "sent" in h.get("action", "").lower()) for l in leads)
        
        replies = sum(1 for l in leads if counts_as_replied(l))
        ooo = sum(1 for l in leads if l["status"] == "OOO")
        wrong_contact = sum(1 for l in leads if l["status"] == "Wrong_Contact")
        # people who got the first email (a restarted lead waiting again was emailed before)
        contacted = sum(1 for l in leads if l.get("last_sent_time")
                        or any(h.get("action") == "Email Sent (Initial)" for h in l.get("history") or []))
        interested = sum(1 for l in leads if l["status"] == "Interested")
        not_interested = sum(1 for l in leads if l["status"] == "Not_Interested")
        junk = sum(1 for l in leads if l["status"] in JUNK_STATUSES)
        
        if "campaign_status" not in campaign:
            campaign["campaign_status"] = {}
            
        campaign["campaign_status"].update({
            "total_leads": total,
            "total_sent": sent,
            "total_replies": replies,
            "total_ooo": ooo,
            "total_wrong_contact": wrong_contact,
            "total_contacted": contacted,
            "total_interested": interested,
            "total_not_interested": not_interested,
            "total_junk": junk
        })
        
        with self._get_conn() as conn:
            conn.execute("""
                UPDATE campaigns 
                SET campaign_status = ? 
                WHERE id = ?
            """, (json.dumps(campaign["campaign_status"]), campaign_id))
            conn.commit()

    def get_campaigns(self) -> List[Dict[str, Any]]:
        with self.lock:
            result = []
            now_m = time.monotonic()
            for cid, campaign in self.state.get("campaigns", {}).items():
                # every lead change already refreshes its own campaign's stats; a full recount
                # of all campaigns on every call (worker pass, every UI poll) was the slow part
                if "_stats_at" not in campaign or now_m - campaign["_stats_at"] > 15:
                    self.update_campaign_stats_unsafe(cid)
                leads = campaign.get("leads", [])
                stats = campaign.get("campaign_status", {})
                result.append({
                    "id": cid,
                    "name": campaign.get("name", "Unnamed Campaign"),
                    "created_at": campaign.get("created_at", datetime.datetime.now().isoformat()),
                    "size": len(leads),
                    "is_running": stats.get("is_running", False),
                    "stopped": bool(stats.get("stopped")),
                    "stopped_at": stats.get("stopped_at"),
                    "paused_at": stats.get("paused_at"),
                    "started_at": stats.get("started_at"),
                    "bounce_base": stats.get("bounce_base"),
                    "state": "running" if stats.get("is_running") else "stopped" if stats.get("stopped") else "paused",
                    "start_date": campaign.get("start_date"),
                    "total_sent": stats.get("total_sent", 0),
                    "total_replies": stats.get("total_replies", 0),
                    "total_ooo": stats.get("total_ooo", 0),
                    "total_wrong_contact": stats.get("total_wrong_contact", 0),
                    "total_contacted": stats.get("total_contacted", 0),
                    "total_interested": stats.get("total_interested", 0),
                    "total_not_interested": stats.get("total_not_interested", 0),
                    "total_junk": stats.get("total_junk", 0),
                    "campaign_type": campaign.get("campaign_type", "warmup"),
                    "allowed_emails": campaign.get("allowed_emails", ""),
                    "content_mode": campaign.get("content_mode", "customized"),
                    "selected_template_ids": campaign.get("selected_template_ids", []),
                    "schedule_timezone": campaign.get("schedule_timezone", "Asia/Kolkata"),
                    "schedule_from_minutes": campaign.get("schedule_from_minutes", 1110),
                    "schedule_to_minutes": campaign.get("schedule_to_minutes", 30),
                    "schedule_days": campaign.get("schedule_days", ["mon", "tue", "wed", "thu", "fri", "sat"])
                })
            result.sort(key=lambda x: x["created_at"])
            return result

    def create_campaign_unsafe(self, name: str, campaign_id: Optional[str] = None, start_date: Optional[str] = None, campaign_type: Optional[str] = "warmup") -> str:
        if not campaign_id:
            campaign_id = str(uuid.uuid4())
        
        self.state["campaigns"][campaign_id] = {
            "id": campaign_id,
            "name": name,
            "created_at": datetime.datetime.now().isoformat(),
            "start_date": start_date,
            "campaign_type": campaign_type or "warmup",
            "allowed_emails": "",
            "content_mode": "customized",
            "selected_template_ids": [],
            "schedule_timezone": "Asia/Kolkata",
            "schedule_from_minutes": 1110,
            "schedule_to_minutes": 30,
            "schedule_days": ["mon", "tue", "wed", "thu", "fri", "sat"],
            "leads": [],
            "logs": [],
            "campaign_status": {
                "is_running": False,
                "total_sent": 0,
                "total_replies": 0,
                "total_interested": 0,
                "total_not_interested": 0,
                "total_leads": 0,
                "total_junk": 0
            }
        }
        
        campaign = self.state["campaigns"][campaign_id]
        with self._get_conn() as conn:
            conn.execute("""
                INSERT INTO campaigns (id, name, created_at, campaign_status, start_date, campaign_type, allowed_emails)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (campaign_id, name, campaign["created_at"], json.dumps(campaign["campaign_status"]), start_date, campaign_type or "warmup", ""))
            conn.commit()

        self.add_log_unsafe("INFO", f"Campaign session '{name}' created ({campaign_type or 'warmup'}).", None, campaign_id)
        return campaign_id

    def create_campaign(self, name: str, start_date: Optional[str] = None, campaign_type: Optional[str] = "warmup") -> str:
        with self.lock:
            campaign_id = self.create_campaign_unsafe(name, start_date=start_date, campaign_type=campaign_type)
        return campaign_id

    def set_campaign_start_date(self, campaign_id: str, start_date: Optional[str]):
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id]["start_date"] = start_date
                with self._get_conn() as conn:
                    conn.execute("UPDATE campaigns SET start_date = ? WHERE id = ?", (start_date, campaign_id))
                    conn.commit()

    def set_campaign_allowed_emails(self, campaign_id: str, allowed_emails: str):
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id]["allowed_emails"] = allowed_emails
                with self._get_conn() as conn:
                    conn.execute("UPDATE campaigns SET allowed_emails = ? WHERE id = ?", (allowed_emails, campaign_id))
                    conn.commit()

    def set_campaign_content_mode(self, campaign_id: str, content_mode: str):
        """'customized' (default, uses Gemini), 'intent' (Gemini writes short emails
        from each lead's intent-signal columns) or 'generic' (free rule-based
        templates, zero API cost, for high-volume campaigns like the
        bizday.online 5000/day one)."""
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id]["content_mode"] = content_mode
                with self._get_conn() as conn:
                    conn.execute("UPDATE campaigns SET content_mode = ? WHERE id = ?", (content_mode, campaign_id))
                    conn.commit()

    def set_campaign_templates(self, campaign_id: str, template_ids: List[str]):
        """The specific subset of the user's saved email templates this
        'generic' campaign shuffles across. A campaign created before this
        feature existed (or one left with no selection) keeps an empty list
        here, which generate_generic_draft treats as "fall back to the
        original fixed template set" rather than as "send nothing."""
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id]["selected_template_ids"] = template_ids
                with self._get_conn() as conn:
                    conn.execute("UPDATE campaigns SET selected_template_ids = ? WHERE id = ?", (json.dumps(template_ids), campaign_id))
                    conn.commit()

    def set_campaign_schedule(self, campaign_id: str, timezone: str, from_minutes: int, to_minutes: int, days: List[str]):
        """This campaign's own send window -- timezone, from/to time (minutes
        since midnight in that timezone, may cross midnight), and which
        weekdays it's allowed to send on at all. Replaces the single global
        6:30 PM-12:30 AM IST / no-Sunday rule every campaign used to share;
        see _campaign_window_open in main.py for how this is read."""
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id].update({
                    "schedule_timezone": timezone,
                    "schedule_from_minutes": from_minutes,
                    "schedule_to_minutes": to_minutes,
                    "schedule_days": days,
                })
                with self._get_conn() as conn:
                    conn.execute(
                        "UPDATE campaigns SET schedule_timezone = ?, schedule_from_minutes = ?, schedule_to_minutes = ?, schedule_days = ? WHERE id = ?",
                        (timezone, from_minutes, to_minutes, json.dumps(days), campaign_id)
                    )
                    conn.commit()

    # --- Email templates (used by "generic" content-mode campaigns) --------
    # Own table, no relation to campaigns/leads beyond being referenced by id
    # in a campaign's selected_template_ids -- deleting a template does NOT
    # touch any campaign that already selected it (its id just stops
    # resolving; generate_generic_draft skips ids it can't find).

    _TEMPLATE_STAGES = ("initial", "followup1", "followup2", "followup3")

    def _template_row_to_dict(self, r) -> Dict[str, Any]:
        return {
            "id": r["id"],
            "label": r["label"],
            "created_at": r["created_at"],
            "initial_pitch": {"subject": r["initial_subject"] or "", "body": r["initial_body"] or ""},
            "follow_up_1": {"subject": r["followup1_subject"] or "", "body": r["followup1_body"] or ""},
            "follow_up_2": {"subject": r["followup2_subject"] or "", "body": r["followup2_body"] or ""},
            "follow_up_3": {"subject": r["followup3_subject"] or "", "body": r["followup3_body"] or ""},
            "add_signature": bool(r["add_signature"]) if "add_signature" in r.keys() and r["add_signature"] is not None else False,
            "add_logo": bool(r["add_logo"]) if "add_logo" in r.keys() and r["add_logo"] is not None else True,
        }

    def get_templates(self) -> List[Dict[str, Any]]:
        with self.lock:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM email_templates ORDER BY created_at")
                return [self._template_row_to_dict(r) for r in cursor.fetchall()]

    def get_templates_by_ids(self, template_ids: List[str]) -> List[Dict[str, Any]]:
        if not template_ids:
            return []
        with self.lock:
            with self._get_conn() as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                placeholders = ",".join("?" for _ in template_ids)
                cursor.execute(f"SELECT * FROM email_templates WHERE id IN ({placeholders})", template_ids)
                by_id = {r["id"]: self._template_row_to_dict(r) for r in cursor.fetchall()}
        # Preserve the campaign's own ordering/duplicates (not the SQL result order).
        return [by_id[tid] for tid in template_ids if tid in by_id]

    def set_template_options(self, template_id: str, add_signature: bool, add_logo: bool) -> None:
        with self.lock:
            with self._get_conn() as conn:
                conn.execute("UPDATE email_templates SET add_signature = ?, add_logo = ? WHERE id = ?",
                             (int(bool(add_signature)), int(bool(add_logo)), template_id))
                conn.commit()

    def create_template(self, label: str, stages: Dict[str, Dict[str, str]]) -> str:
        template_id = str(uuid.uuid4())
        with self.lock:
            with self._get_conn() as conn:
                conn.execute("""
                    INSERT INTO email_templates (
                        id, label, created_at,
                        initial_subject, initial_body,
                        followup1_subject, followup1_body,
                        followup2_subject, followup2_body,
                        followup3_subject, followup3_body
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    template_id, label, datetime.datetime.now().isoformat(),
                    stages.get("initial_pitch", {}).get("subject", ""), stages.get("initial_pitch", {}).get("body", ""),
                    stages.get("follow_up_1", {}).get("subject", ""), stages.get("follow_up_1", {}).get("body", ""),
                    stages.get("follow_up_2", {}).get("subject", ""), stages.get("follow_up_2", {}).get("body", ""),
                    stages.get("follow_up_3", {}).get("subject", ""), stages.get("follow_up_3", {}).get("body", ""),
                ))
                conn.commit()
        return template_id

    def update_template(self, template_id: str, label: str, stages: Dict[str, Dict[str, str]]) -> bool:
        with self.lock:
            with self._get_conn() as conn:
                cursor = conn.execute("""
                    UPDATE email_templates SET
                        label = ?,
                        initial_subject = ?, initial_body = ?,
                        followup1_subject = ?, followup1_body = ?,
                        followup2_subject = ?, followup2_body = ?,
                        followup3_subject = ?, followup3_body = ?
                    WHERE id = ?
                """, (
                    label,
                    stages.get("initial_pitch", {}).get("subject", ""), stages.get("initial_pitch", {}).get("body", ""),
                    stages.get("follow_up_1", {}).get("subject", ""), stages.get("follow_up_1", {}).get("body", ""),
                    stages.get("follow_up_2", {}).get("subject", ""), stages.get("follow_up_2", {}).get("body", ""),
                    stages.get("follow_up_3", {}).get("subject", ""), stages.get("follow_up_3", {}).get("body", ""),
                    template_id,
                ))
                conn.commit()
                return cursor.rowcount > 0

    def delete_template(self, template_id: str) -> bool:
        with self.lock:
            with self._get_conn() as conn:
                cursor = conn.execute("DELETE FROM email_templates WHERE id = ?", (template_id,))
                conn.commit()
                return cursor.rowcount > 0

    def set_campaign_type(self, campaign_id: str, campaign_type: str):
        with self.lock:
            if campaign_id in self.state["campaigns"]:
                self.state["campaigns"][campaign_id]["campaign_type"] = campaign_type
                with self._get_conn() as conn:
                    conn.execute("UPDATE campaigns SET campaign_type = ? WHERE id = ?", (campaign_type, campaign_id))
                    conn.commit()
                self.add_log_unsafe("INFO", f"Campaign '{self.state['campaigns'][campaign_id]['name']}' switched to '{campaign_type}' mode.", None, campaign_id)

    def set_active_campaign(self, campaign_id: str):
        with self.lock:
            if campaign_id in self.state.get("campaigns", {}):
                self.state["active_campaign_id"] = campaign_id
                self.add_log_unsafe("INFO", f"Switched active campaign to '{self.state['campaigns'][campaign_id]['name']}'.", None, campaign_id)
                
                with self._get_conn() as conn:
                    conn.execute("""
                        INSERT INTO settings (key, value)
                        VALUES ('active_campaign_id', ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """, (json.dumps(campaign_id),))
                    conn.commit()

    def delete_campaign(self, campaign_id: str):
        with self.lock:
            if campaign_id in self.state.get("campaigns", {}):
                campaign = self.state["campaigns"][campaign_id]
                self.preserve_historical_sends_before_clear_unsafe([campaign])
                name = campaign.get("name", "Unnamed")
                remembered = [((l.get("email") or "").lower().strip(), l.get("status"),
                               "replied" if l.get("status") in HUMAN_REPLY_STATUSES else "junk", name, datetime.datetime.now().isoformat())
                              for l in campaign.get("leads") or []
                              if l.get("email") and (l.get("status") in HUMAN_REPLY_STATUSES or l.get("status") in JUNK_STATUSES)]
                del self.state["campaigns"][campaign_id]
                
                if self.state.get("active_campaign_id") == campaign_id:
                    if self.state["campaigns"]:
                        self.state["active_campaign_id"] = next(iter(self.state["campaigns"].keys()))
                    else:
                        self.create_campaign_unsafe("Default Session", "default")
                        self.state["active_campaign_id"] = "default"
                
                self.add_log_unsafe("INFO", f"Campaign session '{name}' deleted.", None, self.state["active_campaign_id"])
                
                with self._get_conn() as conn:
                    if remembered:
                        conn.executemany("INSERT INTO remembered_contacts (email, status, kind, campaign_name, deleted_at) VALUES (?, ?, ?, ?, ?)", remembered)
                    conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
                    conn.execute("DELETE FROM campaign_upload_columns WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("DELETE FROM leads WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("DELETE FROM lead_upload_rows WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("DELETE FROM logs WHERE campaign_id = ?", (campaign_id,))
                    conn.execute("""
                        INSERT INTO settings (key, value)
                        VALUES ('active_campaign_id', ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """, (json.dumps(self.state["active_campaign_id"]),))
                    conn.commit()

    def get_remembered_contacts(self) -> List[tuple]:
        """[(email, status, kind, campaign_name)] from deleted campaigns (kind: replied / junk)."""
        try:
            with self._get_conn() as conn:
                return conn.execute("SELECT email, status, kind, campaign_name FROM remembered_contacts").fetchall()
        except Exception:
            return []

    def add_simulated_reply(self, lead_id: str, reply_body: str, campaign_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        lead_to_update = None
        with self.lock:
            if not campaign_id:
                campaign_id = self.find_campaign_id_for_lead(lead_id)
            if not campaign_id:
                return None
            
            campaign = self.state["campaigns"].get(campaign_id)
            if not campaign:
                return None
            
            for lead in campaign.get("leads", []):
                if lead["id"] == lead_id:
                    reply_entry = {
                        "timestamp": datetime.datetime.now().isoformat(),
                        "sender": lead["email"],
                        "body": reply_body
                    }
                    lead["replies"].append(reply_entry)
                    lead["status"] = "Replied"
                    lead["history"].append({
                        "timestamp": datetime.datetime.now().isoformat(),
                        "action": "Reply Received",
                        "details": f"Simulated message: \"{reply_body[:60]}...\""
                    })
                    lead_to_update = lead
                    self.add_log_unsafe("INFO", f"Simulated reply received from {lead['name']} ({lead['company']})", lead_id, campaign_id)
                    
                    with self._get_conn() as conn:
                        conn.execute("""
                            UPDATE leads 
                            SET replies = ?, status = ?, history = ?
                            WHERE id = ?
                        """, (json.dumps(lead["replies"]), lead["status"], json.dumps(lead["history"]), lead_id))
                        conn.commit()
                    break
            self.update_campaign_stats_unsafe(campaign_id)
        return lead_to_update

    def preserve_historical_sends_before_clear_unsafe(self, campaigns_list: list):
        import re
        settings = self.state.get("settings", {})
        historical_counts = settings.get("historical_send_counts", {})
        
        primary_email = (settings.get("sender_email") or settings.get("smtp_user") or "primary@example.com").lower().strip()
        
        for campaign in campaigns_list:
            campaign_type = campaign.get("campaign_type", "warmup")
            is_real_source = (campaign_type == "real" or "real" in campaign.get("name", "").lower() or "outreach" in campaign.get("name", "").lower())
            if is_real_source:
                # Real-outreach volume must never be folded into the warmup baseline --
                # only genuine warmup-campaign sends should count toward an account's
                # warmup progression, same rule as calculate_warmup_progress.
                continue

            leads = campaign.get("leads", [])
            for lead in leads:
                history = lead.get("history", [])
                for event in history:
                    action = event.get("action", "")
                    details = event.get("details", "")

                    if "Email Sent" in action:
                        match = re.search(r"\(Sender:\s*([^\s)]+)\)", details)
                        if match:
                            sender_email = match.group(1).strip().lower()
                        else:
                            acc_id = lead.get("sender_account_id")
                            if acc_id == "primary":
                                sender_email = primary_email
                            elif acc_id:
                                accounts = settings.get("sender_accounts", [])
                                acc = next((a for a in accounts if a.get("id") == acc_id), None)
                                if acc:
                                    sender_email = (acc.get("email") or acc.get("smtp_user") or acc_id).lower().strip()
                                else:
                                    sender_email = acc_id.lower().strip()
                            else:
                                sender_email = primary_email

                        if sender_email in {"primary@example.com", "rota@example.com", "rotb@example.com"}:
                            continue

                        historical_counts[sender_email] = historical_counts.get(sender_email, 0) + 1
                        
        settings["historical_send_counts"] = historical_counts
        
        # Save to database
        with self._get_conn() as conn:
            conn.execute("""
                INSERT INTO settings (key, value)
                VALUES ('historical_send_counts', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (json.dumps(historical_counts),))
            conn.commit()

    def reset_warmup_stats(self):
        with self.lock:
            # 1. Clear historical_send_counts in memory and DB
            settings = self.state.get("settings", {})
            if "historical_send_counts" in settings:
                settings["historical_send_counts"] = {}
            with self._get_conn() as conn:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('historical_send_counts', '{}')")
                
                # 2. Reset all leads in all campaigns back to Pending
                conn.execute("""
                    UPDATE leads 
                    SET status = 'Pending', 
                        sequence_step = 0, 
                        last_sent_time = NULL, 
                        history = '[]', 
                        replies = '[]', 
                        last_action_date = NULL
                """)
                
                # 3. Reset campaign status in DB
                for c_id, campaign in self.state.get("campaigns", {}).items():
                    campaign["campaign_status"] = {
                        "is_running": False,
                        "total_sent": 0,
                        "total_replies": 0,
                        "total_interested": 0,
                        "total_not_interested": 0,
                        "total_leads": len(campaign.get("leads", [])),
                        "total_junk": 0
                    }
                    conn.execute("""
                        UPDATE campaigns 
                        SET campaign_status = ? 
                        WHERE id = ?
                    """, (json.dumps(campaign["campaign_status"]), c_id))
                    
                conn.commit()
                
            # 4. Reset campaigns in memory
            for c_id, campaign in self.state.get("campaigns", {}).items():
                for lead in campaign.get("leads", []):
                    lead["status"] = "Pending"
                    lead["sequence_step"] = 0
                    lead["last_sent_time"] = None
                    lead["history"] = []
                    lead["replies"] = []
                    lead["last_action_date"] = None



# ---------------------------------------------------------------------------
# Provider delivery events (SMTP2GO / SendGrid / Brevo / Mailgun / SES)
# ---------------------------------------------------------------------------

def add_provider_events(self, events: list) -> list:
    """Stores events; returns only the ones not seen before."""
    new = []
    now = datetime.datetime.utcnow().isoformat()
    with self._get_conn() as conn:
        for e in events:
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO provider_events (key, account_id, provider, event, recipient, subject, ts, "
                    "detail, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (e["key"], e.get("account_id"), e.get("provider"), e.get("event"), (e.get("recipient") or "").lower(),
                     e.get("subject") or "", e.get("ts") or now, (e.get("detail") or "")[:500], now))
                if cur.rowcount:
                    e = dict(e)
                    e["row_id"] = cur.lastrowid
                    new.append(e)
            except Exception as err:
                print(f"provider event insert failed: {err}", flush=True)
        conn.commit()
    return new


def mark_provider_event(self, row_id: int, lead_id: str = None, campaign_id: str = None, applied: int = 0):
    with self._get_conn() as conn:
        conn.execute("UPDATE provider_events SET lead_id=?, campaign_id=?, applied=? WHERE id=?",
                     (lead_id, campaign_id, applied, row_id))
        conn.commit()


def list_provider_events(self, event: str = None, days: int = 30, search: str = "", limit: int = 2000) -> list:
    since = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).isoformat()
    sql = "SELECT * FROM provider_events WHERE ts >= ?"
    args = [since]
    if event:
        sql += " AND event = ?"
        args.append(event)
    if search:
        sql += " AND (recipient LIKE ? OR subject LIKE ?)"
        args += [f"%{search.lower()}%", f"%{search}%"]
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(limit)
    with self._get_conn() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def provider_event_counts(self, days: int = 30) -> dict:
    since = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).isoformat()
    with self._get_conn() as conn:
        rows = conn.execute("SELECT account_id, event, COUNT(*) FROM provider_events WHERE ts >= ? "
                            "GROUP BY account_id, event", (since,)).fetchall()
    out = {}
    for account_id, event, n in rows:
        out.setdefault(account_id or "", {})[event] = n
    return out


for _fn in (add_provider_events, mark_provider_event, list_provider_events, provider_event_counts):
    setattr(LeadManager, _fn.__name__, _fn)
