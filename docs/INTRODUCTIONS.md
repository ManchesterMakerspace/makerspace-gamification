# Once-ever introductions

Automatic introductions default off. They invite active members who have never
joined The Ledger to consider participation. They do not enroll anyone, award
XP, change membership or tool clearances, or create sponsorship credit.

## Shared eligibility and history

All automatic triggers require unmerged, unexpired `activeMember` status,
the explicit `member` role, a unique active human Slack mapping and enabled
personal observation preferences. Admins, board members, resource managers,
excluded Slack identities, previous participants and anyone with an explicit
opt-out or prior invitation are excluded. An ordinary member may be a checkout
approver. Each automatic offer requires a qualifying trigger.

Run `ledger init` before enabling. It reconciles participants, consent history,
previous introductions, sponsorships, admin invitations, invitation-bearing
kudos, pending requests, and narrowly matched withdrawal commands in retained
DM ingress. Mongo matches those commands without returning the DM text.
Historical withdrawals by never-joined people sometimes left no record and
cannot always be recovered. New explicit withdrawals persist even before
enrollment. Known member and Slack ID associations survive relinking, including
old source links. These associations can only exclude a candidate.

Queued sponsorship and invitation-bearing kudos requests temporarily hold the
target during processing. Dedicated human invitations block later automatic
offers. Ordinary kudos, App Home, game-channel invites, observation notices and
Join buttons in answers to questions do not count. Human invitations keep their
existing eligibility rules after a decline or timeout.

## Scheduled slots

Set `LEDGER_SCHEDULED_INVITATIONS_ENABLED=true` only after completing the
[rollout checklist](SCHEDULED_INVITATIONS_PLAN.md). The outbox worker has a
separate thread for preparation and delivery. It uses the America/New_York
calendar daily, including weekends and daylight-saving transitions.

| Local time | First priority | Second priority |
| --- | --- | --- |
| 10:24 AM | Longest continuous paid membership | Recent Slack conversation |
| 6:06 PM | Recent Slack conversation | Longest continuous paid membership |

Ties favor the newest verified volunteer credit, then ascending member ID.
Use source `continuous_paid_membership_months`, including estimates. Missing
or invalid values count as zero. Each candidate needs at least one signal.

- A positive approved volunteer credit created in the last 90 days counts
  unless reversed. Task credits require a completed, verified task claimed by
  the credited member.
- A human-authored post or reply in the last 30 days counts once regardless of
  volume. It must follow a confirmed notice in an approved channel the bot still
  belongs to. Observation must be allowed at posting and selection. DMs, group
  DMs, bots, reactions, deleted and inaccessible messages do not count.

The bot posts one disclosure per approved joined channel in the comma-separated
`LEDGER_INVITATION_NOTICE_CHANNEL_IDS` list (empty by default). The notice
explains this use and `/ledger preferences`. A saved version, channel and Slack
timestamp gate eligibility. An unconfirmed post cannot enable selection and
is never blindly repeated. Leaving a channel suspends that signal. Removing
approval stops its use. `LEDGER_OBSERVATION=false` disables the Slack signal
and disclosures while leaving volunteer-only selection possible. Disabling
observation personally excludes the member from automatic invitations.

Live events extend the existing 30-day message reference index to roots and
replies even when checkout suggestions are disabled. Selection checks addresses,
authorship and visibility without analyzing text, using inference, counting
message volume or disclosing activity, role or tenure in a DM or audit post.

Five minutes before each slot the worker prepares ordered pages in
`ledger_catalog` with a short TTL. It rechecks the leading candidates at
delivery and can advance across pages if eligibility or evidence changes.
The slot, member and Slack identity are claimed together. Each local date and
time can send at most one invitation. Maintenance, an empty pool or a missed
minute skips the opportunity. A definite rejection can retry the same person
within that minute and leaves them eligible for later slots. Rate-limit waits
cannot extend the deadline. A possibly delivered post consumes the slot and
lifetime limit while the worker recovers its receipt.

