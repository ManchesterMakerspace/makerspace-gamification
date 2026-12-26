"""Read-only answers use synthetic Rails records only."""
from datetime import datetime, timedelta, timezone

from bson import ObjectId
import pytest

from ledger.sources import MemorySources, Sources

AT = datetime(2026, 6, 2, 3, 59, tzinfo=timezone.utc)  # Monday night in Manchester
DAY = datetime(2026, 6, 1, tzinfo=timezone.utc)  # Mongoid Date label
MEMBER = ObjectId()


def ask(data, topic, text="", at=AT):
    from ledger.discussion_catalog import lookup
    sources = MemorySources(data) if isinstance(data, dict) else data
    return lookup(sources, topic, None if topic == "plans" else str(MEMBER), text, at)


def test_plans_only_show_current_recurring_options_through_final_eastern_day():
    plan = dict(_id=ObjectId(), resource_class="member", name="Family", plan_id="HOUSEHOLD-X",
                amount=95, quantity=3, promotion_end_date=DAY, discount_id="promo123", disabled=False)
    rows = [plan, dict(plan, name="Solo", household_size=4, promotion_end_date=None)]
    for override in (dict(disabled=True), dict(plan_id=""), dict(plan_id=" "), dict(plan_id=None),
                     dict(resource_class="fee"), dict(promotion_end_date=DAY - timedelta(days=1))):
        rows.append(dict(plan, _id=ObjectId(), name="Excluded", **override))
    rows.append(dict(plan, name="<!channel>"))
    result = ask({"invoice_options": rows}, "plans")
    assert result.keys() == {"public"}
    answer = result["public"]
    assert all(s in answer for s in ("Family", "$95.00", "3 months", "2 adults", "4 adults", "/signup"))
    assert all(s not in answer for s in ("Excluded", "HOUSEHOLD-X", "promo123", "<!channel>", str(plan["_id"])))
    assert "Family" not in ask({"invoice_options": rows}, "plans", at=AT + timedelta(minutes=1))["public"]
    plan["disabled"] = True
    assert "Family" not in ask({"invoice_options": rows}, "plans")["public"]


def test_unverified_and_unknown_requests_do_not_read_source_data():
    from ledger.discussion_catalog import lookup
    assert lookup(None, "plans", None, "plans", AT) == {}
    for topic in ("tools", "eligibility", "fees", "classes", "rentals", "volunteer"):
        assert lookup(MemorySources({}), topic, None, "", AT) == {}
    with pytest.raises(ValueError):
        lookup(MemorySources({}), "invoices", str(MEMBER), "", AT)


@pytest.fixture
def tools():
    shop, laser, safety, location = (ObjectId() for _ in range(4))
    return dict(
        members=[dict(_id=MEMBER, status="activeMember", expirationTime=int(AT.timestamp()*1000)+60000)],
        shops=[dict(_id=shop, name="Fabrication", floor_name="1")],
        tools=[dict(_id=laser, name="Laser Cutter", shop_id=shop, location_id=location, reservable=True,
                    prerequisite_ids=[str(safety)], wiki_url="https://wiki.manchestermakerspace.org/laser"),
               dict(_id=safety, name="Orientation", shop_id=shop)],
        locations=[dict(_id=location, shop_id=shop, floor_name="B", name="Staff drawer")],
        tool_checkouts=[dict(_id=ObjectId(), tool_id=safety, member_id=MEMBER, expires_on=DAY)],
    )


def test_match_requires_visible_shop_and_tool_and_asks_for_clarification(tools):
    from ledger.discussion_catalog import tool_matches
    tools["tools"].append(dict(tools["tools"][0], _id=ObjectId(), name="Laser Engraver"))
    assert tool_matches(MemorySources(tools), "Where are the lasers?")
    answer = ask(tools, "eligibility", "Where is the laser?")
    assert answer.keys() == {"public"}
    assert all(s in answer["public"] for s in ("Laser Cutter", "Laser Engraver", "?"))
    assert not tool_matches(MemorySources(tools), "Are there lathes?")
    tools["tools"][0]["disabled"] = True
    assert not tool_matches(MemorySources(tools), "Where is the laser cutter?")
    tools["shops"][0]["disabled"] = True
    assert not tool_matches(MemorySources(tools), "Where is the laser?")
    assert "Laser" not in ask(tools, "tools", "laser")["public"]


