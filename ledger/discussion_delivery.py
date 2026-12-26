"""Short, read-only fact lookups. Only the lease holder can send a result."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
import logging
import time
from uuid import NAMESPACE_URL, uuid5

from pymongo import timeout

from . import discussion_router as router
from .domain import Denied
from .discussion_catalog import lookup, tool_matches
from .discussion_reads import PORTAL
from .storage import now

log = logging.getLogger(__name__)
# A stalled enrichment must not occupy all slots for the official answers.
_FACTS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="discussion-fact")
_ADVICE = ThreadPoolExecutor(max_workers=2, thread_name_prefix="discussion-advice")
LINKS = {
    "plans": ("published subscriptions", "/signup"), "tools": ("tool details", "/workshops"),
    "eligibility": ("your current qualifications", "/tool-checkouts?mode=self-service"),
    "rentals": ("rental availability", "/rentals"), "fees": ("shop fees", "/workshops"),
    "classes": ("classes", "https://manchestermakerspace.org/calendar"),
    "volunteer": ("volunteer opportunities", "/workshops"), "advice": ("public discussion", "/workshops"),
}


def gap(topic):
    label, link = LINKS[topic]
    return f"I couldn't verify {label}. <{link if link.startswith('https:') else PORTAL + link}|Check here>."


def _read(worker, topic, member_id, text, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {}
    with timeout(remaining):
        return lookup(worker.ledger.sources, topic, None if topic == "plans" else member_id,
                      router.subject("tools" if topic == "eligibility" else topic, text), now())


def _facts(worker, requested, p, text, deadline):
    pending = {topic: _FACTS.submit(_read, worker, topic, p["member_id"], text, deadline)
               for topic in sorted(requested & router.enabled())}
    results = {}
    if pending:
        wait(pending.values(), timeout=max(0, deadline - time.monotonic()))
    for topic, future in pending.items():
        if not future.done():
            future.cancel()
            log.info("Discussion timeout topic=%s", topic)
        elif future.exception() is not None:
            log.warning("Discussion unavailable topic=%s error=%s", topic, type(future.exception()).__name__)
        elif future.result():
            results[topic] = future.result()
    return results


def _resolve(worker, text):
    with timeout(0.45):
        return tool_matches(worker.ledger.sources, text)


def _answer(worker, job, request):
    from .discussion_advice import render, retrieve
    p = job["payload"]
    private = p.get("private")
    dm = p["channel"].startswith("D")
    text = request.get("text", "")
    if request.get("prior"):
        prior = worker.store.get("ledger_context", request["prior"]) or {}
        if prior.get("kind") == "discussion" and prior["expires_at"] > now():
            text = prior["text"] + "\n" + text
    requested = set(p["topics"])
    if private:
        requested.intersection_update({"rentals", "eligibility"} & router.enabled())
    elif not dm:
        requested.discard("eligibility")
    if requested == {"general"}:
        match = _FACTS.submit(_resolve, worker, text)
        try:
            requested = {"tools"} if match.result(timeout=0.5) else {"advice"}
        except Exception:
            match.cancel()
            requested = {"advice"}
    advice = None
    deadline = time.monotonic() + 2.3
    if p.get("ambient_knowledge"):
        requested.add("advice")
    if "advice" in requested and "advice" in router.enabled():
        advice = _ADVICE.submit(retrieve, worker, text, deadline)
    wanted_advice = "advice" in requested
    requested.discard("advice")
    facts = _facts(worker, requested, p, text, deadline)
    evidence = None
    if advice:
        try:
            evidence = advice.result(timeout=max(0, deadline - time.monotonic()))
        except Exception:
            advice.cancel()
    # Refresh after the last potentially slow Slack identity check. Rendering
    # verifies source visibility independently and cannot delay official facts.
    router.verify(worker, job)
    deadline = time.monotonic() + 1.1
    citation = _ADVICE.submit(render, worker, evidence) if evidence else None
    if facts:
        facts = _facts(worker, set(facts), p, text, deadline)
    lines = []
    for topic in sorted(requested):
        result = facts.get(topic) or {}
        if not result:
            if not p.get("ambient_knowledge") and not p.get("managed"):
                lines.append(gap(topic))
            continue
        if not private and topic != "eligibility" and result.get("public"):
            lines.append(result["public"])
        if (private or dm) and result.get("private"):
            lines.append(result["private"])
    summary = None
    if citation:
        try:
            candidate = citation.result(timeout=max(0, deadline - time.monotonic()))
            index, item, _ = evidence
            with timeout(0.3):
                if candidate and index.valid_evidence([item]):
                    summary = candidate
                    lines.append(summary)
        except Exception:
            citation.cancel()
            log.info("Discussion source could not be confirmed")
    if p["ambient_knowledge"] and not summary:
        return []
    if wanted_advice and not summary and not private and not p["managed"]:
        lines.append(gap("advice"))
    return lines


def deliver(worker, job):
    p = job["payload"]
    request = router.verify(worker, job)
    private = p.get("private")
    channel = p["channel"]
    if private:
        if not set(p["topics"]) & router.enabled():
            return
        channel = worker.slack.conversations_open(users=p["slack_id"])["channel"]["id"]
        if not router.own_dm(worker, channel, p["slack_id"]):
            raise Denied("Private recipient unavailable.")
    lines = _answer(worker, job, request)
    if not lines:
        return
    router.confirm_request(worker, job)
    args = {"channel": channel, "text": "\n\n".join(dict.fromkeys(lines)), "unfurl_links": False,
            "unfurl_media": False, "client_msg_id": str(uuid5(NAMESPACE_URL, job["_id"]))}
    if not private:
        args["thread_ts"] = p["thread"]
    response = worker.post_message(**args)
    if not response.get("ok") or not response.get("ts"):
        raise RuntimeError("Slack did not confirm discussion reply")
    if not private:
        worker.store.atomic(lambda s: s.put("ledger_context", {"_id": router.followup_key(p),
            "kind": "discussion_followup", "member_id": p["member_id"], "request": p["request"],
            "expires_at": now() + timedelta(minutes=15)}))
    log.info("Discussion delivered audience=%s latency_ms=%d",
             "private" if private else "dm" if channel.startswith("D") else "thread",
             int((now().timestamp() - float(p["received_at"])) * 1000))
