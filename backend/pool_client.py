"""This agent's link to the shared warmup pool (the platform's warmup_pool_hub, 2026-11-30).

Every 2 minutes, while warmup is on and the pool is joined:
  - offers this agent's warmup mailboxes to the pool (address, name, provider, and whether its
    domain has SPF + DKIM and is on no blocklist; checked here, cached for a day),
  - reports the warmup emails it sent to pool mailboxes, and where pool emails it received landed,
  - takes in the pool emails to expect in its own inboxes (engaged like any warmup email),
  - takes back where its own pool emails landed (so health scores cover the whole pool),
  - refreshes the directory of pool mailboxes it may send to.
Passwords and sign-in keys never leave this agent.

Which agent this is:
  a customer workspace:  WORKSPACE_SLUG + POOL_API + CONTROL_SECRET   (set by the platform)
  our own (core) agent:  PLATFORM_ADMIN_API + PLATFORM_ADMIN_KEY      (instance "core")
Python 3.9 compatible.
"""
import hashlib
import hmac
import json
import os
import random
import threading
import time
from typing import Dict, List, Optional

import requests

import warmup_network as wn

SYNC_EVERY = 120
POOL_SHARE_DEFAULT = 50          # % of new warmup conversations that go to pool mailboxes

_state = {"members": {}, "directory": [], "last_sync": None, "last_error": None, "counts": {}}
_dns_cache: Dict[str, tuple] = {}
_lock = threading.Lock()
_running = False


def identity() -> tuple:
    """(instance, api base, secret) or ("", "", "") when this agent isn't part of the platform."""
    if os.getenv("POOL_API") and os.getenv("POOL_INSTANCE") and os.getenv("POOL_SECRET"):
        return os.getenv("POOL_INSTANCE"), os.getenv("POOL_API").rstrip("/"), os.getenv("POOL_SECRET")
    if os.getenv("WORKSPACE_SLUG") and os.getenv("POOL_API") and os.getenv("CONTROL_SECRET"):
        return os.getenv("WORKSPACE_SLUG"), os.getenv("POOL_API").rstrip("/"), os.getenv("CONTROL_SECRET")
    if os.getenv("PLATFORM_ADMIN_API") and os.getenv("PLATFORM_ADMIN_KEY") and not os.getenv("SOLUTION_NAME"):
        return "core", os.getenv("PLATFORM_ADMIN_API").rstrip("/"), os.getenv("PLATFORM_ADMIN_KEY")
    return "", "", ""


def configured() -> bool:
    return bool(identity()[0])


def joined() -> bool:
    s = wn.get_settings()
    return configured() and s.get("pool_enabled", True) is not False and bool(s.get("master_enabled"))


def share() -> int:
    try:
        return max(0, min(100, int(wn.get_settings().get("pool_share", POOL_SHARE_DEFAULT))))
    except (TypeError, ValueError):
        return POOL_SHARE_DEFAULT


def member_id(account_id: str) -> str:
    """The pool's id for one of this agent's mailboxes (same formula as the hub), so emails sent
    before the first exchange can still be reported."""
    return "pm_" + hashlib.sha1(f"{identity()[0]}|{account_id}".encode()).hexdigest()[:16]


def member(account_id: str) -> Optional[dict]:
    return _state["members"].get(account_id)


def status() -> dict:
    inst = identity()[0]
    return {"configured": bool(inst), "instance": inst, "joined": joined(), "share": share(),
            "last_sync": _state["last_sync"], "last_error": _state["last_error"],
            "directory_size": len(_state["directory"]), "members": _state["members"]}


# ---------------------------------------------------------------------------
# Who may be sent to
# ---------------------------------------------------------------------------

def pick_recipient(sender: dict) -> Optional[dict]:
    """A pool mailbox for this sender's next new conversation, or None (then a local one is used).
    Our own (core) mailboxes only exchange with trusted pool mailboxes, and a mailbox that isn't
    trusted yet never gets core mailboxes."""
    if not joined() or random.random() * 100 >= share():
        return None
    me = member(sender["id"])
    if not me or me.get("status") != "active":
        return None
    core = identity()[0] == "core"
    own_domain = wn._domain(sender.get("email"))
    cands = [d for d in _state["directory"]
             if d["email"].lower() != (sender.get("email") or "").lower()
             and (d.get("trusted") if core else (me.get("trusted") or not d.get("core")))]
    if not cands:
        return None
    weights = [3 if wn._domain(d["email"]) != own_domain else 1 for d in cands]
    d = random.choices(cands, weights=weights, k=1)[0]
    return {"id": "pool:" + d["member_id"], "email": d["email"], "name": d.get("name") or "", "provider": d.get("provider") or "other"}


def peer(sender_id: str) -> Optional[dict]:
    """The pool mailbox behind a "pool:<member>" id (to reply to it)."""
    if not str(sender_id).startswith("pool:"):
        return None
    with wn._conn() as c:
        r = c.execute("SELECT * FROM wn_pool_peers WHERE member_id=?", (sender_id[5:],)).fetchone()
    return {"id": sender_id, "email": r["email"], "name": r["name"] or "", "provider": r["provider"] or "other"} if r else None


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

def _domain_ok(email: str, provider: str) -> tuple:
    dom = wn._domain(email)
    hit = _dns_cache.get(dom)
    if hit and time.time() - hit[2] < 86400:
        return hit[0], hit[1]
    try:
        rep = wn.dns_report(dom, provider or "other")
    except Exception as e:
        return False, f"DNS check failed: {e}"[:150]
    problems = []
    if not rep.get("spf"):
        problems.append("no SPF record")
    if not rep.get("dkim_selector"):
        problems.append("no DKIM record found")
    listed = [b["list"] for b in rep.get("blocklists", []) if b.get("status") == "listed"]
    if listed:
        problems.append("domain listed on " + ", ".join(listed))
    ok, reason = not problems, "; ".join(problems)
    _dns_cache[dom] = (ok, reason, time.time())
    return ok, reason