def test_public_detail_uses_own_location_and_excludes_hidden_prerequisites_and_bad_links(tools):
    laser, safety = tools["tools"]
    laser["out_of_service"] = True
    public = ask(tools, "tools", "<@U111> where is the laser cutter?")["public"]
    assert all(s in public for s in ("Laser Cutter", "Fabrication", "floor B", "Orientation",
                                     "/public.html", "/reserve", laser["wiki_url"]))
    assert "out of service" in public.lower()
    assert "Staff drawer" not in public
    safety["disabled"] = True
    tools["locations"][0]["shop_id"] = ObjectId()
    laser.update(wiki_url="https://bad.invalid/|<!channel>", reservation_prerequisite_tool_ids=[safety["_id"]])
    response = ask(tools, "eligibility", "Laser Cutter")
    assert "floor B" not in response["public"]
    assert all(s not in str(response) for s in ("bad.invalid", "Orientation", "<!channel>"))
    assert "verify" in response["private"]


def test_member_checkouts_stay_private_and_track_renewal_revocation_and_active_requests(tools):
    laser, safety = tools["tools"]
    msg = "Where is the laser cutter and do I have the checkouts to reserve it?"
    before = ask(tools, "eligibility", msg)
    assert before["public"] == ask(tools, "tools", msg)["public"]
    assert "request" in before["private"].lower()
    assert "current prerequisites include Orientation" in before["private"]
    assert "Laser Cutter" in before["private"]
    checkout = dict(_id=ObjectId(), tool_id=laser["_id"], member_id=MEMBER, expires_on=DAY)
    tools["tool_checkouts"].append(checkout)
    assert "meet" in ask(tools, "eligibility", msg)["private"]
    checkout["revoked_at"] = AT
    assert "reinstat" in ask(tools, "eligibility", msg)["private"]
    checkout["superseded_by_id"] = ObjectId()
    tools["tool_checkouts"].append(dict(checkout, _id=checkout["superseded_by_id"], revoked_at=None,
                                        superseded_by_id=None, expires_on=DAY + timedelta(days=1)))
    after = ask(tools, "eligibility", msg)
    assert "meet" in after["private"] and after["public"] == before["public"]
    tools["tool_checkouts"][-1]["member_id"] = ObjectId()
    tools["tool_checkout_requests"] = [dict(tool_id=laser["_id"], member_id=MEMBER, status="open")]
    assert "open request" in ask(tools, "eligibility", msg)["private"]
    tools["tool_checkouts"][0]["expires_on"] = DAY - timedelta(days=1)
    assert "Orientation" in ask(tools, "eligibility", msg)["private"]
    tools["members"][0]["expirationTime"] = int(AT.timestamp()*1000)
    assert "private" not in ask(tools, "eligibility", msg)


@pytest.mark.parametrize("override", [dict(superseded_by_id=ObjectId()), dict(revoked_at=AT),
                                      dict(expires_on=DAY - timedelta(days=1))])
def test_open_tools_keep_explicit_reservation_requirements(tools, override):
    laser, safety = tools["tools"]
    laser.update(open=True, reservation_prerequisite_tool_ids=[safety["_id"]])
    tools["tool_checkouts"][0].update(override)
    answer = ask(tools, "eligibility", "Laser cutter")
    assert "no checkout" in answer["public"].lower()
    assert "Orientation" in answer["private"]
    laser.update(reservation_prerequisite_tool_ids=[])
    assert "meet" in ask(tools, "eligibility", "Laser cutter")["private"]


