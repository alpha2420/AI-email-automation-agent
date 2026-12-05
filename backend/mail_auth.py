"""Sign in with Google / Microsoft for sender mailboxes (OAuth 2.0), instead of app passwords.

A connected mailbox is saved like any other sender account, with:
    auth_type = "oauth", oauth_provider = "google" | "microsoft", oauth_refresh_token = <token>,
    smtp_password = OAUTH_MARKER + provider   (a marker, never a real password)
The marker keeps every existing "does this mailbox have a login?" check working unchanged.

Logging in: this module wraps smtplib.SMTP.login and imaplib.IMAP4.login once, at import.
When the password handed to login() is the marker, it signs in with XOAUTH2 using a fresh
access token for that mailbox; any other password logs in exactly as before. So every place
that sends or reads mail (campaigns, replies, warmup, inbox view, health checks) works with a
connected mailbox without being rewritten.

Python 3.9 compatible (the server's Email Agent runs 3.9).
"""
import base64
import hashlib
import hmac
import imaplib
import json
import smtplib
import threading
import time
import urllib.parse
from typing import Callable, Dict, Optional

import requests

OAUTH_MARKER = "oauth2::"
# Personal Microsoft accounts (Outlook.com / Hotmail / Live) all sign in under this one tenant id,
# and send through Outlook.com's own SMTP server rather than Microsoft 365's.
MSA_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
TIMEOUT = 20

PROVIDERS = {
    "google": {
        "label": "Google",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        # full mail access (send, read replies, warmup labels) + who the mailbox is
        "scope": "https://mail.google.com/ openid email profile",
        "extra": {"access_type": "offline", "prompt": "consent select_account", "include_granted_scopes": "true"},
        "smtp_server": "smtp.gmail.com", "smtp_port": 587,
        "imap_server": "imap.gmail.com", "imap_port": 993,
    },
    "microsoft": {
        "label": "Microsoft",
        "auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "scope": ("offline_access openid email profile "
                  "https://outlook.office.com/SMTP.Send https://outlook.office.com/IMAP.AccessAsUser.All"),
        "extra": {"prompt": "select_account", "response_mode": "query"},
        "smtp_server": "smtp.office365.com", "smtp_port": 587,
        "imap_server": "outlook.office365.com", "imap_port": 993,
    },
}
SETTING_KEYS = {p: (f"{p}_oauth_client_id", f"{p}_oauth_client_secret") for p in PROVIDERS}


class OAuthError(Exception):
    pass


# ---------------------------------------------------------------------------
# Wiring (main.py calls configure() once)
# ---------------------------------------------------------------------------

_get_settings: Callable[[], dict] = lambda: {}
_find_account: Callable[[str], Optional[dict]] = lambda email: None
_save_refresh_token: Callable[[str, str], None] = lambda email, token: None


def configure(get_settings: Callable[[], dict], find_account: Callable[[str], Optional[dict]],
              save_refresh_token: Callable[[str, str], None]):
    """get_settings: the agent's settings (client ids / secrets) · find_account(login email) -> the
    sender account · save_refresh_token(login email, new token): Microsoft hands out a new refresh
    token on every refresh, and the newest one must be kept."""
    global _get_settings, _find_account, _save_refresh_token
    _get_settings, _find_account, _save_refresh_token = get_settings, find_account, save_refresh_token


def is_oauth(acc: dict) -> bool:
    return bool(acc and acc.get("auth_type") == "oauth" and acc.get("oauth_refresh_token"))


def client(provider: str) -> tuple:
    """The provider app's Client ID + secret: this agent's own settings, else the environment
    (GOOGLE_OAUTH_CLIENT_ID / _SECRET ...), which is how the email platform hands its shared
    apps to every customer workspace, so customers never set them up."""
    cid_key, sec_key = SETTING_KEYS[provider]
    s = _get_settings() or {}
    cid, sec = (s.get(cid_key) or "").strip(), (s.get(sec_key) or "").strip()
    if cid and sec:
        return cid, sec
    import os
    return (os.getenv(f"{provider.upper()}_OAUTH_CLIENT_ID", "").strip(),
            os.getenv(f"{provider.upper()}_OAUTH_CLIENT_SECRET", "").strip())


