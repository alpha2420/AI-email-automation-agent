"""Adds the five "Cold Email Templates - Medical Devices" sequences to the template library
as medical-device-1 ... medical-device-5.

    python3 add_medical_device_templates.py

Safe while the agent is running: templates are read straight from the database (no cache).
A label that already exists is updated to this wording, so running it again never adds duplicates.
The signature is not in the bodies: every email ends with [Sender Name], which the agent
replaces with "Best," + the sending mailbox's name, title and phone.
"""
import datetime
import os
import sqlite3
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(os.getenv("DATA_DIR") or os.path.join(HERE, "..", "db"), "campaign_state.db")

S = "[Sender Name]"

TEMPLATES = [
    ("medical-device-1", [
        ("Buyer contacts for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Most small device teams lose weeks finding the right people at hospitals, clinics and distributors before a "
         "sales conversation even starts.\n\n"
         "go4database provides verified B2B contacts (procurement heads, department leaders, distributors) filtered by "
         "title, specialty and country across the USA, EU and China.\n\n"
         "Would a sample of contacts matching {{CompanyName}}'s ideal buyer be useful?\n\n" + S),
        ("Re: Buyer contacts for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Quick follow-up. If you share your device category and target region, I can pull a few sample contacts so "
         "you can judge the quality yourself.\n\n"
         "Worth a look?\n\n" + S),
        ("Re: Buyer contacts for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Teams like {{CompanyName}} usually use our data for one of three things: launching a new device, opening a "
         "new territory, or building pipeline.\n\n"
         "Which of those is closest to your plans this quarter?\n\n" + S),
        ("Should I close this out?",
         "Hi {{FirstName}},\n\n"
         "I haven't heard back, so I'll assume buyer data isn't a priority for {{CompanyName}} right now.\n\n"
         "If that changes, reply and I'll send a sample list the same day.\n\n" + S),
    ]),
    ("medical-device-2", [
        ("Bounce rates at {{CompanyName}}?",
         "Hi {{FirstName}},\n\n"
         "Outdated contact lists do two kinds of damage: they waste campaign budget, and a high bounce rate hurts "
         "your sending domain for every campaign after.\n\n"
         "go4database contacts are email-verified before delivery, covering device-industry buyers and influencers "
         "across the USA, EU and China.\n\n"
         "I can send a small sample you can run through your own verifier. Want me to?\n\n" + S),
        ("Re: Bounce rates at {{CompanyName}}?",
         "Hi {{FirstName}},\n\n"
         "Following up on my note. The easiest way to judge data quality is to test it, so I can send a sample "
         "file you can check against whatever tool you already use.\n\n"
         "Shall I send it over?\n\n" + S),
        ("Re: Bounce rates at {{CompanyName}}?",
         "Hi {{FirstName}},\n\n"
         "One more thought. Each record includes title, company, country and verified email, so your team can segment "
         "by role before the first send.\n\n"
         "Which roles matter most for {{CompanyName}}: procurement, clinical leads or distributors?\n\n" + S),
        ("Last note from me",
         "Hi {{FirstName}},\n\n"
         "I'll stop here so I don't fill your inbox. If clean contact data becomes a priority for {{CompanyName}}, "
         "reply any time and I'll send a sample the same day.\n\n" + S),
    ]),
    ("medical-device-3", [
        ("Opening new markets for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Entering a new region is hard when you don't yet know who buys, who recommends and who distributes.\n\n"
         "go4database maintains B2B contact data for healthcare buyers, distributors and clinic decision-makers in the "
         "USA, EU and China, segmented by country and role.\n\n"
         "Is {{CompanyName}} looking at a new territory this year? I can send sample contacts for it.\n\n" + S),
        ("Re: Opening new markets for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Just checking in. Tell me which country or region you're prioritizing, and I'll share a sample of "
         "distributors and buyers there so you can see what's available.\n\n"
         "Which market is first on your list?\n\n" + S),
        ("Re: Opening new markets for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "For smaller device companies, a distributor or reseller network often opens a region faster than direct "
         "sales. Our data can be filtered for exactly those partners.\n\n"
         "Would a distributor-focused sample be useful for {{CompanyName}}?\n\n" + S),
        ("Closing the loop",
         "Hi {{FirstName}},\n\n"
         "Since I haven't heard back, I'll assume regional expansion isn't a focus for {{CompanyName}} at the "
         "moment.\n\n"
         "If it becomes one, reply and I'll send a sample for your target market.\n\n" + S),
    ]),
    ("medical-device-4", [
        ("Where {{CompanyName}}'s reps spend their time",
         "Hi {{FirstName}},\n\n"
         "In most small sales teams, reps spend a large share of their week researching contacts instead of talking "
         "to them.\n\n"
         "go4database delivers ready-to-use buyer lists for device companies (name, title, company, verified email) so "
         "your team can start outreach on day one instead of building lists by hand.\n\n"
         "Open to seeing a sample built around your target accounts?\n\n" + S),
        ("Re: Where {{CompanyName}}'s reps spend their time",
         "Hi {{FirstName}},\n\n"
         "Following up. Lists can be delivered as a CSV ready to import into your CRM or sequencing tool, so there's "
         "no extra formatting work for your team.\n\n"
         "Want me to put together a sample?\n\n" + S),
        ("Re: Where {{CompanyName}}'s reps spend their time",
         "Hi {{FirstName}},\n\n"
         "A quick question: how many hours a week does your team spend finding contacts? If it's more than a few, a "
         "ready-made list could save real time.\n\n"
         "Happy to send a test batch so you can compare.\n\n" + S),
        ("Parting note",
         "Hi {{FirstName}},\n\n"
         "I'll leave it here. If {{CompanyName}} ever wants to give reps more selling time with ready-made lists, "
         "reply to this thread and I'll take it from there.\n\n" + S),
    ]),
    ("medical-device-5", [
        ("Sample contact list for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "I'm reaching out from go4database. We build B2B contact databases covering device-industry buyers, "
         "distributors and healthcare decision-makers in the USA, EU and China.\n\n"
         "I'd like to send {{CompanyName}} a sample list matched to your target customers, so you can judge the "
         "quality before deciding anything.\n\n"
         "Should I send it? Just reply with your target region and job titles.\n\n" + S),
        ("Re: Sample contact list for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "Just bumping this up. All I need to prepare the sample is your target region and the job titles you want "
         "to reach.\n\n"
         "Shall I put it together?\n\n" + S),
        ("Re: Sample contact list for {{CompanyName}}",
         "Hi {{FirstName}},\n\n"
         "If it's easier, just reply with one word: USA, EU or China. I'll send a sample for that market and you can "
         "decide from there.\n\n"
         "No call needed.\n\n" + S),
        ("Is this a no for now?",
         "Hi {{FirstName}},\n\n"
         "I'll take the silence as a not-right-now and won't email again about this. If {{CompanyName}} needs fresh "
         "buyer contacts later, the sample offer stands.\n\n" + S),
    ]),
]


def main():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    try:
        existing = {r[0] for r in conn.execute("SELECT label FROM email_templates")}
        for label, stages in TEMPLATES:
            flat = [x for subject_body in stages for x in subject_body]
            if label in existing:
                with conn:
                    conn.execute("""UPDATE email_templates SET initial_subject=?, initial_body=?,
                                        followup1_subject=?, followup1_body=?, followup2_subject=?, followup2_body=?,
                                        followup3_subject=?, followup3_body=? WHERE label=?""", (*flat, label))
                print(f"updated {label}")
                continue
            with conn:
                conn.execute("""INSERT INTO email_templates (id, label, created_at,
                                    initial_subject, initial_body, followup1_subject, followup1_body,
                                    followup2_subject, followup2_body, followup3_subject, followup3_body)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                             (str(uuid.uuid4()), label, datetime.datetime.now().isoformat(), *flat))
            print(f"added {label}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
