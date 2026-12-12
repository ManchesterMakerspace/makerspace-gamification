"""Weekly, all-rank tool photography. All mutations are Ledger-owned."""
import os
from collections import defaultdict
from datetime import timedelta, timezone
from uuid import uuid4

from . import views
from .admin_access import require_command
from .authority import Authority
from .domain import Ledger, Denied
from .messages import button, escape, section
from .sources import object_id, sid
from .storage import enqueue, now
from .suggestion_candidates import EASTERN, pages, valid

QUEST = "tool_photo_quest"
ENTRY = "tool_photo_entry"
ACTIVE = ["collecting", "reviewing"]
NOTICE = ("Take a clear photo of the named tool without operating it. Leave people and private information "
          "out of the frame. Accepted photos may appear on the public tool page.")


def schedule(ledger, at):
    if os.getenv("LEDGER_TOOL_PHOTO_QUESTS", "").lower() != "true":
        return
    # One durable check at the top of each local hour across worker restarts.
    key = "photo-tick:" + str(int(at.timestamp()) // 3600)
    if not ledger.store.get("ledger_inbox", key):
        ledger.store.atomic(lambda s: enqueue(s, "ledger_inbox", key, "tool_photo_tick", {}))


def next_week(at):
    return (at.astimezone(EASTERN) + timedelta(days=7)).astimezone(timezone.utc)


def inventory(ledger, tool_id=None):
    shops = {sid(s["_id"]): s for s in ledger.sources.rows("shops")
             if not s.get("disabled") and not s.get("out_of_service")}
    for tool in ledger.sources.photo_tools(tool_id):
        shop = shops.get(sid(tool.get("shop_id")))
        if shop and not tool.get("disabled") and not tool.get("out_of_service"):
            yield tool, shop


def holders(ledger, at, tool_id=None, member_id=None):
    by_tool = defaultdict(set)
    query = {"tool_id": object_id(tool_id)} if tool_id else {}
    if member_id:
        query["member_id"] = object_id(member_id)
    today = at.astimezone(EASTERN).date()
    for row in pages(ledger.sources, "tool_checkouts", query):
        if row.get("member_id") and valid(row, today):
            by_tool[sid(row["tool_id"])].add(sid(row["member_id"]))
    return by_tool


def choose(ledger, at):
    history = ledger.store.select("ledger_quests", {"kind": QUEST},
                                  projection={"tool_id": 1, "status": 1, "started_at": 1})
    busy = {q["tool_id"] for q in history if q["status"] in ACTIVE}
    last = defaultdict(float)
    for q in history:
        last[q["tool_id"]] = max(last[q["tool_id"]], q["started_at"].timestamp())
    counts = holders(ledger, at)
    choices = []
    for tool, shop in inventory(ledger):
        key = sid(tool["_id"])
        if key in busy or tool["has_photo"]:
            continue
        order = (-len(counts[key]), last[key], shop["name"].casefold(), tool["name"].casefold(), key)
        choices.append((order, tool, shop, sorted(counts[key])))
    return min(choices, key=lambda item: item[0])[1:] if choices else None


def queue_chat(s, q):
    enqueue(s, "ledger_outbox", f"photo-chat:{q['_id']}:{q['week']}:{q['status']}",
            "tool_photo_chat", {"quest_id": q["_id"]})


def reconcile(ledger, at=None):
    from .review_notifications import channel_id
    at = at or now()
    if (ledger.store.get("ledger_catalog", "control") or {}).get("paused"):
        return
    for quest in ledger.store.select("ledger_quests", {"kind": QUEST, "status": "collecting"}):
        while quest and quest["status"] == "collecting" and quest["deadline"] <= at:
            quest = cutoff(ledger, quest)
    local = at.astimezone(EASTERN)
    if local.weekday() != 0 or local.hour < 9:
        return
    key = "photo-" + local.date().isoformat()
    if ledger.store.get("ledger_quests", key) or ledger.store.get("ledger_catalog", key):
        return
    if not (channel_id() and os.getenv("LEDGER_TOOL_PHOTO_SECRET") and os.getenv("LEDGER_TOOL_PHOTO_ORIGIN")
            and ledger.store.get("ledger_channels", "chat")):
        raise ValueError("Configure photo delivery, review and chat before issuing quests.")
    selected = choose(ledger, at)
    if not selected:
        # Record an empty draw too. A rejection later today competes next Monday.
        ledger.store.atomic(lambda s: s.put("ledger_catalog", {"_id": key, "kind": "empty_photo_draw", "at": at}))
        return
    tool, shop, members = selected
    recipients = [(m, ledger.participant(m).get("consent_generation", 0)) for m in members if ledger.active(m)]
    start = local.replace(hour=9, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    quest = {"_id": key, "logical_id": key, "kind": QUEST, "status": "collecting",
             "title": f"Photograph {tool['name']} ({shop['name']})", "description": "All ranks welcome. No checkout required.",
             "criteria": NOTICE, "shop_ids": [sid(shop["_id"])], "tool_id": sid(tool["_id"]),
             "started_at": start, "deadline": next_week(start), "week": 1, "reward": 100,
             "entries": {}, "validating": {}, "dm_pending": [member for member, _ in recipients]}

    def issue(s):
        if s.get("ledger_quests", key) or s.exists("ledger_quests", {
                "kind": QUEST, "tool_id": quest["tool_id"], "status": {"$in": ACTIVE}}):
            return
        s.put("ledger_quests", quest)
        for member, generation in recipients:
            enqueue(s, "ledger_outbox", f"photo-invite:{key}:{member}", "tool_photo_dm",
                    {"quest_id": key, "member_id": member, "consent_generation": generation})
        if not recipients:
            queue_chat(s, quest)
    ledger.store.atomic(issue)


def cutoff(ledger, old):
    current = next(inventory(ledger, old["tool_id"]), None)
    tool = current[0] if current else None

    def close(s):
        q = s.get("ledger_quests", old["_id"])
        if q["status"] != "collecting" or q["deadline"] != old["deadline"] or q["validating"]:
            return None
        d = Ledger(s, ledger.sources)
        entries = []
        for member, key in q["entries"].items():
            row = s.get("ledger_evidence", key)
            if (row and d.active(member) and
                    row["generation"] == d.participant(member).get("consent_generation", 0)):
                entries.append(row)
        if not tool or sid(tool["shop_id"]) != q["shop_ids"][0]:
            q["status"] = "cancelled"
        elif entries:
            q["status"] = "reviewing"
            q["remaining"] = len(entries)
            for entry in entries:
                entry.update(kind=ENTRY, status="pending", reward=q["reward"], title=q["title"])
                s.put("ledger_evidence", entry)
        elif tool["has_photo"] or (tool.get("last_photo_added_at") and tool["last_photo_added_at"] >= q["started_at"]):
            q["status"] = "closed"
        else:
            if q["week"] >= 2:
                q["reward"] = min(500, (q["reward"] * 12 + 5) // 10)
            q["week"] += 1
            q["deadline"] = next_week(q["deadline"])
        s.put("ledger_quests", q)
        if q.get("chat_ts") or q["status"] == "collecting":
            queue_chat(s, q)
        return q
    return ledger.store.atomic(close)


def available(ledger, member, key):
    ledger.require(member)
    q = ledger.store.get("ledger_quests", key)
    if (not q or q.get("kind") != QUEST or q["status"] != "collecting" or now() >= q["deadline"]
            or not any(sid(shop["_id"]) in q["shop_ids"] for _, shop in inventory(ledger, q["tool_id"]))):
        raise Denied("This tool photo quest is unavailable or closed.")
    return q


def offer_blocks(q):
    closing = q["deadline"].astimezone(EASTERN).strftime("%b %d at %I:%M %p %Z")
    return [section(f"*{q['reward']} XP* per accepted contributor · Submit by {closing}."),
            {"type": "actions", "elements": [button("Submit photo", "tool_photo_form", q["_id"])]}]


def form(ledger, actor, key):
    q = available(ledger, actor, key)
    field = views.file_input("photo", "One JPEG or PNG, up to 10 MiB and 25 megapixels", optional=False)
    field["element"]["filetypes"] = ["jpg", "jpeg", "png"]
    return views.modal("tool_photo_submit", "Tool photo", [
        section(f"*{escape(q['title'])}* · {q['reward']} XP\n{NOTICE}\nA new valid photo replaces your previous entry."),
        field], {"quest": key, "id": uuid4().hex, "week": q["week"]}, "Submit photo")


def submit(ledger, actor, meta, files):
    if len(files) != 1 or not isinstance(files[0], str) or not files[0]:
        raise ValueError("Choose one photo.")
    key = "tool-photo-" + meta["id"]

    def save(s):
        d = Ledger(s, ledger.sources)
        q = available(d, actor, meta["quest"])
        if s.get("ledger_evidence", key):
            return
        if q["week"] != meta["week"]:
            raise Denied("Reopen this quest to see the new deadline and reward.")
        # Serialize the reservation with cutoff. An invalid replacement keeps the prior photo.
        q["sequence"] = q.get("sequence", 0) + 1
        q["validating"][key] = actor
        s.put("ledger_quests", q)
        s.put("ledger_evidence", {"_id": key, "kind": "tool_photo_attempt", "quest_id": q["_id"],
              "member_id": actor, "generation": d.participant(actor).get("consent_generation", 0),
              "photo": {"id": files[0]}, "sequence": q["sequence"], "status": "validating", "at": now()})
        enqueue(s, "ledger_outbox", "validate:" + key, "tool_photo_validate", {"entry": key})
    ledger.store.atomic(save)


def authorize(ledger, actor, entry, commit=False):
    require_command(ledger, actor)
    if not entry or entry.get("kind") != ENTRY or entry.get("status") not in ("pending", "import_failed"):
        raise Denied("Choose an entry awaiting review.")
    q = ledger.store.get("ledger_quests", entry["quest_id"])
    if not q or q["status"] != "reviewing":
        raise Denied("Review closed.")
    authority = Authority(ledger).authorize(actor, entry["member_id"], "quest_complete",
                                            q["shop_ids"], q["_id"], commit=commit)
    return q, authority


def review_form(ledger, actor, key):
    row = ledger.store.get("ledger_evidence", key)
    q, _ = authorize(ledger, actor, row)
    preview = ({"type": "image", "slack_file": {"id": row["photo"]["id"]}, "alt_text": q["title"][:150]}
               if row["photo"].get("available", True) else section("This photo is unavailable. Please reject it."))
    return views.modal("tool_photo_decide", "Review tool photo", [
        section(f"*{escape(q['title'])}* · {q['reward']} XP\n{NOTICE}"),
        preview,
        views.select_input("decision", "Decision", [views.option("Accept", "approve"), views.option("Reject", "reject")]),
        views.text_input("reason", "Reason (required for rejection)", optional=True, max_length=500)
        ], {"entry": key}, "Save decision")


def review_summary(ledger, actor):
    lines = []
    for row in ledger.store.select("ledger_evidence", {"kind": ENTRY, "status": {"$in": ["pending", "import_failed"]}}):
        try:
            authorize(ledger, actor, row)
        except Denied:
            continue
        lines.append(f"\nTool photo: {escape(row['title'])} ({row['status']}) /ledger-admin review-photo {row['_id']}")
    return "".join(lines)


def resolved(s, q):
    q["remaining"] -= 1
    if not q["remaining"]:
        q.update(status="closed", closed_at=now())
    s.put("ledger_quests", q)


def review(ledger, actor, key, approve, reason):
    def decide(s):
        d = Ledger(s, ledger.sources)
        d.require(actor)
        row = s.get("ledger_evidence", key)
        q, authority = authorize(d, actor, row, commit=True)
        member = row["member_id"]
        if approve:
            if not row["photo"].get("available", True):
                raise Denied("This photo is unavailable.")
            participant = d.require(member)
            if participant.get("consent_generation", 0) != row["generation"]:
                raise Denied("This entry belongs to a previous participation.")
            if not any(sid(shop["_id"]) in q["shop_ids"] for _, shop in inventory(d, q["tool_id"])):
                raise Denied("The tool is unavailable or has moved.")
            d.touch(member)
            row["status"] = "importing"
            row["attempt"] = row.get("attempt", 0) + 1
            enqueue(s, "ledger_outbox", f"import:{key}:{row['attempt']}", "tool_photo_import",
                    {"entry": key, "attempt": row["attempt"]})
        else:
            if not reason.strip():
                raise ValueError("Rejection requires a reason.")
            row["status"] = "rejected"
            resolved(s, q)
            d.notify(member, "quest", {"quest_title": q["title"], "summary": "Photo declined: " + reason}, key)
        row.update(reviewer=actor, reviewed_at=now(), reason=reason, review_authority=authority)
        s.put("ledger_evidence", row)
        s.put("ledger_evidence", {"_id": "decision:" + uuid4().hex, "kind": "tool_photo_decision",
              "entry": key, "actor": actor, "approve": approve, "reason": reason, "at": now(), **authority})
    ledger.store.atomic(decide)


def deliver(worker, job):
    from .tool_photo_delivery import process
    return process(worker, job)
