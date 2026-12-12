"""Two additional first-contact slots on the Manchester calendar, never a catch-up batch."""
from datetime import datetime, time, timedelta, timezone
from heapq import heappop, heappush
from uuid import NAMESPACE_URL, uuid5

from . import invitation_candidates as candidates, invitation_history as history, introductions as intro
from .domain import Ledger
from .storage import enqueue
from .suggestion_candidates import EASTERN

KINDS = ["invitation_prepare", "invitation_slot"]
SLOTS = (time(10, 24), time(18, 6))
MINUTE = timedelta(minutes=1)
CATALOG = "ledger_catalog"
OUTBOX = "ledger_outbox"


def paused(store):
    return (store.get(CATALOG, "control") or {}).get("paused", False)


def schedule(ledger, at):
    if not intro.scheduled_enabled():
        return
    day = at.astimezone(EASTERN).date()
    for slot in SLOTS:
        due = datetime.combine(day, slot, EASTERN).astimezone(timezone.utc)
        if due - 5 * MINUTE <= at < due + MINUTE:
            key = f"scheduled-intro:{day}:{slot:%H%M}"
            if ledger.store.get(OUTBOX, key):
                return
            def create(s):
                payload = {"slot": key, "due": due, "evening": slot == SLOTS[1]}
                enqueue(s, OUTBOX, key + ":prepare", "invitation_prepare", payload)
                enqueue(s, OUTBOX, key, "invitation_slot", payload, delay=max(0, (due - intro.now()).total_seconds()))
            ledger.store.atomic(create)


def _owns(store, job):
    current = store.get(OUTBOX, job["_id"])
    return current and current.get("lease") == job["lease"] and current["status"] == "working"


def _prepare(worker, job):
    p = job["payload"]
    history.remember_links(worker.ledger)
    rows, _ = candidates.scan(worker, intro.now())
    rows.sort(key=lambda row: candidates.priority(row, p["evening"]))
    # The manifest becomes visible only after all pages of this lease exist.
    expiry = p["due"] + 2 * MINUTE
    prefix = f"{p['slot']}:{job['lease']}:"
    pages = []
    for offset in range(0, len(rows), candidates.PAGE):
        page = prefix + str(offset)
        worker.store.put(CATALOG, {"_id": page, "kind": "invitation_candidates", "expires_at": expiry,
                                   "rows": rows[offset:offset + candidates.PAGE]})
        pages.append(page)
    def publish(s):
        if _owns(s, job) and intro.now() < p["due"] + MINUTE:
            s.put(CATALOG, {"_id": p["slot"], "kind": "invitation_ranking", "expires_at": expiry, "pages": pages})
    worker.store.atomic(publish)


def _ordered(worker, manifest, evening, end):
    # A deleted Slack post can move a volunteer behind candidates on later pages.
    downgraded = []
    for page in manifest["pages"]:
        for candidate in worker.store.get(CATALOG, page)["rows"]:
            if intro.now() >= end:
                return
            priority = candidates.priority(candidate, evening)
            while downgraded and downgraded[0][0] <= priority:
                yield heappop(downgraded)[1]
            current = candidates.refresh(worker, candidate, intro.now())
            if current:
                rank = candidates.priority(current, evening)
                if rank <= priority:
                    yield current
                else:
                    heappush(downgraded, (rank, current))
    while downgraded:
        yield heappop(downgraded)[1]


def outcome(store, key, value):
    slot = store.get(OUTBOX, key)
    if slot and slot.get("outcome") != "sent":
        slot["outcome"] = value
        store.put(OUTBOX, slot)


def failed_post(store, row, unsent, cancelled):
    """Only positive evidence of no dispatch can release this attempt's reservations."""
    key = row["scheduled_job"]
    if not unsent:
        outcome(store, key, "unknown")
        return False
    outcome(store, key, "skipped" if cancelled else "rejected")
    identity_key = "introduction-identity:" + row["slack_id"]
    identity = store.get(intro.COLLECTION, identity_key)
    if identity and identity.get("member_id") == row["member_id"]:
        identity["released_at"] = intro.now()
        store.put(intro.COLLECTION, identity)
    if row["status"] == "queued":
        # Preserve event-trigger baselines and concurrent opt-outs.
        for field in ("reserved_at", "trigger", "scheduled_job", "slack_id"):
            row.pop(field, None)
        row.update(status="watching", messages={})
    else:
        row["messages"]["question"]["state"] = "aborted"
    intro._save(store, row)
    return True


def _claim(worker, job, candidate, dm):
    key = job["_id"]
    member, uid = candidate["member"], candidate["uid"]
    def commit(s):
        live = s.get(OUTBOX, key)
        if not _owns(s, job) or live.get("outcome") not in (None, "rejected"):
            return
        ledger = Ledger(s, worker.ledger.sources)
        if (paused(s) or history.exclusion(s, member, uid) or not intro.eligible(ledger, member, uid)
                or intro.now() >= job["payload"]["due"] + MINUTE):
            return
        row = intro.record(s, member) or intro._new(member)
        intro.reserve_identity(s, row, uid, "scheduled")
        row["scheduled_job"] = key
        row["messages"]["question"] = {"state": "posting", "channel": dm, "attempted_at": intro.now(),
            "client_msg_id": str(uuid5(NAMESPACE_URL, key + ":" + member)), "text": intro.INVITATION}
        intro._save(s, row)
        live.update(outcome="posting", member_id=member, slack_id=uid)
        s.put(OUTBOX, live)
        return row
    return worker.store.atomic(commit)


def process(worker, job):
    store, p = worker.store, job["payload"]
    end = p["due"] + MINUTE
    if job["kind"] == "invitation_prepare":
        if intro.scheduled_enabled() and not paused(store) and intro.now() < end:
            _prepare(worker, job)
        return
    # Even a reclaimed lease after a crash may not post a second time.
    if job.get("outcome") not in (None, "rejected"):
        return

    def finish(value):
        def write(s):
            if _owns(s, job):
                outcome(s, job["_id"], value)
        store.atomic(write)

    def running():
        return intro.scheduled_enabled() and not paused(store) and p["due"] <= intro.now() < end

    if not running():
        return finish("paused" if paused(store) else job.get("outcome", "missed"))
    manifest = store.get(CATALOG, p["slot"])
    if not manifest:
        # Never select from a partial scan. Preparation can be finishing on another worker.
        from .review_notifications import ReviewDeliveryBusy
        raise ReviewDeliveryBusy()
    for candidate in _ordered(worker, manifest, p["evening"], end):
        member, uid = candidate["member"], candidate["uid"]
        if job.get("member_id") and (member, uid) != (job["member_id"], job["slack_id"]):
            continue
        if not running():
            break
        dm = worker.slack.conversations_open(users=uid)["channel"]["id"]
        checked = intro.now()
        if not running() or not candidates.refresh(worker, candidate, checked):
            continue
        row = _claim(worker, job, candidate, dm)
        if not row:
            continue
        def preflight():
            if not running() or not _owns(store, job):
                return False
            # A Slack cooldown may have separated validation from transport.
            if intro.now() - checked >= timedelta(seconds=1):
                if not candidates.refresh(worker, candidate, intro.now(), own=True):
                    return False
            return (not history.exclusion(store, member, uid, own=True)
                    and intro.eligible(worker.ledger, member, uid) and running())
        return intro.post(worker, row, "question", preflight=preflight)
    finish(job.get("outcome", "empty" if running() else "missed"))
