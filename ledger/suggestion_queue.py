"""One runnable background refresh per member, with receipts for every trigger."""
from .storage import enqueue, now

OUTBOX = "ledger_outbox"
KINDS = ("suggestion_generate", "suggestion_render")


def forced(job):
    return job["payload"].get("backfill", False) or job.get("force_backfill", False)


def _pending(s, job):
    """Called in the enqueue, defer or retry transaction. Never attach to a live lease."""
    member = job["payload"]["member_id"]
    key = "suggestion-pending:" + member
    pending_id = (s.get("ledger_catalog", key) or {}).get("job")
    leader = s.get(OUTBOX, pending_id) if pending_id and pending_id != job["_id"] else None
    job["consolidated"] = True
    job.pop("lease", None)
    if not leader or leader["status"] != "pending" or leader.get("backfill_applied"):
        s.put("ledger_catalog", {"_id": key, "job": job["_id"]})
        s.put(OUTBOX, job)
        return

    # A later trigger must not bypass a cooldown or a retry delay. Preserve each
    # original payload and ID so replay and per-run progress still work.
    ready = max(leader["available_at"], job["available_at"])
    leader["available_at"] = ready if ready > now() else min(leader["available_at"], job["available_at"])
    leader["attempts"] = max(leader.get("attempts", 0), job.get("attempts", 0))
    if job["kind"] == "suggestion_render":
        leader["kind"] = "suggestion_render"
    if forced(job):
        leader["force_backfill"] = True
    if "pending_prompt" in job:
        leader.setdefault("pending_prompt", job.pop("pending_prompt"))
    leader.setdefault("covered_jobs", []).append(job["_id"])
    leader["covered_jobs"].extend(job.pop("covered_jobs", []))
    job.update(status="merged", merged_into=leader["_id"])
    s.put(OUTBOX, job)
    s.put(OUTBOX, leader)


def queue(store, kind, member, key, **fields):
    token = f"{kind}:{member}:{key}"
    payload = {"member_id": member, **fields}
    if kind not in KINDS or fields.get("priority"):
        return enqueue(store, OUTBOX, token, kind, payload)

    def add(s):
        if s.get(OUTBOX, token, {"_id": 1}):
            return
        stamp = now()
        _pending(s, {"_id": token, "kind": kind, "payload": payload, "attempts": 0,
                     "status": "pending", "created_at": stamp, "available_at": stamp})
    store.atomic(add)


def finish(s, job):
    """Update all covered triggers under the same lease check as the runnable job."""
    if job["status"] != "pending" and job.pop("pending_prompt", None):
        s.put(OUTBOX, job)
    if job["payload"].get("priority"):
        return
    if job["status"] == "pending":
        if not job.get("backfill_applied"):
            _pending(s, job)
        return
    key = "suggestion-pending:" + job["payload"]["member_id"]
    if (s.get("ledger_catalog", key) or {}).get("job") == job["_id"]:
        # The Ledger writer can upsert catalog data. Its TTL index retires
        # unused pointers without requiring remove privileges.
        s.put("ledger_catalog", {"_id": key, "expires_at": now()})
    if job.get("covered_jobs"):
        receipts = s.select(OUTBOX, {"_id": {"$in": job["covered_jobs"]}, "status": "merged"})
        for receipt in receipts:
            receipt.update(status=job["status"], available_at=job["available_at"],
                           last_error=job.get("last_error"))
            if job.get("backfill_applied") and receipt["payload"].get("backfill"):
                receipt["backfill_applied"] = True
                if "applied_revision" in job:
                    receipt["applied_revision"] = job["applied_revision"]
        s.put_many(OUTBOX, receipts)


def consolidate(store, clock, batch_size=40):
    """Upgrade pending legacy jobs in resumable transactions before discovery."""
    def batch(s):
        rows = s.select(OUTBOX, {
            "kind": {"$in": list(KINDS)}, "payload.priority": {"$ne": True},
            "backfill_applied": {"$ne": True},
            "$or": [{"status": "pending", "consolidated": {"$ne": True}},
                    {"status": "working", "available_at": {"$lte": clock}}],
        }, sort=[("available_at", 1)], limit=batch_size)
        for job in rows:
            job["status"] = "pending"
            _pending(s, job)
        return len(rows)

    total = 0
    while True:
        count = store.atomic(batch)
        total += count
        if count < batch_size:
            return total
