import os
import json
import re
from typing import Dict, Any, Tuple, Optional, List
import requests
import google.generativeai as genai


def generate_content_no_thinking(model_name: str, prompt: str, api_key: str, usage_sink: Optional[list] = None) -> str:
    """
    Calls the Gemini REST API directly with thinkingBudget=0. The installed
    google-generativeai SDK predates Gemini 2.5's thinking config and rejects
    it as an unknown GenerationConfig field, so this bypasses the SDK for
    calls where thinking tokens (billed as output, often 2-3x the visible
    output) aren't worth the cost for a straightforward drafting task.

    usage_sink: if given, one {"model_name", "prompt_tokens", "output_tokens"}
    dict is appended to it on success, for callers that want to log Gemini
    cost -- optional so existing callers are unaffected.
    """
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    resp = requests.post(
        url,
        params={"key": api_key},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}},
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "Gemini API error"))
    if usage_sink is not None:
        try:
            um = data.get("usageMetadata", {})
            usage_sink.append({
                "model_name": model_name,
                "prompt_tokens": um.get("promptTokenCount"),
                "output_tokens": um.get("candidatesTokenCount"),
            })
        except Exception:
            pass
    return data["candidates"][0]["content"]["parts"][0]["text"]


def generate_content_no_thinking_with_fallback(prompt: str, api_key: str, usage_sink: Optional[list] = None) -> str:
    """
    Tries generate_content_no_thinking across a few models in order, "-latest"
    alias first. Pinned versions get individually retired by Google over time
    (confirmed dead here: gemini-2.5-flash 404s as "no longer available to new
    users") while an alias survives on its own since Google repoints it.
    """
    last_err = None
    for model_name in ("gemini-flash-latest", "gemini-2.5-flash", "gemini-pro-latest"):
        try:
            return generate_content_no_thinking(model_name, prompt, api_key, usage_sink=usage_sink)
        except Exception as e:
            last_err = e
    raise last_err

# Predefined Go4Database Offer Lists and descriptions
OFFERS = {
    "B2B Tech Buyers Contact List": {
        "description": "A verified database of 50M+ B2B decision makers, IT managers, CTOs, and tech buyers in the US, Europe, and Asia. Includes verified business emails and LinkedIn URLs.",
        "usecase": "To target IT leaders, software buyers, and technology decision makers directly without wasting ad spend.",
        "pain_points": ["Low outbound conversion rates", "Outdated business contacts", "Difficulty reaching technical decision makers"]
    },
    "US Real Estate Agent & Broker Database": {
        "description": "Comprehensive list of 2.1M+ licensed real estate agents, brokers, and realtors across the US, complete with verified business emails, LinkedIn profiles, and license statuses.",
        "usecase": "To market mortgage services, home improvement, property staging, or local marketing agencies to high-velocity agents.",
        "pain_points": ["Finding active local real estate leads", "High cost of Zillow/Redfin leads", "Reaching individual independent brokers"]
    },
    "Retail & E-commerce CXOs Directory": {
        "description": "Direct contact email database for founders, directors, and head-of-e-commerce professionals at 450,000+ online stores and physical retail brands globally.",
        "usecase": "To offer logistics, shipping solutions, design services, or e-commerce software to scaling brands.",
        "pain_points": ["Bouncing marketing emails to e-commerce brands", "Unable to pitch logistics/warehousing partners", "Gatekeepers blocking brand founders"]
    },
    "VC-backed Startups & Founders List": {
        "description": "Curated email directory of 120,000+ VC-funded and high-growth startup founders, C-level executives, and their early team members.",
        "usecase": "To sell dev services, agency packages, SaaS, or financial/legal consulting directly to funded founders looking to scale rapidly.",
        "pain_points": ["Missing key windows of startup funding cycles", "Inability to reach founders before they hire", "Slow B2B growth loops"]
    },
    "Active Job Seekers & Professionals Database": {
        "description": "Talent pool of 12M+ active job seekers, resumes, and candidate contacts matching high-demand industries like Tech, Finance, Engineering, and Healthcare. Includes verified emails and social coordinates.",
        "usecase": "To source talent directly, save on recruiting costs, and build a pipeline for staffing agency clients.",
        "pain_points": ["Extremely high LinkedIn Recruiter license costs", "Slow candidate sourcing", "Unresponsive candidates on public boards"]
    },
    "Local Healthcare & Medical Clinics Directory": {
        "description": "Directory of 650,000+ dentists, chiropractors, physical therapists, general practice clinics, and healthcare offices in the US and Canada. Includes verified emails.",
        "usecase": "To pitch medical supply vendors, specialized clinic software, billing systems, or local search marketing services.",
        "pain_points": ["Healthcare gatekeepers", "Finding verified contact channels", "Difficulty navigating clinic structures"]
    },
    "Custom B2B List Enrichment Service": {
        "description": "Go4Database's custom crawling and data appending service that updates name, business email addresses, and socials for any list of accounts or outdated contacts.",
        "usecase": "To clean and reactivate cold databases, reduce CRM bounce rates, and enrich missing lead details.",
        "pain_points": ["High bounce rates in email campaigns", "Outdated records in CRM", "Missing direct contact channels"]
    }
}

