"""Permanent exclusions for unsolicited invitations. Never authorize or veto peer requests."""
import re

from .sources import sid

REL = "ledger_relationships"
READY = "invitation-history-v1"
WITHDRAW = r"^\s*(?:opt[ -]out|leave|stop)\s*[.!]?\s*$"
DM_FILTER = {"kind": "slack_event", "payload.type": "message", "payload.subtype": None,
             "payload.bot_id": None, "payload.app_id": None, "payload.bot_profile": None,
             "$or": [{"payload.channel_type": "im"}, {"payload.channel": {"$regex": "^D"}}],
             "payload.text": {"$regex": WITHDRAW, "$options": "i"}}


def withdrawal(event):
    return (event.get("type") == "message" and event.get("user")
            and not any(event.get(k) for k in ("subtype", "bot_id", "app_id", "bot_profile"))
            and (event.get("channel_type") == "im" or str(event.get("channel", "")).startswith("D"))
            and re.fullmatch(WITHDRAW, event.get("text") or "", re.I))


def keys(member, uid):
    return [f"outreach:{kind}:{value}" for kind, value in (("member", member), ("slack", uid)) if value]


def record(store, member=None, uid=None, *, block=None, hold=None, release=None, touch=False):
    """Update both identities in the caller's transaction. Links survive reassignment."""
    ids = keys(member, uid)
    for key in ids:
        row = store.get(REL, key) or {"_id": key, "kind": "invitation_guard"}
        prior = dict(row)
        row["links"] = sorted((set(row.get("links", ())) | set(ids)) - {key})
        if block:
            row.setdefault("blocked", block)
            if block == "withdrawn":
                # A previous participation/invitation reason must not hide a later opt-out.
                row["withdrawn"] = True
        if hold or release:
            pending = set(row.get("pending", ()))
            if hold:
                pending.add(hold)
            pending.discard(release)
            row["pending"] = sorted(pending)
        if touch or row != prior:
            row["revision"] = row.get("revision", 0) + 1
            store.put(REL, row)


def pending_target(job):
    payload = job["payload"]
    if job["kind"] == "kudos_submit" and payload.get("data", {}).get("invitation") == "yes":
        return payload["meta"]["recipient"], None
    if job["kind"] == "command":
        from .slack_app import mentions
        parts = payload["command"].split()
        if parts[:2] == ["/ledger", "sponsor"]:
            targets = mentions(" ".join(parts[2:]))
            if len(targets) == 1:
                return None, targets[0]
    return None


def pending(store, job, *, release=False):
    target = pending_target(job)
    if target:
        record(store, *target, **{"release" if release else "hold": job["_id"]})


def enqueue_request(store, collection, key, kind, payload):
    from .storage import enqueue
    if not store.get(collection, key):
        pending(store, {"_id": key, "kind": kind, "payload": payload})
        enqueue(store, collection, key, kind, payload)


def _aliases(store, member, uid):
    seen, todo = set(), set(keys(member, uid))
    while todo:
        if len(seen | todo) > 64:
            return "ambiguous_identity"
        seen.update(todo)
        rows = store.select(REL, {"_id": {"$in": list(todo)}})
        todo = set()
        for row in rows:
            if row.get("blocked"):
                return row["blocked"]
            if row.get("pending"):
                return "pending_invitation"
            todo.update(set(row["links"]) - seen)
    return None


def exclusion(store, member, uid, *, own=False):
    """Also protect installations upgraded before their first history reconciliation."""
    if store.get("ledger_participants", member, ["_id"]):
        return "participant"
    if not own:
        intro = store.get(REL, "automatic-introduction:" + member)
        identity = store.get(REL, "introduction-identity:" + uid)
        if (intro and (intro.get("reserved_at") or intro["status"] != "watching")
                or identity and not identity.get("released_at")):
            return "introduced"
    blocked = _aliases(store, member, uid)
    if blocked:
        return blocked
    if not store.get("ledger_catalog", READY):
        for collection, query, field, reason in HISTORY:
            if store.exists(collection, {**query, field: uid if field == "payload.user" else member}):
                return reason
    return None


# Legacy DM bodies are matched on Mongo, never projected into the application.
HISTORY = [
    ("ledger_participants", {}, "_id", "participant"),
    ("ledger_evidence", {"kind": "consent"}, "member_id", "participant"),
    (REL, {"kind": {"$in": ["sponsor", "sponsor_invitation"]}}, "recipient", "peer_invitation"),
    ("ledger_evidence", {"kind": "kudos", "invite": True}, "recipient", "peer_invitation"),
    ("ledger_outbox", {"$or": [{"kind": "admin_invitation"},
                               {"kind": "message", "payload.type": "invitation"}]}, "payload.member_id", "peer_invitation"),
    ("ledger_inbox", DM_FILTER, "payload.user", "withdrawn"),
]


def pages(store, collection, query, fields):
    cursor = None
    while True:
        page = store.select(collection, {**query, **({"_id": {"$gt": cursor}} if cursor else {})},
                            sort=[("_id", 1)], projection=fields, limit=100)
        yield from page
        if len(page) < 100:
            return
        cursor = page[-1]["_id"]


def reconcile(ledger):
    """Idempotent ledger init step. No Slack calls, message export or source writes."""
    store = ledger.store
    for collection, query, field, reason in HISTORY:
        for row in pages(store, collection, query, [field]):
            value = row.get("payload", {}).get(field.split(".")[1]) if "." in field else row.get(field)
            if value:
                target = (None, value) if field == "payload.user" else (str(value), None)
                store.atomic(lambda s: record(s, *target, block=reason))
    for row in pages(store, REL, {"kind": {"$in": ["automatic_introduction", "automatic_introduction_identity"]}},
                     ["member_id", "slack_id", "status", "reserved_at", "released_at"]):
        if not row.get("released_at") and (row.get("reserved_at") or row.get("status") != "watching"):
            store.atomic(lambda s: record(s, row["member_id"], row.get("slack_id"),
                                          block="introduced" if row.get("status") not in (None, "queued") else None))
    for collection, kind in (("ledger_inbox", "command"), ("ledger_outbox", "kudos_submit")):
        for job in pages(store, collection, {"kind": kind, "status": {"$in": ["pending", "working"]}}, ["kind"]):
            def track(s):
                current = s.get(collection, job["_id"], ["kind", "status", "payload.command",
                                                       "payload.data.invitation", "payload.meta.recipient"])
                if current and current["status"] in ("working", "pending"):
                    pending(s, current)
            store.atomic(track)
    remember_links(ledger)
    store.put("ledger_catalog", {"_id": READY, "kind": "invitation_history"})


def remember_links(ledger):
    """Historical pairs only ever *exclude*. Current links are verified separately."""
    cursor = None
    while True:
        page = ledger.sources.bounded("slack_users", {"_id": {"$gt": cursor}} if cursor else {},
                                      ["member_id", "slack_id"], 100)
        pairs = [(sid(r["member_id"]), r["slack_id"]) for r in page if r.get("member_id") and r.get("slack_id")]
        # Avoid hundreds of transaction reads on the normal unchanged path.
        known = {r["_id"]: r.get("links", []) for r in ledger.store.select(
            REL, {"_id": {"$in": [key for pair in pairs for key in keys(*pair)]}}, projection=["links"])}
        missing = [pair for pair in pairs if keys(*pair)[1] not in known.get(keys(*pair)[0], [])]
        if missing:
            def save(s):
                for member, uid in missing:
                    record(s, member, uid)
            ledger.store.atomic(save)
        if len(page) < 100:
            return
        cursor = page[-1]["_id"]
