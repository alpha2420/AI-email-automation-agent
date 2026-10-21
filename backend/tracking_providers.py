"""Delivery tracking from sending providers (SMTP relays).

Each adapter answers three things for one sender account:
  check(acc)          -> short "API OK ..." message (raises TrackingError)
  summary(acc, days)  -> {sent, delivered, opens, clicks, hard_bounces,
                          soft_bounces, spam, unsubscribes, rejects,
                          quota_used, quota_max} (missing keys = unknown)
  events(acc, days)   -> [{key, event, recipient, subject, ts, detail}]
where event is one of: delivered, opened, clicked, hard_bounce, soft_bounce,
spam, unsubscribe, rejected, deferred.

Credentials live on the sender account: tracking_api_key (SMTP2GO, SendGrid,
Brevo, Mailgun), tracking_domain + tracking_region (Mailgun),
aws_access_key_id + aws_secret_access_key + aws_region (SES).

Plain `requests` + stdlib only (Python 3.9; nothing to install). Amazon SES
requests are signed with SigV4 by hand instead of pulling in boto3.
"""
import datetime
import hashlib
import hmac
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlencode, urlparse

import requests

TIMEOUT = 30
EVENT_TYPES = ("delivered", "opened", "clicked", "hard_bounce", "soft_bounce", "spam", "unsubscribe", "rejected", "deferred")
PROVIDER_LABELS = {
    "google": "Google Workspace", "microsoft": "Microsoft 365", "zoho": "Zoho Mail", "smtp2go": "SMTP2GO",
    "sendgrid": "SendGrid", "brevo": "Brevo", "mailgun": "Mailgun", "ses": "Amazon SES", "other": "Other SMTP",
}
RELAYS = ("smtp2go", "sendgrid", "brevo", "mailgun", "ses")


class TrackingError(Exception):
    pass


def detect_provider(acc: dict) -> str:
    """Provider from the account's explicit field, else from its SMTP server."""
    p = (acc.get("provider") or "").strip().lower()
    if p in PROVIDER_LABELS:
        return p
    host = (acc.get("smtp_server") or "").lower()
    for needle, prov in (("smtp2go", "smtp2go"), ("sendgrid", "sendgrid"), ("brevo", "brevo"),
                         ("sendinblue", "brevo"), ("mailgun", "mailgun"), ("amazonaws", "ses"),
                         ("gmail", "google"), ("google", "google"), ("office365", "microsoft"),
                         ("outlook", "microsoft"), ("hotmail", "microsoft"), ("zoho", "zoho")):
        if needle in host:
            return prov
    return "other"


def has_credentials(acc: dict) -> bool:
    prov = detect_provider(acc)
    if prov == "ses":
        return bool(acc.get("aws_access_key_id") and acc.get("aws_secret_access_key"))
    if prov == "mailgun":
        return bool(acc.get("tracking_api_key") and acc.get("tracking_domain"))
    return prov in RELAYS and bool(acc.get("tracking_api_key"))


def _key(provider: str, *parts) -> str:
    raw = "|".join(str(p or "") for p in parts)
    return provider + ":" + hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def _iso(dt) -> str:
    if isinstance(dt, (int, float)):
        dt = datetime.datetime.utcfromtimestamp(dt)
    return dt.replace(microsecond=0).isoformat()


def _norm_ts(value) -> str:
    """Any provider timestamp -> 'YYYY-MM-DDTHH:MM:SS' (UTC)."""
    if value in (None, ""):
        return _iso(datetime.datetime.utcnow())
    if isinstance(value, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(value)):
        return _iso(float(value))
    s = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.datetime.fromisoformat(s) if fmt is None else datetime.datetime.strptime(s, fmt)
            if dt.tzinfo:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return _iso(dt)
        except ValueError:
            continue
    return s[:19]


def _err(r, provider: str):
    try:
        body = r.json()
        msg = body.get("message") or body.get("error") or (body.get("errors") or [{}])[0].get("message") or ""
        if isinstance(body.get("data"), dict):
            msg = body["data"].get("error") or msg
    except Exception:
        msg = (r.text or "")[:200]
    raise TrackingError(f"{PROVIDER_LABELS[provider]} answered {r.status_code}: {msg or 'error'}")


# ---------------------------------------------------------------------------
# SMTP2GO
# ---------------------------------------------------------------------------