def managed_by_platform(provider: str) -> bool:
    """True when the app comes from the email platform (env), not from this agent's settings."""
    import os
    s = _get_settings() or {}
    cid_key, _ = SETTING_KEYS[provider]
    return not (s.get(cid_key) or "").strip() and bool(os.getenv(f"{provider.upper()}_OAUTH_CLIENT_ID", "").strip())


def is_configured(provider: str) -> bool:
    cid, sec = client(provider)
    return bool(cid and sec)


# ---------------------------------------------------------------------------
# The sign-in page and the callback
# ---------------------------------------------------------------------------

def _sign(payload: dict, secret: str) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{sig}"


def read_state(state: str, secret: str, max_age: int = 900) -> dict:
    try:
        raw, sig = state.rsplit(".", 1)
    except ValueError:
        raise OAuthError("The sign-in link is broken. Start again from Email Accounts.")
    good = hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, good):
        raise OAuthError("The sign-in link is not valid. Start again from Email Accounts.")
    data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    if time.time() - float(data.get("t", 0)) > max_age:
        raise OAuthError("The sign-in took too long (15 minutes). Start again from Email Accounts.")
    return data


def authorize_url(provider: str, redirect_uri: str, state_payload: dict, secret: str, login_hint: str = "") -> str:
    if provider not in PROVIDERS:
        raise OAuthError("Unknown provider")
    cid, _ = client(provider)
    if not cid:
        raise OAuthError(f"Sign in with {PROVIDERS[provider]['label']} isn't set up yet: add its Client ID and secret first.")
    p = PROVIDERS[provider]
    params = {"client_id": cid, "redirect_uri": redirect_uri, "response_type": "code", "scope": p["scope"],
              "state": _sign(dict(state_payload, t=time.time(), p=provider), secret), **p["extra"]}
    if login_hint:
        params["login_hint"] = login_hint
    return p["auth_url"] + "?" + urllib.parse.urlencode(params)


def _jwt_claims(id_token: str) -> dict:
    """Who signed in, from the id_token the token endpoint just gave us over TLS (no network
    check needed for that: it came straight from Google / Microsoft, not from the browser)."""
    try:
        part = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}


def exchange_code(provider: str, code: str, redirect_uri: str) -> dict:
    """{email, name, refresh_token, access_token, expires_in} for the mailbox that just signed in."""
    cid, sec = client(provider)
    r = requests.post(PROVIDERS[provider]["token_url"], data={
        "client_id": cid, "client_secret": sec, "code": code, "redirect_uri": redirect_uri,
        "grant_type": "authorization_code", "scope": PROVIDERS[provider]["scope"]}, timeout=TIMEOUT)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or not data.get("access_token"):
        raise OAuthError(f"{PROVIDERS[provider]['label']} refused the sign-in: "
                         f"{data.get('error_description') or data.get('error') or r.text[:200]}")
    if not data.get("refresh_token"):
        raise OAuthError("No long-lived access was granted. Remove the app's access in your account's security "
                         "settings and connect again.")
    claims = _jwt_claims(data.get("id_token") or "")
    email = (claims.get("email") or claims.get("preferred_username") or claims.get("upn") or "").strip().lower()
    if "@" not in email:
        raise OAuthError("Couldn't tell which mailbox signed in. Try again.")
    _cache[data["refresh_token"]] = (data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 120)
    return {"email": email, "name": claims.get("name") or "", "refresh_token": data["refresh_token"],
            "personal": provider == "microsoft" and claims.get("tid") == MSA_TENANT}


def account_fields(provider: str, email: str, name: str, refresh_token: str, personal: bool = False) -> dict:
    """The sender-account fields for a connected mailbox."""
    p = dict(PROVIDERS[provider])
    if personal:   # Outlook.com / Hotmail / Live
        p["smtp_server"] = "smtp-mail.outlook.com"
    return {"auth_type": "oauth", "oauth_provider": provider, "oauth_refresh_token": refresh_token,
            "oauth_connected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "oauth_error": "",
            "email": email, "smtp_user": email, "smtp_password": OAUTH_MARKER + provider,
            "smtp_server": p["smtp_server"], "smtp_port": p["smtp_port"],
            "imap_server": p["imap_server"], "imap_port": p["imap_port"],
            "provider": provider, "name": name or email.split("@")[0]}


