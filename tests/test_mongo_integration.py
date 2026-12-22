"""Run only against an explicitly supplied disposable replica set."""
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from pymongo.errors import DuplicateKeyError

from conftest import oid
from ledger.domain import Ledger
from ledger.messages import Composer
from ledger.storage import connect


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable Mongo replica set")
def test_private_kudos_delivery_commits_sponsorship_and_updates_original_receipts(env, monkeypatch):
    from ledger.worker import Worker

    _, _, source, _, api, slack = env
    monkeypatch.setenv("SLACK_CHANNEL_ANOMALY", "CAUDIT")
    slack.conversations_info.return_value = {"channel": {
        "id": "CAUDIT", "is_member": True, "is_archived": False, "is_ext_shared": False}}
    slack.chat_postMessage.side_effect = [
        {"ok": True, "ts": ts} for ts in ("100.1", "101.2", "102.3")]
    name = "ledger_test_" + uuid4().hex
    store = connect(os.environ["LEDGER_TEST_MONGO_URI"], name)
    try:
        store.ready()
        store.indexes()
        ledger = Ledger(store, source)
        ledger.seed()
        worker = Worker(ledger, Composer(store, api), slack)
        giver, target = str(oid(1)), str(oid(2))
        ledger.join(giver)
        ledger.kudos(giver, target, "Thanks", key="invite", invite=True, expected_participation=False)
        assert worker.step("ledger_outbox", kinds=["invitation_status"])
        assert not store.get("ledger_relationships", "sponsor:" + target)
        assert worker.step("ledger_outbox", kinds=["kudos"])
        key = "kudos:invite:recipient"
        receipt = store.get("ledger_outbox", key)["invitation"]
        assert receipt["dm_ts"] == "101.2" and receipt["inviter_message_ts"] == "100.1"
        assert store.get("ledger_evidence", "kudos:invite")["invite"]
        assert store.get("ledger_relationships", "sponsor:" + target)["at"] == receipt["sent_at"]
        assert worker.step("ledger_outbox", kinds=["invitation_status"])
        assert worker.step("ledger_outbox", kinds=["invitation_audit"])
        ledger.join(target, invitation=key)
        for kind in ("invitation_status", "invitation_audit"):
            assert worker.step("ledger_outbox", kinds=[kind])
        saved = store.get("ledger_outbox", key)["invitation"]
        assert saved["inviter_outcome"] == saved["audit_outcome"] == "accepted"
        assert [(c.kwargs["channel"], c.kwargs["ts"]) for c in slack.chat_update.call_args_list] == [
            ("DU1", "100.1"), ("DU1", "100.1"), ("CAUDIT", "102.3")]
    finally:
        store.db.client.drop_database(name)
        store.db.client.close()


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable Mongo replica set")
def test_scheduled_invitation_source_reads_and_audit_receipt(env, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from ledger import introductions, invitation_candidates, invitation_history, scheduled_invitations, storage
    from ledger.sources import Sources
    from ledger.worker import Worker

    _, _, fixtures, composer, _, slack = env
    monkeypatch.setenv("LEDGER_SCHEDULED_INVITATIONS_ENABLED", "true")
    monkeypatch.setenv("LEDGER_INVITATION_NOTICE_CHANNEL_IDS", "")
    monkeypatch.setenv("SLACK_CHANNEL_ANOMALY", "CAUDIT")
    clock = [datetime(2026, 12, 12, 15, 19, tzinfo=timezone.utc)]
    monkeypatch.setattr(introductions, "now", lambda: clock[0])
    monkeypatch.setattr(storage, "now", lambda: clock[0])
    monkeypatch.setattr("ledger.invitation_audit.now", lambda: clock[0])
    monkeypatch.setattr("ledger.worker.now", lambda: clock[0])
    name = "ledger_test_" + uuid4().hex
    store = connect(os.environ["LEDGER_TEST_MONGO_URI"], name)
    source = store.db.client[name + "_source"]
    try:
        store.ready()
        store.indexes()
        for n, months in enumerate((1, 30, 72), start=1):
            source.members.insert_one({**fixtures.data["members"][n-1],
                "expirationTime": int((clock[0] + timedelta(days=1)).timestamp() * 1000),
                "continuous_paid_membership_months": months, "continuous_paid_membership_estimated": True})
            source.slack_users.insert_one(fixtures.data["slack_users"][n-1])
            source.volunteer_credits.insert_one({"member_id": oid(n), "credit_value": 1,
                "created_at": clock[0], "status": "approved"})
        ledger = Ledger(store, Sources(source))
        ledger.seed()
        store.put("ledger_inbox", {"_id": "withdrawn", "kind": "slack_event", "payload": {
            "type": "message", "user": "U3", "channel": "DU3", "text": " Opt Out! "}})
        invitation_history.reconcile(ledger)
        worker = Worker(ledger, composer, slack, bot_id="UBOT")
        assert invitation_candidates.dry_run(worker, clock[0])["eligible"] == 2
        scheduled_invitations.schedule(ledger, clock[0])
        assert worker.step("ledger_outbox", kinds=["invitation_prepare"])
        clock[0] += timedelta(minutes=5)
        slack.chat_postMessage.side_effect = lambda **kwargs: {"ok": True, "ts": str(clock[0].timestamp())}
        assert worker.step("ledger_outbox", kinds=["invitation_slot"])
        assert slack.chat_postMessage.call_args.kwargs["channel"] == "DU2"
        slack.conversations_info.return_value = {"channel": {
            "id": "CAUDIT", "is_member": True, "is_archived": False, "is_ext_shared": False}}
        clock[0] += timedelta(seconds=5)
        assert worker.step("ledger_outbox", kinds=["invitation_audit"])
        member = str(oid(2))
        introductions.respond(ledger, member, "U2", introductions.key(member), "no")
        assert worker.step("ledger_outbox", kinds=["invitation_audit"])
        saved = introductions.record(store, member)["invitation"]
        assert saved["audit_outcome"] == "declined"
        assert saved["audit_message_ts"] == slack.chat_update.call_args.kwargs["ts"]
        assert saved["audit_message_ts"] != saved["dm_ts"]
        assert slack.chat_postMessage.call_count == 2
    finally:
        store.db.client.drop_database(source.name)
        store.db.client.drop_database(name)
        store.db.client.close()


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get("LEDGER_TEST_MONGO_URI"), reason="Requires a disposable Mongo replica set")
@pytest.mark.parametrize("competitor", ["checkout", "renewal", "sponsor", "kudos", "admin"])
def test_scheduled_invitation_competing_writers(env, monkeypatch, competitor):
    from datetime import datetime, timedelta, timezone
    from threading import Barrier
    from ledger import admin_access, introductions, invitation_history, scheduled_invitations, storage
    from ledger.worker import Worker

    _, _, src, composer, _, slack = env
    monkeypatch.setenv("LEDGER_SCHEDULED_INVITATIONS_ENABLED", "true")
    monkeypatch.setenv("LEDGER_AUTO_INTRODUCTIONS_ENABLED", "true")
    clock = [datetime(2026, 12, 12, 15, 19, tzinfo=timezone.utc)]
    monkeypatch.setattr(introductions, "now", lambda: clock[0])
    monkeypatch.setattr(storage, "now", lambda: clock[0])
    database = "ledger_test_" + uuid4().hex
    store = connect(os.environ["LEDGER_TEST_MONGO_URI"], database)
    member = str(oid(1))
    try:
        store.ready()
        store.indexes()
        ledger = Ledger(store, src)
        ledger.seed()
        for person in src.data["members"]:
            person["expirationTime"] = int((clock[0] + timedelta(days=60)).timestamp() * 1000)
        src.data["volunteer_credits"].append({"_id": oid(810), "member_id": oid(1),
            "status": "approved", "created_at": clock[0], "credit_value": 1})
        store.put("ledger_catalog", {"_id": introductions.CONTROL, "phase": "active", "generation": "race",
            "activated_at": clock[0], "facilities_id": str(oid(299))})
        invitation_history.reconcile(ledger)
        worker = Worker(ledger, composer, slack, bot_id="UBOT")
        slack.chat_postMessage.side_effect = lambda **kwargs: {"ts": str(clock[0].timestamp())}
        actor = str(oid(10))
        if competitor == "renewal":
            src.data["members"][0]["status"] = "expired"
            introductions.observe(ledger, member)
            src.data["members"][0]["status"] = "activeMember"
        elif competitor == "checkout":
            src.data["tool_checkouts"].append({"_id": oid(501), "member_id": oid(1),
                "tool_id": oid(311), "checked_out_at": clock[0]})
        else:
            ledger.join(actor)
        scheduled_invitations.schedule(ledger, clock[0])
        assert worker.step("ledger_outbox", kinds=["invitation_prepare"])
        clock[0] += timedelta(minutes=5)
        barrier = Barrier(3)
        def compete(path):
            barrier.wait(timeout=10)
            if path == "slot":
                return worker.step("ledger_outbox", kinds=["invitation_slot"])
            if path in ("renewal", "checkout"):
                return introductions.observe(ledger, member)
            if path == "sponsor":
                return ledger.sponsor(actor, member)
            if path == "admin":
                return admin_access.invite(ledger, actor, member, "", "", "test")
            return ledger.kudos(actor, member, "Thanks", key="race", invite=True, expected_participation=False)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(compete, ("slot", "slot", competitor)))
        worker.step("ledger_outbox", kinds=["intro_send"])
        assert slack.chat_postMessage.call_count <= 1
        if competitor in ("renewal", "checkout"):
            assert slack.chat_postMessage.call_count == 1
        else:
            assert store.get("ledger_relationships", "outreach:member:" + member)["blocked"] in (
                "introduced", "peer_invitation")
        assert invitation_history.exclusion(store, member, "U1")
        assert not ledger.participant(member)
        assert not store.exists("ledger_outbox", {"kind": "invitation_slot", "last_error": {"$ne": None}})
    finally:
        store.db.client.drop_database(database)
        store.db.client.close()


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get('LEDGER_TEST_MONGO_URI'), reason='Set LEDGER_TEST_MONGO_URI to a disposable Mongo replica set')
def test_concurrent_introduction_reservation_delivery_and_consent(env, monkeypatch):
    from datetime import timedelta
    from ledger import introductions as intro
    from ledger.storage import now
    from ledger.worker import Worker
    _, _, source, composer, _, slack = env
    monkeypatch.setenv('LEDGER_AUTO_INTRODUCTIONS_ENABLED', 'true')
    database = 'ledger_test_' + uuid4().hex
    store = connect(os.environ['LEDGER_TEST_MONGO_URI'], database)
    try:
        store.ready()
        store.indexes()
        ledger = Ledger(store, source)
        ledger.seed()
        member_id = str(oid(1))
        store.put('ledger_catalog', {'_id': intro.CONTROL, 'phase': 'active', 'generation': 'integration',
            'facilities_id': str(oid(299)), 'activated_at': now() - timedelta(minutes=1)})
        source.data['tool_checkouts'].append({'_id': oid(501), 'member_id': oid(1),
            'tool_id': oid(311), 'checked_out_at': now()})
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: intro.observe(ledger, member_id), range(8)))
        assert store.count('ledger_outbox', {'kind': 'intro_send'}) == 1
        assert store.count('ledger_relationships', {'kind': 'automatic_introduction_identity'}) == 1
        slack.chat_postMessage.side_effect = lambda **kwargs: {'ok': True, 'ts': str(now().timestamp())}
        def deliver(_):
            return Worker(ledger, composer, slack, bot_id='UBOT').step('ledger_outbox', kinds=['intro_send'])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(deliver, range(8)))
        assert slack.chat_postMessage.call_count == 1
        intro.respond(ledger, member_id, 'U1', intro.key(member_id), 'yes')
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: ledger.join(member_id, introduction=intro.key(member_id)), range(8)))
        assert store.count('ledger_evidence', {'kind': 'consent', 'member_id': member_id}) == 1
        assert intro.record(store, member_id)['status'] == 'joined'
        assert ledger.participant(member_id)['opted_in']
    finally:
        store.db.client.drop_database(database)
        store.db.client.close()