def _s2g(acc, endpoint, body=None):
    try:
        r = requests.post("https://api.smtp2go.com/v3/" + endpoint, json=body or {}, timeout=TIMEOUT,
                          headers={"X-Smtp2go-Api-Key": acc.get("tracking_api_key") or "",
                                   "Content-Type": "application/json"})
    except requests.RequestException as e:
        raise TrackingError(f"Couldn't reach SMTP2GO: {e}")
    try:
        data = r.json().get("data") or {}
    except ValueError:
        _err(r, "smtp2go")
    if r.status_code >= 400 or data.get("error"):
        raise TrackingError("SMTP2GO: " + str(data.get("error") or r.status_code))
    return data


def _s2g_event(name: str, detail: str = "") -> str:
    e = (name or "").lower()
    if "bounce" in e or e in ("hard", "soft"):
        return "soft_bounce" if "soft" in e or "soft" in detail.lower() else "hard_bounce"
    for needle, ev in (("spam", "spam"), ("unsub", "unsubscribe"), ("reject", "rejected"),
                       ("open", "opened"), ("click", "clicked"), ("deliver", "delivered"), ("defer", "deferred")):
        if needle in e:
            return ev
    return ""


def smtp2go_check(acc):
    d = _s2g(acc, "stats/email_summary")
    return f"API OK: {d.get('cycle_used', 0)} of {d.get('cycle_max', 0)} emails used this month"


def smtp2go_summary(acc, days=30):
    d = _s2g(acc, "stats/email_summary")
    out = {"sent": d.get("email_count"), "opens": d.get("opens"), "clicks": d.get("clicks"),
           "hard_bounces": d.get("hardbounces"), "soft_bounces": d.get("softbounces"), "spam": d.get("spam_emails"),
           "unsubscribes": d.get("unsubscribes"), "rejects": d.get("rejects"), "quota_used": d.get("cycle_used"),
           "quota_max": d.get("cycle_max"), "period": "this billing cycle"}
    try:
        out["domains"] = [{"domain": (x.get("domain") or {}).get("fulldomain"),
                           "dkim": (x.get("domain") or {}).get("dkim_verified"),
                           "return_path": (x.get("domain") or {}).get("rpath_verified"),
                           "tracking": all(t.get("cname_verified") for t in x.get("trackers") or []) if x.get("trackers") else None}
                          for x in _s2g(acc, "domain/view").get("domains", [])]
    except TrackingError:
        pass
    return out


def smtp2go_events(acc, days=7):
    end = datetime.datetime.utcnow()
    start = end - datetime.timedelta(days=days)
    data = _s2g(acc, "activity/search", {"start_date": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                          "end_date": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 1000})
    out = []
    for e in data.get("events") or []:
        detail = str(e.get("smtp_response") or e.get("reason") or e.get("description") or e.get("url") or "")
        ev = _s2g_event(str(e.get("event") or e.get("type") or ""), detail)
        if not ev:
            continue
        rcpt = e.get("recipient") or e.get("to") or e.get("email") or ""
        ts = _norm_ts(e.get("date") or e.get("timestamp") or e.get("time"))
        out.append({"key": _key("smtp2go", e.get("email_id") or e.get("id"), ev, rcpt, ts), "event": ev,
                    "recipient": rcpt, "subject": e.get("subject") or "", "ts": ts, "detail": detail})
    return out


# ---------------------------------------------------------------------------
# SendGrid (stats + suppression lists; per-message activity is a paid add-on)
# ---------------------------------------------------------------------------

def _sg(acc, path, params=None):
    try:
        r = requests.get("https://api.sendgrid.com/v3/" + path, params=params or {}, timeout=TIMEOUT,
                         headers={"Authorization": "Bearer " + (acc.get("tracking_api_key") or "")})
    except requests.RequestException as e:
        raise TrackingError(f"Couldn't reach SendGrid: {e}")
    if r.status_code >= 400:
        _err(r, "sendgrid")
    return r.json()


def sendgrid_check(acc):
    _sg(acc, "scopes")
    return "API OK: SendGrid key accepted"


