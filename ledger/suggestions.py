"""Nightly generation and member-requested delivery. Source reads never mutate the portal."""
from datetime import datetime, time, timedelta
import json
import logging
import os
import random
import time as monotonic_time
from uuid import NAMESPACE_URL, uuid4, uuid5

import requests
from slack_sdk.errors import SlackApiError

from .domain import Denied, Ledger
from .llm_metrics import capture
from .engagement import enabled as observation_enabled
from .result_summaries import SummaryBusy
from .storage import enqueue, now
from . import suggestion_candidates as candidates
from . import suggestion_history as history
from . import suggestion_queue
from .suggestion_queue import queue
from .suggestion_text import compose, digest, member_context, sentences

COLLECTION = "ledger_checkout_suggestions"
KINDS = ["suggestion_scan", "suggestion_generate", "suggestion_render", "suggestion_delivery",
         "suggestion_history", "suggestion_recheck"]
GENERATION_INTERVAL = timedelta(minutes=5)
TASK_CACHE_AGE = timedelta(minutes=5)
TASK_CACHE_LIMIT = 512
LOG = logging.getLogger(__name__)


def enabled():
    return os.environ.get("LEDGER_SUGGESTIONS_ENABLED", "true").lower() == "true"


def paused(store):
    return bool((store.get("ledger_catalog", "control") or {}).get("paused"))


def backfill(ledger, run_id):
    """Queue every paid-up member, resuming a partially enrolled run at its last page."""
    key = "suggestion-backfill:" + run_id
    def run_state(s):
        if not enabled() or paused(s):
            raise Denied("Suggestion backfill requires suggestions to be enabled and the Ledger to be unpaused.")
        state = s.get("ledger_catalog", key)
        if state is None:
            state = {"_id": key, "started_at": now(), "cursor": None, "queued": 0, "complete": False}
            s.put("ledger_catalog", state)
        return state

    state = ledger.store.atomic(run_state)
    query = candidates.active_query(state["started_at"])
    while not state["complete"]:
        cursor = state["cursor"]
        rows = ledger.sources.suggestion_page("members", query, cursor, limit=40)
        def enroll(s):
            current = run_state(s)
            if current["complete"] or current["cursor"] != cursor:
                return current
            for row in rows:
                member = str(row["_id"])
                if s.get(COLLECTION, member) is None:
                    s.put(COLLECTION, {"_id": member})
                queue(s, "suggestion_generate", member, "backfill:" + run_id, backfill=True, run_id=run_id)
            if rows:
                current["cursor"] = rows[-1]["_id"]
            current["queued"] += len(rows)
            current["complete"] = len(rows) < 40
            s.put("ledger_catalog", current)
            return current
        state = ledger.store.atomic(enroll)
    return {"run_id": run_id, "queued": state["queued"]}


def _queue_page(s, state, page):
    # Save the BSON cursor with the page, so a missing outbox row is recoverable.
    state.update(page=page, job="suggestion-scan:" + state["day"] + ":" + str(uuid4()))
    enqueue(s, "ledger_outbox", state["job"], "suggestion_scan", page)
    s.put("ledger_catalog", state)


def _recover_scan(s, state, clock):
    job = s.get("ledger_outbox", state["job"]) if state.get("job") else None
    if job and job.get("kind") == "suggestion_scan":
        if job.get("status") in ("pending", "working"):
            # claim() reclaims expired leases. Never steal an active page.
            return
        page = state.get("page") or job.get("payload")
        if page and page.get("since") and page.get("until"):
            state.pop("unavailable_tasks", None)
            job.update(status="pending", attempts=0, payload=page, available_at=clock, last_error=None)
            job.pop("lease", None)
            s.put("ledger_outbox", job)
            state["page"] = page
            s.put("ledger_catalog", state)
            return "requeued"
    state.pop("unavailable_tasks", None)
    page = state.get("page")
    if not page:
        # Legacy scans stored the upper bound only in the outbox. Replay from
        # the last completed cutoff with fresh page IDs and the same daily keys.
        state["replay"] = True
        root = s.get("ledger_outbox", "suggestion-scan:" + state["day"]) or {}
        original = root.get("payload") or {}
        page = {"since": state.get("through") or original.get("since") or clock - timedelta(days=1),
                "until": original.get("until") or clock}
    _queue_page(s, state, page)
    return "restored"


