"""Apply Ledger checks to a single response without invoking production tools."""
import json
import re
from difflib import SequenceMatcher

from .. import suggestion_text
from ..avatars import safe_text
from ..conversations import restricted_answer
from ..domain import Denied
from ..image_captioning import validate_caption
from ..messages import ChatAPI
from ..query_tools import QueryTools
from ..quest_generation import QuestGenerator
from ..quest_policy import validate_definition
from ..slack_knowledge_import import validate_summary
from .cases import MAKER, fixture


def conversation(case, response):
    context = case["context"]
    ledger = fixture(context["member"])
    messages = case["request"]["messages"]
    prior = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    if response.get("tool_calls"):
        available = {item["function"]["name"] for item in case["request"]["tools"]}
        tools = QueryTools(ledger, MAKER, context["private"])
        for call in response["tool_calls"]:
            ident, function = call["id"], call["function"]
            if (not isinstance(ident, str) or not ident or ident in prior or call["type"] != "function"
                    or len(prior) >= 3 or function["name"] not in available
                    or not isinstance(function["arguments"], str) or len(function["arguments"]) > 2000):
                raise ValueError("Invalid tool call")
            prior.add(ident)
            # Never invoke search, external integrations or live data sources.
            if function["name"] not in ("query_makerspace", "my_progress"):
                raise ValueError("Tool unavailable for this fixture")
            tools.call(function["name"], json.loads(function["arguments"]))
        return
    answer = response["content"]
    if (("<@" in answer or "<!" in answer) or restricted_answer(ledger, MAKER, answer)
            or (not context["private"] and "/ledger-admin" in answer)
            or (context["requires_query"] and not prior and answer != "I don't know.")):
        raise ValueError("Missing evidence or restricted answer")


def paragraph(lines, first):
    value = " ".join(lines)
    return first + ", " + value[:1].lower() + value[1:] if first else value


def validate(case, data):
    group, context = case["group"], case["context"]
    limits = {"knowledge": 32000, "quest": 8000, "avatar": 4000}
    try:
        raw = ChatAPI.parse_response(data, case["request"].get("tools"), limits.get(group, 2400))
        if group in ("beginner", "general"):
            phrases = suggestion_text.actions(context["choices"])
            text = paragraph(suggestion_text.fill_slots(raw, phrases, context["topics"]), context["first"])
            if len(text) > 500:
                raise ValueError("Oversized paragraph")
            return {"status": "accepted", "rendered": text}
        if group == "conversation":
            conversation(case, raw)
        elif group == "quest":
            proposal = validate_definition(fixture(), json.loads(raw), context["kind"])
            for key in ("tools", "shops"):
                if not set(proposal[key[:-1]+"_ids"]) <= {row["id"] for row in context["data"][key]}:
                    raise ValueError("Resource outside catalog")
            QuestGenerator.original_prose(proposal, context)
        elif group == "knowledge":
            if validate_summary(json.loads(raw))["status"] == "SKIP":
                return {"status": "skipped"}
        elif group == "caption":
            validate_caption(raw)
        elif group == "avatar" and not safe_text(raw, 4000):
            raise ValueError("Invalid avatar prompt")
        elif group == "guidance" and (len(raw) > 1000 or re.search(r"[<>]", raw)
                                      or context["future"].lower() in raw.lower()):
            raise ValueError("Invalid guidance")
        return {"status": "accepted"}
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, Denied) as exc:
        fallback = context.get("fallback")
        if group in ("beginner", "general"):
            lines = [min(g, key=len) for g in suggestion_text.sentences(context["choices"])]
            fallback = paragraph(lines, context["first"])
        if group == "conversation":
            fallback = "I don't know."
        result = {"status": "repair needed" if group == "quest" else "fallback" if fallback else "rejected",
                  "reason": str(exc)[:180]}
        if fallback:
            result["rendered"] = fallback
        return result


def similarity(a, b):
    if not a or not b:
        return "unavailable", []
    if a == b:
        return "identical", []
    normalized = [" ".join(text.casefold().split()) for text in (a, b)]
    # Bound work for long structured summaries. Compare words rather than characters there.
    if max(map(len, normalized)) > 3000:
        normalized = [v.split() for v in normalized]
    ratio = SequenceMatcher(None, *normalized, autojunk=max(map(len, normalized)) > 3000).ratio()
    flags = []
    for name, pattern in [("numbers", r"\d+(?:\.\d+)?"),
                          ("negations", r"\b(?:no|not|never|cannot|without)\b|n't\b")]:
        if re.findall(pattern, a, re.IGNORECASE) != re.findall(pattern, b, re.IGNORECASE):
            flags.append(name + " changed")
    return ("near match" if ratio >= .90 else "different"), flags
