"""Exercise real BSON filters, nested arrays and projection shapes on disposable data only."""
from datetime import timedelta
import os
from uuid import uuid4

from bson import ObjectId
from pymongo import MongoClient
import pytest

from ledger.discussion_catalog import lookup
from ledger.sources import Sources
from ledger.storage import now


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.getenv("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable replica set")
def test_discussion_catalog_mongo_reads(monkeypatch):
    monkeypatch.setenv("EVENTBRITE_ORGANIZATION_IDS", "org1")
    monkeypatch.setenv("GOOGLE_EVENTS_CALENDAR_ID", "public")
    at = now()
    member, shop, tool, fee, kind, promo, event = [ObjectId() for _ in range(7)]
    with MongoClient(os.environ["LEDGER_TEST_MONGO_URI"], tz_aware=True) as db_client:
        db = db_client["ledger_test_discussion_" + uuid4().hex]
        sources = Sources(db)

        def answer(topic, text=""):
            return lookup(sources, topic, None if topic == "plans" else str(member), text, at)

        try:
            from ledger.storage import MongoStore
            MongoStore(db).indexes()
            assert "workspace_id_1_channel_id_1_messages.ts_1" in db.ledger_knowledge.index_information()
            db.members.insert_one({"_id": member, "status": "activeMember", "expirationTime": int(at.timestamp()*1000)+60000})
            db.invoice_options.insert_many([
                {"_id": fee, "resource_class": "fee", "name": "Day pass", "disabled": False, "amount": 17},
                {"_id": promo, "resource_class": "member", "name": "Classic", "disabled": False,
                 "amount": 80, "quantity": 1, "plan_id": "internal", "promotion_end_date": at + timedelta(days=1)}])
            db.shops.insert_one({"_id": shop, "name": "Fabrication", "reservable": True,
                                 "duration_fees": [{"invoice_option_id": str(fee), "full_day": True}]})
            db.tools.insert_one({"_id": tool, "shop_id": shop, "name": "Router", "reservable": True})
            db.tool_checkouts.insert_one({"member_id": member, "tool_id": tool, "checked_out_at": at})
            db.rental_types.insert_one({"_id": kind, "display_name": "Locker", "active": True})
            db.rental_spots.insert_one({"number": "C21", "rental_type_id": str(kind), "active": True})
            db.volunteer_tasks.insert_one({"status": "available", "title": "Sweeping"})
            db.eventbrite_events.insert_one({"_id": event, "name": "Welding", "organization_id": "org1",
                "eventbrite_id": "1", "listed": True, "status": "live", "starts_at": at + timedelta(days=2)})
            assert "Classic" in answer("plans")["public"]
            assert "Fabrication" in answer("tools", "Router")["public"]
            assert "your checkout is current" in answer("eligibility", "Router")["private"].lower()
            assert "$17" in answer("fees")["public"]
            assert "Sweeping" in answer("volunteer")["public"]
            assert "Welding" in answer("classes")["public"]
            db.google_events.insert_one({"eventbrite_event_id": event, "calendar_id": "public", "removed": False,
                                         "venue_label": "Silent Reminder"})
            assert "Welding" not in answer("classes")["public"]
            assert "C21" in answer("rentals")["private"]
            db.rentals.insert_one({"number": "C21", "status": "pending_agreement"})
            assert "C21" not in answer("rentals")["private"]
        finally:
            db_client.drop_database(db.name)