def sendgrid_summary(acc, days=30):
    start = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    tot = {}
    for day in _sg(acc, "stats", {"start_date": start}):
        for st in day.get("stats") or []:
            for k, v in (st.get("metrics") or {}).items():
                tot[k] = tot.get(k, 0) + (v or 0)
    return {"sent": tot.get("requests"), "delivered": tot.get("delivered"), "opens": tot.get("unique_opens"),
            "clicks": tot.get("unique_clicks"), "hard_bounces": (tot.get("bounces") or 0) + (tot.get("invalid_emails") or 0),
            "soft_bounces": tot.get("blocks"), "spam": tot.get("spam_reports"), "unsubscribes": tot.get("unsubscribes"),
            "rejects": tot.get("bounce_drops"), "period": f"last {days} days"}


def sendgrid_events(acc, days=7):
    since = int((datetime.datetime.utcnow() - datetime.timedelta(days=days)).timestamp())
    out = []
    for path, ev in (("suppression/bounces", "hard_bounce"), ("suppression/invalid_emails", "hard_bounce"),
                     ("suppression/blocks", "soft_bounce"), ("suppression/spam_reports", "spam"),
                     ("suppression/unsubscribes", "unsubscribe")):
        for e in _sg(acc, path, {"start_time": since, "limit": 500}):
            ts = _norm_ts(e.get("created"))
            rcpt = e.get("email") or ""
            out.append({"key": _key("sendgrid", path, rcpt, e.get("created")), "event": ev, "recipient": rcpt,
                        "subject": "", "ts": ts, "detail": str(e.get("reason") or e.get("status") or "")})
    return out


# ---------------------------------------------------------------------------
# Brevo
# ---------------------------------------------------------------------------

BREVO_EVENTS = {"delivered": "delivered", "opened": "opened", "uniqueopened": "opened", "clicks": "clicked",
                "hardbounces": "hard_bounce", "softbounces": "soft_bounce", "spam": "spam", "unsubscribed": "unsubscribe",
                "blocked": "rejected", "invalid": "hard_bounce", "deferred": "deferred", "error": "rejected"}


def _brevo(acc, path, params=None):
    try:
        r = requests.get("https://api.brevo.com/v3/" + path, params=params or {}, timeout=TIMEOUT,
                         headers={"api-key": acc.get("tracking_api_key") or "", "accept": "application/json"})
    except requests.RequestException as e:
        raise TrackingError(f"Couldn't reach Brevo: {e}")
    if r.status_code >= 400:
        _err(r, "brevo")
    return r.json()


def brevo_check(acc):
    d = _brevo(acc, "account")
    return f"API OK: Brevo account {d.get('email', '')}".strip()


def brevo_summary(acc, days=30):
    d = _brevo(acc, "smtp/statistics/aggregatedReport", {"days": days})
    return {"sent": d.get("requests"), "delivered": d.get("delivered"), "opens": d.get("uniqueOpens"),
            "clicks": d.get("uniqueClicks"), "hard_bounces": d.get("hardBounces"), "soft_bounces": d.get("softBounces"),
            "spam": d.get("spamReports"), "unsubscribes": d.get("unsubscribed"),
            "rejects": (d.get("blocked") or 0) + (d.get("invalid") or 0), "period": f"last {days} days"}


def brevo_events(acc, days=7):
    out, offset = [], 0
    while offset < 5000:
        d = _brevo(acc, "smtp/statistics/events", {"days": days, "limit": 2500, "offset": offset})
        batch = d.get("events") or []
        for e in batch:
            ev = BREVO_EVENTS.get(str(e.get("event") or "").lower().replace("_", ""))
            if not ev:
                continue
            ts = _norm_ts(e.get("date"))
            rcpt = e.get("email") or ""
            out.append({"key": _key("brevo", e.get("messageId"), ev, rcpt, ts), "event": ev, "recipient": rcpt,
                        "subject": e.get("subject") or "", "ts": ts, "detail": str(e.get("reason") or "")})
        if len(batch) < 2500:
            break
        offset += 2500
    return out


# ---------------------------------------------------------------------------
# Mailgun
# ---------------------------------------------------------------------------

def _mg_base(acc):
    return "https://api.eu.mailgun.net/v3/" if (acc.get("tracking_region") or "").lower() == "eu" else "https://api.mailgun.net/v3/"


def _mg(acc, path, params=None, url=None):
    try:
        r = requests.get(url or (_mg_base(acc) + path), params=params, timeout=TIMEOUT,
                         auth=("api", acc.get("tracking_api_key") or ""))
    except requests.RequestException as e:
        raise TrackingError(f"Couldn't reach Mailgun: {e}")
    if r.status_code >= 400:
        _err(r, "mailgun")
    return r.json()