## First checkout and renewal

Run `ledger init` to install the owned relationship lookup index. Set
`LEDGER_AUTO_INTRODUCTIONS_ENABLED=true` consistently for web and workers, then
restart them. Set `LEDGER_FACILITIES_SHOP_ID` to the source shop ID, or leave it
blank to resolve exactly one shop whose trimmed, case-insensitive name is
Facilities. Invalid or ambiguous configuration blocks activation. The resolved
ID is saved so renaming the shop cannot change its meaning during an activation.

The first periodic reconciliation (also scheduled at accounting-worker startup)
baselines source members' status and checkout history without messaging anyone.
It reads bounded pages and retries interrupted pages safely. The durable
`ledger_catalog` record `automatic-introductions` changes from `baseline` to
`active` and records `activated_at` on completion. Source reads use `MLAB_URI`;
all new state and indexes use existing `LEDGER_URI` collections.

After activation, either of these future changes can qualify:

- First-ever checkout outside Facilities, with a verified timestamp at or after
  activation and a non-revoked checkout. Historical revoked checkouts still
  count as prior history. Missing dates or unresolved tool/shop history cannot
  prove a new first checkout.
- Observed source status transition from `expired` to `activeMember`.
  Renewal does not require a checkout.

Both paths require `activeMember`, a unique Slack mapping, an active human Slack
account, no merged identity or `SLACKIDS_INELIGIBLE` exclusion, and no previous
Ledger participant record. `pending` is not active. Delivery and consent recheck
eligibility. No participant profile is created before explicit consent.

MQTT schedules authoritative source reads; packet contents never authorize a
send. Periodic scans include nonparticipants and recover missed notifications.
A complete expiry/renewal cycle missed by both events and polling cannot be
reconstructed. Concurrent observations retry with fresh source reads rather than
overwrite newer snapshots. Reads exceeding 1,000 checkouts per member fail rather
than guess. Disabling and reenabling performs a fresh baseline without replaying
activity from the disabled interval.

## Member experience

The scheduled DM asks **Would you like to join The Ledger?** and briefly
explains the optional game. **Review and opt in** opens the consent form
directly without another DM. **No thanks** declines. Neither selection enrolls
the member. A typed affirmative can receive the button by DM.

The checkout and renewal DM asks “Hi! Do you enjoy role-playing games?” with Yes/No buttons.
Clear typed replies in that DM/thread also work. One unclear reply may receive
further explanation and buttons without extending the deadline. Unrelated
threads and questions retain ordinary routing; edited or old messages do not
advance this flow.

A Yes click opens the existing consent form with an explanation. Typed Yes sends
the explanation with an “Explore The Ledger and opt in” button, since Slack
requires an interaction trigger to open a modal. The explanation also offers No
thanks. Yes expresses interest; only the explicit checkbox and successful consent
submission enroll the member.

Each stage gets 14 days from confirmed question delivery and then from the first
available explanation, through the modal or DM. Closing the modal leaves it
pending; reopening never restarts the clock. No reminders are sent. No or timeout
closes the flow and deletes every bot-authored introduction message. Slack cannot
erase the member's replies or entire DM through bot message deletion. Stale
buttons/forms cannot restart the flow; `/ledger join` and peer invitations remain
available. Every join path stops pending introduction delivery in the consent
transaction. Successful joining removes old controls; an already declined or
expired introduction still finishes deletion.

## Invitation audit

For a scheduled, checkout, renewal, sponsor, admin or invitation-bearing
kudos DM, an independent `invitation_audit` outbox job
posts to the existing **#ledger-audit** channel (`SLACK_CHANNEL_ANOMALY`).
It runs independently of anomaly analytics. All channel readers can see the
inviter and invitee Slack IDs, Eastern time, send result and outcome.
Automated invitations name The Ledger. Plain IDs avoid pinging either party.
Message content, selection reasons, source IDs and paid duration stay private.
An uncertain attempt shows unconfirmed delivery. Slack confirmation updates
that post with the send time. Follow-up explanations do not count twice.