# ---------------------------------------------------------------------------
# Access tokens (cached, refreshed a couple of minutes before they expire)
# ---------------------------------------------------------------------------

_cache: Dict[str, tuple] = {}
_cache_lock = threading.Lock()


def access_token(acc: dict) -> str:
    rt = acc.get("oauth_refresh_token") or ""
    provider = acc.get("oauth_provider") or ""
    if not rt or provider not in PROVIDERS:
        raise OAuthError("This mailbox isn't connected with Google / Microsoft sign-in.")
    with _cache_lock:
        hit = _cache.get(rt)
        if hit and hit[1] > time.time():
            return hit[0]
    cid, sec = client(provider)
    r = requests.post(PROVIDERS[provider]["token_url"], data={
        "client_id": cid, "client_secret": sec, "refresh_token": rt, "grant_type": "refresh_token",
        "scope": PROVIDERS[provider]["scope"]}, timeout=TIMEOUT)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or not data.get("access_token"):
        err = data.get("error") or ""
        if err in ("invalid_grant", "unauthorized_client", "interaction_required"):
            raise OAuthError(f"Access was removed or expired ({err}): reconnect this mailbox with "
                             f"{PROVIDERS[provider]['label']} sign-in.")
        raise OAuthError(f"Couldn't refresh access: {data.get('error_description') or err or r.text[:200]}")
    token = data["access_token"]
    new_rt = data.get("refresh_token")
    with _cache_lock:
        _cache[rt] = (token, time.time() + int(data.get("expires_in", 3600)) - 120)
        if new_rt and new_rt != rt:   # Microsoft rotates refresh tokens: keep the newest
            _cache[new_rt] = _cache[rt]
    if new_rt and new_rt != rt:
        try:
            _save_refresh_token(acc.get("smtp_user") or acc.get("email") or "", new_rt)
        except Exception as e:
            print(f"mail_auth: couldn't save the new refresh token for {acc.get('email')}: {e}", flush=True)
    return token


def _xoauth2(user: str, token: str) -> str:
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def _account_for(user: str) -> dict:
    acc = _find_account((user or "").strip().lower())
    if not acc or not is_oauth(acc):
        raise OAuthError(f"{user}: connected with sign-in, but its access key is missing. Reconnect it.")
    return acc


# ---------------------------------------------------------------------------
# login() for both libraries: the marker means "sign in with the access token"
# ---------------------------------------------------------------------------

_orig_smtp_login = smtplib.SMTP.login
_orig_imap_login = imaplib.IMAP4.login


def _smtp_login(self, user, password, *args, **kwargs):
    if not (isinstance(password, str) and password.startswith(OAUTH_MARKER)):
        return _orig_smtp_login(self, user, password, *args, **kwargs)
    try:
        token = access_token(_account_for(user))
    except OAuthError as e:
        raise smtplib.SMTPAuthenticationError(535, str(e).encode())
    self.ehlo_or_helo_if_needed()
    auth = _xoauth2(user, token)
    code, resp = self.auth("XOAUTH2", lambda challenge=None: auth, initial_response_ok=True)
    return code, resp


def _imap_login(self, user, password):
    if not (isinstance(password, str) and password.startswith(OAUTH_MARKER)):
        return _orig_imap_login(self, user, password)
    try:
        token = access_token(_account_for(user))
    except OAuthError as e:
        raise imaplib.IMAP4.error(str(e))
    auth = _xoauth2(user, token).encode()
    return self.authenticate("XOAUTH2", lambda challenge: auth)


if not getattr(smtplib.SMTP.login, "_oauth_wrapped", False):
    _smtp_login._oauth_wrapped = True
    _imap_login._oauth_wrapped = True
    smtplib.SMTP.login = _smtp_login
    imaplib.IMAP4.login = _imap_login
