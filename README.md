# AI Email Automation Agent

A self-hosted cold-email outreach tool with a web dashboard. You upload a lead
list, it writes an email sequence for each lead (with Google Gemini or from your
own templates), sends it through a rotating set of mailboxes, reads the replies
and sorts them so people can follow up.

It is built around Go4Database's own sales outreach: the default persona,
intent playbook and built-in templates describe Go4Database's offers.

- **Backend:** Python, FastAPI, SQLite
- **Frontend:** plain HTML, CSS and JavaScript, served by the backend (no build step)
- **AI:** Google Gemini

## What it does

**Campaigns**
- Imports leads from CSV, Excel (`.xls`, `.xlsx`) or pasted tables.
- Writes emails in one of four content modes:

  | Mode | How emails are written |
  |---|---|
  | `customized` | Gemini writes a sequence for each lead (default) |
  | `intent` | Gemini writes a short email around the lead's strongest buying signal |
  | `remarks` | The sequence is written around the lead's remark column |
  | `generic` | Uses your saved templates |

- Sends on a schedule per campaign: timezone, hours and days. The default is
  18:30–00:30 India time, Monday to Saturday.
- Spreads sending over several mailboxes, with daily limits and random delays.
- Sends follow-ups, and adds a one-click unsubscribe link to the email headers.

**Replies**
- Checks mailboxes over IMAP, or through the Zoho Mail API where IMAP is off.
- Sorts replies into groups such as interested, out of office, bounced or not interested.
- Translates replies that are not in English.
- Can send automatic answers, and can hand qualified leads to an external sales
  system through a URL and shared secret.

**Mailbox health**
- **Warmup:** your own mailboxes email each other, slowly increasing volume. Off by default.
- **Spam Monitor:** checks domain blocklists and SPF, DKIM and DMARC records.
- **Deliverability and inbox tests:** show whether emails land in Inbox or Spam.
- **Email Verification:** tests a list of addresses before you use it.
- **Delivery tracking:** SMTP2GO, SendGrid, Brevo, Mailgun and Amazon SES.

## Setup

Python 3.12 is the version this README was tested with. Several modules are
written to stay compatible with Python 3.9.

```bash
cd backend
python3 -m venv ../.venv
source ../.venv/bin/activate        # Windows: ..\.venv\Scripts\activate
pip install -r requirements.txt

export ADMIN_EMAIL="you@example.com"
export ADMIN_INITIAL_PASSWORD="choose-a-strong-password"
export GEMINI_API_KEY="your-key"

uvicorn main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000> and log in.

- The admin user is created the first time the app starts with an empty
  database. Changing `ADMIN_EMAIL` or `ADMIN_INITIAL_PASSWORD` later has no effect
  on that user.
- Without `ADMIN_EMAIL`, the login is `admin@admin.com`. Without
  `ADMIN_INITIAL_PASSWORD`, a random one-time password is printed in the startup log.
- **The app does not read `.env` files.** Set variables in the shell or in your
  process manager. To use a `.env` file, add `--env-file ../.env` to the `uvicorn`
  command. `HOST` and `PORT` in `.env.example` are not used by the code; pass
  `--host` and `--port` instead.

## How to use it

1. **Mailboxes → Settings:** add the Gemini key if you did not set it above, and
   your main mailbox.
2. **Mailboxes → Mailboxes:** add more sending mailboxes and test them. For
   Microsoft 365, follow [microsoft_365_smtp_setup.md](microsoft_365_smtp_setup.md).
3. **Campaigns → New Campaign:** upload leads, choose the content mode and set the schedule.
4. **Campaigns → Leads** and **Email Editor:** review the leads and drafts.
5. **Campaigns → Campaigns:** start, pause or stop the campaign. Once started, it
   sends real email whenever its schedule is open.
6. **Replies & Alerts:** read and work through replies.

### Lead file columns

An email column is required: `email`, `personal_email`, `email_address` or `e-mail`.
If both exist, `personal_email` is used. Other recognised columns include:

- Name: `first_name` and `last_name`, or `full_name` / `name`
- Company: `company_name` / `company`, `company_size`, `industry`
- Role: `job_title` / `title`, `seniority_level`, `functional_level`
- Context: `notes`, `keywords`, `headline`

### User roles

`Admin` can manage everything. `Sales Rep` has a limited view. Add users in Settings.

## Settings

### Environment variables

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Gemini key for a new database. Can also be set in the dashboard |
| `ADMIN_EMAIL` | First admin's login. Default `admin@admin.com` |
| `ADMIN_INITIAL_PASSWORD` | First admin's password. Random if not set |
| `ADMIN_INITIAL_PASSWORD_HASH` | Same, as a bcrypt hash. Takes priority over the plain password |
| `DATA_DIR` | Folder for all databases. Default is `db/` in the project root |
| `URL_PREFIX` | Subpath when served behind a proxy, for example `/AI-email-automation-agent` |
| `OAUTH_REDIRECT_BASE` | Shared return address for Google and Microsoft sign-in |

These are only needed when the app runs as part of a larger, multi-customer
platform that is not in this repository: `SOLUTION_NAME`, `WORKSPACE_SLUG`,
`CONTROL_SECRET`, `PLATFORM_URL`, `PLATFORM_ADMIN_API`, `PLATFORM_ADMIN_KEY`,
`PLATFORM_PUBLIC_ORIGIN`, `POOL_API`, `POOL_INSTANCE`, `POOL_SECRET`.

### Dashboard defaults

| Setting | Default |
|---|---|
| SMTP server | `smtp.gmail.com:587` |
| Daily limit | 50 emails |
| Delay between emails | 5–15 seconds |
| Automation mode | Off |
| Mailbox warmup | Off |

## Data

Everything is stored in SQLite files in `db/` (or `DATA_DIR`). `campaign_state.db`
is the main one: campaigns, leads, users and settings, **including mailbox
passwords and API keys**. Keep this folder private, back it up, and never commit
it. `.gitignore` already excludes it.

## Deployment

The repository has no Dockerfile, service file or proxy configuration. What the
code expects:

- **Run one process only.** Login sessions, campaign state and the background
  workers live in memory, so do not use `--workers` with more than one.
- **Start it from `backend/`** with `uvicorn main:app`, under a process manager
  such as systemd. `assign_free_mailboxes.py --apply` expects the service to be
  called `go4-email-agent`.
- **Use HTTPS** through a reverse proxy. To serve it under a subpath, set
  `URL_PREFIX` and have the proxy pass the prefix through unchanged.
- **For Google or Microsoft sign-in**, forward `X-Forwarded-Proto` and
  `X-Forwarded-Host`, then register the redirect address shown in the dashboard.
- **Frontend location:** if `frontend/` does not exist, the app looks for `public_html/`.
- **Check the unsubscribe address.** Unsubscribe links use the saved setting
  `public_base_url`, then `oauth_public_base`, then `https://go4database.in`.
  `URL_PREFIX` is added automatically. If you host the app on another domain, set
  `public_base_url` through `POST /api/settings`; the dashboard has no field for it.