def _post(payload: dict) -> dict:
    inst, api, secret = identity()
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{inst}:{ts}:{hashlib.sha256(body).hexdigest()}".encode(), hashlib.sha256).hexdigest()
    r = requests.post(f"{api}/api/pool/sync", data=body, timeout=60,
                      headers={"Content-Type": "application/json", "X-Pool-Instance": inst, "X-Pool-Ts": ts, "X-Pool-Sig": sig})
    if r.status_code != 200:
        raise RuntimeError(f"pool sync refused ({r.status_code}): {r.text[:200]}")
    return r.json()


def sync_once() -> dict:
    """One exchange with the pool. Returns what moved."""
    pairs = wn.mailbox_rows()
    members = []
    for acc, row in pairs:
        if row["enabled"] and not row["paused_reason"] and not row.get("engage_error") and wn.role_of(acc) == "send_receive":
            ok, reason = _domain_ok(acc.get("email") or "", acc.get("provider") or "other")
            members.append({"account_id": acc["id"], "email": acc.get("email"), "name": acc.get("name") or "",
                            "provider": acc.get("provider") or "other", "dns_ok": ok, "dns_reason": reason})
    mids = {acc["id"]: member_id(acc["id"]) for acc, _row in pairs}
    with wn._conn() as c:
        out_rows = [dict(r) for r in c.execute(
            "SELECT * FROM wn_messages WHERE recipient_id LIKE 'pool:%' AND sender_id NOT LIKE 'pool:%' "
            "AND status='sent' AND pool_pushed=0 LIMIT 500")]
        in_rows = [dict(r) for r in c.execute(
            "SELECT message_id, placement, opened, replied, pool_reported FROM wn_messages "
            "WHERE sender_id LIKE 'pool:%' AND (placement IS NOT NULL OR opened=1) LIMIT 2000")]
    outgoing = [{"message_id": r["message_id"], "thread_id": r["thread_id"], "depth": r["depth"], "subject": r["subject"],
                 "sender_member": mids[r["sender_id"]], "recipient_member": r["recipient_id"][5:], "sent_at": r["sent_at"]}
                for r in out_rows if r["sender_id"] in mids]
    reports = []
    for r in in_rows:
        key = f"{r['placement']}|{r['opened']}|{r['replied']}"
        if key != (r["pool_reported"] or ""):
            reports.append({"message_id": r["message_id"], "placement": r["placement"], "opened": r["opened"],
                            "replied": 1 if (r["replied"] or 0) > 0 else 0, "_key": key})
    resp = _post({"members": members, "outgoing": outgoing,
                  "reports": [{k: v for k, v in x.items() if k != "_key"} for x in reports]})
    with wn._lock, wn._conn() as c:
        for m in outgoing:
            c.execute("UPDATE wn_messages SET pool_pushed=1 WHERE message_id=?", (m["message_id"],))
        for x in reports:
            c.execute("UPDATE wn_messages SET pool_reported=? WHERE message_id=?", (x["_key"], x["message_id"]))
        for m in resp.get("incoming") or []:
            c.execute("INSERT INTO wn_pool_peers(member_id, email, name, provider) VALUES(?,?,?,?) "
                      "ON CONFLICT(member_id) DO UPDATE SET email=excluded.email, name=excluded.name, provider=excluded.provider",
                      (m["sender_member"], m["sender_email"], m.get("sender_name") or "", m.get("sender_provider") or "other"))
            c.execute("INSERT OR IGNORE INTO wn_messages(message_id, thread_id, depth, kind, sender_id, recipient_id, subject, "
                      "sent_at, status, error, pool_pushed) VALUES(?,?,?,?,?,?,?,?,?,?,1)",
                      (m["message_id"], m.get("thread_id") or "", int(m.get("depth") or 0), "warmup", "pool:" + m["sender_member"],
                       m["recipient_account"], m.get("subject") or "", m.get("sent_at") or wn._iso(), "sent", ""))
        for res in resp.get("results") or []:
            fields = {"opened": int(res.get("opened") or 0)}
            if res.get("placement"):
                fields["placement"] = res["placement"]
            if res.get("replied"):
                fields["replied"] = 1
            c.execute(f"UPDATE wn_messages SET {', '.join(k + '=?' for k in fields)} "
                      f"WHERE message_id=? AND recipient_id LIKE 'pool:%'", (*fields.values(), res["message_id"]))
    _state.update(members=resp.get("members") or {}, directory=resp.get("directory") or [],
                  last_sync=wn._iso() + "Z", last_error=None)
    moved = {"offered": len(members), "sent": len(outgoing), "reported": len(reports),
             "incoming": len(resp.get("incoming") or []), "results": len(resp.get("results") or []),
             "directory": len(_state["directory"])}
    _state["counts"] = moved
    return moved


def _loop():
    time.sleep(30)
    while _running:
        if joined():
            try:
                sync_once()
            except Exception as e:
                _state["last_error"] = str(e)[:300]
                print(f"warmup pool sync: {e}", flush=True)
        time.sleep(SYNC_EVERY)


def start():
    global _running
    if _running or not configured():
        return
    _running = True
    threading.Thread(target=_loop, daemon=True).start()