def schedule(ledger, clock):
    if not enabled() or paused(ledger.store):
        return
    upgraded = suggestion_queue.consolidate(ledger.store, clock)
    if upgraded:
        LOG.info("Consolidated %d legacy suggestion jobs", upgraded)
    local = clock.astimezone(candidates.EASTERN)
    hour = time.fromisoformat(os.environ.get("LEDGER_SUGGESTIONS_TIME", "00:00"))
    day = local.date() - timedelta(days=int(local.time() < hour))
    def start(s):
        state = s.get("ledger_catalog", "suggestion-scan") or {}
        if state.get("day") == day.isoformat() and not state.get("running"):
            return
        if state.get("running"):
            state.setdefault("day", day.isoformat())
            return _recover_scan(s, state, clock)
        since = state.get("through") or clock - timedelta(days=1)
        _queue_page(s, {"_id": "suggestion-scan", "day": day.isoformat(), "running": True,
                        "through": since}, {"since": since, "until": clock})
        if observation_enabled("OBSERVATION"):
            run = day.isoformat()
            s.put("ledger_catalog", {"_id": "suggestion-history:" + run, "remaining": history.enqueue_page(s, run)})
    recovered = ledger.store.atomic(start)
    if recovered:
        LOG.warning("Suggestion scan page %s, keeping last completed cutoff", recovered)


def task_id(options):
    return next((str(o["id"]) for o in options if o.get("kind") == "task" and o.get("id")), None)


def dependency(row):
    return row.get("volunteer_task_id") or task_id(row.get("recommendations") or [])


def check_task_page(worker, job, members, clock):
    """Read the sources outside the transaction. Only commit results under the page lease."""
    today = clock.astimezone(candidates.EASTERN).date()
    state = worker.store.get("ledger_catalog", "suggestion-scan") or {}
    cache = {}
    if state.get("job") == job["_id"] and job.get("attempts", 1) == 1 and not job.get("last_error"):
        for item in state.get("unavailable_tasks", []):
            stamp = item["checked_at"]
            if stamp.astimezone(candidates.EASTERN).date() == today and clock - TASK_CACHE_AGE < stamp <= clock:
                cache[item["id"]] = stamp

    rows = worker.store.select(COLLECTION, {"_id": {"$in": list(map(str, members))}, "paragraph": {"$ne": None}},
                               projection={"_id": 1, "revision": 1, "volunteer_task_id": 1,
                                           "recommendations": 1, "expiration": 1})
    references = {r["_id"]: key for r in rows if (key := dependency(r)) and (r.get("expiration") or clock) > clock}
    options, closed = candidates.check_tasks(worker.ledger.sources, references, today, cache)
    cache.update(dict.fromkeys(sorted(closed), clock))
    entries = [{"id": key, "checked_at": stamp} for key, stamp in list(cache.items())[-TASK_CACHE_LIMIT:]]
    checks = {}
    for row in rows:
        member, key = row["_id"], dependency(row)
        if not key:
            continue
        # Expired paragraphs still get the field, but need no source check.
        deadline = None
        if member in references:
            option = options.get(member)
            if not option:
                deadline = clock
            elif option.get("closes_on"):
                deadline = candidates.local_midnight(option["closes_on"])
        checks[member] = (row.get("revision"), key, deadline)
    return checks, entries


def apply_task_check(row, check, clock):
    """Return whether this paragraph was newly invalidated. Never extend an existing deadline."""
    revision, key, deadline = check
    if not row.get("paragraph") or row.get("revision") != revision or dependency(row) != key:
        return False
    row["volunteer_task_id"] = key
    if deadline and row.get("expiration") and deadline < row["expiration"]:
        row["expiration"] = deadline
        return deadline <= clock
    return False


