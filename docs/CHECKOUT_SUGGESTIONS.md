# Checkout suggestions

The Ledger writes checkout suggestions after a new or renewed tool checkout, at a member's request, or when an operator runs a backfill. A paragraph can suggest a new tool checkout, volunteering as a checkout approver, taking a class, claiming a volunteer task or joining a scheduled volunteer event. Members apply for checkouts, volunteer or register for classes through the usual makerspace channels.

## Who gets a paragraph

The suggestions worker schedules discovery once per local calendar day at midnight in America/New_York by default. On its first run it looks back 24 hours. Later runs start at the last completed scan, including after downtime. It pages through unmerged members with `status=activeMember` and an `expirationTime` later than the scan instant. A recurring subscription, Slack link and game opt-in are all optional.

The nightly trigger for a member's first paragraph is a current checkout's `checked_out_at`. Reinstatements, revocations, superseded or expired checkouts and changes to an existing expiration date do not trigger a paragraph. A checkout remains valid through its expiration date in Manchester. Multiple grants in a scan produce one paragraph. Subsequent nights revisit existing owners and keep a valid paragraph when its inputs still select the same options. Each successful check sets `checked_at`. Regeneration also sets `generated_at` and increments `revision`.

## Scan recovery and pacing

The worker checks the daily schedule on startup and about once a minute while active. In `ledger_catalog`, the `suggestion-scan` document keeps the day, last completed cutoff (`through`), active job and current page bounds and cursor. If a job disappears or reaches a terminal status while the scan is still running, the scheduler restores that page. Older records can reuse the saved job payload or replay from the last completed cutoff with daily member deduplication. A pending job or live lease stays intact. The queue can reclaim an expired lease. Only the final page advances the cutoff.

Set `LEDGER_SUGGESTIONS_IDLE_POLL_SECONDS` in `.env` to a whole number from 1 to 86400. The default and fallback are 30 seconds. A longer idle interval can also delay discovery of a new request or scan. After a MongoDB connection loss, the worker retries after 1, 2, 4, 8 and then 15 minutes until polling succeeds. Other queues keep their own timing.

The shared `suggestion-generation` record in `ledger_catalog` reserves one background generation every five minutes, including backfills. This allows up to 288 background generations per day. Discovery pages and unchanged checks can run consecutively. Changed jobs waiting for a slot use `suggestion_render` and recheck eligibility when claimed. New member requests and deliveries have priority and bypass this limit. Deploy the delivery worker with the suggestions worker so both recognize the deferred job kind.

### One pending refresh per member

On startup and at schedule checks, the enabled, unpaused worker groups existing pending background jobs and expired leases in transactions of up to 40 jobs. It resumes after interruption. Nightly scans, history rechecks, privacy changes and backfills join the same pending job through `ledger_catalog` key `suggestion-pending:<member>`. The worker keeps the original trigger IDs, outstanding checkout IDs, attempt count and latest applicable retry deadline. Active leases, member requests and DM deliveries stay separate. A trigger arriving during inference gets a follow-up check.

In `ledger_outbox`, the runnable job lists `covered_jobs`. Other original requests have status `merged` until the worker records the shared result. Each original run ID remains queryable. The member pointer expires through the existing catalog TTL index after completion. Leave these records in place for replay and recovery.