def test_pending_exception_only_waives_implicit_self_requirement(tools):
    tools["members"][0]["status"] = "pending"
    laser = tools["tools"][0]
    assert "activat" in ask(tools, "eligibility", "Laser cutter")["private"]
    laser["allow_pending"] = True
    assert "meet" in ask(tools, "eligibility", "Laser cutter")["private"]
    laser["reservation_prerequisite_tool_ids"] = [str(laser["_id"])]
    assert "still need" in ask(tools, "eligibility", "Laser cutter")["private"]
    laser.update(reservable=False)
    assert "not individually reservable" in ask(tools, "tools", "laser")["public"]


def test_private_timeout_preserves_public_tool_details(tools):
    class MissingPrivateReads(dict):
        def get(self, key, default=None):
            if key == "tool_checkouts":
                raise TimeoutError
            return super().get(key, default)

    answer = ask(MissingPrivateReads(tools), "eligibility", "laser")
    assert "Fabrication" in answer["public"]
    assert "/tool-checkouts" in answer["private"] and "verify" in answer["private"]


def test_fees_apply_to_the_actual_enabled_tool_or_shop_rule_only(tools):
    fee = dict(_id=ObjectId(), resource_class="fee", disabled=False, name="Bench block", amount=17.5)
    day = dict(fee, _id=ObjectId(), name="Full shop", amount=85)
    disabled = dict(fee, _id=ObjectId(), name="Withdrawn", disabled=True)
    tools["invoice_options"] = [fee, day, disabled, dict(fee, _id=ObjectId(), name="Unlinked")]
    tools["shops"][0].update(reservable=True, duration_fees=[dict(invoice_option_id=day["_id"], full_day=True)])
    tools["tools"][0]["duration_fees"] = [dict(invoice_option_id=str(row["_id"]), minimum_hours=1, maximum_hours=2)
                                           for row in (fee, disabled)]
    answer = ask(tools, "fees", "How much does the laser cutter cost?")["public"]
    assert all(s in answer for s in ("Bench block", "Laser Cutter", "$17.50", "2 hour", "minimum", "/reservations"))
    assert all(s not in answer for s in ("Withdrawn", "Unlinked", "Full shop"))
    shop = ask(tools, "fees", "Shop rates")["public"]
    assert "Full shop" in shop and "$85.00" in shop and "full day" in shop
    tools["shops"][0]["disabled"] = True
    assert "$" not in ask(tools, "fees", "Shop rates")["public"]


@pytest.fixture
def rentals():
    price = dict(_id=ObjectId(), resource_class="rental", amount=10, quantity=1, disabled=False)
    locker = dict(_id=ObjectId(), display_name="Locker", invoice_option_id=str(price["_id"]), active=True)
    spot = dict(number="A1", rental_type_id=str(locker["_id"]), active=True, notes="Do not publish")
    spots = [spot, dict(spot, number="A2", requires_approval=True), dict(spot, number="A3", active=False),
             dict(spot, number="A1-top", parent_number="A1"), dict(spot, number="A1-bottom", parent_number="A1")]
    return dict(invoice_options=[price], rental_types=[locker], rental_spots=spots, rentals=[])


@pytest.mark.parametrize("hold", ["pending", "pending_agreement", "active", "vacating", "awaiting_verification"])
def test_rental_hold_on_spot_parent_or_child_is_private_and_rechecked(rentals, hold):
    assignment = dict(number="A1", status=hold, member_id="Renter", notes="Do not publish")
    rentals["rentals"].append(assignment)
    result = ask(rentals, "rentals", "Which lockers are available and how much do they cost?")
    assert "Locker" in result["public"] and "$10.00" in result["public"] and "/rentals" in result["public"]
    assert "A2" not in result["public"] and "A2" in result["private"] and "approval" in result["private"]
    assert all(s not in str(result) for s in ("A1", "A3", "Renter", "Do not publish"))
    assignment["number"] = "A1-top"
    result = ask(rentals, "rentals")["private"]
    assert "A1-bottom" in result and "A1-top" not in result
    assert "A1" not in result.replace("A1-bottom", "")
    assignment["status"] = "cancelled"
    assert "A1-top" in ask(rentals, "rentals")["private"]