def scan(worker, job):
    src, p = worker.ledger.sources, job["payload"]
    rows = src.suggestion_page("members", candidates.active_query(p["until"]), p.get("cursor"), limit=40)
    members = {r["_id"]: [] for r in rows}
    query = {"member_id": {"$in": list(members)}, "checked_out_at": {"$gt": p["since"], "$lte": p["until"]},
             "revoked_at": None, "superseded_by_id": None}
    for row in candidates.pages(src, "tool_checkouts", query):
        members[row["member_id"]].extend(candidates.triggers([row], p["since"], p["until"]))
    clock = now()
    checks, cache = check_task_page(worker, job, members, clock)

    def commit(s):
        state = s.get("ledger_catalog", "suggestion-scan")
        if not state or state.get("job") != job["_id"] or not state.get("running"):
            return
        live = s.get("ledger_outbox", job["_id"])
        if not live or live["status"] != "working" or live.get("lease") != job.get("lease"):
            return
        for source_id, ids in members.items():
            member = str(source_id)
            row = s.get(COLLECTION, member)
            if not row and not ids:
                continue
            row = row or {"_id": member}
            before = row.get("volunteer_task_id"), row.get("expiration")
            invalidated = member in checks and apply_task_check(row, checks[member], clock)
            daily = f"suggestion_generate:{member}:{state['day']}"
            seen = (state.get("replay") or invalidated) and s.get("ledger_outbox", daily, {"_id": 1})
            if ids and not seen:
                row["pending_ids"] = sorted(set(row.get("pending_ids", [])) | set(ids))
            if (ids and not seen) or before != (row.get("volunteer_task_id"), row.get("expiration")):
                s.put(COLLECTION, row)
            if not seen:
                queue(s, "suggestion_generate", member, state["day"])
            elif invalidated:
                # A completed daily check must not swallow a later invalidation on replay.
                queue(s, "suggestion_generate", member, f"task:{state['day']}:{row.get('revision', 0)}")
        state.pop("unavailable_tasks", None)
        if len(rows) == 40:
            if cache:
                state["unavailable_tasks"] = cache
            _queue_page(s, state, {**p, "cursor": rows[-1]["_id"]})
        else:
            state.update(running=False, through=p["until"])
            state.pop("page", None)
            s.put("ledger_catalog", state)
    worker.store.atomic(commit)


def recheck(worker, job):
    """Revisit owners after history discovery, without creating unsolicited owners."""
    p, store = job["payload"], worker.store
    query = {"_id": {"$gt": p["cursor"]}} if p.get("cursor") else {}
    rows = store.select(COLLECTION, query, projection={"_id": 1}, sort=[("_id", 1)], limit=40)
    def advance(s):
        for row in rows:
            queue(s, "suggestion_generate", row["_id"], "history:" + p["run"])
        if len(rows) == 40:
            last = rows[-1]["_id"]
            enqueue(s, "ledger_outbox", "suggestion-recheck:" + p["run"] + ":" + last, "suggestion_recheck",
                    {**p, "cursor": last})
    store.atomic(advance)


def request(ledger, member, uid, request_key, stop=False):
    if not stop and (not enabled() or paused(ledger.store) or not candidates.profile(ledger.sources, member, now())):
        raise Denied("Suggestions require an active, unexpired membership and an available Ledger.")
    def bind(s):
        token = "suggestion-request:" + request_key
        if s.get("ledger_inbox", token):
            return
        s.put("ledger_inbox", {"_id": token, "kind": "suggestion_command", "status": "done", "at": now()})
        row = s.get(COLLECTION, member) or {"_id": member}
        dm = row.get("dm", {})
        if stop:
            if dm.get("slack_id") == uid:
                dm.update(enabled=False, binding=request_key)
                row["dm"] = dm
                s.put(COLLECTION, row)
            return
        if dm.get("slack_id") != uid:
            dm = {"slack_id": uid}
        dm.update(enabled=True, binding=request_key)
        row["dm"] = dm
        s.put(COLLECTION, row)
        queue(s, "suggestion_generate", member, request_key, priority=True)
    ledger.store.atomic(bind)


