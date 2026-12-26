"""Freeze actual Ledger chat requests from fictional, in-memory inputs."""
import json
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from xml.etree import ElementTree

from PIL import Image, ImageDraw

from .. import suggestion_text
from ..avatars import avatar_messages, prompt_timeout
from ..conversations import converse
from ..domain import Ledger
from ..image_captioning import describe_image
from ..messages import ChatAPI, Composer
from ..quest_generation import QuestGenerator
from ..quest_policy import QUEST_SCHEMA
from ..slack_knowledge_import import QwenDistiller
from ..sources import MemorySources
from ..storage import MemoryStore
from .sampler import ANNOUNCEMENTS

MIX = {"conversation": 12, "beginner": 5, "general": 5, "announcement": 4, "guidance": 4,
       "quest": 4, "knowledge": 4, "avatar": 6, "caption": 6}
MAKER = "maker"
SHOPS = [
    ("Woodworking", "Band Saw", "Sort hardwood offcuts", "a maple keepsake box"),
    ("Electronics", "Soldering Station", "Restock resistors", "a light-up badge"),
    ("Textiles", "Sewing Machine", "Sort thread spools", "a quilted tote"),
    ("Fabrication", "Laser Cutter", "Label sample tiles", "a plywood skyline"),
    ("Metalworking", "Drill Press", "Restock hardware bins", "a brass clock"),
    ("Printmaking", "Screen Press", "Organize ink samples", "a two-color poster"),
]


def fixture(member=False):
    sources = MemorySources({
        "members": [{"_id": MAKER, "firstname": "Robin", "status": "active"}],
        "slack_users": [{"_id": "link", "slack_id": "UFICTION", "member_id": MAKER}],
        "shops": [{"_id": f"s{i}", "name": row[0]} for i, row in enumerate(SHOPS)],
        "tools": [{"_id": f"t{i}", "shop_id": f"s{i}", "name": row[1], "open": True}
                  for i, row in enumerate(SHOPS)],
    })
    ledger = Ledger(MemoryStore(), sources)
    ledger.seed()
    if member:
        ledger.join(MAKER)
    return ledger


def picture(i):
    """Small deterministic raster fixtures for the real multimodal request builder."""
    image = Image.new("RGB", (384, 288), "#e7eaef")
    draw = ImageDraw.Draw(image)
    color = ("#e26c29", "#206ca2", "#2e7958")[i % 3]
    if i % 3 == 0:
        draw.ellipse((89, 203, 295, 400), fill=color)
        draw.ellipse((126, 43, 258, 213), fill="#cb976a")
        draw.ellipse((109, 10, 275, 90), fill="#503936")
        for x in (160, 224):
            draw.ellipse((x-5, 116, x+5, 126), fill="black")
        draw.arc((163, 140, 221, 176), 5, 175, fill="#702d1f", width=5)
    elif i % 3 == 1:
        draw.rounded_rectangle((34, 66, 350, 241), 20, fill=color)
        draw.rectangle((130, 24, 250, 65), outline="#313843", width=14)
        draw.line((34, 136, 350, 136), fill="black", width=6)
        draw.rectangle((171, 120, 210, 151), fill="#ffd949")
    else:
        draw.rectangle((45, 30, 339, 254), fill=color)
        for y in (70, 143, 215):
            draw.line((64, y, 320, y), fill="#e7c669", width=8)
            draw.ellipse((140, y-15, 246, y+15), fill="#dbbd91")
        draw.line((265, 38, 209, 100, 256, 135, 187, 251), fill="black", width=7)
    if i >= 3:
        draw.polygon([(20, 80), (50, 14), (80, 80)], fill="#ffe044", outline="black")
        draw.text((48, 48), "!", fill="black")
    stream = BytesIO()
    image.save(stream, "PNG")
    return stream.getvalue()


def query_call():
    return {"id": "fictional_1", "type": "function", "function": {
        "name": "query_makerspace", "arguments": '{"collection":"tools","limit":6}'}}


class Recorded(Exception):
    """Stop before I/O, including when the real builder normally retries."""


class Recorder(ChatAPI):
    def __init__(self, followup=False):
        super().__init__("", "fixture")
        self.followup = followup

    def _exchange(self, endpoint, payload, deadline=None):
        if self.followup:
            self.followup = False
            return {"choices": [{"finish_reason": "tool_calls",
                                 "message": {"role": "assistant", "tool_calls": [query_call()]}}]}
        self.body = deepcopy(payload)
        del self.body["model"]
        for message in self.body["messages"]:
            if message["role"] == "tool":
                result = json.loads(message["content"])
                result["retrieved_at"] = "2026-01-10T12:00:00+00:00"
                message["content"] = json.dumps(result)
        self.limit = min(deadline or self.deadline, self.deadline)
        raise Recorded