- **Put `DATA_DIR` on persistent storage**, outside the code folder.

## Maintenance scripts

Run these from `backend/`. Each file's header explains its options.

| Script | Purpose |
|---|---|
| `scan_campaign_replies.py` | Finds replies the live checker missed. Read-only |
| `apply_scan_results.py` | Applies that scan to lead statuses |
| `explain_replies.py` | Shows why leads are marked interested. Read-only |
| `assign_free_mailboxes.py` | Gives campaigns free, healthy mailboxes |
| `import_sender_passwords.py` | Updates mailbox passwords from a CSV |
| `add_medical_device_templates.py` | Adds five medical-device templates |
| `reclassify_nurture.py`, `repair_delay_junk.py` | One-off data repairs |

`apply_scan_results.py`, `assign_free_mailboxes.py`, `reclassify_nurture.py` and
`repair_delay_junk.py` only show what would change until you add `--apply`. Stop
the app before running anything that writes lead or mailbox data, because the
running app keeps its own copy in memory and can overwrite the change.

The four scripts in the project root (`check_latest_inbox.py`,
`check_latest_logs.py`, `get_msg_details.py`, `list_campaign_ids.py`) read the old
`campaign_state.json` format and do not work with the current database.

## Project layout

```
backend/
  main.py               API routes and background workers
  agent_logic.py        Email writing and reply classification
  lead_manager.py       Database, campaigns, leads, users, settings
  warmup_network.py     Mailbox warmup and health checks
  mail_auth.py          Google and Microsoft sign-in for mailboxes
  ...                   One module per feature; see the header of each file
frontend/               Dashboard (index.html, app.js, styles.css)
static/                 Logo used in emails
```

## Troubleshooting

For mailbox logins, DNS records and common mail errors, see the
[mailbox setup guide](frontend/help/mailbox-setup-guide.pdf), also linked from the
Mailboxes page.

| Problem | What to check |
|---|---|
| Do not know the admin password | On first start, look for the `[SECURITY] Empty database` line in the log |
| Logged out after a restart | Expected: sessions are kept in memory |
| Campaign is running but nothing is sent | The schedule may be closed, or the daily limits reached. Check the campaign's hours, days and timezone |
| "No Gemini API key configured in Settings." | Add the key in Settings |
| "Unsupported file format" | Upload `.csv`, `.xls` or `.xlsx` |
| "No leads with valid email addresses found." | Check the email column name and its values |
| Microsoft 365 login fails | Follow [microsoft_365_smtp_setup.md](microsoft_365_smtp_setup.md) |
| Zoho replies are not found | If IMAP is off for the organisation, connect the mailbox to the Zoho Mail API |

## Tests

There is no automated test suite. `inbox_test.py` and `reply_test.py` are app
features that send real test emails, not unit tests.