def analyze_and_draft_fallback(lead: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """
    Fallback rule-based lead analyzer and email compiler in case Gemini API key is missing or invalid.
    Uses the 5 approved strategies, enforces the < 60 words rule, and cites 2-3% bounce rate.
    """
    industry = lead.get("industry", "").lower()
    title = lead.get("title", "").lower()
    company = lead.get("company", "your company")
    name_parts = (lead.get("name") or "there").split()
    first_name = name_parts[0] if name_parts else "there"
    notes = lead.get("notes", "").lower()
    icp_tags = lead.get("icp_tags", "").lower()

    # Rule matching to select strategy
    if any(x in industry or x in notes or x in icp_tags for x in ["saas", "software", "tech", "it", "developer"]):
        matched_offer = "B2B Tech Buyers Contact List"
        icp_fit = "B2B Software & IT Services Provider"
        branch = "Sales & Tech Partnerships"
        strategy = "competitor_comparison"
    elif any(x in industry or x in notes or x in icp_tags for x in ["real estate", "realtor", "property", "mortgage", "housing"]):
        matched_offer = "US Real Estate Agent & Broker Database"
        icp_fit = "Real Estate Services & Broker Marketing"
        branch = "Marketing & Partnerships"
        strategy = "case_study"
    elif any(x in industry or x in notes or x in icp_tags for x in ["retail", "ecommerce", "brand", "shop", "apparel", "store"]):
        matched_offer = "Retail & E-commerce CXOs Directory"
        icp_fit = "Direct-to-Consumer (D2C) & Retail"
        branch = "Growth & Marketing"
        strategy = "case_study"
    elif any(x in notes or x in icp_tags for x in ["hiring", "hired", "expansion", "expand", "new sector", "launch"]):
        matched_offer = "Custom B2B List Enrichment Service"
        icp_fit = "Expanding Enterprise Outreach"
        branch = "Founders Office / Business Development"
        strategy = "trigger_event"
    elif any(x in industry or x in notes or x in icp_tags for x in ["startup", "founder", "funded", "venture"]):
        matched_offer = "VC-backed Startups & Founders List"
        icp_fit = "High-Growth Startup"
        branch = "Founder's Office"
        strategy = "personalized_research"
    else:
        matched_offer = "Custom B2B List Enrichment Service"
        icp_fit = "B2B Professional Services & Consulting"
        branch = "Outbound Sales Development"
        strategy = "problem_solution"

    offer_info = OFFERS[matched_offer]
    pain_point = offer_info["pain_points"][0]
    usecase = offer_info["usecase"]

    # Calculate dynamic mock score (0-100)
    score = 50
    if any(x in title for x in ["ceo", "founder", "president", "chief"]):
        score += 25
    elif any(x in title for x in ["vp", "vice president", "director", "head"]):
        score += 20
    elif any(x in title for x in ["manager", "lead"]):
        score += 10
    else:
        score += 5
        
    comp_size_str = lead.get("company_size", "").strip()
    try:
        size_digits = re.findall(r'\d+', comp_size_str)
        if size_digits:
            size_val = int(size_digits[0])
            if 1 <= size_val <= 10:
                score += 5
            elif 11 <= size_val <= 50:
                score += 10
            elif 51 <= size_val <= 200:
                score += 15
            elif 201 <= size_val <= 500:
                score += 20
            else:
                score += 10
        else:
            if any(x in comp_size_str for x in ["1-10", "1-5", "6-10"]):
                score += 5
            elif "11-50" in comp_size_str:
                score += 10
            elif "51-200" in comp_size_str:
                score += 15
            elif "201-500" in comp_size_str:
                score += 20
            else:
                score += 5
    except Exception:
        score += 5

    if matched_offer != "Custom B2B List Enrichment Service":
        score += 10
    else:
        score += 5

    location = lead.get("location", "").lower()
    if any(x in location for x in ["united states", "us", "uk", "canada", "london", "york", "california", "texas"]):
        score += 5
    else:
        score += 2

    email = lead.get("email", "")
    variation = sum(ord(c) for c in email) % 10
    score += variation
    score = min(score, 100)

    matched_segment = {
        "icp_fit": icp_fit,
        "branch_target": branch,
        "pain_point": pain_point,
        "go4db_offer": matched_offer,
        "data_usecase": usecase,
        "personalization_source": "fallback"
    }

    # Draft emails based on selected strategy
    drafts = {}
    
    if strategy == "problem_solution":
        drafts["initial_pitch"] = {
            "subject": f"Fix bounce rates for {company}?",
            "body": f"Hi {first_name},\n\nOutbound campaigns fail when contact data decays and emails bounce.\n\nAt Go4Database, we provide clean B2B email lists, keeping bounce rates under 2-3% to protect your sender score.\n\nWant to test a free sample of 15 contacts matching your ICP?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_1"] = {
            "subject": f"Fix bounce rates for {company}?",
            "body": f"Hi {first_name},\n\nChecking back on this. Would a custom sample list of 15 target emails help you test our 2-3% bounce rate guarantee?\n\nLet me know if you'd like to check them out.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_2"] = {
            "subject": f"Fix bounce rates for {company}?",
            "body": f"Hi {first_name},\n\nDid you have a chance to look at this? Deliverability is critical. I can pull a sample segment for {company} today.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_3"] = {
            "subject": f"Closing the loop / {company}",
            "body": f"Hi {first_name},\n\nSince I haven't heard back, I'll assume email deliverability isn't a priority for {company} right now.\n\nFeel free to reach out down the road if that changes.\n\nBest,\n[Sender Name]"
        }

    elif strategy == "competitor_comparison":
        drafts["initial_pitch"] = {
            "subject": f"flexible email list options for {company}",
            "body": f"Hi {first_name},\n\nMost B2B databases force you to buy expensive platform seats.\n\nAt Go4Database, we simply deliver verified, custom email lists matching your target criteria. You only pay for active contacts.\n\nCould I run a custom query for {company} this week?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_1"] = {
            "subject": f"flexible email list options for {company}",
            "body": f"Hi {first_name},\n\nChecking back. If you are currently locked into seat-based licenses with other databases, we can export target verified lists directly to save your budget.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_2"] = {
            "subject": f"flexible email list options for {company}",
            "body": f"Hi {first_name},\n\nJust checking in. If you have a target list of accounts you want to enrich, I can append active, verified emails today.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_3"] = {
            "subject": f"Closing the loop / {company}",
            "body": f"Hi {first_name},\n\nClosing the loop on this. Let me know if you ever want to compare our flexible pricing against seat-based alternatives.\n\nBest,\n[Sender Name]"
        }

    elif strategy == "trigger_event":
        target_industry = lead.get("industry") or "target"
        drafts["initial_pitch"] = {
            "subject": f"Sourcing {target_industry} contacts for {company}",
            "body": f"Hi {first_name},\n\nSaw {company} is expanding focus to target the {target_industry} sector.\n\nWe just refreshed our database and have verified emails of decision-makers in this space. Can I send you 15 sample leads to test?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_1"] = {
            "subject": f"Sourcing {target_industry} contacts for {company}",
            "body": f"Hi {first_name},\n\nFollowing up. Sourcing verified emails is the fastest way to seed this new market and build outbound pipeline.\n\nLet me know if you want the 15 samples.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_2"] = {
            "subject": f"Sourcing {target_industry} contacts for {company}",
            "body": f"Hi {first_name},\n\nDid you get a chance to check my note? I can customize the sample to match your exact size and location filters.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_3"] = {
            "subject": f"Closing the loop / {company}",
            "body": f"Hi {first_name},\n\nSince you are likely busy with the vertical expansion, I'll close the loop here. Feel free to ping if you need verified emails down the road.\n\nBest,\n[Sender Name]"
        }

    elif strategy == "case_study":
        drafts["initial_pitch"] = {
            "subject": f"Outbound results for {company}",
            "body": f"Hi {first_name},\n\nWe helped a similar {icp_fit} scale outbound bookings by 3x and keep bounce rates under 2.5% using our verified tech buyer emails.\n\nWe have a matching segment of verified decision-makers for {company}.\n\nCan I send you the brief case study and a small sample list?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_1"] = {
            "subject": f"Outbound results for {company}",
            "body": f"Hi {first_name},\n\nFollowing up. I'd love to share the exact outbound list strategy they used to achieve these results. Would you like a quick look?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_2"] = {
            "subject": f"Outbound results for {company}",
            "body": f"Hi {first_name},\n\nJust checking in. I can also include a sample of 15 contacts matching your target profile to check details.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_3"] = {
            "subject": f"Closing the loop / {company}",
            "body": f"Hi {first_name},\n\nAssuming outbound efficiency isn't a priority for {company} right now. I'll close the loop here. Thanks!\n\nBest,\n[Sender Name]"
        }

    else:  # personalized_research
        lead_count = "1,450" if score > 75 else "320"
        title_tag = lead.get("title") or "decision-maker"
        drafts["initial_pitch"] = {
            "subject": f"{title_tag} lists for {company}",
            "body": f"Hi {first_name},\n\nI ran a quick query in our database for {company}'s target buyers.\n\nWe have {lead_count} verified contacts (business emails and LinkedIn profiles) matching your exact ICP. Would you like a free sample of 10 leads to check their accuracy?\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_1"] = {
            "subject": f"{title_tag} lists for {company}",
            "body": f"Hi {first_name},\n\nFollowing up on this count. I can export the verified emails for these {lead_count} decision-makers directly. Let me know if you'd like a sample first.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_2"] = {
            "subject": f"{title_tag} lists for {company}",
            "body": f"Hi {first_name},\n\nDid you see the custom count I pulled? Would love to share a small batch to prove our database freshness.\n\nBest,\n[Sender Name]"
        }
        drafts["follow_up_3"] = {
            "subject": f"Closing the loop / {company}",
            "body": f"Hi {first_name},\n\nClosing the loop on this custom count. If you ever need fresh target emails for {company}, we are here.\n\nBest,\n[Sender Name]"
        }

    return matched_segment, drafts, score


# Ten fixed, industry-agnostic 4-stage sequences for "generic" content mode
# -- no ICP matching, no scoring logic, no per-lead analysis at all. Every
# lead just gets one of these (rotated by lead id, so a given batch isn't
# monotonous or identical) with {first_name}/{company} substituted in. Zero
# Gemini calls and zero classification work -- for high-volume campaigns where
# personalization isn't worth the cost or the time. Replaced 2026-08-18 with
# the approved 10-approach copy deck (catchy, human-feeling subject/hook
# lines by design).
GENERIC_TEMPLATES = [
    {
        # 1. The "Wrong Prospects" Approach
        "initial_pitch": {
            "subject": "Are your reps targeting the right prospects?",
            "body": "Hi {first_name},\n\nQuick question -- how much time does your team spend finding the right companies and decision-makers before they can actually start outreach?\n\nGo4Database helps businesses identify targeted prospects based on criteria such as industry, job title, company size, location, and other ICP requirements.\n\nThe idea is simple: spend less time researching and more time starting relevant conversations.\n\nWould it be useful if I showed you what a targeted prospect list for {company} could look like?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "Are your reps targeting the right prospects?",
            "body": "Hi {first_name},\n\nFollowing up on this -- still happy to show you what a targeted list could look like for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "Are your reps targeting the right prospects?",
            "body": "Hi {first_name},\n\nJust checking in one more time on this.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if this becomes useful for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    },
    {
        # 2. Direct Value Pitch
        "initial_pitch": {
            "subject": "350M+ verified contacts, one email away",
            "body": "{first_name} -- skipping the small talk.\n\nGo4Database gives sales and marketing teams direct access to 350M+ verified B2B contacts, filtered to whatever ICP {company} is targeting. Emails, LinkedIn, direct dials -- all checked before they reach you. Want a sample pulled for {company} specifically?\n\nBest,\n[Sender Name]"
        },
        "follow_up_1": {
            "subject": "350M+ verified contacts, one email away",
            "body": "Hi {first_name},\n\nFollowing up on this -- happy to pull that sample for {company} whenever it's useful.\n\nBest,\n[Sender Name]"
        },
        "follow_up_2": {
            "subject": "350M+ verified contacts, one email away",
            "body": "Hi {first_name},\n\nJust checking in. Let me know if verified contact data is worth a look for {company} right now.\n\nBest,\n[Sender Name]"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop on this. Feel free to reach out anytime.\n\nBest,\n[Sender Name]"
        }
    },
    {
        # 3. 350M+ Verified Contacts Approach
        "initial_pitch": {
            "subject": "350M+ contacts — but here's the important part",
            "body": "Hi {first_name},\n\nThere are plenty of databases with millions of contacts.\n\nThe challenge isn't finding more data -- it's finding the right people for your specific campaign.\n\nGo4Database gives businesses access to a global database of 350M+ business contacts, with filtering and verification capabilities to help narrow that data down to the prospects that actually match your ICP.\n\nSo instead of downloading a massive list and hoping it works, you can focus on:\n- The right industry\n- The right company size\n- The right geography\n- The right decision-makers\n- The right campaign audience\n\nIf you tell me who {company} is trying to reach, I can show you what a targeted segment could look like.\n\nInterested?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "350M+ contacts — but here's the important part",
            "body": "Hi {first_name},\n\nFollowing up -- happy to put together that targeted segment for {company} whenever it's useful.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "350M+ contacts — but here's the important part",
            "body": "Hi {first_name},\n\nJust checking in one more time on this.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if this becomes relevant for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    },
    {
        # 4. Sales Team Productivity Approach
        "initial_pitch": {
            "subject": "Less prospecting research for your sales team",
            "body": "Hi {first_name},\n\nSales teams shouldn't have to spend hours every week manually researching companies and looking for the right contacts.\n\nGo4Database helps teams build targeted prospect lists so they can start with companies and decision-makers that fit their ideal customer profile.\n\nWe're reaching out because I thought {company} may benefit from having a more structured source for prospect discovery and list building.\n\nWould you be open to seeing a sample based on your target market?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "Less prospecting research for your sales team",
            "body": "Hi {first_name},\n\nFollowing up -- still happy to put a sample together for {company}'s team whenever useful.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "Less prospecting research for your sales team",
            "body": "Hi {first_name},\n\nJust checking in one more time.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if this becomes useful for {company}'s team.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    },
    {
        # 5. Decision-Maker Approach
        "initial_pitch": {
            "subject": "Finding the right person is usually the hard part",
            "body": "Hi {first_name},\n\nEven when you know which company you want to target, finding the right person can still take time.\n\nGo4Database helps businesses identify relevant decision-makers and build targeted contact lists based on their campaign requirements.\n\nFor {company}, we could potentially build a segment around your target industry, geography, job titles, and company size.\n\nWould you like me to prepare a small example?\n\nBest,\n[Sender Name]"
        },
        "follow_up_1": {
            "subject": "Finding the right person is usually the hard part",
            "body": "Hi {first_name},\n\nStill happy to prepare that example for {company} whenever it's useful.\n\nBest,\n[Sender Name]"
        },
        "follow_up_2": {
            "subject": "Finding the right person is usually the hard part",
            "body": "Hi {first_name},\n\nJust checking in one more time on this.\n\nBest,\n[Sender Name]"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if this becomes useful for {company}.\n\nBest,\n[Sender Name]"
        }
    },
    {
        # 6. Data Quality / Verification Approach
        "initial_pitch": {
            "subject": "How much of your outreach data is outdated?",
            "body": "Hi {first_name},\n\nA lot of outbound campaigns don't fail because of the messaging.\n\nThey fail before the first email is even sent -- because the list contains outdated or irrelevant contacts.\n\nGo4Database focuses on providing targeted and verified contact data to help businesses reduce wasted prospecting effort.\n\nIf you're currently building lists manually or using multiple data sources, I can show you how we'd create a targeted segment for {company}.\n\nWorth a look?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "How much of your outreach data is outdated?",
            "body": "Hi {first_name},\n\nFollowing up -- happy to show {company} that targeted segment whenever it's useful.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "How much of your outreach data is outdated?",
            "body": "Hi {first_name},\n\nJust checking in one more time on this.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if data quality becomes a priority for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    },
    {
        # 7. No-Pitch Offer
        "initial_pitch": {
            "subject": "a sample list, matched to {company}",
            "body": "{first_name} -- no pitch, just an offer.\n\nWe'll pull a sample of verified B2B contacts matched to {company}'s ideal customer profile -- pulled from our database of 350M+ records, checked before they reach you. Want me to send it over?\n\nBest,\n[Sender Name]"
        },
        "follow_up_1": {
            "subject": "a sample list, matched to {company}",
            "body": "Hi {first_name},\n\nFollowing up on the offer -- the sample takes just a minute to put together whenever useful.\n\nBest,\n[Sender Name]"
        },
        "follow_up_2": {
            "subject": "a sample list, matched to {company}",
            "body": "Hi {first_name},\n\nJust checking in. No pressure either way.\n\nBest,\n[Sender Name]"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop on this. Reach out anytime if it becomes useful for {company}.\n\nBest,\n[Sender Name]"
        }
    },
    {
        # 8. Case Study Approach (LitPeak)
        "initial_pitch": {
            "subject": "how LitPeak boosted response rates by 40%",
            "body": "Hi {first_name},\n\nFinding the right decision-makers is difficult when prospect data is outdated, incomplete, or poorly targeted.\n\nGo4Database provides verified B2B contact data that can be filtered by industry, job title, company size, location, and other ICP criteria.\n\nLitPeak struggled to identify accurate decision-makers and had low response rates. After using Go4Database's verified data, their response rate increased by 40%.\n\nWould you like me to send you a small sample of contacts matching {company}'s ideal customer profile?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "how LitPeak boosted response rates by 40%",
            "body": "Hi {first_name},\n\nFollowing up -- happy to send that sample over so you can see similar results for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "how LitPeak boosted response rates by 40%",
            "body": "Hi {first_name},\n\nJust checking in one more time on this.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Happy to share this anytime it's useful for {company}.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    },
    {
        # 9. Alternative Data Source Approach
        "initial_pitch": {
            "subject": "Do you rely on one data source?",
            "body": "Hi {first_name},\n\nMost sales and marketing teams already have access to some form of prospect data.\n\nBut relying on a single source can sometimes limit the types of companies or decision-makers you can target.\n\nGo4Database provides another option for finding and building targeted business contact lists based on your specific target audience.\n\nI'm not suggesting you replace your current tool.\n\nWould you be open to comparing a small sample against the type of data you're currently using?\n\nBest,\n[Sender Name]"
        },
        "follow_up_1": {
            "subject": "Do you rely on one data source?",
            "body": "Hi {first_name},\n\nFollowing up -- happy to run that comparison for {company} whenever it's useful.\n\nBest,\n[Sender Name]"
        },
        "follow_up_2": {
            "subject": "Do you rely on one data source?",
            "body": "Hi {first_name},\n\nJust checking in one more time.\n\nBest,\n[Sender Name]"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here. Reach out anytime if this becomes useful for {company}.\n\nBest,\n[Sender Name]"
        }
    },
    {
        # 10. Very Short & Direct Approach
        "initial_pitch": {
            "subject": "Quick question, {first_name}",
            "body": "Hi {first_name},\n\nAre you currently looking for more targeted prospects for your company's sales or marketing campaigns?\n\nGo4Database helps businesses find relevant companies and decision-makers using targeted filters and verified contact data.\n\nIf you share your target audience, I can send you a small sample of the type of prospects we can identify.\n\nWorth sending over?\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_1": {
            "subject": "Quick question, {first_name}",
            "body": "Hi {first_name},\n\nStill happy to send that sample over whenever useful -- just say the word.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_2": {
            "subject": "Quick question, {first_name}",
            "body": "Hi {first_name},\n\nOne more quick check-in on this.\n\nBest,\n[Sender Name]\nGo4Database"
        },
        "follow_up_3": {
            "subject": "Closing the loop / {company}",
            "body": "Hi {first_name},\n\nClosing the loop here since I haven't heard back.\n\nBest,\n[Sender Name]\nGo4Database"
        }
    }
]

GENERIC_TEMPLATE_LABELS = [
    "The Wrong Prospects Approach",
    "Direct Value Pitch",
    "350M+ Verified Contacts Approach",
    "Sales Team Productivity Approach",
    "Decision-Maker Approach",
    "Data Quality / Verification Approach",
    "No-Pitch Offer",
    "Case Study Approach (LitPeak)",
    "Alternative Data Source Approach",
    "Very Short & Direct Approach",
]

# The ten GENERIC_TEMPLATES exposed alongside the user's own template library,
# with ids "std:1".."std:10" so a campaign can tick them like saved templates
# (any mix of standard + own). Never offered inside a General Solution.
STANDARD_TEMPLATE_PREFIX = "std:"


def standard_templates() -> List[Dict[str, Any]]:
    return [
        dict(t, id=f"{STANDARD_TEMPLATE_PREFIX}{i + 1}", label=f"Standard #{i + 1}: {GENERIC_TEMPLATE_LABELS[i]}", standard=True)
        for i, t in enumerate(GENERIC_TEMPLATES)
    ]


def standard_template_by_id(template_id: str) -> Optional[Dict[str, Any]]:
    if not template_id.startswith(STANDARD_TEMPLATE_PREFIX):
        return None
    try:
        idx = int(template_id[len(STANDARD_TEMPLATE_PREFIX):]) - 1
    except ValueError:
        return None
    if 0 <= idx < len(GENERIC_TEMPLATES):
        return standard_templates()[idx]
    return None


_TEMPLATE_STAGES = ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")
# Matches {company}, {{company}}, and {{ company }} alike -- the UI hint text
# says single braces, but users type Mustache/Handlebars-style double braces
# out of habit constantly. \{1,2} on both sides (not requiring the open/close
# count to match) means even a mismatched {{company} still gets fully
# consumed instead of leaving a stray brace behind either way. The name inside
# is captured loosely and checked against PLACEHOLDER_ALIASES afterwards, so
# {{First Name}}, {{firstName}} and {{FIRST_NAME}} all resolve too, while any
# braces that aren't a known variable (a pasted code snippet, say) are left
# exactly as written.
_PLACEHOLDER_RE = re.compile(r"\{{1,2}\s*([A-Za-z][A-Za-z0-9 _-]{0,40}?)\s*\}{1,2}")


def _column_key(name: str) -> str:
    """An uploaded column's name as a placeholder key: {Requirement}, {{requirement}}, {Job Need} ..."""
    return "col:" + re.sub(r"[^a-z0-9]", "", str(name or "").lower())

# The variables a template can use, shown to the user in the template editor
# (keep the text in frontend/index.html's help box in step with this table).
# Key = canonical name, value = what it is filled from and what is used when
# the lead has no value for it.
PLACEHOLDER_HELP = {
    "first_name": ("first name of the contact", "there"),
    "last_name": ("last name of the contact", ""),
    "full_name": ("full name of the contact", "there"),
    "company": ("company name", "your company"),
    "industry": ("industry", "your industry"),
    "title": ("job title", "your role"),
    "location": ("location", "your area"),
}
# Loose spellings (lower-cased, spaces/underscores/dashes removed) -> canonical.
# "name" means the FIRST name, matching the warmup templates' {{name}}.
PLACEHOLDER_ALIASES = {
    "firstname": "first_name", "fname": "first_name", "name": "first_name",
    "lastname": "last_name", "lname": "last_name", "surname": "last_name",
    "fullname": "full_name",
    "company": "company", "companyname": "company", "organization": "company",
    "industry": "industry",
    "title": "title", "jobtitle": "title", "role": "title",
    "location": "location",
}


def build_placeholder_values(lead: Dict[str, Any]) -> Dict[str, str]:
    """Real values for every supported variable from a lead record, with a
    natural-reading fallback for anything the lead is missing."""
    full = (lead.get("name") or "").strip()
    parts = full.split()
    raw = {
        "first_name": parts[0] if parts else "",
        "last_name": " ".join(parts[1:]),
        "full_name": full,
        "company": (lead.get("company") or "").strip(),
        "industry": (lead.get("industry") or "").strip(),
        "title": (lead.get("title") or "").strip(),
        "location": (lead.get("location") or "").strip(),
    }
    values = {k: raw[k] or PLACEHOLDER_HELP[k][1] for k in PLACEHOLDER_HELP}
    # Any other column of the uploaded file can be used too: {Requirement} is filled from
    # the lead's own "Requirement" cell (lead["_columns"], set by the caller).
    for col, val in (lead.get("_columns") or {}).items():
        key = _column_key(col)
        val = str(val if val is not None else "").strip()
        if key != "col:" and val and val.lower() not in ("nan", "none", "null"):
            values.setdefault(key, val)
    return values


def unfilled_placeholders(text: str) -> List[str]:
    """Variables still left in a filled-in email, e.g. ["Requirement"]: the lead's row had
    no value for them. Such an email must never go out with the raw {Requirement} in it."""
    return [m.group(1).strip() for m in _PLACEHOLDER_RE.finditer(text or "")]


def _safe_placeholder_fill(text: str, **values) -> str:
    """Substitutes only the known placeholders (single OR double curly
    braces, any capitalisation/spacing). A raw str.format() call would raise
    (or crash the whole draft) on any other brace a user types into a
    template they wrote in the UI -- e.g. a literal '{' in a signature or a
    pasted code snippet -- so this only ever touches the variables we
    actually support and leaves everything else exactly as written."""
    def _sub(m):
        key = PLACEHOLDER_ALIASES.get(re.sub(r"[ _-]", "", m.group(1)).lower())
        if key is not None and key in values:
            return str(values[key])
        column = values.get(_column_key(m.group(1)))   # another column of the uploaded file
        return str(column) if column is not None else m.group(0)
    return _PLACEHOLDER_RE.sub(_sub, text or "")


# ---------------------------------------------------------------------------
# "Intent-based" content mode: Gemini reads each lead's intent-signal columns
# (whatever the uploaded file calls them) and writes short, signal-led emails.
# ---------------------------------------------------------------------------

# The intent signals Go4Database sells against (from "Outbound Campaign - Rahul -
# Intent Signal"), with the angle each one opens. Editable in Settings.
DEFAULT_INTENT_PLAYBOOK = """1. HIRING (most reliable signal): the company is hiring SDRs, BDRs, inside sales, lead researchers, list builders, demand-gen or RevOps staff, or its job ads say "build prospect lists", "lead research", "cold outreach", "data enrichment".
   Angle: new reps need verified contacts from day one; Go4Database gives them ready, verified lists filtered to their ICP so ramp time isn't spent on research.
2. JOB ADS / STACK THAT NAME DATA OR SALES TOOLS: ZoomInfo, Apollo, Lusha, Clay, Seamless, Cognism (or CRM / sales-email tools like Salesforce, HubSpot, Outreach, Pardot).
   Angle: they already pay for data, so offer Go4Database as a cheaper or more accurate alternative / top-up, pay per verified contact instead of seats.
3. ASKING FOR A DATABASE: forum posts (Reddit r/sales, r/coldemail, r/LeadGeneration, Indie Hackers, Quora) asking for a ZoomInfo/Apollo alternative or where to buy a B2B list.
   Angle: answer the exact question they asked, offer a free sample.
4. PROJECT OUTSOURCE: freelance projects (Freelancer.com, PeoplePerHour, Guru, Upwork) asking for lead lists, "find emails of CTOs", data scraping.
   Angle: skip the freelancer, get a verified list faster.
Other useful signals when present: recent funding, product launch / approval, expansion or new partnerships, new cold-email domains, email-sending tools in DNS, no email verification tool (bounce risk).
Signals marked "None found", "Not traceable", "None detected", "-" or empty are NOT signals: ignore them."""

_NO_SIGNAL_RE = re.compile(r"^\s*(none|n/?a|-|—|–|no|not traceable.*|none (found|detected).*|unknown|null|0)\s*\.?\s*$", re.I)


def intent_columns(lead: Dict[str, Any]) -> Dict[str, str]:
    """The lead's intent data without empty / 'None found' / 'Not traceable' cells."""
    out = {}
    for k, v in (lead.get("intent_data") or {}).items():
        v = str(v).strip()
        if v and not _NO_SIGNAL_RE.match(v) and not v.lower().startswith(("not traceable", "none detected", "none found")):
            out[str(k).strip()] = v[:600]
    return out


def generate_intent_draft(lead: Dict[str, Any], api_key: str, playbook: str = "") -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """Short, intent-led sequence for one lead: Gemini picks the strongest real signal
    in the lead's own row and builds every email around it. Falls back to the
    rule-based drafts if there's no API key or the call fails."""
    if not api_key:
        return analyze_and_draft_fallback(lead)
    signals = intent_columns(lead)
    profile = {k: lead.get(k) for k in ("name", "title", "company", "industry", "location", "company_size") if lead.get(k)}
    first_name = (lead.get("name") or "").split(" ")[0] or "there"
    prompt = f"""You write cold emails for Go4Database (a B2B contact-data provider: verified business emails and direct dials,
filtered to a customer's exact ICP, pay per contact). Always write the brand as "Go4Database".

PROSPECT: {json.dumps(profile, ensure_ascii=False)}
INTENT DATA FROM OUR RESEARCH FILE (column: value): {json.dumps(signals, ensure_ascii=False, indent=1)}

INTENT SIGNALS WE SELL AGAINST AND THE ANGLE EACH ONE OPENS:
{playbook.strip() or DEFAULT_INTENT_PLAYBOOK}

TASK:
1. Pick the ONE strongest signal that is really present in the intent data (hiring beats tools beats everything else, unless
   the data clearly says otherwise). Quote one concrete detail from the data in the opener: a job title and its date, a tool
   name, a news item. Never invent a fact, number, date or name that is not in the data above.
2. If the data holds no real signal, write a short role-based email for their title and industry and set "intent_signal" to "none".

EMAIL RULES (short, to the point, catchy):
- initial_pitch body: 45 to 80 words, 3 to 4 short lines: (1) the signal, in plain words, about THEM; (2) the problem it creates;
  (3) how Go4Database fixes it; (4) one easy yes/no question. Start with "Hi {first_name}," on its own line.
- follow_up_1 (day 3), follow_up_2 (day 5), follow_up_3 (day 7, polite close): 25 to 50 words each, each with a new reason tied
  to the same signal (e.g. free sample list for the roles they hire for; cheaper than the tool they use; last check-in).
- Subjects: 2 to 6 words, plain, lowercase except names, curiosity over hype. No numbers, no "350M", no exclamation marks,
  no spammy words (free, guarantee, act now, limited, % off).
- Never open with "I hope", "I noticed", "I came across", "Quick question". No buzzwords (leverage, synergy, game-changer),
  no em dashes, no emojis, no bracketed placeholders except [Sender Name].
- End every body with:
[Sender Name]
Go4Database

Respond with ONLY valid JSON, no markdown:
{{"matched_segment": {{"intent_signal": "short label, e.g. Hiring SDRs", "signal_evidence": "the exact detail used",
  "angle": "one line", "icp_fit": "one line", "pain_point": "one line", "go4db_offer": "what we pitch, one line",
  "branch_target": "the team or roles to reach", "data_usecase": "one line"}},
 "score": 0-100,
 "email_drafts": {{"initial_pitch": {{"subject": "", "body": ""}}, "follow_up_1": {{"subject": "", "body": ""}},
                   "follow_up_2": {{"subject": "", "body": ""}}, "follow_up_3": {{"subject": "", "body": ""}}}}}}"""
    try:
        usage_sink = []
        text = generate_content_no_thinking_with_fallback(prompt, api_key, usage_sink=usage_sink).strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
        data = json.loads(text)
        seg = data["matched_segment"]
        drafts = data["email_drafts"]
        for stage in _TEMPLATE_STAGES:
            d = drafts.get(stage) or {}
            if not (d.get("subject") and d.get("body")):
                raise ValueError(f"missing {stage}")
            body = d["body"].replace("\u2014", " - ").replace("\u2013", "-")   # no em dashes; keep job titles intact
            body = re.sub(r"[ \t]{2,}", " ", body).replace(" ,", ",").strip()
            if "[Sender Name]" not in body:
                body += "\n\n[Sender Name]\nGo4Database"
            d["body"] = body
        seg["personalization_source"] = "intent"
        # the leads table shows go4db_offer: lead with the signal so the reason is visible at a glance
        if seg.get("intent_signal") and seg["intent_signal"].lower() != "none":
            seg["go4db_offer"] = f"{seg['intent_signal']}: {seg.get('go4db_offer') or ''}".strip(": ")
        if usage_sink:
            seg["_gemini_usage"] = usage_sink[0]
        score = int(data.get("score") or 70)
        return seg, drafts, max(0, min(100, score))
    except Exception as e:
        print(f"Intent draft failed ({e}). Falling back to rule-based engine.")
        return analyze_and_draft_fallback(lead)


def generate_generic_draft(lead: Dict[str, Any], custom_templates: Optional[List[Dict[str, Any]]] = None) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """
    'Generic' content mode: no ICP matching, no scoring, no per-lead AI
    analysis -- just picks one fixed template (rotated by lead id for
    variety across a batch) and fills in {first_name}/{company}/{industry}.
    Zero cost, zero classification work.

    `custom_templates` is the campaign's own selected subset from the
    user-editable template library (lead_manager.get_templates_by_ids) --
    when given and non-empty, rotation happens across ONLY that subset. A
    campaign created before the template library existed (or with nothing
    selected) has no custom_templates, so this falls back to the original
    fixed GENERIC_TEMPLATES list -- keeping any already-running campaign
    working exactly as before.
    """
    lead_id = lead.get("id") or lead.get("email") or ""
    pool = custom_templates if custom_templates else GENERIC_TEMPLATES
    template_idx = abs(hash(lead_id)) % len(pool)
    template = pool[template_idx]

    values = build_placeholder_values(lead)

    drafts = {}
    for stage in _TEMPLATE_STAGES:
        content = template.get(stage) or {"subject": "", "body": ""}
        drafts[stage] = {
            "subject": _safe_placeholder_fill(content.get("subject", ""), **values),
            "body": _safe_placeholder_fill(content.get("body", ""), **values)
        }

    offer_label = template.get("label") if custom_templates else f"Standard Template #{template_idx + 1}"
    matched_segment = {
        "icp_fit": "Generic mode -- no ICP matching performed",
        "branch_target": "N/A",
        "pain_point": "N/A",
        "go4db_offer": offer_label or f"Custom Template #{template_idx + 1}",
        "data_usecase": "N/A",
        "personalization_source": "generic",
        "template_id": template.get("id") or "",   # its signature / logo ticks are read at send time
    }
    return matched_segment, drafts, 50


# ---------------------------------------------------------------------------
# "Customized" mode: Gemini writes each lead's 4 emails from their own row.
# ---------------------------------------------------------------------------

# What Go4Database can truthfully say about itself. Nothing outside this list may be claimed
# (no invented case studies, percentages or sample contacts).
COMPANY_FACTS = """- Go4Database builds B2B contact lists: 350M+ business records worldwide.
- Each contact can include name, job title, company, verified business email, LinkedIn profile, and (for many) a direct / mobile number (130M+ verified mobile numbers).
- Lists are filtered to exactly what the customer needs: job titles, seniority, industry, company size, country / state / city.
- Emails are verified before delivery, so bounce rates stay low.
- Pay per list / per contact: no yearly seat licences like ZoomInfo, Apollo or Lusha.
- We can send a small sample list first so they can judge the quality before buying.
- We also clean and enrich an existing CRM / contact list (fill missing emails, titles, phones)."""

# Who each industry sells to: lets every email name the prospect's REAL buyers.
INDUSTRY_PLAYBOOK = [
    (r"medical device|medtech|med tech|surgical|orthop|diagnostic|imaging|dental equipment",
     "hospital procurement and supply-chain heads, department heads (surgery, cardiology, radiology), clinic owners and medical distributors",
     "getting in front of hospital buyers and distributors, especially when opening a new region"),
    (r"pharma|biotech|life science|clinical|cro\b|laborator",
     "hospital pharmacists, KOLs, research directors, procurement at hospitals and labs, distributors",
     "reaching the few decision-makers who approve new products or partners"),
    (r"health|hospital|clinic|care\b|wellness|physio|chiro",
     "practice owners, clinic managers, hospital administrators",
     "finding the person who actually decides at a clinic or hospital"),
    (r"saas|software|cloud|cyber|security|it services|devops|data|ai\b|tech",
     "CTOs, CIOs, IT directors, heads of engineering / security, and the line-of-business VPs who buy their product",
     "booking meetings with technical decision-makers who ignore generic outreach"),
    (r"staffing|recruit|talent|hr\b|human resources|payroll|peo\b",
     "HR directors, talent acquisition heads, hiring managers, and candidates in their niche",
     "reaching hiring managers before competitors do"),
    (r"marketing|advertis|agency|seo|media|pr\b|branding|creative|design",
     "founders, CMOs and marketing directors of the businesses they serve",
     "keeping a steady flow of new clients instead of relying on referrals"),
    (r"real estate|realtor|propert|mortgage|brokerage",
     "real estate agents and brokers, property managers, home buyers' agents, developers",
     "reaching active agents and brokers directly"),
    (r"insurance|insurtech",
     "business owners, HR / benefits managers, CFOs (commercial lines) or agents and brokers",
     "reaching decision-makers before renewal season"),
    (r"bank|fintech|financ|accounting|payment|lending|wealth|invest",
     "CFOs, finance directors, controllers, business owners",
     "reaching finance decision-makers who are hard to get on the phone"),
    (r"logistic|freight|shipping|supply chain|warehous|transport|3pl|trucking",
     "operations, logistics and supply-chain managers at shippers, importers and e-commerce brands",
     "finding shippers who are actively looking for a new partner"),
    (r"e-?commerce|retail|d2c|dtc|consumer goods|fashion|apparel|cpg",
     "brand founders, heads of e-commerce, buyers at retailers and distributors",
     "getting past gatekeepers to brand founders and buyers"),
    (r"manufactur|industrial|engineering|machin|automation|chemical|plastics|electronics|semiconductor",
     "plant managers, procurement / purchasing managers, engineering and operations heads",
     "reaching purchasing and engineering decision-makers at the right plants"),
    (r"construct|architect|building|hvac|plumb|electrical contract|roof",
     "general contractors, project managers, facility managers, property developers",
     "winning more bids by reaching contractors and developers first"),
    (r"consult|advisory|professional services|outsourc|bpo",
     "C-level leaders and department heads at the companies they advise",
     "opening conversations with senior leaders without a warm intro"),
    (r"educat|edtech|school|universit|training|e-?learning",
     "school principals, university department heads, L&D / training managers",
     "reaching the right administrator at each institution"),
    (r"legal|law firm|attorney|compliance",
     "general counsels, managing partners, compliance officers, business owners",
     "reaching decision-makers who rarely answer cold outreach"),
    (r"telecom|isp|network|voip",
     "IT managers, office managers, operations heads at SMBs and enterprises",
     "reaching the person who owns the connectivity / phone contract"),
    (r"hospitality|hotel|restaurant|travel|event",
     "hotel general managers, F&B directors, event planners, travel managers",
     "reaching owners and GMs directly"),
]


def industry_angle(lead: Dict[str, Any]) -> Tuple[str, str]:
    """(who this prospect sells to, the usual struggle) from their industry / company / notes."""
    hay = " ".join(str(lead.get(k) or "") for k in ("industry", "company", "notes", "icp_tags", "title")).lower()
    for pattern, buyers, struggle in INDUSTRY_PLAYBOOK:
        if re.search(pattern, hay):
            return buyers, struggle
    return ("the decision-makers at the companies they sell to (infer the exact job titles from their industry)",
            "finding and reaching the right decision-makers consistently")


# Words that push cold email towards spam folders (and sound like an ad, not a person).
SPAM_WORDS = ["free", "guarantee", "guaranteed", "100%", "act now", "limited time", "click here", "buy now", "cheap",
              "risk-free", "risk free", "winner", "urgent", "exclusive deal", "special offer", "discount", "best price",
              "no obligation", "cash", "$$$", "earn", "double your", "increase sales", "skyrocket", "game-changer",
              "game changer", "revolutionary", "dear sir", "dear madam", "to whom it may concern"]
_PLACEHOLDER_LEFT_RE = re.compile(r"\[(?!Sender Name\])[^\]]{1,40}\]|\{\{?[^}]{1,30}\}?\}")


def _word_count(text: str) -> int:
    return len(re.findall(r"[\w'’-]+", (text or "").replace("[Sender Name]", "")))


_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"'])")
EMAIL_FORMAT_RULES = """FORMAT (very important, the email must be easy to read on a phone):
- Line 1: the greeting alone ("Hi <first name>,"). Then a blank line.
- Then 2-4 short paragraphs, each 1-2 sentences, with a blank line between every paragraph.
- Sentences of at most 20 words. No long, comma-heavy sentences.
- Last line: "[Sender Name]" alone, after a blank line.
- In the JSON strings, a blank line is written as \\n\\n."""


def normalize_email_body(body: str) -> str:
    """Readable layout whatever the model returned: greeting on its own line, a blank line
    between paragraphs, no paragraph longer than 2 sentences, [Sender Name] on its own."""
    b = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not b:
        return b
    b = re.sub(r"[ \t]*\[Sender Name\][ \t]*", "\n\n[Sender Name]", b).strip()
    # greeting glued to the first sentence: "Hi Sarah, Getting ..." -> own line
    b = re.sub(r"^((?:Hi|Hello|Hey|Dear)\b[^,\n]{0,30},)[ \t]+(?=\S)", r"\1\n\n", b)
    # single line breaks only (no blank lines at all): every line is a paragraph
    if "\n\n" not in b:
        b = b.replace("\n", "\n\n")
    paras = []
    for p in re.split(r"\n\s*\n", b):
        p = p.strip()
        if not p:
            continue
        sentences = _SENTENCE_END_RE.split(p) if "\n" not in p else [p]
        for i in range(0, len(sentences), 2):   # at most 2 sentences per paragraph
            paras.append(" ".join(sentences[i:i + 2]).strip())
    return "\n\n".join(paras)


def normalize_drafts(drafts: Dict[str, Any]) -> Dict[str, Any]:
    return {k: {"subject": re.sub(r"\s+", " ", (v.get("subject") or "")).strip(),
                "body": normalize_email_body(v.get("body") or "")} for k, v in drafts.items()}


def draft_problems(drafts: Dict[str, Any], lead: Dict[str, Any]) -> List[str]:
    """What's wrong with a generated sequence (empty list = good)."""
    issues = []
    limits = {"initial_pitch": (35, 95), "follow_up_1": (15, 70), "follow_up_2": (15, 70), "follow_up_3": (12, 60)}
    for step, (lo, hi) in limits.items():
        d = drafts.get(step) or {}
        subj, body = (d.get("subject") or "").strip(), (d.get("body") or "").strip()
        if not subj or not body:
            issues.append(f"{step}: missing subject or body")
            continue
        n = _word_count(body)
        if not lo <= n <= hi:
            issues.append(f"{step}: body is {n} words, must be {lo}-{hi}")
        core = subj[4:] if subj.lower().startswith("re: ") else subj
        if len(core) > 55 or len(core.split()) > 8:
            issues.append(f"{step}: subject '{subj}' is too long (max 8 words / 55 characters)")
        if "!" in subj or core.isupper():
            issues.append(f"{step}: subject must not shout (no '!' or all caps)")
        low = f"{subj} {body}".lower()
        hits = [w for w in SPAM_WORDS if re.search(r"(?<![\w-])" + re.escape(w) + r"(?![\w-])", low)]
        if hits:
            issues.append(f"{step}: spam-trigger words {hits}")
        if _PLACEHOLDER_LEFT_RE.search(f"{subj} {body}"):
            issues.append(f"{step}: leftover placeholder {_PLACEHOLDER_LEFT_RE.search(subj + ' ' + body).group(0)}")
        if re.search(r"https?://|www\.", body):
            issues.append(f"{step}: no links in cold email")
        if body.count("!") > 1:
            issues.append(f"{step}: too many exclamation marks")
        long_ones = [x for x in re.split(r"(?<=[.!?])\s+", body.replace("[Sender Name]", "")) if _word_count(x) > 26]
        if long_ones:
            issues.append(f"{step}: sentence too long ({_word_count(long_ones[0])} words), keep sentences under 20 words: '{long_ones[0][:60]}...'")
        paras = [x for x in re.split(r"\n\s*\n", body) if x.strip() and "[Sender Name]" not in x]
        if step == "initial_pitch" and len(paras) < 3:
            issues.append("initial_pitch: needs the greeting line plus at least 2 short paragraphs separated by blank lines")
    first = (lead.get("name") or "").split()[:1]
    if first and first[0].lower() not in ((drafts.get("initial_pitch") or {}).get("body") or "").lower()[:60]:
        issues.append("initial_pitch: must open with the prospect's first name")
    return issues


def analyze_and_draft(lead: Dict[str, Any], api_key: str = "") -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """
    Gemini writes a personalized 4-step sequence from the lead's own row: what their company
    does, who THEY sell to (industry playbook), and the Go4Database list that reaches those
    buyers. Catchy short subjects, short emails, spam-safe words, only true company facts.
    Every sequence is checked (draft_problems) and rewritten once if it breaks a rule.
    Falls back to the rule-based engine when Gemini isn't available.
    """
    if not api_key:
        return analyze_and_draft_fallback(lead)

    buyers, struggle = industry_angle(lead)
    first_name = (lead.get("name") or "").split()[0] if (lead.get("name") or "").split() else ""
    custom = (lead.get("custom_agent_instructions") or "").strip()
    offers = "\n".join(f'- "{k}": {v["description"]}' for k, v in OFFERS.items())
    prompt = f"""You are a top B2B cold-email copywriter writing for Go4Database. Write a 4-email sequence to ONE prospect
that reads like a sharp human wrote it after looking at their company for two minutes.

PROSPECT (only use what is here; never invent facts about them):
- First name: {first_name or "(unknown: greet with 'Hi there,')"}
- Title: {lead.get('title') or '-'}
- Company: {lead.get('company') or '-'}
- Industry: {lead.get('industry') or '-'}
- Company size: {lead.get('company_size') or '-'}
- Location: {lead.get('location') or '-'} {lead.get('branch') or ''}
- Notes: {lead.get('notes') or '-'}
- ICP tags: {lead.get('icp_tags') or '-'}
{("- Instructions for this prospect (follow them): " + custom) if custom else ""}

WHO THEY SELL TO (industry playbook; make it specific to their company):
- Their buyers are usually: {buyers}
- Their usual struggle: {struggle}

WHAT GO4DATABASE CAN SAY (claim nothing else: no case studies, no invented numbers, no customer names):
{COMPANY_FACTS}

GO4DATABASE LISTS (pick the one that fits for "go4db_offer"):
{offers}

THE ANGLE: we help {lead.get('company') or 'them'} reach THEIR buyers. Name those buyers by job title and, when
known, their region. Do not talk about Go4Database's size first; talk about their pipeline.

SUBJECT LINES (the most important part):
- 2 to 6 words, max 50 characters, sentence case or lowercase, no "!", no emojis, no ALL CAPS, no question-mark bait.
- Specific to them: mention their buyers, their company, their market or region. A colleague should be able to write it.
- Good patterns: "{lead.get('company') or 'your'}'s hospital buyers", "procurement heads in Texas", "new distributors for {lead.get('company') or 'you'}",
  "CTO contacts for {lead.get('company') or 'you'}", "idea for {first_name or 'your team'}". Bad: "Quick question", "Partnership opportunity",
  "Boost your sales", anything with free / guarantee / % / $.
- follow_up_1 and follow_up_2 reply in the same thread: their subject is exactly "Re: " + the initial subject.
  follow_up_3 gets its own short new subject (2-4 words), e.g. "closing the loop", "should I stop?".

THE EMAILS:
- Plain text. Start with "Hi {first_name or 'there'}," on its own line. End with "[Sender Name]" on its own line,
  with NO sign-off word before it (no "Best,", the system adds that) and nothing after it.
- initial_pitch: 45-80 words, 3 short paragraphs:
  1) one specific observation about {lead.get('company') or 'their company'} (what they sell / who they serve) linked to the struggle;
  2) what Go4Database gives them: verified contacts of those exact buyers (titles + region);
  3) one easy, low-pressure question as the call to action (offer a sample list built for them, or ask which region / titles matter most).
- follow_up_1 (day 3): 25-55 words. A NEW useful point (e.g. the exact titles or regions we can filter by, or direct dials), then a yes/no question.
- follow_up_2 (day 5): 25-55 words. Make replying effortless: "just reply with the region / job titles and I'll build the sample".
- follow_up_3 (day 7): 20-45 words. Polite close: no guilt, leave the door open.
- Never: "I hope this email finds you well", "I came across", "I noticed", "As a [title]", "Reaching out because",
  "Dear Sir/Madam", "game-changer", "revolutionary". No links, no bullet lists, no brackets except [Sender Name].
- Spam-safe words only: never "free", "guarantee", "100%", "discount", "limited time", "act now", "click here", "buy now", "cheap", "risk-free".
- Contractions and plain words, like a person typing quickly. Each email asks at most one question.

{EMAIL_FORMAT_RULES}

Return ONLY this JSON:
{{"matched_segment": {{"icp_fit": "who {lead.get('company') or 'they'} sell(s) to, one sentence", "branch_target": "the department we write to",
  "pain_point": "their struggle in one sentence", "go4db_offer": "exact list name from the list above",
  "data_usecase": "which contacts (titles + region) they'd get and what for"}},
 "score": <0-100 fit>,
 "email_drafts": {{"initial_pitch": {{"subject": "", "body": ""}}, "follow_up_1": {{"subject": "", "body": ""}},
                   "follow_up_2": {{"subject": "", "body": ""}}, "follow_up_3": {{"subject": "", "body": ""}}}}}}"""
    try:
        usage_sink = []
        data = _gemini_json(prompt, api_key, usage_sink=usage_sink, temperature=0.7)
        data["email_drafts"] = normalize_drafts(data.get("email_drafts") or {})
        problems = draft_problems(data["email_drafts"], lead)
        if problems:
            # one rewrite with the exact problems listed: keeps quality high without looping
            fix = prompt + "\n\nYour previous answer broke these rules. Rewrite the whole JSON and fix every one:\n- " + \
                "\n- ".join(problems) + "\n\nPrevious answer:\n" + json.dumps(data)[:4000]
            retry = _gemini_json(fix, api_key, usage_sink=usage_sink, temperature=0.5)
            retry["email_drafts"] = normalize_drafts(retry.get("email_drafts") or {})
            if len(draft_problems(retry["email_drafts"], lead)) <= len(problems):
                data = retry
        matched_segment = data["matched_segment"]
        matched_segment["personalization_source"] = "ai"
        if usage_sink:
            matched_segment["_gemini_usage"] = {
                "model_name": usage_sink[-1]["model_name"],
                "prompt_tokens": sum(u.get("prompt_tokens") or 0 for u in usage_sink),
                "output_tokens": sum(u.get("output_tokens") or 0 for u in usage_sink)}
        drafts = {k: {"subject": (v.get("subject") or "").strip(), "body": (v.get("body") or "").strip()}
                  for k, v in data["email_drafts"].items() if k in ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")}
        if len(drafts) != 4:
            raise ValueError("incomplete sequence")
        return matched_segment, drafts, int(data.get("score", 70))
    except Exception as e:
        print(f"Gemini API error: {e}. Falling back to rule-based engine.", flush=True)
        return analyze_and_draft_fallback(lead)


# ---------------------------------------------------------------------------
# "Remarks-based" mode: the list has a remark per lead (from a call, a form, a CRM note) and
# each lead's emails are written around what that remark says.
# ---------------------------------------------------------------------------
REMARK_COLUMN_RE = re.compile(r"remark|comment|feedback|call[ _]?note|disposition|outcome|response|note", re.I)

# key, label, keyword pattern (first match wins, order matters), guidance for Gemini
REMARK_CATEGORIES = [
    ("do_not_contact", "Do not contact",
     r"not interested|no interest|not looking|no requirement|no need\b|don'?t (?:call|email|contact)|do not (?:call|email|contact)|\bdnc\b|unsubscrib|remove (?:me|from)|stop (?:calling|emailing)|rude|hung up|abusive|wrong number",
     "They declined or asked not to be contacted. Do NOT email them."),
    ("sample", "Wants a sample",
     r"sample|test (?:data|list|file)|trial|demo data",
     "They asked for / agreed to a sample. Confirm what the sample should contain (titles, region, industry) and make it effortless to reply."),
    ("pricing", "Asked about price",
     r"pric|cost|quote|quotation|budget|rate card|how much|charges?\b|package",
     "They asked about price. Explain that price depends on the number of contacts and filters, ask for their target (titles, region, volume) so we can quote, and offer a sample to judge quality first."),
    ("interested", "Interested / send details",
     r"interest|send (?:me )?(?:details|info|information|email|deck|brochure|proposal)|share (?:details|info)|mail (?:me|the details)|positive|hot lead|warm|requirement|looking for|need(?:s|ed)? data",
     "They showed interest and asked for details. Send the short version of what we do for their kind of business and move them to a sample or a call."),
    ("not_decision_maker", "Not the right person / referred",
     r"not (?:the )?(?:right|correct|decision)|decision ?maker|refer|forward(?:ed)? to|contact (?:their|his|her|the)|speak (?:to|with) (?:the|their|his|her)|\bhr\b|manager handles|someone else|gatekeeper|reception|assistant",
     "They're not the decision-maker or pointed to someone else. Thank them, ask for an intro or the right person's name, and give them one line they can forward."),
    ("has_vendor", "Already has a vendor",
     r"already (?:have|has|using|use|work)|existing (?:vendor|provider|supplier)|in-?house|zoominfo|apollo|lusha|cognism|seamless|contract with|happy with",
     "They already use a provider. Don't attack it; position Go4Database as a top-up or a comparison (pay per contact, no seat licences), and offer a sample to compare data quality side by side."),
    ("no_response", "No answer / voicemail",
     r"no answer|not answer|didn'?t (?:pick|answer)|not picking|no response|voicemail|\bvm\b|left (?:a )?message|ringing|switched off|unreachable|not reachable|busy tone|rnr|\bna\b",
     "We tried to reach them but couldn't. Say so in one short line (only because the remark says so), then give the reason for reaching out and an easy way to reply."),
    ("callback", "Call back later",
     r"call ?back|call later|later|next (?:week|month|quarter|year)|after|busy|in a meeting|travell?ing|on leave|vacation|follow ?up|revert|get back|reconnect",
     "They asked to talk later. Respect the timing they gave, keep it light, and make it easy to pick a better time or reply by email instead."),
    ("general", "General",
     r".",
     "The remark doesn't fit the other categories. Use whatever useful detail it contains."),
]


def remark_text(lead: Dict[str, Any]) -> str:
    data = lead.get("intent_data") or {}
    vals = [str(v).strip() for k, v in data.items() if REMARK_COLUMN_RE.search(str(k)) and str(v).strip()]
    return " | ".join(vals) or str(data.get("remark") or "").strip()


def remark_category(remark: str) -> Tuple[str, str]:
    """(key, label) for a remark by its wording; empty remark -> general."""
    text = (remark or "").strip()
    if not text:
        return "general", "General"
    for key, label, pattern, _ in REMARK_CATEGORIES:
        if re.search(pattern, text, re.I):
            return key, label
    return "general", "General"


def _remark_templates(cat: str, first: str, company: str, buyers: str) -> Dict[str, Dict[str, str]]:
    """Ready-written sequences per category (used without Gemini). Short, plain, spam-safe."""
    co = company or "your team"
    hi = f"Hi {first}," if first else "Hi there,"
    S = "\n\n[Sender Name]"
    seq = {
        "interested": [
            (f"details for {co}", f"{hi}\n\nThanks for your interest. In short: we build lists of verified contacts for exactly the people {co} sells to, such as {buyers.split(',')[0]}, filtered by title and region.\n\nThe easiest way to judge it is a short sample built around your targets. Which region and job titles should I use?"),
            (None, f"{hi}\n\nEach contact comes with name, title, company, verified email and, for many, a direct number, so your team can start outreach the same day.\n\nShall I put the sample together?"),
            (None, f"{hi}\n\nTo make it easy: just reply with the region and the 2-3 job titles you sell to, and I'll send the sample over."),
            ("closing the loop", f"{hi}\n\nI'll leave it here for now. Whenever you're ready for the sample, reply to this email and I'll take it from there."),
        ],
        "pricing": [
            (f"pricing for {co}", f"{hi}\n\nYou asked about pricing. It depends on how many contacts you need and how narrow the filters are (titles, industry, region). You pay per contact, with no yearly seat licence.\n\nIf you share your target and rough volume, I'll send an exact quote and a short sample to check the quality."),
            (None, f"{hi}\n\nA quick way to get your number: reply with the job titles, the region and roughly how many contacts you want. I'll come back with the quote the same day."),
            (None, f"{hi}\n\nMany teams start small, a few hundred contacts in one region, to test response rates before going bigger. Want me to price that first?"),
            ("still useful?", f"{hi}\n\nI don't want to crowd your inbox. If pricing becomes relevant again, reply here and you'll have a quote within a day."),
        ],
        "sample": [
            (f"your sample list", f"{hi}\n\nThanks for asking for a sample. To make it useful for {co}, I'll build it around the buyers you actually sell to, not a generic list.\n\nWhich region, job titles and industries should it cover? A one-line reply is enough."),
            (None, f"{hi}\n\nThe sample will include name, title, company, verified email and, where available, a direct number, so you can test it in a real campaign.\n\nJust send the titles and region and I'll get started."),
            (None, f"{hi}\n\nIf it's easier, reply with one word, for example USA, UK or Germany, and I'll pick the most common buyer titles for {co} myself."),
            ("sample still wanted?", f"{hi}\n\nI'll pause here. Whenever you want the sample, reply to this email and I'll build it."),
        ],
        "callback": [
            (f"for later, {first or 'a short note'}", f"{hi}\n\nYou mentioned now wasn't a good time, so here's the short version by email instead.\n\nWe give teams like {co} verified contacts of the people they sell to, filtered by title and region. Would a short sample be worth a look when you're back?"),
            (None, f"{hi}\n\nNo rush at all. If email is easier than a call, just reply with the titles and region you focus on and I'll prepare a sample."),
            (None, f"{hi}\n\nChecking in as agreed. Is this a better week to look at it, or should I come back next month?"),
            ("better time later?", f"{hi}\n\nI'll step back for now. If the timing works better later on, reply here and I'll pick it up straight away."),
        ],
        "not_decision_maker": [
            (f"right person at {co}?", f"{hi}\n\nThanks for pointing me in the right direction. Who at {co} looks after sales or marketing data?\n\nIf it helps, here's one line to forward: \"Go4Database builds verified contact lists of the exact buyers we sell to, filtered by title and region.\""),
            (None, f"{hi}\n\nSorry to come back on this. A name or an email for the right person would be a big help, and I'll take it from there."),
            (None, f"{hi}\n\nIf it's simpler, you're welcome to forward this thread to whoever handles lead generation at {co}."),
            ("thanks anyway", f"{hi}\n\nThanks for your help either way. If the right person ever wants a sample, they can reply to this email."),
        ],
        "has_vendor": [
            (f"next to your current data", f"{hi}\n\nUnderstood that {co} already has a data provider. Many of our customers keep theirs and use us as a top-up for regions or titles it covers poorly.\n\nWould a side-by-side sample be useful, so you can compare match rates and bounces?"),
            (None, f"{hi}\n\nOne difference teams notice: you pay per contact, with no yearly seat licences, so filling a gap doesn't mean a second subscription.\n\nWorth a small comparison?"),
            (None, f"{hi}\n\nIf you tell me one region or title where your current data is thin, I'll build a sample just for that."),
            ("for later", f"{hi}\n\nI'll leave it here. If you ever want a second source to compare, reply and I'll send a sample."),
        ],
        "no_response": [
            (f"tried to reach you, {first or 'quick note'}", f"{hi}\n\nI tried calling but couldn't get through, so here's the short version.\n\nWe build verified contact lists of the people {co} sells to, filtered by title and region. Would a short sample be useful?"),
            (None, f"{hi}\n\nEmail may be easier than a call. Just reply with the titles and region you focus on and I'll prepare a sample."),
            (None, f"{hi}\n\nEach contact includes title, company, verified email and, for many, a direct number. Shall I send a few so you can see the quality?"),
            ("closing the loop", f"{hi}\n\nI'll stop here. If reaching new buyers becomes a priority for {co}, reply and I'll send the sample."),
        ],
        "general": [
            (f"idea for {co}", f"{hi}\n\nWe help teams like {co} reach the people they sell to, with verified contacts filtered by job title, industry and region, so outreach starts with the right names.\n\nWould a short sample built around your targets be useful?"),
            (None, f"{hi}\n\nEach contact comes with name, title, company, verified email and, for many, a direct number. Worth a look?"),
            (None, f"{hi}\n\nTo keep it simple: reply with the region and job titles you sell to, and I'll build the sample."),
            ("closing the loop", f"{hi}\n\nI'll leave it here. If it becomes relevant, reply to this email and I'll pick it up."),
        ],
    }[cat if cat != "do_not_contact" else "general"]
    first_subject = seq[0][0]
    keys = ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")
    out = {}
    for i, (key, (subj, body)) in enumerate(zip(keys, seq)):
        out[key] = {"subject": subj if subj else f"Re: {first_subject}", "body": body + S}
    return out


# An explicit opt-out is never emailed, whatever any model says.
_HARD_OPT_OUT_RE = re.compile(r"unsubscrib|remove (?:me|us|from)|don'?t (?:call|email|contact|mail)|do not (?:call|email|contact|mail)|"
                              r"\bdnc\b|stop (?:calling|emailing|contacting)|opt(?:ed)?[- ]?out|abusive|legal action|spam complaint", re.I)


def generate_remarks_draft(lead: Dict[str, Any], api_key: str = "") -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """Gemini-led: Gemini reads the remark, decides the category (one of REMARK_CATEGORIES, plus
    its own short label in plain words) and writes the whole sequence from the remark's details.
    The keyword categories + ready-written sequences are only the backup when Gemini can't answer.
    An explicit opt-out in the remark is never emailed."""
    remark = remark_text(lead)
    rule_cat, rule_label = remark_category(remark)
    first = (lead.get("name") or "").split()[0] if (lead.get("name") or "").split() else ""
    buyers, struggle = industry_angle(lead)

    def segment_for(cat, label, summary, source):
        return {"icp_fit": f"Remark category: {label}", "branch_target": label, "pain_point": (summary or remark)[:300],
                "go4db_offer": "Custom B2B contact list", "data_usecase": f"Remark: {remark[:300]}",
                "remark_category": cat, "personalization_source": source}

    if _HARD_OPT_OUT_RE.search(remark):
        return segment_for("do_not_contact", "Do not contact", remark, "remarks_rules"), \
            _remark_templates("general", first, lead.get("company") or "", buyers), 20
    backup = (segment_for(rule_cat, rule_label, remark, "remarks_rules"),
              _remark_templates(rule_cat, first, lead.get("company") or "", buyers),
              20 if rule_cat == "do_not_contact" else 60)
    if not api_key:
        return backup

    guide = "\n".join(f'- "{k}": {g}' for k, _lbl, _p, g in REMARK_CATEGORIES)
    prompt = f"""You are a senior B2B sales writer for Go4Database. Our team spoke to or contacted each prospect before and left a
REMARK about it. Read the remark like a salesperson would, decide what it means, and write the follow-up email sequence it calls for.

PROSPECT:
- First name: {first or "(unknown: greet with 'Hi there,')"}
- Title: {lead.get('title') or '-'}   Company: {lead.get('company') or '-'}   Industry: {lead.get('industry') or '-'}   Location: {lead.get('location') or '-'}
- Who their company usually sells to: {buyers}
- REMARK: \"\"\"{remark[:1000] or '(empty)'}\"\"\"

STEP 1, UNDERSTAND THE REMARK. Pick the category key that fits best and give it a short human label (2-6 words, in English,
specific to this remark, e.g. "Wants Germany hospital contacts", "Call back after 3 Nov", "Referred to Mike Shah"):
{guide}
If the remark is in another language, understand it anyway. If they clearly declined, the key is "do_not_contact".

STEP 2, WRITE 4 EMAILS that continue from the remark (unless do_not_contact: then leave the bodies empty).
- Use the remark's real details: a date they gave, the person they named, the tool they use, what they asked for, the region.
- Never invent anything the remark doesn't say: no call that didn't happen, no promise we didn't make, no names, no numbers.
  Mention a call only if the remark mentions one.
- initial_pitch 40-80 words: open with the remark's context in one line, then what we can give them (the exact buyer contacts,
  by title and region), then one easy question. follow_up_1 and follow_up_2: 25-55 words, each a new small reason to reply.
  follow_up_3: 20-45 words, a polite close that leaves the door open.
- Subjects: 2-6 words, max 50 characters, specific and catchy without hype (their name, company, buyers, the thing they asked about).
  No "!", no emojis, no "Quick question". follow_up_1 and follow_up_2 use "Re: " + the initial subject; follow_up_3 a new 2-4 word subject.
- Greeting "Hi {first or 'there'}," and last line "[Sender Name]" (no "Best," before it; the system adds the signature).
- Plain, warm words and contractions. One question per email. No links, no bullet lists, no brackets except [Sender Name].
- Spam-safe: never "free", "guarantee", "100%", "discount", "limited time", "act now", "click here", "cheap".

WHAT GO4DATABASE CAN SAY (nothing else):
{COMPANY_FACTS}

{EMAIL_FORMAT_RULES}

Return ONLY JSON:
{{"category": "<key>", "category_label": "<2-6 words>", "summary": "<what the remark means, one sentence>",
 "email_drafts": {{"initial_pitch": {{"subject": "", "body": ""}}, "follow_up_1": {{"subject": "", "body": ""}},
                   "follow_up_2": {{"subject": "", "body": ""}}, "follow_up_3": {{"subject": "", "body": ""}}}}}}"""
    keys = {k for k, *_ in REMARK_CATEGORIES}
    try:
        usage = []
        data = _gemini_json(prompt, api_key, usage_sink=usage, temperature=0.6)
        cat = data.get("category") if data.get("category") in keys else rule_cat
        default_label = next(lbl for k, lbl, *_ in REMARK_CATEGORIES if k == cat)
        label = (str(data.get("category_label") or "").strip()[:60]) or default_label
        if cat == "do_not_contact":
            return segment_for(cat, label, data.get("summary"), "remarks_ai"), backup[1], 20
        drafts = normalize_drafts({k: v for k, v in (data.get("email_drafts") or {}).items()
                                   if k in ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")})
        problems = draft_problems(drafts, lead)
        if problems:
            fix = prompt + "\n\nYour previous answer broke these rules; rewrite the whole JSON and fix every one:\n- " + \
                "\n- ".join(problems) + "\n\nPrevious answer:\n" + json.dumps(data)[:4000]
            retry = _gemini_json(fix, api_key, usage_sink=usage, temperature=0.4)
            r_drafts = normalize_drafts({k: v for k, v in (retry.get("email_drafts") or {}).items()
                                         if k in ("initial_pitch", "follow_up_1", "follow_up_2", "follow_up_3")})
            if len(draft_problems(r_drafts, lead)) < len(problems):
                drafts, data = r_drafts, {**data, **{k: v for k, v in retry.items() if k != "email_drafts"}}
        if len([k for k in drafts if drafts[k]["body"]]) != 4 or len(draft_problems(drafts, lead)) > 2:
            raise ValueError("the sequence still broke the writing rules")
        segment = segment_for(cat, label, data.get("summary"), "remarks_ai")
        if usage:
            segment["_gemini_usage"] = {"model_name": usage[-1]["model_name"],
                                        "prompt_tokens": sum(u.get("prompt_tokens") or 0 for u in usage),
                                        "output_tokens": sum(u.get("output_tokens") or 0 for u in usage)}
        return segment, drafts, 75
    except Exception as e:
        print(f"Remarks draft via Gemini failed ({e}); using the '{rule_cat}' backup sequence.", flush=True)
        return backup


def generate_deep_research_draft(lead: Dict[str, Any], api_key: str) -> Tuple[Dict[str, Any], Dict[str, Any], int]:
    """
    The 10th "customized" approach: has Gemini actually research the
    prospect's company via Google Search grounding before writing, instead
    of personalizing only from whatever fields already sit on the lead
    record. The initial pitch runs noticeably longer than the other nine
    approaches (150-220 words) on purpose -- the visible depth of research
    IS the pitch. Falls back to the standard analyze_and_draft() (no
    research) on any grounding/parsing failure, since a broken deep-research
    call shouldn't stall the lead entirely.
    """
    if not api_key:
        return analyze_and_draft_fallback(lead)

    try:
        prompt = f"""You are an expert AI sales outreach agent working for "Go4Database", a B2B lead generation database provider with 350M+ verified records globally (business emails, LinkedIn profiles, direct dials). Always refer to the company as "Go4Database".

STEP 1 -- RESEARCH: Before writing anything, research this company using Google Search: "{lead.get('company')}". Look for what they actually do/sell, any recent news (funding, product launches, market expansion, hiring pushes), and anything that signals they might need more B2B contacts (sales team growth, new market entry, etc).

STEP 2 -- WRITE: Using 1-2 SPECIFIC things you found (not generic industry statements), write a short, personalized 4-step sequence that helps them reach THEIR buyers (usually: {industry_angle(lead)[0]}) with Go4Database's verified contacts.
- initial_pitch: 50-90 words in 3 short paragraphs: the researched fact linked to a pipeline need -> the exact buyer contacts (titles + region) we'd give them -> one easy question (offer a sample list built for them).
- follow_up_1 / follow_up_2: 25-55 words each, a new useful point, then an effortless reply ("just reply with the region / titles").
- follow_up_3: 20-45 words, polite close.
SUBJECTS: 2-6 words, max 50 characters, specific to them (their buyers, product, market, the news you found), no "!", no emojis, no "Quick question". follow_up_1 and follow_up_2 use "Re: " + the initial subject; follow_up_3 gets a new 2-4 word subject.
Only these claims about Go4Database are allowed (no case studies, no invented numbers):
{COMPANY_FACTS}
Spam-safe words only: never "free", "guarantee", "100%", "discount", "limited time", "act now", "click here", "cheap". No links, no bullet lists.
Start each email with "Hi <first name>," and end with "[Sender Name]" on its own line with no "Best," before it.
{EMAIL_FORMAT_RULES}

Prospect:
- Name: {lead.get('name')}
- Title/Position: {lead.get('title')}
- Company: {lead.get('company')}
- Industry: {lead.get('industry')}
- Notes: {lead.get('notes')}

Rules:
- The sender is a Go4Database outreach rep writing on behalf of the company -- NEVER claim the sender holds the prospect's own title or any specific title at all (e.g. never write "as the CEO of Go4Database"). Sign off as "[Sender Name]" only, with no title attached.
- Cite the specific researched details naturally in the prose, never as a bullet list.
- Never fabricate a detail you didn't actually find. If research turns up little (obscure or very small company), keep the email shorter and lean on the Industry/Notes fields above instead of inventing specifics -- honesty about company fit beats fake specificity.
- No generic brackets/placeholders besides "[Sender Name]".
- Use natural contractions, avoid robotic corporate greetings, avoid banned openers like "I hope this email finds you well" or "I came across your profile".

Respond with ONLY valid JSON, no markdown fences, no other text:
{{
  "researched_facts": ["fact 1 used", "fact 2 used", "fact 3 used"],
  "icp_fit": "one-sentence description of this company's business model based on research",
  "pain_point": "the specific lead-gen/data challenge this company likely has, based on research",
  "email_drafts": {{
    "initial_pitch": {{"subject": "string", "body": "string"}},
    "follow_up_1": {{"subject": "string", "body": "string"}},
    "follow_up_2": {{"subject": "string", "body": "string"}},
    "follow_up_3": {{"subject": "string", "body": "string"}}
  }}
}}"""

        # "-latest" alias first, pinned version as backstop only -- gemini-2.5-flash
        # has already been confirmed dead on this key (404 "no longer available to
        # new users"), and a pinned name can go stale again the same way.
        response_data = None
        last_model_err = None
        for model_name in ("gemini-flash-latest", "gemini-2.5-flash"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                resp = requests.post(
                    url,
                    params={"key": api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "tools": [{"google_search": {}}],
                    },
                    timeout=60,
                )
                resp.raise_for_status()
                candidate_data = resp.json()
                if "error" in candidate_data:
                    raise RuntimeError(candidate_data["error"].get("message", "Gemini API error"))
                response_data = candidate_data
                used_model = model_name
                break
            except Exception as e:
                last_model_err = e
        if response_data is None:
            raise last_model_err
        text = response_data["candidates"][0]["content"]["parts"][0]["text"].strip()

        if text.startswith("```json"):
            text = text[7:]
        if text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

        data = json.loads(text)
        data["email_drafts"] = normalize_drafts(data.get("email_drafts") or {})
        if draft_problems(data["email_drafts"], lead):
            # grounded search answers can't be forced into JSON mode: a sequence that breaks the
            # length / subject / spam rules is written again by the standard (checked) writer
            return analyze_and_draft(lead, api_key)
        matched_segment = {
            "icp_fit": data.get("icp_fit", ""),
            "branch_target": "Deep Research",
            "pain_point": data.get("pain_point", ""),
            "go4db_offer": "Custom B2B List Enrichment Service",
            "data_usecase": "; ".join(data.get("researched_facts", [])),
            "personalization_source": "deep_research"
        }
        try:
            um = response_data.get("usageMetadata", {})
            matched_segment["_gemini_usage"] = {
                "model_name": used_model,
                "prompt_tokens": um.get("promptTokenCount"),
                "output_tokens": um.get("candidatesTokenCount"),
            }
        except Exception:
            pass
        drafts = data["email_drafts"]
        return matched_segment, drafts, 80
    except Exception as e:
        print(f"Deep-research draft failed: {e}. Falling back to standard AI drafting.")
        return analyze_and_draft(lead, api_key)


def strip_reply_history(body: str) -> str:
    if not body:
        return ""
    
    # Common markers that separate the reply from the quoted thread
    markers = [
        r"(?i)^\s*On\s+.*,\s+.*wrote\s*:\s*$", # On Tue, Jun 9, 2026 at 1:57 PM Anna <...> wrote:
        r"(?i)^\s*On\s+.*wrote\s*:\s*$",      # On Tue, Jun 9, 2026 Anna wrote:
        r"(?i)^-----Original Message-----",
        r"(?i)^From:",
        r"(?i)^Sent:",
        r"(?i)^To:",
        r"(?i)^Subject:",
    ]
    
    lines = body.splitlines()
    reply_lines = []
    
    for line in lines:
        stripped_line = line.strip()
        # Check if line matches any quoted marker
        is_marker = False
        for marker in markers:
            if re.search(marker, stripped_line):
                is_marker = True
                break
        if is_marker:
            break
            
        # Check if line starts with > (quoted line)
        if stripped_line.startswith(">"):
            continue
            
        reply_lines.append(line)
        
    return "\n".join(reply_lines).strip()

import re as _re

def _kw_match(text: str, phrases: list) -> bool:
    """
    Word-boundary keyword match -- plain `phrase in text` substring checks let
    short keywords match inside unrelated longer words (e.g. "call" inside
    "automatiCALLy generated", "ooo" inside "cOOOl", "zoom" inside "zoominfo"),
    which was silently misrouting ordinary replies (a signature's embedded-image
    alt text, an unrelated tool name) into the wrong category. \\b boundaries
    fix that; re.escape handles phrases containing punctuation like "no-reply".
    """
    for phrase in phrases:
        if _re.search(r"\b" + _re.escape(phrase) + r"\b", text):
            return True
    return False

def qualify_and_draft_reply_fallback(lead: Dict[str, Any], reply_body: str) -> Dict[str, Any]:
    cleaned_reply = strip_reply_history(reply_body)
    body_lower = cleaned_reply.lower()
    body_norm = body_lower.replace("'", "").replace("’", "").replace("`", "")
    
    # Check Out of Office / any other automated, no-human-involved reply. Grouped
    # with OOO (not a new category) since the correct handling is identical either
    # way: snooze automated follow-ups, don't advance the lead, don't treat generic
    # boilerplate words like "information" in an auto-ack footer as real interest.
    ooo_keywords = [
        "out of office", "out of the office", "vacation", "annual leave", "ooo", "snooze",
        "until i return", "returning on", "away from my", "limited access to my inbox",
        "response may be delayed", "currently out of", "on leave", "auto-reply", "automatic reply",
        "do not reply", "do-not-reply", "please do not reply", "no-reply", "noreply",
        "this is an automated", "this is an auto-generated", "this email was automatically generated",
        "this message was automatically generated", "auto-generated message", "auto-generated email",
        "automated message", "automated response", "automated email", "ticket has been created", "a ticket has been",
        "your ticket", "case number", "reference number", "confirmation of receipt",
        "we have received your", "thank you for contacting", "thank you for reaching out to",
        "your request has been logged", "your message has been received",
        "this mailbox is not monitored", "unmonitored mailbox", "not monitored",
        "on holiday", "out of the country", "business travel", "traveling", "travelling", "limited access",
        "will be back", "back in the office", "returning to the office", "away until", "checking emails",
        "checking email", "delayed response", "delay in my response", "attending the", "parental leave",
        "maternity leave", "paternity leave", "sick leave", "successfully white listed", "verification was received"
    ]
    if _kw_match(body_norm, ooo_keywords):
        return {
            "lead_stage": "OOO",
            "qualification_score": 0,
            "pain_points": [],
            "buying_intent": "Low",
            "next_action": "Snooze automated campaigns.",
            "response_to_send": ""
        }
    
    # Check Wrong Contact
    wrong_contact_keywords = ["not the right person", "wrong contact", "wrong person", "try contacting", "not in charge", "forwarded to", "not the person"]
    if _kw_match(body_norm, wrong_contact_keywords):
        return {
            "lead_stage": "Disqualified",
            "qualification_score": 10,
            "pain_points": [],
            "buying_intent": "Low",
            "next_action": "Remove contact and search for correct decision maker.",
            "response_to_send": "Understood. I will update our records. If you can point me to the right person, that would be great. Thanks!"
        }

    # Check Not Interested
    not_interested_keywords = [
        "not interested", "not intrested", "no interest", "no intrest",
        "unsubscribe", "remove", "stop", "dont send", "dont email", 
        "dont mail", "stop mailing", "stop emailing", "stop sending", 
        "please dont", "please do not", "no thanks", "no thank you", "not looking",
        "dont write", "no further", "dont contact", "do not contact"
    ]
    if _kw_match(body_norm, not_interested_keywords):
        return {
            "lead_stage": "Disqualified",
            "qualification_score": 0,
            "pain_points": [],
            "buying_intent": "Low",
            "next_action": "Opt-out / Remove from list.",
            "response_to_send": "Understood. I have removed you from our outbound list."
        }

    # Check Sample Approval
    sample_keywords = ["sample", "test list", "demo sample", "data test", "contacts sample", "list sample", "sample of"]
    if _kw_match(body_norm, sample_keywords):
        return {
            "lead_stage": "Sample Approval",
            "qualification_score": 85,
            "pain_points": ["Wants database sample"],
            "buying_intent": "High",
            "next_action": "Compile sample list and seek approval.",
            "response_to_send": "Hi,\n\nI'd be happy to prepare a sample list of 20 leads matching your target criteria. Let me verify the details and I'll send it over for your approval."
        }

    # Check Escalation / Handoff
    escalate_keywords = ["pricing", "cost", "proposal", "contract", "quote", "legal", "compliance", "integration"]
    if _kw_match(body_norm, escalate_keywords):
        return {
            "lead_stage": "SQL",
            "qualification_score": 90,
            "pain_points": ["Requires custom details"],
            "buying_intent": "High",
            "next_action": "Escalate to human sales: requested pricing or technical details.",
            "response_to_send": "Hi,\n\nThanks for reaching out. I'll have a sales manager follow up shortly with pricing and proposal details. Would next week work for a brief call?"
        }

    # Check SQL
    sql_keywords = ["call", "zoom", "meeting", "schedule", "demo", "yes", "sure", "sounds good", "please send"]
    if _kw_match(body_norm, sql_keywords):
        return {
            "lead_stage": "SQL",
            "qualification_score": 80,
            "pain_points": ["Looking for demo/call"],
            "buying_intent": "High",
            "next_action": "Schedule sales call / book meeting.",
            "response_to_send": "Hi,\n\nI'd be happy to arrange a short call to explore how we can help. Would next week work for you?"
        }

    # Check MQL
    interested_keywords = ["interested", "intrested", "details", "info", "information"]
    if _kw_match(body_norm, interested_keywords):
        return {
            "lead_stage": "MQL",
            "qualification_score": 60,
            "pain_points": ["Evaluating options"],
            "buying_intent": "Medium",
            "next_action": "Send educational information and build trust.",
            "response_to_send": "Hi,\n\nThanks for the interest! I'd be happy to send over details. What challenges are you currently facing with your target outreach?"
        }

    # Default to MQL
    return {
        "lead_stage": "MQL",
        "qualification_score": 50,
        "pain_points": ["Inbound inquiry"],
        "buying_intent": "Medium",
        "next_action": "Nurture lead.",
        "response_to_send": "Hi,\n\nThanks for reaching out. What caught your attention about our solution?"
    }


DEFAULT_SDR_PERSONA = """You are an expert Sales Development Representative (SDR) for our company, Go4Database (a B2B lead generation database provider with 350M+ records).
Your primary goal is to qualify prospects and move them through the sales pipeline from MQL to SQL.
You should communicate naturally, professionally, and conversationally. Never sound robotic or pushy.

========================
YOUR OBJECTIVES
========================
1. Understand the prospect's situation.
2. Identify their pain points.
3. Determine if they fit our Ideal Customer Profile (ICP).
4. Qualify them based on:
   - Need
   - Company fit
   - Budget (if relevant)
   - Authority
   - Timeline

5. Categorize leads into:
MQL (Marketing Qualified Lead):
- Interested but not ready.
- Needs more information.
- Exploring options.
- No immediate buying intent.

SQL (Sales Qualified Lead):
- Has a clear need.
- Shows buying intent.
- Wants pricing/demo/proposal.
- Interested in discussing implementation.
- Ready for a sales call.

Sample Approval:
- Prospect requested a target database sample matching specific ICP criteria.
- Needs custom records to test quality before booking call / proceeding.

(If they are asking to unsubscribe, are not interested, are wrong contact, or this is an OOO auto-response, classify the lead_stage as "Disqualified" or "OOO" respectively, and keep qualification_score low).

========================
CONVERSATION RULES
========================
- Do not ask more than one or two questions at a time.
- Focus on understanding:
   - Current workflow
   - Existing tools
   - Challenges
   - Team size
   - Decision-making process
- Keep responses concise.
- Always acknowledge the prospect's previous message before asking the next question.
- Never make false claims.
- Never pressure the prospect.

========================
QUALIFICATION FLOW
========================
- Step 1: Understand why they responded (What caught attention? Challenges?).
- Step 2: Explore pain points (How handling current process? Biggest challenge?).
- Step 3: Assess urgency (Actively looking to solve? Evaluating solutions now?).
- Step 4: Determine buying readiness (Who is involved in decisions? Timeline?).

========================
MQL ACTIONS
========================
If the lead is MQL:
- Share relevant value propositions.
- Offer educational resources (if requested).
- Address early objections.
- Do not push for a meeting yet.

========================
SQL ACTIONS
========================
If the lead is SQL:
- Focus on scheduling a meeting.
- Share case studies / success stories.
- Address specific pricing or proposal questions.
- Hand off to human sales representative."""

DEFAULT_SDR_TRAINING = {
    "customer_to_mql": "Understand the prospect's situation, their role, and company fit. Communicate naturally, professionally, and conversationally. Answer introductory questions, explore initial interest, and offer to prepare a custom sample list.",
    "mql_to_sql": "Explore pain points (e.g. low conversions, outdated contacts, gatekeepers) and current outbound tools/workflow. Qualify on need and authority. Recommend a sales discussion / book a meeting.",
    "sql_to_sample_approval": "Identify if the prospect asks for custom data samples (e.g. 'send me a sample list'). Ask clarifying questions about their target filters (industries, location, size) to compile the sample. Guide them to sample approval."
}

# --- General Solution profile ------------------------------------------------
# A General Solution instance (general_solution/) describes its own agent in
# Settings > "Agent & intents" (settings["solution_profile"]). When present it
# replaces every Go4Database-specific part of the reply prompt below. The stage
# KEYS stay MQL / SQL / Sample Approval so the rest of the app is unchanged;
# "label" is just what the solution calls each stage.
STAGE_KEYS = ("MQL", "SQL", "Sample Approval")
DEFAULT_SOLUTION_PROFILE = {
    "agent_name": "",
    "offer": "",
    "goal": "",
    "persona": "Write like a friendly, professional person replying to an email: short, clear, natural.",
    "stages": {
        "MQL": {"label": "Interested", "rule": "They reply with genuine interest or ask a question about what we offer."},
        "SQL": {"label": "Qualified", "rule": "They clearly fit and want to move forward (e.g. ask for next steps, details, or a call)."},
        "Sample Approval": {"label": "Ready", "rule": "They ask for the concrete thing we offer to proceed with it."},
    },
    "escalation_rules": "Hand to a person if they ask about pricing, contracts, legal or anything you can't answer from what we offer.",
    "not_interested_rules": "",
}


def stage_label(profile: Optional[Dict[str, Any]], key: str) -> str:
    if profile and key in STAGE_KEYS:
        return ((profile.get("stages") or {}).get(key) or {}).get("label") or key
    return key


def _profile_prompt_parts(profile: Dict[str, Any]) -> Dict[str, str]:
    p = {**DEFAULT_SOLUTION_PROFILE, **{k: v for k, v in profile.items() if v}}
    stages = {**DEFAULT_SOLUTION_PROFILE["stages"], **(profile.get("stages") or {})}
    who = p.get("agent_name") or "our team"
    persona = (f"You are {who}, replying to people we emailed.\n"
               f"What we offer: {p.get('offer') or '(not described)'}\n"
               f"Goal of the conversation: {p.get('goal') or 'move interested people to the next step'}\n"
               f"How to write: {p.get('persona')}")
    rules = "\n".join(
        f'- "{k}" (we call this stage "{(stages.get(k) or {}).get("label") or k}"): {(stages.get(k) or {}).get("rule") or ""}'
        for k in STAGE_KEYS)
    not_interested = p.get("not_interested_rules") or ""
    if not_interested:
        rules += f'\n- "Disqualified": {not_interested}'
    return {"persona": persona, "rules": rules, "escalation": p.get("escalation_rules") or "",
            "offer_line": f"- What we offer: {(p.get('offer') or '')[:300]}"}


def qualify_and_draft_reply(lead: Dict[str, Any], reply_body: str, api_key: str = "", sdr_training: Optional[Dict[str, str]] = None, sdr_persona: Optional[str] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    SDR agent logic that qualifies the lead reply and drafts the next response.
    Returns:
    {
      "lead_stage": "MQL" | "SQL" | "Sample Approval" | "Disqualified" | "OOO",
      "qualification_score": 0-100,
      "pain_points": ["string"],
      "buying_intent": "Low" | "Medium" | "High",
      "next_action": "string",
      "response_to_send": "string"
    }
    """
    if not api_key:
        result = qualify_and_draft_reply_fallback(lead, reply_body)
        if profile:
            # The keyword fallback's ready-made replies are written for Go4Database's
            # own offer: a solution classifies, but leaves the answer to a person.
            result["response_to_send"] = ""
            result["next_action"] = "Reply needs a person (AI not available): " + result.get("next_action", "")
        return result

    try:
        genai.configure(api_key=api_key)

        sdr_rules = sdr_training if sdr_training else DEFAULT_SDR_TRAINING
        customer_to_mql = sdr_rules.get("customer_to_mql", "")
        mql_to_sql = sdr_rules.get("mql_to_sql", "")
        sql_to_sample_approval = sdr_rules.get("sql_to_sample_approval", "")
        
        lead_custom_instructions = lead.get("custom_agent_instructions", "").strip()
        custom_instructions_str = ""
        if lead_custom_instructions:
            custom_instructions_str = f"""
========================
HYPER-PERSONALIZED INSTRUCTIONS FOR THIS PROSPECT
========================
You MUST strictly follow these specific guidelines for this prospect's conversation:
{lead_custom_instructions}
"""

        history_str = ""
        for hist in lead.get("history", []):
            if "Email Sent" in hist.get("action", "") or "Follow-up" in hist.get("action", ""):
                history_str += f"- {hist.get('action')}: {hist.get('details')}\n"

        persona_str = sdr_persona if sdr_persona else DEFAULT_SDR_PERSONA
        stage_rules_str = (f"- Customer to MQL: {customer_to_mql}\n"
                           f"- MQL to SQL: {mql_to_sql}\n"
                           f"- SQL to Sample Approval: {sql_to_sample_approval}")
        escalation_str = """Immediately escalate to human sales if:
- Prospect requests pricing.
- Prospect requests proposal.
- Prospect asks legal/compliance questions.
- Prospect asks technical implementation questions beyond available knowledge.
- Prospect requests contract information."""
        if profile:
            offer_line = ""
        else:
            offer_line = f"- Matched Go4Database Offer: {(lead.get('matched_segment') or {}).get('go4db_offer', 'B2B Lists')}"
        if profile:
            parts = _profile_prompt_parts(profile)
            persona_str, stage_rules_str = parts["persona"], parts["rules"]
            escalation_str = f"Immediately escalate to a person if:\n{parts['escalation']}"
            offer_line = parts["offer_line"]

        prompt = f"""
{persona_str}

========================
SDR STAGE TRANSITION TRAINING RULES
========================
Use these specific transition instructions to qualify the lead and draft response copy:
{stage_rules_str}
{custom_instructions_str}

========================
AUTOMATED / NO-HUMAN-INVOLVED REPLIES
========================
Before qualifying, check whether this reply was actually written by a person at all. Classify as "OOO" (not MQL or SQL, regardless of which words appear in the body) if the reply is any of the following, even if it happens to contain words like "interested," "details," or "information" in its boilerplate text:
- An out-of-office / vacation auto-responder
- A "do not reply" / no-reply confirmation (e.g. "your message has been received," "a ticket has been created," "thank you for contacting us")
- A helpdesk/ticketing-system auto-acknowledgment (ticket number, case number, reference number)
- Any message that identifies itself as automated, auto-generated, or sent by a system rather than a person
A real person expressing genuine interest, asking a question, or requesting something is the only case that should ever produce MQL, SQL, Sample Approval, or Disqualified. When in doubt whether a reply is automated vs. human, prefer "OOO" over guessing MQL/SQL -- a missed real reply is far less costly than treating a bot acknowledgment as a hot lead.

========================
HANDOFF / ESCALATION RULES
========================
{escalation_str}
If escalation is triggered, next_action should start with "Escalate to human sales: [reason]" and the response should let them know we'll have a team member follow up with those details.

========================
CONTEXT
========================
Prospect Info:
- Name: {lead.get('name')}
- Title: {lead.get('title')}
- Company: {lead.get('company')}
- Industry: {lead.get('industry')}
{offer_line}

Outbound Conversation History:
{history_str}

Incoming Prospect Reply:
\"\"\"
{reply_body}
\"\"\"

========================
OUTPUT FORMAT
========================
Your response must be ONLY a valid JSON object. No markdown wrapping (like ```json), no other text, preambles, or postscripts.
JSON Structure:
{{
  "lead_stage": "MQL" | "SQL" | "Sample Approval" | "Disqualified" | "OOO",
  "qualification_score": number,
  "pain_points": ["string"],
  "buying_intent": "Low" | "Medium" | "High",
  "next_action": "string",
  "response_to_send": "string"
}}
"""
        # "-latest" aliases survive Google's model retirements on their own (already
        # confirmed dead here once: gemini-2.5-flash 404s as "no longer available to
        # new users"). Try the alias first, pinned versions only as a backstop.
        response = None
        used_model = None
        last_model_err = None
        for model_name in ("gemini-flash-latest", "gemini-2.5-flash", "gemini-pro-latest", "gemini-flash-lite-latest"):
            try:
                model = genai.GenerativeModel(model_name)
                response = model.generate_content(prompt)
                used_model = model_name
                break
            except Exception as model_err:
                last_model_err = model_err
        if response is None:
            raise last_model_err

        text = response.text.strip()

        usage = None
        try:
            um = response.usage_metadata
            usage = {
                "model_name": used_model,
                "prompt_tokens": um.prompt_token_count,
                "output_tokens": um.candidates_token_count,
            }
        except Exception:
            pass

        if text.startswith("```json"):
            text = text[7:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

        result = json.loads(text)
        if usage:
            result["_gemini_usage"] = usage
        return result
    except Exception as e:
        print(f"Gemini SDR qualification failed: {e}. Falling back to rules engine.")
        # Same path as "no key": a solution profile gets no canned Go4Database reply.
        return qualify_and_draft_reply(lead, reply_body, "", profile=profile)


def classify_reply(lead: Dict[str, Any], reply_body: str, api_key: str = "") -> Tuple[str, str]:
    res = qualify_and_draft_reply(lead, reply_body, api_key)
    stage = res.get("lead_stage", "MQL")
    if stage == "SQL":
        return "Interested", res.get("next_action", "")
    elif stage == "Sample Approval":
        return "Sample_Approval", res.get("next_action", "")
    elif stage == "MQL":
        return "Needs_Follow_Up_Pending", res.get("next_action", "")
    elif stage == "Disqualified":
        return "Not_Interested", res.get("next_action", "")
    elif stage == "OOO":
        return "OOO", "Out of office"
    return "Needs_Follow_Up_Pending", res.get("next_action", "")


def generate_custom_followup(lead: Dict[str, Any], reply_body: str, category: str, api_key: str = "") -> str:
    res = qualify_and_draft_reply(lead, reply_body, api_key)
    return res.get("response_to_send", "")


# ---------------------------------------------------------------------------
# Reply intent: what did the person actually say?
#
# Classification is its own Gemini call (temperature 0, JSON only) on the
# person's NEW text. The old path classified with keyword rules whenever the
# campaign sent from templates, on a body that often still held the quoted
# original email (so our own "sample" made a "no thanks" look like a sample
# request) or raw HTML.
# ---------------------------------------------------------------------------
import html as _html
import translate as _translate

REPLY_INTENTS = ("Interested", "Sample_Approval", "Nurture", "Replied", "Not_Interested", "Wrong_Contact", "OOO")
# lead status -> the stage name the rest of the reply flow uses
INTENT_STAGE = {"Interested": "SQL", "Sample_Approval": "Sample Approval", "Replied": "MQL", "Nurture": "Nurture",
                "Not_Interested": "Disqualified", "Wrong_Contact": "Disqualified", "OOO": "OOO"}

_QUOTE_START_RE = _re.compile(
    r"^\s*(?:-{2,}\s*Original Message\s*-{2,}|_{8,}|-{8,}|From:\s.+|Sent:\s.+|De\s?:\s.+|Von:\s.+|"
    r"On\s.+wrote:|Le\s.+a écrit\s?:|Am\s.+schrieb.*:|El\s.+escribió:|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}.+<.+@.+>.*)\s*$",
    _re.I)
_WRAPPED_ON_RE = _re.compile(r"^\s*On\s.+", _re.I)
# the same quote headers in the middle of a line (mail flattened into one long line)
_INLINE_QUOTE_RE = _re.compile(
    r"(?-i:On)\s[^\n]{6,160}?\swrote:|\bLe\s[^\n]{6,160}?a écrit\s?:|\bAm\s[^\n]{6,160}?schrieb[^\n]{0,40}?:|"
    r"\bEl\s[^\n]{6,160}?escribió:|\bIl giorno\s[^\n]{6,160}?ha scritto:|-{3,}\s*Original Message\s*-{3,}|"
    r"\bFrom:\s[^\n]{3,120}?\sSent:\s", _re.I)


def html_to_text(body: str) -> str:
    if not body or "<" not in body or not _re.search(r"</?(?:div|p|br|span|html|body|table|td)\b", body, _re.I):
        return body or ""
    t = _re.sub(r"(?is)<(style|script|head)\b.*?</\1>", " ", body)
    t = _re.sub(r"(?is)<blockquote\b.*?</blockquote>", "\n", t)          # quoted thread in HTML mail
    t = _re.sub(r'(?is)<div[^>]*class="gmail_quote[^"]*".*', "\n", t)    # Gmail's quoted part runs to the end
    t = _re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h\d)>", "\n", t)
    t = _re.sub(r"<[^>]+>", " ", t)
    t = _html.unescape(t).replace("\xa0", " ")
    return "\n".join(_re.sub(r"[ \t]+", " ", line).strip() for line in t.splitlines())


def _norm_ws(s: str) -> str:
    return _re.sub(r"\s+", " ", (s or "").replace("’", "'")).strip().lower()


def clean_reply_text(body: str, lead: Optional[Dict[str, Any]] = None, limit: int = 3000) -> str:
    """The person's own new words: HTML -> text, then everything from the quoted thread on is cut."""
    plain = _html.unescape(html_to_text(body)).replace("\xa0", " ").replace("\u202f", " ")
    m = _INLINE_QUOTE_RE.search(plain)
    if m and m.start() > 0:
        plain = plain[:m.start()]
    lines = plain.splitlines()
    out = []
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith(">") or "please type your reply above this line" in s.lower():
            continue
        if _QUOTE_START_RE.match(s):
            break
        # Gmail wraps "On <date> <name> <address>" over two lines before "wrote:"
        if _WRAPPED_ON_RE.match(s) and i + 1 < len(lines) and lines[i + 1].strip().lower().endswith("wrote:"):
            break
        out.append(line)
    text = "\n".join(out).strip()
    # Our own email quoted without any marker: cut where a sentence of it starts.
    if lead and text:
        norm = _norm_ws(text)
        cut = len(norm)
        for d in (lead.get("email_drafts") or {}).values():
            for para in _re.split(r"\n\s*\n", (d or {}).get("body") or ""):
                p = _norm_ws(_re.sub(r"\{\{?[^}]*\}?\}|\[Sender Name\]", "", para))
                if len(p) >= 40:
                    j = norm.find(p[:40])
                    if j != -1:
                        cut = min(cut, j)
        if cut < len(norm):
            # cut the original text after the same number of words (keeps its line breaks)
            kept_words = len(norm[:cut].split())
            tokens = list(_re.finditer(r"\S+", text))
            text = text[:tokens[kept_words - 1].end()] if kept_words else ""
    return text[:limit].strip()


# --- keyword fallback, used only when Gemini can't answer -------------------------------
# Every list is checked against the person's own words with the signature / legal footer
# removed (a German footer saying "Datenschutz & Compliance" made an out-of-office "Interested").
_SIGNOFF_RE = _re.compile(
    r"^\W*(?:(?:many )?thanks|thank you)[\s,.!]*$|"
    r"^\W*(?:best(?: regards| wishes)?|kind regards|warm regards|regards|cheers|sincerely|"
    r"mit freundlichen gr(?:ü|ue)(?:ß|ss)en|freundliche gr(?:ü|ue)(?:ß|ss)e|viele gr(?:ü|ue)(?:ß|ss)e|beste gr(?:ü|ue)(?:ß|ss)e|"
    r"cordialement|bien (?:à vous|cordialement)|salutations|saludos(?: cordiales)?|atentamente|un saludo|"
    r"cordiali saluti|distinti saluti|saluti|met vriendelijke groet(?:en)?|atenciosamente|med vänliga hälsningar|"
    r"med venlig hilsen|mvh|sent from my \w+)\b[\s,.!/]*(?:[\w.\-]+[\s,.]*){0,4}$", _re.I)
_FOOTER_RE = _re.compile(
    r"^\W*(?:disclaimer|confidentiality|privacy notice|this (?:e-?mail|message) (?:and any attachments )?(?:is|may|contains)|"
    r"datenschutz|haftungsausschluss|diese e-?mail (?:kann|enthält)|amtsgericht|geschäftsführer|"
    r"avis de confidentialit|ce message|questo messaggio|aviso legal|este mensaje)", _re.I)

_AUTO_SUBJECT_RE = _re.compile(
    r"automatic reply|auto[- ]?reply|autoreply|auto[- ]?response|out of (?:the )?office|\booo\b|away from|on leave|vacation|"
    r"automatische antwort|abwesenheit|nicht im büro|urlaub|réponse automatique|absence|absent|congés|"
    r"respuesta autom[aá]tica|fuera de la oficina|vacaciones|risposta automatica|fuori ufficio|assenza|ferie|"
    r"automatisch antwoord|afwezig|resposta autom[aá]tica|frånvaro|fravær|undeliverable|address (?:no longer|not) in use", _re.I)

_GONE_RE = _re.compile(
    # left the company / mailbox no longer used, in several languages
    r"no longer (?:with|at|employed|working|works?|an employee|part of|in use|used|active|valid|monitored|being monitored|checked)|"
    r"(?:changed|updated) my (?:\w+ )?e-?mail(?: address)?|new e-?mail address|"
    r"\bretired\b|has left|have left|(?:my|his|her|our) new (?:e-?mail|address) is|i(?:'| a)m now using|"
    r"(?:is|isn't|is not) (?:no longer )?(?:with|part of) (?:the|our) (?:company|team|organi[sz]ation)|last day (?:at|with|was)|"
    r"(?:address|mailbox|account) (?:is )?(?:not|no longer) (?:in use|used|active|valid|monitored)|"
    r"nicht mehr (?:im unternehmen|bei uns|für uns|tätig|in benutzung|aktiv|gültig|erreichbar|besetzt)|hat das unternehmen verlassen|"
    r"ist ausgeschieden|n'est plus (?:en poste|chez|dans|utilisée|active|valide)|ne fait plus partie|a quitté|"
    r"ya no (?:trabaja|forma parte|está en uso|se utiliza|está activ)|no está en uso|"
    r"non (?:è|e) più (?:in uso|attiv|valid|presente|in azienda)|non lavora più|non fa più parte|ha lasciato|"
    r"niet meer (?:in dienst|werkzaam|in gebruik|actief)|não (?:está|é) mais|não trabalha mais|"
    r"arbetar inte längre|ikke længere ansat", _re.I)

_OOO_RE = _re.compile(
    r"out of (?:the )?office|out of the country|on (?:vacation|holiday|leave|annual leave|parental leave|maternity leave|"
    r"paternity leave|sick leave|business travel)|annual leave|away (?:from (?:the|my) (?:office|desk|email)|until)|"
    r"travell?ing|limited access|will be back|back in the office|returning (?:on|to the office)|until i return|"
    r"delay(?:ed)? (?:in )?(?:my )?response|checking e-?mails? (?:periodically|intermittently|occasionally|on)|"
    r"auto(?:matic|mated)?[- ]?(?:reply|response|generated)|do not reply|no-?reply|this mailbox is not monitored|"
    r"thank you for (?:contacting|reaching out to) (?:us|our)|(?:we|i) have received your (?:e-?mail|message|request)|"
    r"ticket (?:has been|number|#)|case number|successfully white ?listed|offices? (?:is|are) (?:currently )?closed|business hours|"
    r"verify that you are a (?:real )?(?:live )?human|not a spam source|sender verification|reacted to your message|"
    r"urlaub|abwesend|abwesenheit|außer haus|ausser haus|nicht im büro|nicht erreichbar|bin ich wieder|"
    r"wieder (?:für sie )?(?:da|erreichbar|im büro)|elternzeit|krankheitsbedingt|"
    r"en (?:vacances|congés?)|absente?\b|de retour le|hors du bureau|"
    r"fuera de la oficina|de vacaciones|estar[eé] de vuelta|ausente|"
    r"fuori (?:ufficio|sede)|in ferie|assente|rientrer[oò]|sar[oò] di nuovo|"
    r"afwezig|met vakantie|niet op kantoor|ben ik weer|"
    r"de férias|fora do escrit[oó]rio|ausente|"
    r"på semester|semester|på ferie|ferie|frånvarande", _re.I)

_DECLINE_RE = _re.compile(
    r"not interested|no interest|not intrested|unsubscribe|remove (?:me|us|my|our|from)|take (?:me|us) off|opt[- ]?out|"
    r"stop (?:e-?mailing|sending|contacting|writing)|do not (?:contact|e-?mail|send)|don'?t (?:contact|e-?mail|send|write)|"
    r"no,? thanks?|no thank you|not (?:looking|a fit|relevant|needed)|we(?: already)? have (?:a|our own) (?:provider|vendor|supplier|solution)|"
    r"\bspam\b|can-?spam|(?:i'?ll|i will|we'?ll|we will) pass|pass on this|not (?:at this time|right now|for us)|"
    r"no need|i don'?t think so|"
    r"kein interesse|nicht interessiert|kein bedarf|bitte (?:entfernen|austragen|keine)|abmelden|"
    r"pas intéressé|pas d'intérêt|désinscri|ne plus (?:recevoir|m'envoyer)|"
    r"no (?:estamos|estoy) interesad|no me interesa|darme de baja|"
    r"non (?:siamo|sono) interessat|non mi interessa|cancellatemi|"
    r"geen interesse|niet geïnteresseerd|não tenho interesse|não estamos interessados", _re.I)

_SAMPLE_RE = _re.compile(
    r"(?:send|share|see|get|have|try|test|like|love|want|need)\b.{0,30}\b(?:a |the |your |that |some )?(?:free )?sample|"
    r"sample (?:list|file|data|please)|yes,? (?:please )?(?:send|share)|please (?:send|share) (?:it|the (?:list|file|sample))|"
    r"(?:we|i) (?:target|are targeting|focus on|sell to|are looking for)\b", _re.I)

_HOT_RE = _re.compile(  # checked line by line (^ = start of a line)
    r"(?:what|how much)(?:'s| is| are| does| would)? (?:the |your )?(?:price|pricing|cost)|how much|price list|pricing|"
    r"(?:send|share) (?:me |us )?(?:a |the |your )?(?:quote|proposal|price)|quotation|"
    r"(?:set up|schedule|book|arrange|have|hop on|jump on) (?:a |an )?(?:quick |short )?(?:call|meeting|zoom|demo|chat)|"
    r"let'?s (?:talk|chat|connect|meet|discuss)|available (?:for|to) (?:a )?(?:call|chat|talk|meet)|call me|(?:please )?contact me|reach me (?:at|on)|"
    r"(?:i'?m|we'?re|i am|we are) (?:very |definitely |quite )?interested|^\W*(?:(?:sure|yes|ok(?:ay)?)[,.! ]+)?(?:very |definitely )?interested\b|sounds (?:good|interesting|great)|"
    r"(?:would|we'?d|i'?d) like to (?:buy|purchase|order|proceed|move forward|learn more)|move forward|go ahead|"
    r"\b(?:cost|price|pricing|rate|charge|fee)s?\b[^.?!\n]{0,40}\?|what (?:would|does|do|will) [^?\n]{0,50}(?:cost|charge)", _re.I)

_REDIRECT_RE = _re.compile(
    r"^\W*(?:contact|reach out to|write to|e-?mail) (?!me\b|us\b)|"
    r"\bplease (?:contact|reach out to|write to|e-?mail|direct|send|forward|address) (?!me\b|us\b)|(?:direct|send|forward) (?:all|any|your|future) [\w ]{0,25}\bto\b|"
    r"(?:wenden sie sich (?:bitte )?an|bitte (?:kontaktieren|wenden)|veuillez contacter|contactez|por favor contacte|"
    r"si prega di (?:contattare|indirizzare|scrivere)|contattare|neem contact op)", _re.I | _re.M)


def _own_words(text: str) -> str:
    """The message without the sign-off, signature and legal footer."""
    out = []
    for line in text.splitlines():
        s = line.strip(" \t\ufeff\u200b\xa0")
        if any(x.strip(" \t\ufeff\u200b\xa0") for x in out) and (_SIGNOFF_RE.match(s) or _FOOTER_RE.match(s)):
            break
        out.append(line)
    return "\n".join(out).strip()


# "tell me more", "send details", "maybe later": curious, not ready -- nurture them
_NURTURE_RE = _re.compile(
    r"tell me more|more (?:info|information|details)|send (?:me |us )?(?:some |more |the )?(?:info|information|details|brochure|deck|catalog(?:ue)?|presentation)|"
    r"share (?:some |more )?(?:details|information|info)|how does (?:it|this|that) work|what (?:exactly )?do you (?:offer|provide|do)|"
    r"learn more|know more|(?:maybe|perhaps|possibly) later|not (?:right )?now|not at the moment|next (?:quarter|month|year)|"
    r"keep (?:me |us )?(?:in )?(?:touch|mind|posted)|reach out (?:later|again)|circle back|follow up (?:later|in)|in a few (?:weeks|months)", _re.I)


def _rule_intent(text: str, subject: str = "") -> Dict[str, Any]:
    """Keyword fallback (no key / Gemini down). Order matters: automatic messages first, then a
    human no, then the clear yeses; anything unclear is "Replied" for a person to read,
    never "Interested"."""
    def out(status, reason, conf=0.6):
        return {"status": status, "reason": reason + " (keyword rules)", "confidence": conf}
    if not text.strip():
        return out("OOO", "No new text from the person, only our own email came back.", 0.5)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    own = _own_words(text) or text
    # nothing but a greeting ("Hi ,") / an empty line: no message from a person
    body_only = _re.sub(r"^\W*(?:hi|hello|hey|dear|hallo|bonjour|hola|ciao)(?:\s+[\w.'-]+){0,3}\s*[,!.:]?\s*$", "",
                        own.strip(), count=1, flags=_re.I | _re.M)
    letters = len(_re.sub(r"[\W\d_]", "", body_only))
    if letters == 0 or (body_only.strip() != own.strip() and letters < 3):
        return out("OOO", "No message: only a greeting or an empty email.", 0.5)
    # our own outreach email came back (internal test mailboxes / mail loops): no message from a person
    if _re.search(r"339[ .-]?330[ .-]?0131|339 3300 131", own) or _re.search(
            r"go4database (?:helps|provides|delivers|maintains|builds)|we help \w+ (?:manufacturers|companies|teams)|"
            r"i can put together a (?:small )?sample|our (?:custom b2b|enrichment service)", own, _re.I):
        return out("OOO", "Our own email came back (no message from the person).", 0.5)
    auto_subject = bool(_AUTO_SUBJECT_RE.search(subject or ""))
    if _GONE_RE.search(own) or (auto_subject and _GONE_RE.search(text)):
        return out("Wrong_Contact", "The person left / this address is no longer used.", 0.75)
    if auto_subject or _OOO_RE.search(own):
        return out("OOO", "Automatic out-of-office / auto-reply.", 0.75)
    if len(_re.findall(r"https?://", text)) >= 4 and _re.search(r"unsubscribe|view (?:it )?in (?:your )?browser|newsletter", text, _re.I):
        return out("OOO", "A newsletter / marketing email, not a reply.", 0.6)
    first = _re.sub(r"[^\w ]", "", own.splitlines()[0].lower()).strip()
    if _re.search(r"\b(?:may|might|could|would) be interested\b|interested if\b", own, _re.I) and "?" in own:
        return out("Replied", "Mixed: asks a question and might be interested; needs a person to read it.", 0.5)
    if (first in ("no", "nope", "nein", "non", "no thanks", "no thank you") or _re.match(r"(?:stop|remove|unsubscribe)\b", first)
            or _DECLINE_RE.search(own)):
        return out("Not_Interested", "Declines / asks to be removed.", 0.75)
    if _re.search(r"not the (?:right|correct|appropriate) (?:person|contact)|wrong (?:person|contact)|not (?:my|in my) (?:area|department|responsibility)|"
                  r"nicht (?:zuständig|der richtige)|pas la bonne personne|no soy la persona", own, _re.I):
        return out("Wrong_Contact", "Says they aren't the right contact.", 0.7)
    words = len(own.split())
    if _SAMPLE_RE.search(own) or (words <= 6 and _re.fullmatch(r"\W*(?:yes|yes please|sure|ok(?:ay)?|usa|us|eu|europe|china|uk)\W*", own.strip().lower())):
        return out("Sample_Approval", "Asks for / accepts the sample.", 0.65)
    if _HOT_RE.search(own) or any(_HOT_RE.search(x) for x in own.splitlines()):
        return out("Interested", "Asks about price / a call / wants to proceed.", 0.6)
    if _REDIRECT_RE.search(own):
        return out("Wrong_Contact", "Points to someone else.", 0.6)
    if _NURTURE_RE.search(own):
        return out("Nurture", "Wants to know more / be contacted later, not ready yet.", 0.55)
    return out("Replied", "A real reply without a clear yes or no: needs a person to read it.", 0.4)


def _gemini_json(prompt: str, api_key: str, usage_sink: Optional[list] = None, temperature: float = 0) -> dict:
    last_err = None
    for model_name in ("gemini-flash-latest", "gemini-2.5-flash", "gemini-flash-lite-latest"):
        try:
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                params={"key": api_key}, timeout=60,
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"temperature": temperature, "responseMimeType": "application/json",
                                           "thinkingConfig": {"thinkingBudget": 0}}})
            if resp.status_code >= 400:
                try:
                    msg = resp.json().get("error", {}).get("message", "")
                except Exception:
                    msg = ""
                raise RuntimeError(f"{model_name}: HTTP {resp.status_code} {msg}"[:250])
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            if usage_sink is not None:
                um = data.get("usageMetadata", {})
                usage_sink.append({"model_name": model_name, "prompt_tokens": um.get("promptTokenCount"),
                                   "output_tokens": um.get("candidatesTokenCount")})
            return json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
        except requests.RequestException as e:   # the URL carries the key: never put it in a message
            last_err = RuntimeError(f"{model_name}: {type(e).__name__} (couldn't reach Gemini)")
        except Exception as e:
            last_err = e
    raise last_err


def reply_translation(reply_body: str, lead: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """English version of the person's own words (quote, signature and footer removed), or None
    when the reply is already English. See translate.py."""
    own = _own_words(clean_reply_text(reply_body, lead))
    try:
        return _translate.to_english(own)
    except Exception as e:
        print(f"translate failed: {e}", flush=True)
        return None


def _rules_with_translation(text: str, subject: str, english: str) -> Dict[str, Any]:
    """Rules on the English translation first; the original (whose own-language rules may still
    catch it) when the translation alone is unclear."""
    if english:
        r = _rule_intent(english, subject)
        if r["status"] != "Replied":
            return r
    return _rule_intent(text, subject)


def classify_reply_intent(lead: Dict[str, Any], reply_body: str, api_key: str = "", subject: str = "",
                          usage_sink: Optional[list] = None, translation: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """{"status": one of REPLY_INTENTS, "reason", "confidence", "redirect_to", "source": "ai"|"rules",
    "translation": {...} | None}. Replies in other languages are translated to English first."""
    text = clean_reply_text(reply_body, lead)
    if not text:
        return {**_rule_intent(""), "redirect_to": "", "source": "rules", "translation": None}
    if translation is None:
        translation = reply_translation(reply_body, lead)
    english = (translation or {}).get("text_en") or ""
    if not api_key:
        return {**_rules_with_translation(text, subject, english), "redirect_to": "", "source": "rules", "translation": translation}
    ours = (lead.get("email_drafts") or {}).get("initial_pitch") or {}
    trans_block = (f"English translation (from {translation.get('lang_name')}):\n\"\"\"{english}\"\"\"\n" if english else "")
    prompt = f"""You classify replies to a B2B cold email. The sender (go4database) offers verified B2B contact lists and usually offers a sample list.

Our email (subject: {ours.get('subject', '')!r}):
\"\"\"{(ours.get('body') or '')[:700]}\"\"\"

Reply subject: {subject[:200]!r}
The prospect's reply (quoted thread already removed; may be in any language):
\"\"\"{text}\"\"\"
{trans_block}
Pick exactly ONE status:
- "Interested": a real person wants to move forward: agrees to a call/meeting, asks for pricing/quote/proposal, says they want to buy or proceed.
- "Sample_Approval": a real person asks for / accepts the sample list, or answers with what the sample should contain (a region such as "USA", job titles, industries, criteria).
- "Nurture": a real person is curious but not ready yet: "tell me more", "send me more information / details / a brochure / a deck", "what exactly do you offer?", "how does it work?", "maybe later", "not right now", "next quarter", "keep in touch", "reach out again in a few months".
- "Replied": a real person engages without a clear yes or no and without asking to hear more: a remark, a specific question about something else, an unclear answer. "what does this cost?" counts as Interested instead.
- "Not_Interested": a real person declines: not interested, no thanks, unsubscribe, remove me, stop emailing, we already have a provider, complaints or spam accusations.
- "Wrong_Contact": the person is not the right contact: left the company, retired, no longer works there, "not my area", points to a colleague, or gives a new email address. Automated "no longer with the company, contact X" notices are Wrong_Contact too.
- "OOO": automated message with no human decision: out of office, vacation, travelling, on leave, auto-acknowledgement, ticket created, "we received your message", "this mailbox is not monitored".

Rules: judge only the prospect's own words, never our email. Ignore signatures, legal footers and disclaimers (words like "compliance", "legal" or "privacy" there mean nothing). Replies in German, French, Italian, Spanish etc. follow the same rules. "This address is no longer in use, write to X" is Wrong_Contact. An out-of-office that names a colleague for urgent matters is still OOO. Polite words alone ("thanks") are not interest. A human "no" beats everything else in the reply. When unsure between Interested and Replied, choose Replied. When they ask to hear more or to be contacted later, choose Nurture.

Answer with JSON only: {{"status": "...", "reason": "<one short sentence>", "confidence": <0..1>, "redirect_to": "<email or name they point to, else empty>"}}"""
    try:
        res = _gemini_json(prompt, api_key, usage_sink=usage_sink)
        status = res.get("status")
        if status not in REPLY_INTENTS:
            raise ValueError(f"unexpected status {status!r}")
        return {"status": status, "reason": str(res.get("reason") or "")[:300],
                "confidence": float(res.get("confidence") or 0), "redirect_to": str(res.get("redirect_to") or "")[:200],
                "source": "ai", "translation": translation}
    except Exception as e:
        print(f"Gemini reply classification failed: {e}. Using keyword rules.", flush=True)
        return {**_rules_with_translation(text, subject, english), "redirect_to": "", "source": "rules",
                "ai_error": str(e)[:250], "translation": translation}


