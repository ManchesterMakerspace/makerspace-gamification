"""A bounded sampler. No source string, image, identifier or response crosses the file boundary."""
import json
import logging
import os
import time

from .control import CAPTURE, SAMPLES, directory

log = logging.getLogger(__name__)

ANNOUNCEMENTS = ("rank_up", "checkout_earned", "shop_complete", "kudos", "volunteer_credit",
                 "first_build", "onboarding", "project", "mentoring", "recruitment")
GROUPS = {"conversation": "conversation", "checkout_suggestion": "general",
          "checkout_suggestion_beginner": "beginner", "guidance": "guidance",
          "quest_proposal": "quest", "knowledge_summary": "knowledge", "avatar_prompt": "avatar",
          "profile_caption": "caption", "ticket_caption": "caption", "avatar_reference": "caption",
          **dict.fromkeys(ANNOUNCEMENTS, "announcement")}


def shape(operation, payload, deadline):
    """Recognize only supported operations and published styles, including their audience."""
    from ..prompt_library import AUDIENCES, library_template
    if operation not in GROUPS or payload.get("stream") is not False:
        return None
    messages = payload["messages"]
    if not 2 <= len(messages) <= 30 or messages[0]["role"] != "system":
        return None
    system = messages[0]["content"]
    group = GROUPS[operation]
    template = {"guidance": "conversation", "avatar_prompt": "avatar"}.get(operation, operation)
    info = {}
    if group in ("beginner", "general", "announcement", "guidance", "conversation", "avatar"):
        kinds = ("checkout_suggestion_beginner", "checkout_suggestion") if group == "general" else (template,)
        for kind in kinds:
            variants = library_template(kind, "member")["variations"]
            index = next((i for i, pair in enumerate(variants) if pair["system"] in system), None)
            if index is not None:
                break
        else:
            return None
        group = GROUPS.get(kind, group) if group == "general" else group
        info["variation"] = index
        if group == "announcement":
            info["announcement"] = ANNOUNCEMENTS.index(kind)
        for audience in AUDIENCES:
            instruction = library_template(kind, audience)["audience_instruction"]
            if instruction and (instruction in system or instruction in str(messages[1].get("content"))):
                info["audience"] = audience
                break
    roles = [item["role"] for item in messages[1:]]
    if group == "conversation":
        if not payload.get("tools") or roles.count("tool") > 1:
            return None
        if "tool" in roles:
            if roles[-2:] != ["assistant", "tool"]:
                return None
            function = messages[-2]["tool_calls"][0]["function"]
            if function["name"] != "query_makerspace":
                return None
            info["followup"] = True
            roles = roles[:-2]
        if not roles or roles[-1] != "user" or set(roles) - {"user", "assistant"}:
            return None
        info["history"] = roles[:-1]
        info["member"] = len(payload["tools"]) > 1
        info["private"] = "This is a private DM." in system
    elif roles != ["user"]:
        return None
    if group in ("general", "beginner"):
        facts = json.loads(messages[1]["content"].splitlines()[-1])
        info["actions"] = [next((tag for prefix, tag in (
            ("ask about a checkout", "tool"), ("claim the volunteer", "task"),
            ("book the", "class"), ("volunteer as", "approver"), ("volunteer at", "event")
        ) if phrase.startswith(prefix)), "other") for phrase in facts["actions"].values()]
        if not 2 <= len(info["actions"]) <= 4:
            return None
    if group == "quest":
        info["cooperative"] = json.loads(messages[1]["content"])["quest_type"] == "cooperative"
    if group == "avatar":
        info["volunteer"] = "Prioritize the first completed volunteer task" in system
    cap, temp = payload["max_tokens"], payload["temperature"]
    if not (type(cap) is int and 1 <= cap <= 4096 and type(temp) in (int, float) and
            0 <= temp <= 2 and 0 < deadline <= 300):
        return None
    sizes = [min(16000, round(len(m["content"]) / 64) * 64)
             if isinstance(m.get("content"), str) else 0 for m in messages[1:]]
    return dict(group=group, sizes=sizes, max_tokens=cap, temperature=round(temp, 3),
                deadline=round(deadline, 2), **info)


def observe(operation, payload, deadline):
    try:
        root = directory()
        if not root:
            return
        try:
            end = float((root / CAPTURE).read_text())
        except FileNotFoundError:
            return
        if time.time() >= end:
            return
        try:
            sample = shape(operation, payload, deadline)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            sample = None
        line = (json.dumps(sample, separators=(",", ":")) + "\n").encode("ascii")
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(root / SAMPLES, flags, 0o600)
        try:
            if os.fstat(fd).st_size < 1024 * 1024:
                os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as exc:  # noqa: BLE001 - telemetry must never retry a live inference
        log.warning("Benchmark sampler unavailable: %s", type(exc).__name__)
