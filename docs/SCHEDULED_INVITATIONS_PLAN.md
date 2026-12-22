# Scheduled invitation rollout

This checklist accompanies [Once-ever introductions](INTRODUCTIONS.md).
The two daily opportunities are independent of the future checkout and renewal
triggers. All three share a lifetime limit.

## Before enabling scheduling

1. Review membership of **#ledger-audit**. The bot must already belong to this
   channel. Everyone with channel access can see both Slack IDs, time, send result and
   response for **all dedicated invitations**, including existing human-initiated
   paths, as soon as the new workers run. Set `SLACK_CHANNEL_ANOMALY` to the
   channel's stable ID to avoid name lookup. Keep the channel internal and
   restrict its membership. Check access to private channels separately.
2. Deploy matching web and worker builds with
   `LEDGER_SCHEDULED_INVITATIONS_ENABLED=false` and
   `LEDGER_INVITATION_NOTICE_CHANNEL_IDS=`. Retain the existing checkout and
   renewal setting. Stop old invitation producers before reconciliation.
3. Run `ledger init` with the normal read-only source and writable Ledger
   credentials. Repeating it is safe. Verify that the
   `invitation-history-v1` record exists in `ledger_catalog`. Some older
   opt-outs by people who never joined left no record. Every available
   exclusion is honored, but those missing requests cannot be reconstructed.
4. If using a Google Doc, apply the complete [current policy](PROMPT_MATRIX.md)
   there and run `/ledger-admin reload-prompts`. Restart all affected services
   with consistent settings.
5. Run `ledger invitations-dry-run`. Check the aggregate exclusions, volunteer
   and conversation counts, and projected availability for both slots. With no
   confirmed channel disclosures the first run can use volunteer evidence only.
   The command performs source and Slack reads without reserving recipients,
   posting notices or writing Ledger data.

## Pilot and rollback

Choose approved channels by ID. Set the two scheduling variables on all
services, enabling the switch only when the pilot is ready for **real DMs**.
The bot posts a notice in each approved joined channel when observation is
enabled. Confirm that each receipt has a Slack timestamp before expecting chat
activity to count. Re-run the dry run after eligible posts and replies arrive.

Check `/ledger-admin metrics` for slot and response counts. Inspect
`invitation_notice`, `invitation_prepare`, `invitation_slot` and
`invitation_audit` job status and sanitized errors. Verify sent times and
in-place outcomes in the audit channel with a consenting pilot member.
Confirm no eligible member receives a second automatic offer, including after
an account relink. Test missing-post replacement and rate limits in a test
workspace.

For rollback set `LEDGER_SCHEDULED_INVITATIONS_ENABLED=false` everywhere
and restart. Leave delivery, accounting and channel workers running for audit
updates, outstanding receipt recovery and DM cleanup. Keep the disclosure,
identity, consent and lifetime records. Never reset a slot or an uncertain
delivery to force another DM.
