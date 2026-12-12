# Weekly tool photography

## Participate

Open `/ledger-quests`, search for **Photograph**, choose a tool and select
**Submit photo**. Every active opted-in participant is eligible at every
rank. No checkout is needed to take a picture. Do not operate the tool.
Leave people and private information out of the frame. Accepted pictures
may appear on a public tool page.

Upload one still JPEG or PNG, up to 10 MiB and 25 megapixels. A later valid
submission replaces the earlier one until the posted cutoff. A failed
replacement keeps the previous verified image. Slack owns the original
file. Keep it available through review. Reviewers can accept several
contributors, each earning the full displayed reward once.

## Selection and cutoffs

The inbox worker checks for due work at the start of each hour. One draw
runs Monday at 9 a.m. America/New_York, with same-day recovery if the
worker was offline. Both the tool and its shop must be visible and in
service. Exclude tools with gallery photos and tools already collecting
entries or under review. Sort by distinct current checkout holders,
then least recently offered, then shop name, tool name and ID. Expiry
dates are inclusive. Replaced and revoked checkouts do not count.
Open tools and zero-checkout tools can win. No eligible tool means no draw
until the following week.

The quest browser opens to everyone immediately. DM eligible holders,
checking consent and checkout again before sending. Post to Ledge Chat
immediately when nobody can receive a DM. At each Monday 9 a.m. cutoff,
wait for pre-cutoff validation, then freeze valid entries for review.
An empty first week posts or refreshes the chat offer at 100 XP. From the
second empty week, raise the previous whole reward by 20%, rounded half
up to a maximum of 500, and update the chat offer. Existing quests can
overlap. Uploading a portal photo leaves the current week intact. At
cutoff, review valid entries or close an empty quest without another
increase. A hidden, out-of-service or moved tool cancels collection at
cutoff.

## Review and recovery

Use **Review photo** in the private staff channel or `/ledger-admin review`
and `/ledger-admin review-photo <entry>`. The same independent
`quest_complete` authority applies to the reviewer, shop and quest at
decision time. An eligible reviewer can also use `/ledger-admin approve
<entry>` or `/ledger-admin reject <entry> <reason>`. Reject unsafe, unrelated,
private or unavailable images. A rejection needs a reason. When all
entries are resolved the quest ends. After all rejections there is no XP
and the tool competes in future draws.

The outbox worker verifies the original Slack owner, image bytes and
participant consent, then sends a signed copy to Rails for private
upload by its bot. Only a successful portal receipt triggers an atomic
completion and XP credit. A missing file, changed inventory or exhausted
delivery retries returns the entry to review as `import_failed`. Check
bot access, request size limits, clock skew, signing key and the portal.
Retry approval after correcting the issue or reject with a reason.
Retries reuse the submission ID. A removed portal copy stays removed.
Watch failed `tool_photo_*` inbox/outbox jobs along with review notifications.

## Deployment

1. Deploy Rails and the matching portal. Set a dedicated high-entropy
   `LEDGER_TOOL_PHOTO_SECRET` on both applications. Use the portal
   bot for gallery files and the Ledger bot for evidence. Both need
   `files:read` and `files:write`. Permit 14 MiB JSON requests.
2. Set `LEDGER_TOOL_PHOTO_ORIGIN` to the HTTPS portal origin without
   a path. Register Ledge Chat, and set `LEDGER_QUEST_REVIEW_CHANNEL_ID`
   to a private, internal staff channel containing the Ledger bot.
3. Update any Google Doc override to the [current matrix](PROMPT_MATRIX.md)
   and explicitly reload it. Verify the Slack manifest, inbox worker
   and routine outbox worker, set `LEDGER_TOOL_PHOTO_QUESTS=true` and
   restart workers. Default false stops future scheduler ticks. Keep
   scheduling active until open quests reach cutoff.
4. Confirm a test invitation and review with authorized test accounts.
   Check both bot identities, the portal gallery and XP before rollout.

Ledger only reads inventory from MLAB. A narrow projection returns tool
availability, the latest photo addition and a Boolean indicating whether
photos exist. Embedded Slack references never enter the result. Quest
and entry history, original file IDs, review decisions and opaque portal
receipt IDs remain in the existing Ledger collections. No new roles,
collections, direct MLAB writes or external model calls are required.