def test_inactive_types_and_stale_rates_do_not_become_current_offers(rentals):
    price = rentals["invoice_options"][0]
    price["promotion_end_date"] = DAY - timedelta(days=1)
    assert "$10.00" not in ask(rentals, "rentals")["public"]
    rentals["rental_types"][0]["active"] = False
    assert "A1" not in str(ask(rentals, "rentals"))


def test_hold_source_timeout_withholds_availability_only(rentals):
    class MissingHolds(dict):
        def get(self, key, default=None):
            if key == "rentals":
                raise TimeoutError
            return super().get(key, default)

    result = ask(MissingHolds(rentals), "rentals", "lockers")
    assert "$10.00" in result["public"] and "A2" not in str(result)
    assert "verify" in result["private"]


@pytest.fixture
def classes(monkeypatch):
    monkeypatch.setenv("EVENTBRITE_ORGANIZATION_IDS", "one, two")
    monkeypatch.setenv("GOOGLE_EVENTS_CALENDAR_ID", "schedule")
    base = dict(organization_id="one", listed=True, status="live", name="Welding 101", tickets_remaining=0,
                starts_at=AT + timedelta(days=1), ends_at=AT + timedelta(days=1, hours=2))
    rows = [dict(base, _id=ObjectId(), eventbrite_id="e1") for i in range(2)]
    past = dict(base, _id=ObjectId(), eventbrite_id="past", name="Welding Basics", status="ended",
                starts_at=AT - timedelta(days=7), ends_at=AT - timedelta(days=7, hours=-2))
    rows.append(past)
    for i, edit in enumerate((dict(status="canceled"), dict(status="cancelled"), dict(listed=False),
                              dict(restricted=True), dict(organization_id="wrong"), dict(invalidated_at=AT),
                              dict(series_parent=True), dict(venue_label=" sILent Reminder "),
                              dict(name="Unrelated 101"), dict())):
        fields = dict(base, _id=ObjectId(), eventbrite_id=f"n{i}", name=f"Welding exclude{i}")
        rows.append({**fields, **edit})
    google = dict(removed=False, calendar_id="schedule", eventbrite_event_id=rows[-1]["_id"],
                  venue_label="Silent Reminder", portal_state="published")
    return dict(eventbrite_events=rows, google_events=[google])


def test_public_classes_match_title_dedupe_and_exclude_silent_reminders(classes):
    public = ask(classes, "classes", "When is the next welding class?")["public"]
    assert public.count("Welding 101") == 1 and "sold out" in public.lower() and "upcoming" in public.lower()
    assert all(name not in public for name in ("exclude", "Unrelated", "Basics"))
    for override in (dict(calendar_id="other"), dict(removed=True), dict(portal_state="draft"),
                     dict(status="cancelled")):
        row = classes["google_events"][0]
        result = ask({**classes, "google_events": [{**row, **override}]}, "classes", "Welding")
        assert "Welding exclude9" in result["public"]


def test_past_classes_and_incomplete_history(classes):
    public = ask(classes, "classes", "Has welding class run before?")["public"]
    assert "Welding Basics" in public and "past" in public.lower() and "sold out" not in public.lower()
    no_record = ask(classes, "classes", "Has pottery class run before?")["public"].lower()
    assert "never" not in no_record and "welding" not in no_record
    assert "history" in no_record and "/calendar" in no_record


def test_google_link_check_is_required_only_if_rails_has_calendar(classes, monkeypatch):
    class MissingCalendar(dict):
        def get(self, key, default=None):
            if key == "google_events":
                raise TimeoutError
            return super().get(key, default)

    data = MissingCalendar(classes)
    assert ask(data, "classes", "Welding") == {}
    monkeypatch.delenv("GOOGLE_EVENTS_CALENDAR_ID")
    assert "Welding 101" in ask(data, "classes", "Welding")["public"]


