# Checkout suggestions

The Ledger writes checkout suggestions after a new or renewed tool checkout, at a member's request, or when an operator runs a backfill. A paragraph can suggest a new tool checkout, volunteering as a checkout approver, taking a class or joining a scheduled volunteer event. Members apply for checkouts, volunteer or register for classes through the usual makerspace channels.

## Who gets a paragraph

The suggestions worker schedules discovery once per local calendar day at midnight in America/New_York by default. On its first run it looks back 24 hours. Later runs start at the last completed scan, including after downtime. It pages through unmerged members with `status=activeMember` and an `expirationTime` later than the scan instant. A recurring subscription, Slack link and game opt-in are all optional.

The nightly trigger for a member's first paragraph is a current checkout's `checked_out_at`. Reinstatements, revocations, superseded or expired checkouts and changes to an existing expiration date do not trigger a paragraph. A checkout remains valid through its expiration date in Manchester. Multiple grants in a scan produce one paragraph. Subsequent nights revisit existing owners and keep a valid paragraph when its inputs still select the same options. Each successful check sets `checked_at`. Regeneration also sets `generated_at` and increments `revision`.

## Scan recovery and pacing

The worker checks the daily schedule on startup and about once a minute while active. In `ledger_catalog`, the `suggestion-scan` document keeps the day, last completed cutoff (`through`), active job and current page bounds and cursor. If a job disappears or reaches a terminal status while the scan is still running, the scheduler restores that page. Older records can reuse the saved job payload or replay from the last completed cutoff with daily member deduplication. A pending job or live lease stays intact. The queue can reclaim an expired lease. Only the final page advances the cutoff.

Set `LEDGER_SUGGESTIONS_IDLE_POLL_SECONDS` in `.env` to a whole number from 1 to 86400. The default and fallback are 30 seconds. A longer idle interval can also delay discovery of a new request or scan. After a MongoDB connection loss, the worker retries after 1, 2, 4, 8 and then 15 minutes until polling succeeds. Other queues keep their own timing.

The shared `suggestion-generation` record in `ledger_catalog` reserves one background generation every five minutes, including backfills. This allows up to 288 background generations per day. Discovery pages and unchanged checks can run consecutively. Changed jobs waiting for a slot use `suggestion_render` and recheck eligibility when claimed. New member requests and deliveries have priority and bypass this limit. Deploy the delivery worker with the suggestions worker so both recognize the deferred job kind.