def mailgun_check(acc):
    d = _mg(acc, "domains/" + quote(acc.get("tracking_domain") or ""))
    return f"API OK: Mailgun domain {(d.get('domain') or {}).get('name', acc.get('tracking_domain'))} ({(d.get('domain') or {}).get('state', '')})"


def mailgun_summary(acc, days=30):
    params = [("event", e) for e in ("accepted", "delivered", "failed", "opened", "clicked", "unsubscribed", "complained")]
    params.append(("duration", f"{days}d"))
    d = _mg(acc, quote(acc.get("tracking_domain") or "") + "/stats/total", params)
    tot = {}
    for st in d.get("stats") or []:
        for k in ("accepted", "delivered", "opened", "clicked", "unsubscribed", "complained"):
            tot[k] = tot.get(k, 0) + ((st.get(k) or {}).get("total") or 0)
        failed = st.get("failed") or {}
        tot["hard"] = tot.get("hard", 0) + ((failed.get("permanent") or {}).get("total") or 0)
        tot["soft"] = tot.get("soft", 0) + ((failed.get("temporary") or {}).get("total") or 0)
    return {"sent": tot.get("accepted"), "delivered": tot.get("delivered"), "opens": tot.get("opened"),
            "clicks": tot.get("clicked"), "hard_bounces": tot.get("hard"), "soft_bounces": tot.get("soft"),
            "spam": tot.get("complained"), "unsubscribes": tot.get("unsubscribed"), "period": f"last {days} days"}


def mailgun_events(acc, days=7):
    begin = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).timestamp()
    d = _mg(acc, quote(acc.get("tracking_domain") or "") + "/events", {"begin": begin, "ascending": "no", "limit": 300})
    out, pages = [], 0
    while True:
        for e in d.get("items") or []:
            name = e.get("event")
            if name == "failed":
                ev = "hard_bounce" if e.get("severity") == "permanent" else "soft_bounce"
            else:
                ev = {"delivered": "delivered", "opened": "opened", "clicked": "clicked", "unsubscribed": "unsubscribe",
                      "complained": "spam", "rejected": "rejected"}.get(name)
            if not ev:
                continue
            ds = e.get("delivery-status") or {}
            subj = ((e.get("message") or {}).get("headers") or {}).get("subject") or ""
            ts = _norm_ts(e.get("timestamp"))
            out.append({"key": _key("mailgun", e.get("id"), ev), "event": ev, "recipient": e.get("recipient") or "",
                        "subject": subj, "ts": ts,
                        "detail": str(ds.get("description") or ds.get("message") or e.get("reason") or "")[:300]})
        nxt = (d.get("paging") or {}).get("next")
        pages += 1
        if not d.get("items") or not nxt or pages >= 10:
            break
        d = _mg(acc, "", url=nxt)
    return out


# ---------------------------------------------------------------------------
# Amazon SES (SigV4 signed by hand)
# ---------------------------------------------------------------------------