The `invitation` subdocument lives on the automatic introduction in
`ledger_relationships` or on the delivered human invitation job in
`ledger_outbox`. It stores the DM address, send time, outcome,
`audit_channel_id`, `audit_message_ts` and `audit_outcome`. A confirmed
join or explicit decline updates the original post. Opening or dismissing
consent and timing out do not count as a response. Dedicated human controls
bind the response to the recipient, Slack identity and original DM. No
historical deliveries are broadcast by reconciliation.

An `invitation_request` tracks delivery attempts separately from a successful
`invitation`. Each human request has a separate `invitation_status` job for the
inviter's DM. Each destination saves its own channel and timestamp. A failed
audit edit cannot block a private update or cause a second invitation.

Only Slack's `message_not_found` causes a replacement outcome post and a new
saved timestamp. A changed channel, missing access or transient error leaves
the audit job to retry independently of the invitation and enrollment. Inspect
failed jobs after restoring access. Do not resend the invitation to repair an
audit entry.

## Durability and operations

`ledger_relationships` stores permanent `automatic_introduction` records keyed by
member ID and `automatic_introduction_identity` reservations preventing another
introduction after a source merge replaces the member ID under the same Slack
identity. Neither has a TTL. They are separate from participation, preferences,
and sponsorship. Decline, timeout, account relinking, and cleanup never reset the
lifetime marker or change peer-invitation preferences and attribution.

`intro_scan`/`intro_observe` use the accounting inbox. `intro_send` uses the delivery
outbox with fixed Python text and no inference. `intro_maintain` uses the independent
channel worker for deadlines, recovery, and cleanup. Periodic work converges on
one 15-minute polling bucket per member; separate deadline jobs and interaction
checks enforce expiry. Cleanup continues while paused or disabled and deletes
known receipts before reading sources. Disabling suppresses outstanding flows.

Each post has a stable `client_msg_id` and a durable `posting` reservation before
Slack is called. Explicit rejections may retry the same delivery. Crashes and
uncertain network results become `unknown` and are **never blindly reposted**.
Matching bot events or paginated DM history recover the original timestamp, even
after closure, so cleanup can delete the message. Unresolved uncertainty may mean
a missed introduction. Never delete lifetime records or reset `posting`/`unknown`
to force a send.

`/ledger-admin metrics` includes `automatic_introductions.states`,
`uncertain_deliveries`, `cleanup_pending`, `scheduled_slots`,
`scheduled_responses` and `unconfirmed_disclosures`. Inspect failed `intro_*` jobs and
sanitized `last_error` values for authorization/source errors. Cleanup retains its
receipts and schedules another bounded poll on failure; already-deleted messages
count as success. Replies do not enter conversation context or inference. The
existing durable Slack inbox remains the ingress record.

## Verification and rollout

Run both prompt validators and the full pytest suite. Mongo concurrency tests use
`LEDGER_TEST_MONGO_URI` and disposable databases; memory tests do not establish
replica-set behavior. Before broad enablement, pilot Slack human/blacklist checks,
buttons and typed replies, modal close/reopen, opt-in, both timeouts, deletion,
uncertain receipt recovery, and cleanup while inference is offline or maintenance
is enabled. Existing manifest capabilities suffice: `chat:write`, `im:write`,
`im:history`, user lookup, interactivity, and `message.im` events.

Policy version 58 covers scheduled invitations, channel notices, confirmed
delivery, editable inviter DMs and audit receipts.
Google Doc operators must apply the complete updated policy and explicitly run
`/ledger-admin reload-prompts`. Nothing publishes that document automatically.
Previously reserved prompt deliveries keep their policy/text.