@pytest.mark.mongo_integration
@pytest.mark.skipif(not os.environ.get('LEDGER_TEST_MONGO_URI'), reason='Set LEDGER_TEST_MONGO_URI to a disposable Mongo replica set')
def test_real_transactions_and_concurrent_exactly_once_kudos(env, monkeypatch):
    _, _, source, _, _, slack = env
    database = 'ledger_test_' + uuid4().hex
    store = connect(os.environ['LEDGER_TEST_MONGO_URI'], database)
    try:
        store.ready()
        store.indexes()
        l = Ledger(store, source)
        l.seed()
        a, b = str(oid(1)), str(oid(2))
        l.join(a)
        l.join(b)
        def submit(_):
            try:
                return l.kudos(a, b, 'Thank you', key='one', public=True, expected_participation=True)
            except DuplicateKeyError:
                return l.kudos(a, b, 'Thank you', key='one', public=True, expected_participation=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(submit, range(12)))
        assert l.participant(b)['xp'] == '17'
        assert len(store.select('ledger_evidence', {'kind': 'kudos'})) == 1
        assert len(store.select('ledger_outbox', {'kind': 'kudos'})) == 2
        def fail(s):
            s.put('ledger_evidence', {'_id': 'must-rollback'})
            raise RuntimeError('rollback')
        with pytest.raises(RuntimeError):
            store.atomic(fail)
        assert not store.get('ledger_evidence', 'must-rollback')
        # Independent workers serialize prompt history through the same Mongo document.
        composer = Composer(store, None, chooser=lambda candidates: candidates[0])
        def reserve(_):
            try:
                return store.atomic(lambda s: composer.reserve(s, 'rank_up', 'shared', 'shared'))
            except DuplicateKeyError:
                return store.atomic(lambda s: composer.reserve(s, 'rank_up', 'shared', 'shared'))
        with ThreadPoolExecutor(max_workers=3) as pool:
            selections = list(pool.map(reserve, range(3)))
        assert len({s['template']['variations'][0]['id'] for s in selections}) == 3
        assert len(store.get('ledger_context', 'prompt_history:shared')['recent']) == 2
        # Real transaction races for first daily budget creation and revocation.
        from ledger.authority import Authority
        from ledger.domain import Denied
        from ledger.engagement import Engagement
        from ledger.storage import now
        from datetime import timedelta
        grant = Authority(l).grant(str(oid(10)), b, ['learning_review'], {'kind': 'global'}, 'Integration review')
        evidence = l.submit(a, 'learning-challenge', 'Observed integration evidence')
        def approve():
            try:
                return l.review(b, evidence['_id'])['status']
            except Denied:
                return 'denied'
        with ThreadPoolExecutor(2) as pool:
            approval = pool.submit(approve)
            revocation = pool.submit(Authority(l).revoke, str(oid(10)), grant['_id'], 'Concurrent explicit revocation')
            outcome = approval.result()
            revocation.result()
        assert outcome in ('approved', 'denied')
        assert store.get('ledger_relationships', grant['_id'])['status'] == 'revoked'
        with pytest.raises(Denied):
            l.review(b, evidence['_id'])
        monkeypatch.setenv('LEDGER_OBSERVATION', 'true')
        monkeypatch.setenv('LEDGER_OBSERVATION_AUDIT_ONLY', 'false')
        participant = l.participant(a)
        participant['observation_notice_delivered_at'] = now() - timedelta(minutes=1)
        store.put('ledger_participants', participant)
        store.put('ledger_channels', {'_id': 'chat', 'kind': 'channel', 'channel_id': 'CCHAT'})
        proposals = []
        for i in range(6):
            reference = f'message:CCHAT:integration-{i}'
            store.put('ledger_context', {'_id': reference, 'kind': 'message', 'member_id': a, 'text': 'Constructive feedback'})
            observed = Engagement(l).capture(a, reference, 'message', 'Constructive feedback', 'CCHAT', now())
            proposals.append({'member_id': a, 'evidence': [observed['_id']], 'category': 'recognition', 'xp': 4, 'reason': 'Verified feedback'})
        before = l.participant(a)['xp']
        def recognize(i):
            try:
                return Engagement(l).commit(proposals[i], 'integration-' + str(i))['status']
            except Denied:
                return 'denied'
        with ThreadPoolExecutor(6) as pool:
            outcomes = list(pool.map(recognize, range(6)))
        assert outcomes == ['audit_only'] * 6
        from ledger.rules import amount
        assert amount(l.participant(a)['xp']) == amount(before)
        l.reconcile(a)
        assert amount(l.participant(a)['xp']) == amount(before)
        # Game consent and observation preferences are independent. A notice
        # retry remains valid regardless of which game-leave transaction wins.
        c = str(oid(4))
        l.join(c)
        notice_key = f'observation-notice:{c}:1'
        notice = store.get('ledger_outbox', notice_key)
        notice['status'] = 'cancelled'
        store.put('ledger_outbox', notice)
        with ThreadPoolExecutor(2) as pool:
            retry = pool.submit(Engagement(l).notice, c)
            leave = pool.submit(l.leave, c)
            retry.result()
            leave.result()
        assert not l.active(c)
        assert l.preference_profile(c)['preferences']['observation'] is True
        assert store.get('ledger_outbox', notice_key)['status'] == 'pending'
        # An explicit observation opt-out must block a concurrent retry and
        # delivery, including a notice reopened before the preference commits.
        notice = store.get('ledger_outbox', notice_key)
        notice['status'] = 'cancelled'
        store.put('ledger_outbox', notice)
        with ThreadPoolExecutor(2) as pool:
            retry = pool.submit(Engagement(l).notice, c)
            optout = pool.submit(l.preferences, c, False, True)
            retry.result()
            optout.result()
        assert l.preference_profile(c)['preferences']['observation'] is False
        from ledger.worker import Worker
        from test_worker import claim
        worker = Worker(l, Composer(store, None), slack)
        job = store.get('ledger_outbox', notice_key)
        if job['status'] == 'pending':
            job = claim(store, notice_key)
            with pytest.raises(Denied):
                worker.outbox(job)
            worker.finish('ledger_outbox', job, 'cancelled', error='Denied')
        Engagement(l).notice(c)
        assert store.get('ledger_outbox', notice_key)['status'] == 'cancelled'
        slack.chat_postMessage.assert_not_called()
        # Dynamic contribution keys must select only legacy mismatched notices
        # on the real server, including when other rows have missing/bad shapes.
        monkeypatch.delenv('LEDGER_QUEST_REVIEW_CHANNEL_ID', raising=False)
        for key, fields in (
            ('legacy-channel', {'contributions': {a: {'review_channel_id': 'COLD'}}}),
            ('legacy-current', {'contributions': {a: {'review_channel_id': 'CNEW'}}}),
            ('indexed-parent', {'review_notice_channel': 'CNEW', 'contributions': {a: {'review_channel_id': 'COLD'}}}),
            ('no-contributions', {}), ('null-contributions', {'contributions': None}),
            ('list-contributions', {'contributions': []})):
            # Historical addresses belong to existing activities; new-record
            # preparation intentionally strips inherited Slack addresses.
            store.put('ledger_quests', {'_id': key, 'status': 'completed'})
            store.put('ledger_quests', {'_id': key, 'status': 'completed', **fields})
        assert {row['_id'] for row in store.legacy_review_channels('ledger_quests', 'CNEW')} == {'legacy-channel'}
    finally:
        assert database.startswith('ledger_test_') and len(database) == len('ledger_test_') + 32
        store.db.client.drop_database(database)
        store.db.client.close()