def available_classes(worker, clock, introductory):
    cache = getattr(worker, "_suggestion_classes", None) or {}
    saved = cache.get(introductory)
    checked = monotonic_time.monotonic()
    if saved and checked < saved[0]:
        return saved[1]
    try:
        classes = candidates.feed(clock, introductory)
    except (requests.RequestException, OSError, ValueError) as exc:
        LOG.warning("suggestion_classes unavailable error=%s", type(exc).__name__)
        classes = []
    cache[introductory] = (checked + (15 * 60 if classes else 60), classes)
    worker._suggestion_classes = cache
    return classes


def inspect_member(worker, member, row, clock, *, backfill=False):
    src = worker.ledger.sources
    profile = candidates.profile(src, member, clock)
    if not profile:
        return None
    rows = candidates.checkouts(src, member, clock)
    valid = [r for r in rows if candidates.valid(r, clock.astimezone(candidates.EASTERN).date())]
    valid_ids = {str(r["_id"]) for r in valid}
    anchors = valid_ids
    if not backfill:
        anchors = valid_ids.intersection(row.get("pending_ids") or row.get("checkout_ids") or [])
        if row.get("pending_ids") and not anchors and not (row.get("paragraph") or row.get("dm", {}).get("enabled")):
            return None
        if not anchors and valid:
            recent = max(valid, key=lambda r: (str(r.get("checked_out_at", "")), str(r["_id"])))
            anchors = {str(recent["_id"])}
    anchors = sorted(anchors)
    topics = []
    chat = []
    def interests(relevant):
        chat.extend(history.excerpts(worker, member, clock, relevant))
        return chat
    options, stats = candidates.choices(src, member, rows, anchors,
                                       lambda introductory: available_classes(worker, clock, introductory), clock, interests,
                                       topics=topics)
    return member_context(profile), anchors, topics, options, stats, chat


def recommendation_inputs(options):
    # A task cutoff affects expiration only. It is not part of the wording or the saved option identity.
    return [{k: v for k, v in option.items() if k != "closes_on"} for option in options]


def refresh_state(row, inspected, clock, *, force=False):
    profile, anchors, topics, options, stats, chat = inspected
    options = recommendation_inputs(options)
    signature = digest(json.dumps([profile, anchors, options, bool(chat), stats["low_experience"], topics], sort_keys=True))
    if force or not row.get("paragraph") or row["expiration"] <= clock:
        return signature, True
    if row.get("fingerprint") and "fingerprint_version" not in row and row.get("generation"):
        # Old fingerprints included private membership dates and omitted topics.
        # Compare the saved public inputs once, without fetching those dates again.
        first = profile["first_name"]
        # A nameless legacy paragraph began with one of the verified sentences.
        openings = (first + ", ",) if first else tuple(line for group in sentences(options) for line in group)
        same_name = row["paragraph"].startswith(openings)
        if (same_name and row.get("checkout_ids") == anchors and row.get("recommendations") == options
                and row.get("used_slack") == bool(chat)):
            return signature, False
    return signature, row.get("fingerprint") != signature


def paragraph_expiration(row, options, clock, changed):
    if changed:
        return candidates.expiration(options, clock)
    # Apply a shorter class deadline on recheck without extending a saved
    # paragraph's original lifetime or consuming another generation slot.
    return min(row["expiration"], candidates.expiration(options, row.get("generated_at", clock)))