def test_volunteer_uses_eastern_weekday_parent_cooldown_active_tickets_and_event_dates():
    tasks = [dict(title="Sweep", status="recurring", day_of_week=7, next_available=DAY),
             dict(title="Paint", status="repeatable", day_of_week=1, ticket_id=12)]
    for i, edit in enumerate((dict(day_of_week=2), dict(parent_task_id=ObjectId()), dict(status="claimed"),
                              dict(next_available=DAY + timedelta(days=1)), dict(ticket_id=13),
                              dict(ticket_id=14), dict(shop_id=ObjectId()))):
        tasks.append({**tasks[0], "title": f"Exclude{i}", **edit})
    events = [dict(status="open", title="Cleanup", attendee_ids=["John Doe"]),
              dict(status="open", title="Setup", event_date=DAY + timedelta(days=1)),
              dict(status="open", title="Stale", event_date=DAY - timedelta(days=1)),
              dict(status="closed", title="Done", event_date=DAY)]
    data = dict(volunteer_tasks=tasks, volunteer_events=events,
                fix_tickets=[dict(_id=12, status="waiting_for_parts"), dict(_id=13, status="resolved")])
    public = ask(data, "volunteer", "What can I volunteer for this week?")["public"]
    assert all(s in public for s in ("Sweep", "Paint", "Setup", "Cleanup", "undated", "/volunteer"))
    assert all(s not in public for s in ("Exclude", "Stale", "Done", "John Doe"))
    assert "claim" in public.lower()
    result = ask(data, "volunteer", "Paint volunteer tasks")["public"]
    assert "Paint" in result and "Setup" not in result


def test_public_class_matching_ignores_generic_and_context_words(classes):
    classes["eventbrite_events"][0]["name"] = "Welding Class"
    classes["eventbrite_events"][1]["name"] = "Welding Class"
    assert "Welding Class" not in ask(classes, "classes", "When is the pottery class?")["public"]
    assert "Welding Basics" in ask(classes, "classes", "Has this class run before?")["public"]


def test_full_name_match_beats_overlap_and_generic_filler_does_not_hide_ambiguity(tools):
    tools["tools"].append(dict(tools["tools"][0], _id=ObjectId(), name="Laser"))
    assert "Fabrication" in ask(tools, "tools", "Where is Laser Cutter?")["public"]
    assert "floor B" in ask(tools, "tools", "Where is Laser Cutter?")["public"]
    assert "?" in ask(tools, "tools", "Can I book a laser today?")["public"]


def test_missing_database_is_unavailable():
    from ledger.discussion_catalog import tool_matches
    assert not tool_matches(Sources(None), "laser")
    assert ask(Sources(None), "plans") == {}


def test_volunteer_events_not_starved_by_a_full_task_listing():
    data = dict(volunteer_tasks=[dict(status="available", title=f"Task {i}") for i in range(12)],
                volunteer_events=[dict(status="open", title="Setup today", event_date=DAY)])
    assert "Setup today" in ask(data, "volunteer")["public"]


def test_mongo_and_memory_outputs_match_and_reads_are_narrow_bounded(tools, rentals, classes):
    """A driver-level double captures actual projections, filters and cursor bounds."""
    from ledger.storage import matches, project

    class Cursor:
        def __init__(self, docs, fields):
            self.docs, self.fields = docs, fields

        def sort(self, field, direction):
            self.docs.sort(key=lambda row: str(row.get(field)), reverse=direction < 0)
            return self

        def limit(self, count):
            assert 0 < count <= 1600
            self.docs = self.docs[:count]
            self.limit_set = True
            return self

        def max_time_ms(self, ms):
            assert 0 < ms <= 2000 and self.limit_set
            return [project(row, self.fields) for row in self.docs]

    class Collection:
        def __init__(self, name):
            self.name = name

        def find(self, query, fields):
            projected = {k for k, v in fields.items() if v}
            assert not projected.intersection({"description", "member_id", "approver_id", "claimed_by_id",
                                               "attendee_ids", "discount_id", "reporter_id", "notes", "firstname"})
            if self.name == "rentals":
                assert fields.get("_id") == 0 and projected <= {"number", "status"}
            if self.name in {"tool_checkout_requests", "tool_checkouts"}:
                assert query["member_id"] == MEMBER
            if self.name == "google_events":
                assert projected == {"eventbrite_event_id"}
            if self.name in {"shops", "tools"}:
                assert "duration_fees" not in projected
            return Cursor([row for row in data[self.name] if matches(row, query)], fields)

    data = {**rentals, **tools, **classes, "tool_checkout_requests": [],
            "volunteer_events": [dict(status="open", title="Sweep")], "volunteer_tasks": []}
    data["invoice_options"].append(dict(resource_class="member", plan_id="Monthly1",
                                        disabled=False, quantity=1, name="Solo", amount=77))
    db = Sources({name: Collection(name) for name in data})
    for topic, text in (("plans", ""), ("volunteer", ""), ("classes", "Welding"), ("eligibility", "laser"),
                        ("tools", "laser"), ("fees", ""), ("rentals", "")):
        assert ask(db, topic, text) == ask(data, topic, text)