Generated paragraphs carry [LLM performance measurements](DEPLOYMENT.md#llm-performance-logs) in `generation.llm_calls`. A fallback may have `generation.llm_attempts` instead. Rechecking an unchanged paragraph leaves these fields intact.

## How choices are made

* Tools must be enabled, require checkout, be in service in an enabled shop, and have satisfied prerequisites. Already held tools, blocking revocations and open requests (including tools in a requested group) are excluded. Recent checkouts, other held skills, completed verified tasks with unreversed approved credit, shop and vocabulary matches guide the ranking.
* A tool-specific checkout approver can receive an invitation to volunteer for one more tool in the same shop. The member must hold a current checkout for that tool. The worker counts open individual checkout requests across members and selects the eligible tool with the largest queue. Ties go to tool name, then ID. It skips tools already covered by tool, shop, RM, board or admin authority, and tools the member has already applied to approve.
* Classes come from the portal's public Eventbrite calendar. To recommend a class, the worker requires a live listing with at least two unsold tickets. It can reuse calendar results for up to 15 minutes. Each time it generates a paragraph, it checks that the class starts at least 48 hours later. Open Houses are excluded. It reads linked attendee records and joins the event ID **within the same organization**. It excludes exact titles the member previously attended or has already booked. Refunded, invalidated, conflicting and cancelled records do not establish attendance. Unavailable or incomplete attendee history suppresses the class suggestion.
* Members with no current checkouts, or only Facilities checkouts, get the earliest eligible class whose title contains the level **101** or the text **intro**, ignoring case. The search includes published sessions beyond 31 days. With exactly two tickets left, the paragraph says the class is selling out fast. If no eligible introductory class is available, the paragraph invites the member to the earliest eligible scheduled volunteer event on a future local date and gives its name and date. The worker identifies Facilities by `LEDGER_FACILITIES_SHOP_ID` when set, otherwise by its unique shop name.
* For members with a current checkout outside Facilities, the worker looks at future local days within the next 31 days. It prefers a class in the same series, offering **Woodturning 102** ahead of **Woodturning 201** to someone who took **Woodturning 101**. It can also suggest a volunteer event based on the member's activity. All suggested volunteer events must be open, in an available shop when one is assigned, and have prerequisites the member will hold through the event date. Members already signed up are excluded.
* When observation is enabled, a unique, active human Slack identity can contribute up to five sanitized excerpts from the author's own recent channel posts or replies. This covers the preceding 30 days in public and private channels the bot has joined, including before the first scan. DMs and group DMs are excluded. On the first sweep, Slack history pages can include older messages. The indexer uses their thread metadata to find recent replies and discards the older bodies. Later sweeps and incoming channel replies keep the index current. A completed sweep revisits suggestions that may have been generated before the index caught up.
* `/ledger preferences` controls observation independently of participation and DM delivery. A current opt-out suppresses all Slack input. Turning it back on does not re-admit posts from opted-out intervals. Checkout suggestions have no introduction or observation-notice prerequisite. The other observation features retain their own consent rules.

The [dedicated prompt file](../ledger/prompts/checkout_suggestion.json) ships with eight paired variations and accepts up to 32. Each reservation selects a random pair and avoids the last two choices for the member when possible. The prompt receives the first name, join date and continuous paid membership months, including the estimate flag, when recorded. Paid months can include purchased future time. Only a first name and verified public-facing recommendation text may reach the display. The model chooses and orders prepared sentences. Invalid output, an inference timeout or a missing prompt file uses the deterministic wording. Slack quotations, private history and membership dates are never printable sentences.

## Storage and delivery

The top-level collection `LEDGER_URI.ledger_checkout_suggestions` uses the string Rails member ID as its unique `_id`. Each owner keeps at most one plain-text `paragraph` (2–4 sentences, up to 500 characters), a BSON UTC `expiration`, generation time and revision, selected checkout and opportunity IDs, content hash, prompt provenance and optional `dm` receipt. A paragraph lasts up to seven days. An introductory class can shorten that to its start time. Other dated recommendations can shorten it to the start of the event's day in Manchester. A regular expiration index leaves the DM receipt available for the next revision.

Nothing sends a recommendation DM automatically on a grant. A linked eligible member can use **`/ledger suggestions`** even before their first checkout. The first delivery saves the DM channel and Slack's string `ts`. Subsequent changes edit that message. Repeated requests for an unchanged paragraph do not post another copy. **`/ledger suggestions stop`** disables edits and leaves the existing message and local-fob display alone. Delivery rechecks identity and membership. Retries search for an ambiguous first post using its stable Slack client message ID before attempting another post. A missing message can be replaced after Slack confirms deletion.

WelcomePi reads only the current paragraph and expiration by member ID. The local agenda appears first, then updates in place if there is room for the full paragraph. The local details screen also shows the paragraph, with the character sheet for participants or above kudos and checkouts for other members. The entrance screen is visible to bystanders. A door scan and the public LAN board never display the recommendation.

## Deploy and check

1. Apply the [collection grants](MONGODB_ACCESS.md) and run the normal `ledger init` against the intended databases. Give the kiosk's existing Ledger read role `find` on `ledger_checkout_suggestions`. No new Rails route or kiosk secret is required.
2. Deploy the Ledger app and the new Compose service `ledger-suggestions` (or `ledger worker --queue suggestions`). Use `LEDGER_SUGGESTIONS_ENABLED=false` to suspend processing. Set `LEDGER_SUGGESTIONS_TIME=HH:MM` to change the daily Eastern run time. If the portal restricts Eventbrite organizations, mirror its comma-separated `EVENTBRITE_ORGANIZATION_IDS`. The existing `LEDGER_OBSERVATION=false` suppresses Slack input. The Ledger pause switch also suspends this worker.
3. If the workspace overrides the packaged Prompt Matrix, update its source to the [current packaged policy](PROMPT_MATRIX.md) and use the normal admin reload. Confirm the bot can read history of the intended joined channels. The [Slack method documentation](https://docs.slack.dev/reference/methods/conversations.replies/) lists thread-history access and rate limits. No DM or workspace-wide search is used to gather interests.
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
- **Queued regeneration** counts pending deferred renders and forced backfills across all runs. **From current scan** counts just that day's discovery jobs in this queue. Multiple jobs can refer to the same member. **Awaiting evaluation** may include unchanged suggestions.
- **Time to last slot** estimates when the last queued generation can start, using the shared five-minute interval and existing retry delays. It excludes inference time, new work and future retries. A paused Ledger or missing throttle record prevents an estimate. Older workers can show zero deferred renders even when work remains.
- **Generated last 24h** counts documents whose latest generation falls in that window. **Last checked** can advance without **Last generated** when suggestions remain current.

You can also inspect the underlying records directly in the same database.

```javascript
db.ledger_catalog.findOne({ _id: "suggestion-scan" }, { day: 1, through: 1, running: 1, job: 1 })
db.ledger_catalog.findOne({ _id: "suggestion-generation" }, { next_at: 1 })
db.ledger_checkout_suggestions.countDocuments({ expiration: { $lte: new Date() } })
```

A recovered page produces a `Suggestion scan page restored` or `Suggestion scan page requeued` warning. Repeated MongoDB timeouts still need connectivity checks. An expired document can belong to a member who no longer qualifies. Check `checked_at` and `generated_at` separately before starting a backfill.

## Regenerate paragraphs for all active members

Run `ledger suggestions-backfill` to create or regenerate a paragraph for every unmerged, active member with an unexpired membership, including members with no previous suggestion, checkout, Slack link or game participation. The worker checks eligibility again before saving. Each successful backfill job increments the member's revision even when the previous paragraph was current. The resulting wording may be the same. The nightly scan then rechecks these members under its usual refresh rules.

The backfill reads checkout records regardless of age and uses every currently valid checkout to rank opportunities. It also uses verified completed volunteer work with unreversed approved credit and linked class attendance and bookings under the rules above. Slack input follows the member's observation preference and the usual limit of five relevant excerpts from the preceding 30 days. The backfill writes to Ledger-owned collections and grants no tool access. Only members who already requested suggestion DMs can receive a message update when the wording changes.

Deploy the version containing the command to the suggestions worker and the CLI, with suggestions enabled and The Ledger unpaused. The backfill uses the same MongoDB permissions as the nightly worker. From the deployment checkout, use the same Compose project name and configuration files used to start the worker. Confirm that `ps` lists a running worker before starting the backfill.

```sh
docker compose ps ledger-suggestions
docker compose exec ledger-suggestions ledger suggestions-backfill --run-id checkout-refresh-01
```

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

After enrollment finishes, compare the `done` count with `queued`. Jobs in `pending` or `working` still need time. Check `failed` or `cancelled` jobs for exceptions or a change in member eligibility. Reusing the run ID preserves those job results.