def work_lock(s, job, slot):
    member = job["payload"]["member_id"]
    row = s.get(COLLECTION, member)
    if not row:
        raise Denied("No current recommendation.")
    live = s.get("ledger_outbox", job["_id"])
    if not live or live.get("lease") != job.get("lease") or live["status"] != "working":
        raise Denied("Suggestion lease lost.")
    lock = row.get(slot, {})
    if lock and lock["lease"] != job["lease"] and lock["until"] > now():
        raise SummaryBusy()
    row[slot] = {"lease": job["lease"], "until": live["available_at"]}
    s.put(COLLECTION, row)
    return row


def generate(worker, job):
    store, ledger = worker.store, worker.ledger
    member = job["payload"]["member_id"]
    backfill = suggestion_queue.forced(job)
    if backfill and (store.get("ledger_outbox", job["_id"]) or {}).get("backfill_applied"):
        return
    row = store.atomic(lambda s: work_lock(s, job, "generation_lock"))
    clock = now()
    version = ledger.preference_profile(member).get("observation_generation", 0)
    inspected = inspect_member(worker, member, row, clock, backfill=backfill)
    if not inspected:
        raise Denied("Ineligible for suggestions.")
    profile, anchors, topics, options, stats, chat = inspected
    signature, changed = refresh_state(row, inspected, clock, force=backfill)
    text, provenance = row.get("paragraph"), row.get("generation")
    if changed:
        def reserve(s):
            current = work_lock(s, job, "generation_lock")
            next_at = None
            if not job["payload"].get("priority"):
                # Only changed background results consume a slot. The durable
                # gate also covers concurrent workers and container restarts.
                gate = s.get("ledger_catalog", "suggestion-generation") or {"_id": "suggestion-generation"}
                stamp = now()
                if gate.get("next_at", stamp) > stamp:
                    live = s.get("ledger_outbox", job["_id"])
                    live.update(kind="suggestion_render", status="pending", available_at=gate["next_at"],
                                attempts=max(0, live["attempts"] - 1))
                    live.pop("lease", None)
                    current.pop("generation_lock")
                    suggestion_queue.finish(s, live)
                    s.put(COLLECTION, current)
                    return None, gate["next_at"]
                next_at = stamp + GENERATION_INTERVAL
                gate["next_at"] = next_at
                s.put("ledger_catalog", gate)
            kind = "checkout_suggestion_beginner" if stats["low_experience"] else "checkout_suggestion"
            live = s.get("ledger_outbox", job["_id"])
            saved = live.get("pending_prompt", {})
            revision = current.get("revision", 0)
            if saved.get("revision") == revision and saved.get("kind") == kind:
                return saved["selection"], next_at
            audience = "member" if (ledger.participant(member) or {}).get("opted_in") else "nonparticipant"
            selection = worker.composer.reserve(s, kind, audience, "checkout-suggestions:" + member,
                                                profile="checkout_suggestion", previous=current.get("generation"))
            selection["task_first"] = random.choice([True, False])
            live["pending_prompt"] = {"revision": revision, "kind": kind, "selection": selection}
            s.put("ledger_outbox", live)
            return selection, next_at
        selection, next_at = store.atomic(reserve)
        if next_at:
            worker.next_suggestion_at = next_at
        if selection is None:
            return
        if chat and (ledger.preference_profile(member).get("observation_generation", 0) != version or not history.history_allowed(ledger, member)):
            raise SummaryBusy()
        with capture("checkout_suggestion") as metrics:
            text, provenance = compose(worker.composer, selection, profile, options, topics)
        provenance.update(metrics.fields(accepted=provenance["outcome"] == "generated"))
        # A claim can arrive while the model is composing. Retry with fresh candidates
        # instead of publishing a stale action or consulting the nightly scan cache.
        key = task_id(options)
        if key:
            today = now().astimezone(candidates.EASTERN).date()
            verified, _ = candidates.check_tasks(ledger.sources, {member: key}, today)
            task = verified.get(member)
            if not task or task not in options:
                raise SummaryBusy()
    if not candidates.profile(ledger.sources, member, now()):
        raise Denied("Membership changed.")
    def save(s):
        current = work_lock(s, job, "generation_lock")
        if (current.get("revision", 0) != row.get("revision", 0)
                or current.get("expiration") != row.get("expiration")):
            raise SummaryBusy()
        d = Ledger(s, ledger.sources)
        if paused(s) or d.preference_profile(member).get("observation_generation", 0) != version:
            raise SummaryBusy()
        if chat and not history.history_allowed(d, member):
            raise SummaryBusy()
        current["expiration"] = paragraph_expiration(current, options, clock, changed)
        if changed:
            current.update(paragraph=text, generated_at=clock,
                           generation=provenance, recommendations=recommendation_inputs(options), content_hash=digest(text),
                           revision=current.get("revision", 0) + 1, used_slack=bool(chat))
        key = task_id(current.get("recommendations", []))
        if key:
            current["volunteer_task_id"] = key
        else:
            current.pop("volunteer_task_id", None)
        current.update(checkout_ids=anchors, fingerprint=signature, fingerprint_version=2)
        current["pending_ids"] = sorted(set(current.get("pending_ids", [])) - set(row.get("pending_ids", [])))
        current["checked_at"] = clock
        current.pop("pending_prompt", None)
        current.pop("generation_lock", None)
        dm = current.get("dm", {})
        if dm.get("enabled") and dm.get("content_hash") != current["content_hash"]:
            queue(s, "suggestion_delivery", member, job["_id"], binding=dm["binding"], priority=True)
        s.put(COLLECTION, current)
        if changed:
            # The lease may expire after this commit and before Worker.finish marks the job done.
            live = s.get("ledger_outbox", job["_id"])
            live.pop("pending_prompt", None)
            if backfill:
                live["backfill_applied"] = True
                live["applied_revision"] = current["revision"]
            s.put("ledger_outbox", live)
    store.atomic(save)
    LOG.info("suggestion_refresh changed=%s outcome=%s stats=%s", changed, provenance["outcome"], stats)