def build(group, i, sample=None):
    hints = sample or {}
    member = group == "conversation" and hints.get("member", i % 3 != 0)
    ledger = fixture(member)
    followup = group == "conversation" and hints.get("followup", i in (4, 9))
    api = Recorder(followup)
    composer = Composer(ledger.store, api, chooser=lambda pool: pool[hints.get("variation", i) % len(pool)])
    shop, tool, task, project = SHOPS[i % len(SHOPS)]
    sizes = hints.get("sizes", [])
    context = {}
    audience = hints.get("audience", "member")

    def reserve(kind, profile=None):
        return composer.reserve(ledger.store, kind, audience, "shared" if audience == "shared" else "fixture",
                                profile=profile)

    def discussion():
        return [f"{name} {comment}" for name, comment in [
            ("Robin:", f"I am making {project} for the exhibition. Which materials should I test?"),
            ("Ellis:", "We could compare two small samples at open studio on Wednesday."),
            ("Morgan:", f"I can bring a sketch to {shop} and explain the dimensions."),
            ("Robin:", "Let's use the smaller design and document what changed in the build log."),
            ("Ellis:", "I'll bring the samples next Wednesday and add labels after the review."),
            ("Morgan:", "Please leave the remaining stock for the next group."),
        ]]

    lines = discussion()
    target = sizes[-1] if sizes else 0
    try:
        if group == "conversation":
            history = []
            for j, role in enumerate(hints.get("history", [])):
                turns = max(1, min(12, round(sizes[j] / 70)))
                text = " ".join(lines[(j+k) % len(lines)].split(": ", 1)[1] for k in range(turns))
                history.append({"role": role, "content": text})
            prompt = (f"Which tools are listed for {shop}? I am planning {project}." if followup or i % 3 == 0
                      else f"How can I recognize a member who helped me build {project}?" if i % 3 == 1
                      else f"How do I check my progress after working on {project}?")
            if i >= 6 and not sample:
                prompt += " Give one short next step without assuming clearance."
            if sizes:
                extra = sizes[len(history)] - 350 - len(prompt)
                prompt += "".join(" " + lines[k % 6].split(": ", 1)[1] for k in range(min(25, extra // 75)))
            private = hints.get("private", i % 4 != 0)
            audience = "member" if member else "nonparticipant"
            context.update(member=member, private=private, requires_query=followup or i % 3 == 0)
            converse(ledger, composer, MAKER, prompt, history, private, selection=reserve("conversation"))
        elif group in ("beginner", "general"):
            kind = "checkout_suggestion" + ("_beginner" if group == "beginner" else "")
            selection = reserve(kind, "checkout_suggestion")
            options = {"tool": tool, "task": task, "class": f"Introduction to {shop}",
                       "event": "Open Studio", "approver": tool}
            tags = hints.get("actions") or (["tool", "task"] if group == "beginner" else
                                            ["class", ("event", "approver", "tool")[i % 3]])
            choices = [{"kind": k, "name": options[k], "date": f"2030-04-{10+i:02d}"} for k in tags if k in options]
            topics = [["woodworking"], ["electronics"], ["sewing"], [], []][i % 5]
            context.update(choices=choices, topics=topics, first="Robin" if i % 2 else "")
            suggestion_text.compose(composer, selection, {"first_name": context["first"]}, choices, topics)
        elif group == "announcement":
            kind = ANNOUNCEMENTS[hints.get("announcement", i) % len(ANNOUNCEMENTS)]
            audience = hints.get("audience", "shared" if i % 2 == 0 else "member")
            selection = reserve(kind)
            context["fallback"] = selection["template"]["fallback"]
            composer.compose(kind, audience, {"member_full_name": "Robin Diaz", "tool_name": tool,
                "shop_name": shop, "new_rank": "Maker", "old_rank": "Apprentice",
                "summary": (f"Robin finished {project} in {shop}. " + (
                    "Robin advanced from Apprentice to Maker.", f"Robin earned a checkout on the {tool}.",
                    f"All required {shop} checkouts are complete.", "Morgan thanked Robin for sorting the supplies."
                )[i % 4])}, selection=selection)
        elif group == "guidance":
            facts = {"rank": "Maker", "xp": 240+i*20, "remaining_xp": 70-i*10,
                     "blockers": [f"Complete a learning project in {shop}."],
                     "suggestions": [f"Consider building {project}."], "next_rank": "Artisan"}
            context.update(future=facts["next_rank"], fallback=facts["blockers"][0])
            composer.guidance(facts, selection=reserve("conversation", "guidance"))
        elif group == "avatar":
            api.deadline = prompt_timeout()
            data = {"rank": "Maker", "shop": shop, "tools": [tool], "interests": project,
                    "photo_description": "Round glasses and a green canvas apron", "bio": "Weekend tinkerer",
                    "completed_quests": ["First Build"], "active_quests": [],
                    "chat": [{"text": lines[k % 6]} for k in range(min(12, max(0, (target-430)//85)))]}
            if hints.get("volunteer", i % 3 != 0):
                data["completed_volunteer_tasks"] = [task, "Welcome event visitors"]
            api.complete_with_usage(avatar_messages(reserve("avatar"), data), temperature=.5,
                                    max_tokens=768, content_limit=4000)
        elif group == "caption":
            describe_image(api, picture(i), "image/png")
        elif group == "knowledge":
            api.deadline = 90
            rows = [json.dumps({"at": str(1800000000+k), "participant": lines[k % 6].split(":")[0],
                                "message": lines[k % 6].split(": ", 1)[1]})
                    for k in range(min(90, max(2, target//135)) if sizes else (2, 6, 18, 48)[i % 4])]
            QwenDistiller(api)._extract(rows)
        elif group == "quest":
            root = ElementTree.fromstring(composer.matrix.snapshot()["text"])
            policy = "\n".join(root.find(key).text or "" for key in (
                "identity", "authority", "community", "privacy", "response", "roles/role[@id='ledger_quest_author']"))
            data = {"target_rank": ledger.presentation(1), "existing_supply": [],
                    "completed_examples": [{"title": "Build a parts tray", "description": "Design a stackable tray."}],
                    "shops": [{"id": f"s{i}", "name": shop}],
                    "tools": [{"id": f"t{i}", "name": tool, "shop_id": f"s{i}"}],
                    "chat": [{"text": lines[k % 6]} for k in range(min(90, max(2, (target-350)//90))
                                                                  if sizes else (3, 6, 12, 32)[i % 4])]}
            kind = "cooperative" if hints.get("cooperative", i % 2) else "individual"
            context.update(kind=kind, data=data)
            generator = QuestGenerator(ledger, api, composer.matrix, None, None)
            api.quest_response(generator.messages({"policy": policy, "data": data}, kind), QUEST_SCHEMA)
    except Recorded:
        if sample:
            api.body.update(temperature=sample["temperature"], max_tokens=sample["max_tokens"])
        return {"id": f"{group}-{i+1:02d}", "group": group, "context": context,
                "source": "fictionalized production" if sample else "constructed",
                "deadline": hints.get("deadline", round(api.limit, 2)), "request": api.body}
    raise ValueError(f"Ledger could not build {group} fixture {i}")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def text_only_dataset(dataset):
    """Filter a verified replay without rebuilding or changing any retained request."""
    cases, excluded = [], []
    for case in dataset["cases"]:
        messages = case["request"]["messages"]
        if any(isinstance(m.get("content"), list) and any(part["type"] == "image_url" for part in m["content"])
               for m in messages):
            excluded.append(case["id"])
        else:
            cases.append(case)
    if len(cases) < 20:
        raise ValueError(f"Only {len(cases)} text requests remain. Prepare a larger dataset with at least 20 text requests.")
    if not excluded and dataset.get("text_only"):
        return dataset
    sampled = sum(c["source"] == "fictionalized production" for c in cases)
    return {**dataset, "cases": cases, "sha256": digest(cases), "source_sha256": dataset["sha256"],
            "sampled": sampled, "skipped": dataset["skipped"] + dataset["sampled"] - sampled,
            "text_only": True, "excluded_image_ids": excluded}


def prepare(count, samples=()):
    if not 20 <= count <= 50:
        raise ValueError("Choose 20–50 prompts")
    quotas = {key: count * n // 50 for key, n in MIX.items()}
    for key in sorted(MIX, key=lambda k: count*MIX[k] % 50, reverse=True)[:count-sum(quotas.values())]:
        quotas[key] += 1
    pools = {key: [] for key in MIX}
    for sample in samples:
        if sample and sample["group"] in pools and sample not in pools[sample["group"]]:
            pools[sample["group"]].append(sample)
    cases = []
    for group, number in quotas.items():
        for i in range(number):
            # Leave constructed coverage even when production traffic is abundant.
            pool = pools[group]
            sample = pool.pop(0) if pool and i < (number+1)//2 else None
            cases.append(build(group, i, sample))
    used = sum(c["source"] != "constructed" for c in cases)
    return {"version": 1, "sha256": digest(cases), "cases": cases, "sampled": used,
            "skipped": len(samples)-used}