def _sigv4(method, url, region, key_id, secret, body=b"", service="ses", extra_headers=None):
    p = urlparse(url)
    now = datetime.datetime.utcnow()
    amz_date, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    headers = {"host": p.netloc, "x-amz-date": amz_date}
    headers.update({k.lower(): v for k, v in (extra_headers or {}).items()})
    q = sorted((k, v) for k, v in (pair.split("=", 1) if "=" in pair else (pair, "") for pair in p.query.split("&") if pair))
    canon_q = "&".join(f"{k}={v}" for k, v in q)
    signed = ";".join(sorted(headers))
    canon_h = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted(headers))
    payload_hash = hashlib.sha256(body).hexdigest()
    canon = "\n".join([method, p.path or "/", canon_q, canon_h, signed, payload_hash])
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = ("AWS4" + secret).encode()
    for part in (date, region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={sig}"
    return headers


def _ses(acc, method, path, form=None, query=None):
    region = (acc.get("aws_region") or "us-east-1").strip()
    url = f"https://email.{region}.amazonaws.com{path}"
    if query:
        url += "?" + urlencode(sorted(query.items()), quote_via=quote)
    body = urlencode(form).encode() if form else b""
    extra = {"content-type": "application/x-www-form-urlencoded"} if form else {}
    headers = _sigv4(method, url, region, acc.get("aws_access_key_id") or "", acc.get("aws_secret_access_key") or "",
                     body, extra_headers=extra)
    try:
        r = requests.request(method, url, data=body or None, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise TrackingError(f"Couldn't reach Amazon SES: {e}")
    if r.status_code >= 400:
        m = re.search(r"<Message>(.*?)</Message>", r.text or "") or re.search(r'"message"\s*:\s*"([^"]+)"', r.text or "", re.I)
        raise TrackingError(f"Amazon SES answered {r.status_code}: {m.group(1) if m else (r.text or '')[:200]}")
    return r


def _ses_xml(r):
    root = ET.fromstring(r.content)
    for el in root.iter():   # drop namespaces
        el.tag = el.tag.split("}", 1)[-1]
    return root


def ses_check(acc):
    root = _ses_xml(_ses(acc, "POST", "/", form={"Action": "GetSendQuota", "Version": "2010-12-01"}))
    used = root.findtext(".//SentLast24Hours") or "0"
    cap = root.findtext(".//Max24HourSend") or "?"
    return f"API OK: {float(used):.0f} of {float(cap):.0f} sent in the last 24 hours"


def ses_summary(acc, days=14):
    root = _ses_xml(_ses(acc, "POST", "/", form={"Action": "GetSendStatistics", "Version": "2010-12-01"}))
    tot = {"DeliveryAttempts": 0, "Bounces": 0, "Complaints": 0, "Rejects": 0}
    for dp in root.iter("member"):
        for k in tot:
            tot[k] += int(float(dp.findtext(k) or 0))
    return {"sent": tot["DeliveryAttempts"], "hard_bounces": tot["Bounces"], "spam": tot["Complaints"],
            "rejects": tot["Rejects"], "period": "last 14 days"}


def ses_events(acc, days=7):
    out, token, pages = [], None, 0
    start = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    while pages < 10:
        q = {"StartDate": start, "PageSize": "1000"}
        if token:
            q["NextToken"] = token
        d = _ses(acc, "GET", "/v2/email/suppression/addresses", query=q).json()
        for e in d.get("SuppressedDestinationSummaries") or []:
            ev = "spam" if e.get("Reason") == "COMPLAINT" else "hard_bounce"
            ts = _norm_ts(e.get("LastUpdateTime"))
            rcpt = e.get("EmailAddress") or ""
            out.append({"key": _key("ses", rcpt, ev, ts), "event": ev, "recipient": rcpt, "subject": "", "ts": ts,
                        "detail": f"On the SES suppression list ({e.get('Reason', '').lower()})"})
        token = d.get("NextToken")
        pages += 1
        if not token:
            break
    return out


# ---------------------------------------------------------------------------

ADAPTERS = {
    "smtp2go": (smtp2go_check, smtp2go_summary, smtp2go_events),
    "sendgrid": (sendgrid_check, sendgrid_summary, sendgrid_events),
    "brevo": (brevo_check, brevo_summary, brevo_events),
    "mailgun": (mailgun_check, mailgun_summary, mailgun_events),
    "ses": (ses_check, ses_summary, ses_events),
}


def _adapter(acc):
    prov = detect_provider(acc)
    if prov not in ADAPTERS:
        raise TrackingError(f"{PROVIDER_LABELS.get(prov, prov)} has no tracking API: delivery tracking is only for relays.")
    if not has_credentials(acc):
        need = {"ses": "AWS access key, secret key and region", "mailgun": "API key and sending domain"}.get(prov, "API key")
        raise TrackingError(f"Add the {PROVIDER_LABELS[prov]} {need} to this mailbox to turn on tracking.")
    return prov, ADAPTERS[prov]


def check(acc) -> str:
    _, (fn, _s, _e) = _adapter(acc)
    return fn(acc)


def summary(acc, days=30) -> dict:
    prov, (_c, fn, _e) = _adapter(acc)
    out = fn(acc, days)
    out["provider"] = prov
    return out


def events(acc, days=7) -> list:
    prov, (_c, _s, fn) = _adapter(acc)
    evs = fn(acc, days)
    for e in evs:
        e["provider"] = prov
        e["account_id"] = acc.get("id")
        e["recipient"] = (e.get("recipient") or "").strip().lower()
    return [e for e in evs if e["recipient"] and e["event"] in EVENT_TYPES]