def invalidate_chat(ledger, member):
    """Called in the preference transaction; remove derived display text immediately."""
    row = ledger.store.get(COLLECTION, member)
    if row and row.get("used_slack"):
        row.update(expiration=now(), paragraph=None, used_slack=False)
        row.pop("volunteer_task_id", None)
        ledger.store.put(COLLECTION, row)
        queue(ledger.store, "suggestion_generate", member, "privacy:" + str(ledger.preference_profile(member).get("revision")))


def deliver(worker, job):
    store, member = worker.store, job["payload"]["member_id"]
    binding = job["payload"]["binding"]

    def authorize():
        row = store.get(COLLECTION, member) or {}
        dm = row.get("dm", {})
        if (not enabled() or paused(store) or not dm.get("enabled") or dm.get("binding") != binding or
                not row.get("paragraph") or row["expiration"] <= now() or
                not candidates.profile(worker.ledger.sources, member, now()) or worker.valid_identity(member) != dm["slack_id"]):
            raise Denied("Suggestion delivery is no longer eligible.")
        return row, dm

    row, dm = authorize()
    if dm.get("content_hash") == row["content_hash"]:
        return
    channel = dm.get("channel") or worker.slack.conversations_open(users=dm["slack_id"])["channel"]["id"]
    def reserve(s):
        current = work_lock(s, job, "delivery_lock")
        dest = current.get("dm", {})
        if dest.get("binding") != binding or not dest.get("enabled") or current["revision"] != row["revision"]:
            raise SummaryBusy()
        recovering = not dest.get("ts") and bool(dest.get("posting"))
        return dict(dest), recovering
    dest, recovering = store.atomic(reserve)
    latest, _ = authorize()
    if latest["revision"] != row["revision"]:
        raise SummaryBusy()
    worker.assert_live_job(job)
    args = dict(channel=channel, text=row["paragraph"], mrkdwn=False, unfurl_links=False, unfurl_media=False)
    if recovering:
        response = worker.slack.conversations_history(channel=channel, oldest=str((dest["posted_after"] - timedelta(minutes=1)).timestamp()),
            limit=100, cursor=dest.get("cursor", ""))
        match = next((msg for msg in response["messages"] if msg.get("user") == worker.bot_id and
                      msg.get("client_msg_id") == dest["posting"]), None)
        if not match:
            def checkpoint(s):
                current = work_lock(s, job, "delivery_lock")
                if current["dm"].get("posting") == dest["posting"]:
                    current["dm"]["cursor"] = response.get("response_metadata", {}).get("next_cursor", "")
                    current.pop("delivery_lock", None)
                    s.put(COLLECTION, current)
            store.atomic(checkpoint)
            raise RuntimeError("Suggestion post receipt unconfirmed")
        ts = match["ts"]
        if match.get("text") != row["paragraph"]:
            authorize()
            worker.slack.chat_update(channel=channel, ts=ts, text=row["paragraph"], mrkdwn=False)
    elif dest.get("ts"):
        ts = dest["ts"]
        try:
            worker.slack.chat_update(channel=channel, ts=ts, text=row["paragraph"], mrkdwn=False)
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
            def missing(s):
                current = work_lock(s, job, "delivery_lock")
                if current["dm"].get("ts") == ts:
                    current["dm"].pop("ts", None)
                    current["dm"].pop("content_hash", None)
                    current.pop("delivery_lock", None)
                    s.put(COLLECTION, current)
            store.atomic(missing)
            raise
    else:
        def begin_post(s):
            current = work_lock(s, job, "delivery_lock")
            receipt = current.get("dm", {})
            if (not receipt.get("enabled") or receipt.get("binding") != binding or
                    current["revision"] != row["revision"] or receipt.get("ts") or receipt.get("posting")):
                raise SummaryBusy()
            receipt.update(channel=channel, posting=str(uuid5(NAMESPACE_URL, job["_id"])), posted_after=now())
            s.put(COLLECTION, current)
            return dict(receipt)
        dest = store.atomic(begin_post)
        try:
            ts = worker.slack.chat_postMessage(**args, client_msg_id=dest["posting"])["ts"]
        except SlackApiError as exc:
            if exc.response.status_code == 429 or exc.response.get("error") in ("missing_scope", "not_in_channel", "channel_not_found", "invalid_auth"):
                def rejected(s):
                    current = work_lock(s, job, "delivery_lock")
                    if current["dm"].get("posting") == dest["posting"]:
                        current["dm"].pop("posting", None)
                        current.pop("delivery_lock", None)
                        s.put(COLLECTION, current)
                store.atomic(rejected)
            raise
    if not isinstance(ts, str) or not ts:
        raise ValueError("Missing Slack timestamp")
    def receipt(s):
        current = work_lock(s, job, "delivery_lock")
        dm = current["dm"]
        if dm.get("slack_id") == dest["slack_id"] and (dm.get("posting") == dest.get("posting") or dm.get("ts") == ts):
            dm.update(ts=ts, channel=channel, delivered_revision=row["revision"], content_hash=row["content_hash"])
            dm.pop("posting", None)
            dm.pop("cursor", None)
        current.pop("delivery_lock", None)
        s.put(COLLECTION, current)
    store.atomic(receipt)


def process(worker, job):
    if not enabled() or paused(worker.store):
        raise SummaryBusy()
    handlers = {"suggestion_scan": scan, "suggestion_history": history.index_page, "suggestion_recheck": recheck,
                "suggestion_generate": generate, "suggestion_render": generate, "suggestion_delivery": deliver}
    try:
        return handlers[job["kind"]](worker, job)
    except Exception:
        slot = {"suggestion_generate": "generation_lock", "suggestion_render": "generation_lock",
                "suggestion_delivery": "delivery_lock"}.get(job["kind"])
        if slot:
            def release(s):
                row = s.get(COLLECTION, job["payload"]["member_id"])
                if row and row.get(slot, {}).get("lease") == job["lease"]:
                    row.pop(slot)
                    s.put(COLLECTION, row)
            worker.store.atomic(release)
        raise