def test_current_class_is_labeled_in_progress_without_becoming_history(classes):
    row = dict(classes["eventbrite_events"][0], _id=ObjectId(), eventbrite_id="current",
               name="Welding Lab", starts_at=AT - timedelta(hours=1), ends_at=AT + timedelta(hours=1),
               status="started")
    data = {"eventbrite_events": [row]}
    assert "in progress" in ask(data, "classes", "Welding")["public"].lower()
    assert "Welding Lab" not in ask(data, "classes", "Was there a welding class?")["public"]


def test_bson_integer_plans_and_generic_rental_question(rentals):
    from bson.int64 import Int64
    plan = dict(resource_class="member", plan_id="ABC", disabled=False, name="Family",
                amount=Int64(40), quantity=Int64(1), household_size=Int64(3))
    assert "3 adults" in ask({"invoice_options": [plan]}, "plans")["public"]
    for question in ("Describe available rental types and spots.", "What rental types are available?"):
        result = ask(rentals, "rentals", question)
        assert "Locker" in result["public"] and "A1" in result["private"]
    assert "A1" not in str(ask(rentals, "rentals", "Are any loft rentals available?"))


def test_class_matches_subject_not_just_number(classes):
    result = ask(classes, "classes", "When is the next Welding 101 class?")["public"]
    assert "Welding 101" in result and "Unrelated 101" not in result


def test_public_training_plan_is_distinct_from_wiki(tools):
    tool = tools["tools"][0]
    tool["checkout_training_plan_url"] = "https://docs.example.org/training"
    result = ask(tools, "tools", "Laser cutter")["public"]
    assert "docs.example.org/training|Training" in result and "|Wiki" in result
    tool["checkout_training_plan_url"] = "https://example.org/|<!here>"
    assert "here" not in ask(tools, "tools", "Laser cutter")["public"]


def test_volunteer_partial_result_and_tomorrow():
    class NoTickets(dict):
        def get(self, key, default=None):
            if key == "fix_tickets":
                raise TimeoutError()
            return super().get(key, default)
    data = NoTickets(volunteer_tasks=[dict(title="Sweep", status="available"),
        dict(title="Repair", status="available", ticket_id=ObjectId()),
        dict(title="Monday only", status="reusable", day_of_week=1)],
        volunteer_events=[dict(title="Cleanup", status="open", event_date=DAY + timedelta(days=1)),
                          dict(title="Later", status="open", event_date=DAY + timedelta(days=25))])
    result = ask(data, "volunteer", "Can I volunteer tomorrow?")["public"]
    assert all(term in result for term in ("Cleanup", "Sweep", "verify"))
    assert all(term not in result for term in ("Monday only", "Repair", "Later"))


def test_combined_current_past_and_generic_tool_list(classes, tools):
    result = ask(classes, "classes", "Show current and past Eventbrite classes for welding")["public"]
    assert "Welding 101" in result and "Welding Basics" in result
    tools["tools"].append(dict(_id=ObjectId(), shop_id=tools["shops"][0]["_id"], name="Secret", disabled=True))
    reply = ask(tools, "tools", "What tools are in the Fabrication shop?")["public"]
    assert "Laser Cutter" in reply and "Orientation" in reply and "Secret" not in reply
    assert "Laser Cutter" in ask(tools, "tools", "What tools are available?")["public"]
