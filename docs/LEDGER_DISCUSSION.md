# Slack discussion rollout

The Ledger reads makerspace facts directly from the Rails Mongo database and answers with fixed Python templates. Shared advice comes from summaries of screened public discussions. Each topic can be switched off. The game continues to use its own consent, rank, progress and sponsorship rules.

## Who gets an answer

| Requester | Available answers |
| --- | --- |
| Human user in this Slack workspace | Currently published recurring memberships, plus existing space-use and new-member counts |
| Linked human with current membership | Public workshop information, events, volunteer opportunities, fees, rentals and public community advice, regardless of game opt-in |
| Eligible linked nonparticipant | The existing introduction to The Ledger and XP |
| Ledger participant | Authorized quests, ranks, progress and game features. Public makerspace topics still require current membership. |

Current membership requires a unique Slack link in both directions, no merged record, status `activeMember` or `pending` and an integer `expirationTime` in milliseconds strictly after now. The worker rechecks the requester, Slack identity, original message, current authorization and channel at delivery. A private answer goes only to a verified one-to-one DM. An edit or deletion invalidates queued discussion replies. Ask again after editing.

DM The Ledger or address it by mention, “The Ledger” or “The System” in a joined channel. A reply in a bot thread also works. Registered channels retain their question triggers. Other ambient replies still require the [configured channel, notice, observation preference, cooldown and supporting evidence](SLACK_KNOWLEDGE.md). Collecting public posts enables no new reply triggers.

## Enable in stages

Keep the previous image, environment, prompt version and any operator override available. Recheck the deployed Rails schema and policies against revision `2c0cf5db920f32ef8c1698eecccd2e79b2814111`. Use [source permissions](MONGODB_ACCESS.md) and [Slack setup](SLACK.md) for the same workspace as `SLACK_TEAM_ID` and `SLACK_BOT_USER_ID`. Confirm `users:read`, channel read/history scopes, `im:read`, `im:write`, `chat:write` and event subscriptions. Run `ledger init` for the new owned thread lookup index. Keep the database user for `MLAB_URI` read-only. No new Rails endpoint, portal build or client release is required.

An empty `LEDGER_DISCUSSION_TOPICS` keeps the existing chat path. Once the enhanced path is in use, remove a topic from its comma-separated list to disable it. Use `off` to disable all topics while retaining the new access checks. Set the same values for the accounting and interactive workers. Recreate containers after changing environment values.

| Phase | Add to `LEDGER_DISCUSSION_TOPICS` | Validate in a test workspace before expanding |
| --- | --- | --- |
| 1 | `plans` | Ask about dues and a tool from an unlinked account. Only current recurring plans and the signup link should appear. Check a final promotion day in Eastern time, then withdraw the plan before delivery. |
| 2 | `tools,eligibility` | Ask where the laser cutter is and whether you have the checkouts to reserve it. Expect public location and training in the thread, current qualifications by DM. Try a hidden shop, ambiguous tool, pending member and expired checkout. Keep `tools` enabled with `eligibility`. |
| 3 | `classes,volunteer` | Match `EVENTBRITE_ORGANIZATION_IDS` and `GOOGLE_EVENTS_CALENDAR_ID` to Rails. Blank organizations allow all stored organizations. Leave the calendar ID blank only when Rails has no linked calendar. Verify upcoming, in-progress, sold-out and past listings, silent reminders, recurring tasks and undated events. A listing is no guarantee of admission or claim eligibility. |
| 4 | `fees,rentals` | Check actual shop and tool rate rules. Public rental prices stay in the thread. Open spot numbers go by DM. A pending agreement blocks a spot, as do holds on the spot, parent or child. This follows the stricter Rails rental-number rule even though the spot helper omits `pending_agreement`. |
| 5 | `advice` | Enable `LEDGER_KNOWLEDGE_ENABLED=true` and the private [knowledge services](SLACK_KNOWLEDGE.md). Test a public export, an excluded channel and an edited source. Verify dated thread links. Confirm that old prices and hidden resources stay out of replies. |
| 6 | Keep `advice` | Enable `LEDGER_KNOWLEDGE_LIVE_ENABLED=true` and start `ledger-knowledge` under the knowledge profile. Verify a public post and its export produce one source, public edits revoke the old answer, and private messages never enter shared knowledge. |

The complete topic list is `plans,tools,eligibility,classes,volunteer,fees,rentals,advice`. Personal qualification checks do not quote a booking, check a slot, make a reservation or create a checkout. Use `/reserve` in the shop’s configured channel or the [Member Portal](https://members.manchestermakerspace.org/reservations).

## Verification and rollback

Run `python -m ledger.prompt_matrix`, `python -m ledger.prompt_library` and `python -m pytest` with `LEDGER_TEST_MONGO_URI` pointing **only** to a disposable replica set. The Mongo tests create and drop test databases. Check the generated role and effective grants, including rejected source writes and denied reads of unrelated collections. Apply the [version 60 matrix](PROMPT_MATRIX.md) before enabling topics. Test in the target workspace with a second person joining a thread, a changed link, a failed DM and an unavailable source.

Compare median and 95th percentile `Discussion delivered` latency by audience with the prior deployment, at idle and during a large import. Logged times use the Slack message timestamp and include queueing. Count retries, duplicate client message IDs and missing answers separately. A controlled test stalls a lookup for up to 30 seconds and expects the verified portion within five seconds. This is a test target. Provider and transport delays can extend end-to-end latency. One failed topic gives a gap and portal link. Late work cannot post an automatic update. A failed Slack delivery retries independently using its original client message ID.

On stale facts, unauthorized access or a privacy issue, disable the affected topic immediately. Stop live capture independently. For a problematic source, exclude its channel or remove the thread. Preserve exclusions and tombstones across rollback. Restore a compatible image, settings and prompt policy using [deployment instructions](DEPLOYMENT.md). Keep search off on any older image that cannot enforce the current exclusions. Revoke additional grants only after all consumers stop using them.

## Wiki copy to hold until deployment

**Ask The Ledger in Slack**

Ask “What membership plans can I subscribe to?” in a DM or mention The Ledger in a channel it has joined. With a current linked membership you can also ask about tools, training, recent or past classes, volunteer work, shop fees and available rentals. You can ask without joining the game. Try “Where is the laser cutter, and what do I still need to reserve it?” Look in your DMs for personal details or open rental spot numbers. Availability can change. Use `/reserve` or the Member Portal for times, approval and final cost.

Community advice includes a date and a link to the public discussion. Check current staff guidance before acting on it. Public posts in joined channels and public Slack exports can inform answers in other channels or DMs. Turning off **Allow observation** in `/ledger preferences` stops personal observation and the use of Slack activity for your personalized suggestions. Shared public knowledge stays available. Contact staff about a discussion that should be removed.

If you receive only part of an answer, follow the portal link or ask again later. For missing personal results, check your Slack link, current membership and DMs. Ask staff for help if your account details look correct.