Generated paragraphs carry [LLM performance measurements](DEPLOYMENT.md#llm-performance-logs) in `generation.llm_calls`. A fallback may have `generation.llm_attempts` instead. Rechecking an unchanged paragraph leaves these fields intact.

## How choices are made

### Members with little recorded experience

The beginner pool applies when a member holds current checkouts for **zero, one or two distinct tools** and has **no valid past class registrations**. Renewals count once. Expiration can move someone back into this group. A past registration counts even for a no-show. Future bookings, Open Houses, cancellations, refunds, invalidated records and conflicting links do not count. The worker uses the calendar's class and introductory wording in the event title or summary. If it cannot resolve class history, it uses the general pool and skips class recommendations.

When current checkouts satisfy **all** prerequisites of a tool and a claimable volunteer task, the paragraph offers one of each in varying order. In this first pass each candidate must require at least one checkout. If just one category matches, the worker offers that one. When neither matches, including for someone with zero checkouts, it looks for a tool and task with no prerequisites. If that pair is incomplete, eligible classes and scheduled events can supplement the available option.

Tasks are available parent tasks in active shops or without an assigned shop. The worker checks recurring cooldowns, Manchester weekdays, existing reusable claims and active repair tickets. It excludes the ticket reporter from a repair bounty. The portal checks availability again at claim time.

### Volunteer task dependencies

When a paragraph recommends a specific task, its current `ledger_checkout_suggestions` document stores the parent task's string ID in `volunteer_task_id`. The next nightly scan copies missing IDs from `recommendations[]` entries with `kind: "task"` and checks them in the same pass. Copying the ID preserves the saved expiration and costs no generation slot. Scheduled volunteer events use `kind: "volunteer"` and have no task dependency. A replacement without a task removes the field.

New task recommendations use the normal **seven days** unless an earlier deadline applies. A weekday restriction shortens the deadline to the first local midnight when the task closes. A Sunday-and-Monday task can stay up through Monday. Each required tool must retain a valid checkout. When the last overlapping grant for a required tool runs out, the paragraph expires at midnight after its final valid date in Manchester. Existing class and event deadlines still apply.

During the nightly scan the worker checks whether each member can still claim the task. If the task is unavailable, the worker immediately expires the **entire paragraph**, including any tool recommendation, and queues a replacement in the same transaction. New kiosk reads skip the expired paragraph while the replacement waits for a generation slot. A screen that already loaded the text and a previously delivered Slack message may still show it. The worker rechecks the selected task against live data before saving new wording.

The worker batches distinct task IDs on each 40-member page. For example, if 25 members were offered a single-use task that someone has claimed, one lookup can invalidate all 25 suggestions. The active `ledger_catalog` record for `suggestion-scan` keeps up to 512 confirmed unavailable task IDs and check times in `unavailable_tasks` across pages and workers. Entries last up to five minutes within the same Eastern date. The worker discards them on retry, recovery or completion. A task that reopens during that interval may still trigger a refresh. A member's missing prerequisite, prior reusable claim or reporter status affects only that member. A failed database read leaves the page pending for retry without recording a task as unavailable.

### General recommendations and shared eligibility checks

* Tools must be enabled, require checkout, be in service in an enabled shop, and have satisfied prerequisites. Already held tools, blocking revocations and open requests (including tools in a requested group) are excluded. Recent checkouts, other held skills, completed verified tasks with unreversed approved credit, shop and vocabulary matches guide the ranking.
* A tool-specific checkout approver can receive an invitation to volunteer for one more tool in the same shop. The member must hold a current checkout for that tool. The worker counts open individual checkout requests across members and selects the eligible tool with the largest queue. Ties go to tool name, then ID. It skips tools already covered by tool, shop, RM, board or admin authority, and tools the member has already applied to approve.
* Classes come from the portal's public Eventbrite calendar. To recommend a class, the worker requires a live listing with at least two unsold tickets. It can reuse calendar results for up to 15 minutes. Each time it generates a paragraph, it checks that the class starts at least 48 hours later. Open Houses are excluded. It reads linked attendee records and joins the event ID **within the same organization**. It excludes exact titles the member previously attended or has already booked. Refunded, invalidated, conflicting and cancelled records do not establish attendance. Unavailable or incomplete attendee history suppresses the class suggestion.
* Members with no current checkouts, or only Facilities checkouts, get the earliest eligible class whose title contains the level **101** or the text **intro**, ignoring case. The search includes published sessions beyond 31 days. With exactly two tickets left, the paragraph says the class is selling out fast. If no eligible introductory class is available, the paragraph invites the member to the earliest eligible scheduled volunteer event on a future local date and gives its name and date. The worker identifies Facilities by `LEDGER_FACILITIES_SHOP_ID` when set, otherwise by its unique shop name.
* For members with a current checkout outside Facilities, the worker looks at future local days within the next 31 days. It prefers a class in the same series, offering **Woodturning 102** ahead of **Woodturning 201** to someone who took **Woodturning 101**. It can also suggest a volunteer event based on the member's activity. All suggested volunteer events must be open, in an available shop when one is assigned, and have prerequisites the member will hold through the event date. Members already signed up are excluded.
* When observation is enabled, a unique, active human Slack identity can contribute up to five sanitized excerpts from the author's own recent channel posts or replies. This covers the preceding 30 days in public and private channels the bot has joined, including before the first scan. DMs and group DMs are excluded. On the first sweep, Slack history pages can include older messages. The indexer uses their thread metadata to find recent replies and discards the older bodies. Later sweeps and incoming channel replies keep the index current. A completed sweep revisits suggestions that may have been generated before the index caught up.
* `/ledger preferences` controls observation independently of participation and DM delivery. A current opt-out suppresses all Slack input. Turning it back on does not re-admit posts from opted-out intervals. Checkout suggestions have no introduction or observation-notice prerequisite. The other observation features retain their own consent rules.

### Wording and prompt history

The [general](../ledger/prompts/checkout_suggestion.json) and [beginner](../ledger/prompts/checkout_suggestion_beginner.json) prompt files each contain 32 system/user pairs. Their lead-ins vary the length, rhythm and reasons to explore, from finding an idea to helping other makers. The beginner pool assumes no prior experience. Both pools keep invitations practical and leave achievement humor to checkout recognition. Python supplies verified public actions and broad topics such as woodworking, electronics or sewing derived from permitted activity. The model receives no raw posts, names of members, membership dates, tenure or private activity history. It writes short invitations with numbered placeholders. Python checks wording, order and coverage, inserts the exact actions, names and dates, and optionally adds the member's screened first name. Invalid output, timeout or a missing prompt uses verified fallback wording.

On regeneration the worker randomly selects a different pair, even after the 30-day history expires or a template is renamed. It avoids the two most recent IDs when possible. A retry reuses its reserved pair and order for the same pool and suggestion revision. An unchanged check preserves the published paragraph and hashes. The first check after upgrade can adopt the new input fingerprint without spending a slot when the existing paragraph is current and its saved recommendations, checkout IDs, name and Slack usage still match. Legacy paragraphs gain prompt hashes on their next generation.

* `generation.pool` and `generation.variation` identify the selected library and pair.
* `generation.template_sha256` hashes the unrendered system and user strings as a two-element JSON array. This is the exclusion key. A legacy suggestion without it uses the previous variation ID when available.
* `generation.prompt_sha256` hashes the exact rendered message array including policy, instructions, actions and topics. Both hashes use compact UTF-8 JSON with sorted object keys. They describe the attempted prompt even when validation falls back. If no pair can be selected, the hashes are null.

## Storage and delivery

The top-level collection `LEDGER_URI.ledger_checkout_suggestions` uses the string Rails member ID as its unique `_id`. Each owner keeps at most one plain-text `paragraph` (2–4 sentences, up to 500 characters), a BSON UTC `expiration`, generation time and revision, selected checkout and opportunity IDs, content hash, prompt provenance and optional `dm` receipt. A regular expiration index leaves the DM receipt available for the next revision.

A paragraph normally expires seven days after generation. If an introductory or regular class starts **before** that deadline, the paragraph expires **eight hours before the class starts**. A class starting at or after the deadline leaves it unchanged. The worker stores the exact class start in `recommendations[].starts_at` and counts eight elapsed hours across daylight-saving changes. An earlier volunteer deadline still wins. A nightly check can shorten an existing paragraph's expiration without generating new wording or extending its lifetime.

Nothing sends a recommendation DM automatically on a grant. A linked eligible member can use **`/ledger suggestions`** even before their first checkout. The first delivery saves the DM channel and Slack's string `ts`. Subsequent changes edit that message. Repeated requests for an unchanged paragraph do not post another copy. **`/ledger suggestions stop`** disables edits and leaves the existing message and local-fob display alone. Delivery rechecks identity and membership. Retries search for an ambiguous first post using its stable Slack client message ID before attempting another post. A missing message can be replaced after Slack confirms deletion.

WelcomePi reads only the current paragraph and expiration by member ID. The local agenda appears first, then updates in place if there is room for the full paragraph. The local details screen also shows the paragraph, with the character sheet for participants or above kudos and checkouts for other members. The entrance screen is visible to bystanders. A door scan and the public LAN board never display the recommendation.

## Deploy and check

1. Apply the [collection grants](MONGODB_ACCESS.md) and run the normal `ledger init` against the intended databases. Give the kiosk's existing Ledger read role `find` on `ledger_checkout_suggestions`. No new Rails route or kiosk secret is required.
2. Rebuild and recreate the Ledger services together, including every suggestions worker, avatar worker and backfill CLI. Retire old consumers before starting the updated workers. Existing jobs consolidate automatically. No manual deletion or new backfill is needed. Use `LEDGER_SUGGESTIONS_ENABLED=false` to suspend processing. Set `LEDGER_SUGGESTIONS_TIME=HH:MM` to change the daily Eastern run time. If the portal restricts Eventbrite organizations, mirror its comma-separated `EVENTBRITE_ORGANIZATION_IDS`. The existing `LEDGER_OBSERVATION=false` suppresses Slack input. The Ledger pause switch also suspends this worker.
3. If the workspace overrides the packaged Prompt Matrix, update its source to the [current packaged policy](PROMPT_MATRIX.md) and run `/ledger-admin reload-prompts`. Confirm the bot can read history of the intended joined channels. The [Slack method documentation](https://docs.slack.dev/reference/methods/conversations.replies/) lists thread-history access and rate limits. No DM or workspace-wide search is used to gather interests.
4. Run `ledger suggestions-dry-run --member MEMBER_ID` to inspect eligibility, whether the paragraph would change, selected opportunity IDs/titles, expiration and aggregate filter counts. It reads the configured sources without generating, writing or messaging. Do not put member-specific diagnostic output in public logs. Deploy WelcomePi after the read grant. Existing personal screens remain available if there is no readable current suggestion.

## Monitor scan progress and the regeneration backlog

The [read-only progress report](../scripts/suggestion-progress.mongosh.js) needs `find` access to `ledger_catalog`, `ledger_outbox` and `ledger_checkout_suggestions` in the Ledger database. Run it from the repository root with `mongosh`. This command assumes your shell has `LEDGER_URI` set and the URI selects the Ledger database. The script does not load `.env`.

```sh
mongosh "$LEDGER_URI" --quiet --file scripts/suggestion-progress.mongosh.js
```

In an existing `mongosh` session, check `db.getName()` first. If the deployment sets `LEDGER_DATABASE`, use `use <database>` to select that database before loading the script. The path is relative to the directory where you started `mongosh`.

```javascript
load("scripts/suggestion-progress.mongosh.js")
```

Repeat the command after a minute to compare snapshots. Timestamps are UTC. The scan date follows the Eastern schedule.

- Look for an increase in **Completed pages** or a change in **Current cursor**. Each page covers up to 40 members. Only the final page advances **Completed through** and clears **Running**. Background work may still be queued.
- **Background requests** counts original triggers, including merged requests. **Unique members queued** counts members with pending background work, including expired leases. **Queued regeneration** counts each member once if any request is a deferred render or forced backfill. **From current scan** counts that subset with a trigger from the displayed scan day. **Awaiting evaluation** counts the remaining members whose checks may leave their suggestions unchanged. Priority requests, live leases and already applied backfills consume no pending slots in this report.
- **Time to last slot** starts at the next permitted generation, respects the latest retry delay for each member and allows five minutes per additional member. For 315 regeneration requests across 122 ready members, the last start is 10 hours and 5 minutes after the first. The estimate uses the same grouping before, during and after consolidation. It excludes inference time, new work and future retries. A paused Ledger or missing throttle record prevents an estimate. Older workers can show zero deferred renders even when work remains.
- **Generated last 24h** counts documents whose latest generation falls in that window. **Last checked** can advance without **Last generated** when suggestions remain current.

You can also inspect the underlying records directly in the same database.

```javascript
db.ledger_catalog.findOne({ _id: "suggestion-scan" }, { day: 1, through: 1, running: 1, job: 1 })
db.ledger_catalog.findOne({ _id: "suggestion-generation" }, { next_at: 1 })
db.ledger_checkout_suggestions.countDocuments({ expiration: { $lte: new Date() } })
```

A recovered page produces a `Suggestion scan page restored` or `Suggestion scan page requeued` warning. Repeated MongoDB timeouts still need connectivity checks. An expired document can belong to a member who no longer qualifies. Check `checked_at` and `generated_at` separately before starting a backfill.

## Regenerate paragraphs for all active members

Run `ledger suggestions-backfill` to create or regenerate a paragraph for every unmerged, active member with an unexpired membership, including members with no previous suggestion, checkout, Slack link or game participation. The worker checks eligibility again before saving. Overlapping pending runs force one fresh paragraph per member even when the previous paragraph was current. All covered runs receive the same `applied_revision`. A run requested after completion forces another revision. The resulting wording may be the same. The nightly scan then rechecks these members under its usual refresh rules.

The backfill reads checkout records regardless of age and uses every currently valid checkout to rank opportunities. It also uses verified completed volunteer work with unreversed approved credit and linked class attendance and bookings under the rules above. Slack input follows the member's observation preference and the usual limit of five relevant excerpts from the preceding 30 days. The backfill writes to Ledger-owned collections and grants no tool access. Only members who already requested suggestion DMs can receive a message update when the wording changes.

Deploy the version containing the command to the suggestions worker and the CLI, with suggestions enabled and The Ledger unpaused. The backfill uses the same MongoDB permissions as the nightly worker. From the deployment checkout, use the same Compose project name and configuration files used to start the worker. Confirm that `ps` lists a running worker before starting the backfill.

```sh
docker compose ps ledger-suggestions
./scripts/suggestions-backfill.sh --run-id checkout-refresh-01
```

The Bash launcher locates the checkout from its own path, so it can also run from another working directory, including cron. For a deployment under `/home/ledger/makerspace-gamification`, start a fresh run with the following command.

```sh
/home/ledger/makerspace-gamification/scripts/suggestions-backfill.sh
```

Docker Compose reads the checkout's `.env` and resolves the project and any Compose overrides. The running service supplies Ledger's database settings. Recreate that service after changing its environment. The launcher runs `docker compose exec -T ledger-suggestions ledger suggestions-backfill`, passes through the optional `--run-id` argument and returns the command's output and exit status. Use `--help` to see the options without queuing work.

If Compose reports `service "ledger-suggestions" is not running`, check for the worker across projects on the current Docker daemon. This command works from any directory.

```sh
docker ps --filter label=com.docker.compose.service=ledger-suggestions --format '{{.Names}}'
```

Use the container name from your deployment's output. For example, if it is `makerspace-gamification-ledger-suggestions-1`, run the backfill directly.

```sh
docker exec makerspace-gamification-ledger-suggestions-1 ledger suggestions-backfill --run-id checkout-refresh-01
```

If Ledger reports `invalid choice`, run `docker exec makerspace-gamification-ledger-suggestions-1 ledger --help` with your container name. If the actions omit `suggestions-backfill`, update the deployment checkout to a revision containing the command. From the original Compose project, run `docker compose up -d --no-deps --build ledger-suggestions` to rebuild and recreate that worker, then retry with the same run ID.

The CLI prints JSON with `run_id` and `queued`, the total number of members enrolled in that run. The `ledger-suggestions` worker generates the paragraphs asynchronously. Repeat the command with the **same run ID** to resume interrupted enrollment or retrieve the final count. Use a new ID when you want another full regeneration. Omitting `--run-id` creates a fresh run.

This `mongosh` query shows generation progress for that run. Execute it in the Ledger-owned database.

```javascript
db.ledger_outbox.aggregate([
  { $match: { kind: { $in: ["suggestion_generate", "suggestion_render"] }, "payload.run_id": "checkout-refresh-01", "payload.backfill": true } },
  { $group: { _id: "$status", members: { $sum: 1 } } },
  { $sort: { _id: 1 } }
])
```

After enrollment finishes, compare the `done` count with `queued`. Jobs in `pending`, `working` or `merged` still need time. A merged job follows its runnable job to the same terminal status. Check `failed` or `cancelled` jobs for exceptions or a change in member eligibility. Reusing the run ID preserves those job results.
