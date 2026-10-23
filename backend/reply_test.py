"""Reply delivery test: "which mailboxes don't get their replies?"

For every mailbox it works out where a lead's reply actually lands (the mailbox itself,
or its Reply-To inbox for relays), sends that inbox one short test email from a
different, working mailbox, waits, and looks for it the way the reply checker reads
mail (IMAP, or the Zoho Mail API where connected). Each inbox is tested once even when
several mailboxes route their replies to it.

Test emails carry X-Warmup-Id, so the reply checker never mistakes them for a lead's
reply; once found they're marked read and filed into the warmup folder like warmup mail.
"""
import datetime
import json
import os
import random
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional

import warmup_content as wc
import warmup_network as wn
import zoho_mail_api

DB_DIR = os.getenv("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "db")
RESULT_PATH = os.path.join(DB_DIR, "reply_test_last.json")
RELAYS = {"smtp2go", "sendgrid", "brevo", "mailgun", "ses", "aliyun"}
WAIT_FIRST = 90      # seconds before the first look
POLLS = 5            # then up to this many looks, 45 s apart

_lock = threading.Lock()
_state = {"running": False, "phase": "", "done": 0, "total": 0, "started_at": None, "finished_at": None}
_get_mailboxes: Callable[[], List[dict]] = lambda: []
_receiver_for: Callable[[dict], tuple] = lambda acc: (acc, "")
_health_of: Callable[[], Dict[str, str]] = lambda: {}

LABELS = {
    "inbox": "Replies arrive and are read",
    "spam": "Replies land in Spam (still read)",
    "not_arriving": "Replies are NOT arriving",
    "unreadable": "Agent can't read this inbox",
    "not_routed": "Replies go to an inbox the agent doesn't have",
    "send_failed": "Couldn't send the test",
}


def configure(get_mailboxes, receiver_for, health_of):
    global _get_mailboxes, _receiver_for, _health_of
    _get_mailboxes, _receiver_for, _health_of = get_mailboxes, receiver_for, health_of


def _now() -> str:
    return datetime.datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def _domain(addr: str) -> str:
    return (addr or "").rsplit("@", 1)[-1].lower()


def last_result() -> Optional[dict]:
    try:
        with open(RESULT_PATH) as f:
            return json.load(f)
    except Exception:
        return None


def state() -> dict:
    return dict(_state)


def _pick_sender(senders: List[dict], target: str, used: Dict[str, int], skip: set) -> Optional[dict]:
    """A working mailbox on another domain, spreading the tests over several senders."""
    pool = [s for s in senders if s["id"] not in skip and _domain(s.get("email")) != _domain(target)]
    if not pool:
        pool = [s for s in senders if s["id"] not in skip and (s.get("email") or "").lower() != target.lower()]
    if not pool:
        return None
    pool.sort(key=lambda s: (used.get(s["id"], 0), random.random()))
    return pool[0]


def _look_imap(rcpt: dict, items: List[dict]):
    """Looks for each item's token in one inbox; fills item['result']."""
    m = wn._imap_connect(rcpt)
    try:
        info = wn._folders(m)
        for it in items:
            hit = wn._find_check(m, info, it["token"])
            if not hit:
                continue
            where, folder, uid = hit
            it["result"], it["folder"] = where, folder
            try:   # tidy up: read + filed away like warmup mail
                m.select(wn._q(folder))
                m.uid("STORE", uid, "+FLAGS", "(\\Seen)")
                fname = wn.get_settings().get("folder") or "Warmup"
                if fname.lower() not in info["names"]:
                    m.create(wn._q(fname))
                    info["names"].add(fname.lower())
                wn._move(m, uid, fname, info)
            except Exception:
                pass
    finally:
        try:
            m.logout()
        except Exception:
            pass


def _look_zoho(rcpt: dict, items: List[dict], since: datetime.datetime):
    msgs = zoho_mail_api.list_messages(rcpt, since, max_per_folder=400)
    for it in items:
        sender = (it.get("sent_from") or "").lower()
        for msg in msgs:
            if msg["from"] != sender:
                continue
            if it["token"] in (msg.get("summary") or "") or it["token"] in zoho_mail_api.content_text(rcpt, msg["folder_id"], msg["zoho_id"]):
                folder = msg.get("folder") or ""
                it["result"] = "spam" if any(x in folder.lower() for x in ("spam", "junk")) else "inbox"
                it["folder"] = folder
                break


def run(include_inactive: bool = True) -> bool:
    if not _lock.acquire(blocking=False):
        return False
    _state.update(running=True, phase="preparing", done=0, total=0, started_at=_now(), finished_at=None)
    try:
        boxes = [b for b in _get_mailboxes() if include_inactive or b.get("is_active", True)]
        health = _health_of()
        # senders: real, active mailboxes that can send; healthy ones first
        senders = [b for b in boxes if b.get("is_active", True) and not b.get("receive_only") and b.get("smtp_user")
                   and b.get("smtp_password") and b.get("provider") not in RELAYS]
        # healthy first; Google / Zoho before Microsoft (which often refuses SMTP AUTH)
        senders.sort(key=lambda b: (0 if health.get(b["id"]) == "healthy" else 1 if health.get(b["id"]) in (None, "", "not_checked", "warning") else 2,
                                    0 if b.get("provider") in ("google", "zoho") else 1))
        senders = [b for b in senders if health.get(b["id"]) not in ("spammed", "not_working")] or senders

        rows, inboxes = [], {}   # inbox key -> {"rcpt": acc, "target": addr, "rows": [...]}
        for b in boxes:
            row = {"id": b["id"], "email": b.get("email"), "name": b.get("name"), "provider": b.get("provider"),
                   "active": bool(b.get("is_active", True)), "replies_to": "", "result": None, "detail": ""}
            rows.append(row)
            try:
                rcpt, target = _receiver_for(b)
            except Exception as e:
                rcpt, target = None, ""
                row["detail"] = str(e)[:200]
            if rcpt is None:
                row.update(result="not_routed", replies_to=target,
                           detail=f"Replies go to {target}, which isn't added as a mailbox here, so nobody reads them."
                                  " Add it (Receive-only is fine) or change the Reply-To.")
                continue
            addr = target or rcpt.get("email") or rcpt.get("smtp_user")
            row["replies_to"] = addr
            if rcpt.get("provider") == "microsoft":
                row.update(result="unreadable", detail="Microsoft 365 blocks password (IMAP) logins, so replies to this inbox are invisible "
                                                       "to the agent. Set a Reply-To to a Google / Zoho mailbox added here.")
                continue
            if rcpt.get("provider") in RELAYS:
                row.update(result="not_routed", detail="Relay with no Reply-To: replies go nowhere the agent can read. Set a Reply-To.")
                continue
            key = addr.lower()
            inboxes.setdefault(key, {"rcpt": rcpt, "target": addr, "rows": []})["rows"].append(row)

        _state.update(total=len(inboxes), phase="sending test emails")
        items, used, broken = [], {}, set()   # broken: senders that failed once are not tried again
        for key, ib in inboxes.items():
            rcpt = ib["rcpt"]
            if not zoho_mail_api.is_connected(rcpt) and not (rcpt.get("smtp_user") and rcpt.get("smtp_password")):
                for r in ib["rows"]:
                    r.update(result="unreadable", detail="No login saved for this inbox.")
                continue
            it = {"key": key, "token": "rt" + uuid.uuid4().hex[:10], "rcpt": rcpt, "result": None, "sent_from": ""}
            tried = set(broken)
            for _ in range(3):   # a sender that fails is swapped for another one
                s = _pick_sender(senders, ib["target"], used, tried)
                if not s:
                    break
                tried.add(s["id"])
                content = wc.new_message(s.get("name") or "", rcpt.get("name") or "", it["token"])
                try:
                    wn._smtp_send(s, rcpt.get("name") or "", ib["target"], content["subject"], content["body"],
                                  wn._new_mid(s), "replytest-" + it["token"])
                    it["sent_from"] = s.get("email")
                    used[s["id"]] = used.get(s["id"], 0) + 1
                    break
                except Exception as e:
                    broken.add(s["id"])
                    it["send_error"] = f"{s.get('email')}: {e}"[:200]
            if not it["sent_from"]:
                for r in ib["rows"]:
                    r.update(result="send_failed", detail="No working mailbox could send the test. " + it.get("send_error", ""))
                continue
            items.append(it)

        since = datetime.datetime.utcnow() - datetime.timedelta(minutes=10)
        if items:
            _state["phase"] = "waiting for the test emails to arrive"
            time.sleep(WAIT_FIRST)
        pending = list(items)
        for poll in range(POLLS):
            if not pending:
                break
            _state["phase"] = f"looking in each inbox ({poll + 1}/{POLLS})"
            for it in pending:
                try:
                    if zoho_mail_api.is_connected(it["rcpt"]):
                        _look_zoho(it["rcpt"], [it], since)
                    else:
                        _look_imap(it["rcpt"], [it])
                except Exception as e:
                    it["result"], it["read_error"] = "unreadable", str(e)[:200]
                if it["result"]:
                    _state["done"] += 1
            pending = [it for it in pending if not it["result"]]
            if pending and poll < POLLS - 1:
                time.sleep(45)
        for it in pending:
            it["result"] = "not_arriving"
            _state["done"] += 1

        for it in items:
            for r in inboxes[it["key"]]["rows"]:
                r["sent_from"] = it["sent_from"]
                r["result"] = it["result"]
                if it["result"] == "inbox":
                    r["detail"] = f"Test email from {it['sent_from']} arrived in {it.get('folder') or 'Inbox'} and was read."
                elif it["result"] == "spam":
                    r["detail"] = (f"Test email from {it['sent_from']} landed in {it.get('folder') or 'Spam'}. The agent still reads Spam, "
                                   "but the lead may think you never answered: check this inbox's spam filters.")
                elif it["result"] == "unreadable":
                    r["detail"] = f"Couldn't log in to read it: {it.get('read_error', '')} (IMAP off, wrong password or app password needed)."
                else:
                    r["detail"] = (f"Test email from {it['sent_from']} never showed up in {r['replies_to']} after ~5 minutes. "
                                   "The domain's MX records may be wrong, the mailbox may be full / suspended, or mail is being dropped.")
        out = {"started_at": _state["started_at"], "finished_at": _now(), "rows": rows,
               "summary": {k: sum(1 for r in rows if r["result"] == k) for k in LABELS}, "labels": LABELS}
        try:
            os.makedirs(DB_DIR, exist_ok=True)
            with open(RESULT_PATH, "w") as f:
                json.dump(out, f)
        except Exception as e:
            print(f"reply test: couldn't save result: {e}", flush=True)
    finally:
        _state.update(running=False, phase="", finished_at=_now())
        _lock.release()
    return True
