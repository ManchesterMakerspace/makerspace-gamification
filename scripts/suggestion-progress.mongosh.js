// Read-only snapshot. Run from the repo root with the Ledger database selected:
// load("scripts/suggestion-progress.mongosh.js")
(() => {
  const cat = db.ledger_catalog;
  const q = db.ledger_outbox;
  const now = new Date();
  const interval = 5 * 60 * 1000; // GENERATION_INTERVAL in ledger/suggestions.py

  const scan = cat.findOne({ _id: "suggestion-scan" });
  const gate = cat.findOne({ _id: "suggestion-generation" });
  const paused = !!cat.findOne({ _id: "control", paused: true });
  const page = scan?.job ? q.findOne({ _id: scan.job }) : null;
  const day = scan?.day;

  // Both the legacy cursor and the new UUID page keys start with the scan day.
  const pages = day ? q.aggregate([
    { $match: {
      kind: "suggestion_scan",
      status: "done",
      _id: new RegExp("^suggestion-scan:" + day + "(:|$)")
    } },
    { $group: { _id: null, count: { $sum: 1 }, last: { $max: "$available_at" } } }
  ]).toArray()[0] : null;

  const kinds = ["suggestion_generate", "suggestion_render"];
  const jobs = q.find({
    kind: { $in: kinds },
    status: { $in: ["pending", "working"] }
  }, {
    kind: 1, status: 1, available_at: 1, covered_jobs: 1, force_backfill: 1, backfill_applied: 1,
    "payload.member_id": 1, "payload.backfill": 1, "payload.priority": 1
  }).sort({ available_at: 1 }).toArray();

  // Count legacy jobs and consolidated receipts identically, even during upgrade.
  const daily = new RegExp("^suggestion_generate:[^:]+:" + day + "$");
  const members = new Map();
  let triggers = 0;
  for (const job of jobs) {
    if (job.payload.priority || job.backfill_applied ||
        (job.status === "working" && job.available_at > now)) continue;
    const id = String(job.payload.member_id);
    const entry = members.get(id) || { ready: +now, render: false, daily: false };
    const ids = [job._id, ...(job.covered_jobs || [])];
    triggers += ids.length;
    entry.daily ||= !!day && ids.some(key => daily.test(key));
    entry.render ||= job.kind === "suggestion_render" || job.payload.backfill || job.force_backfill;
    entry.ready = Math.max(entry.ready, +(job.available_at || now));
    members.set(id, entry);
  }
  const queue = [...members.values()].filter(m => m.render).sort((a, b) => a.ready - b.ready);

  // Schedule the first job at the next free slot, respecting later retry times.
  let last = Math.max(+now, +(gate?.next_at || now)) - interval;
  for (const job of queue) {
    last = Math.max(last + interval, job.ready);
  }

  const stats = db.ledger_checkout_suggestions.aggregate([
    { $group: {
      _id: null,
      total: { $sum: 1 },
      lastChecked: { $max: "$checked_at" },
      lastGenerated: { $max: "$generated_at" },
      expired: { $sum: { $cond: [
        { $and: [
          { $eq: [{ $type: "$expiration" }, "date"] },
          { $lte: ["$expiration", now] }
        ] },
        1, 0
      ] } },
      generatedLast24h: { $sum: { $cond: [
        { $gte: ["$generated_at", new Date(now - 86400000)] }, 1, 0
      ] } }
    } }
  ]).toArray()[0] || {};

  function duration(ms) {
    const minutes = Math.max(0, Math.ceil(ms / 60000));
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    return `${days}d ${hours}h ${minutes % 60}m`;
  }

  function show(label, value) {
    const text = value instanceof Date ? value.toISOString() : String(value ?? "-");
    print((label + ":").padEnd(24) + text);
  }

  print("\n========== LEDGER SUGGESTION STATUS ==========");
  show("Database", db.getName());
  show("Report time", now);
  show("Ledger paused", paused);

  print("\n---------- SCAN PROGRESS ----------");
  show("Scan date", day ?? "No scan");
  show("Running", scan?.running);
  show("Completed through", scan?.through);
  show("Completed pages", pages?.count ?? 0);
  show("Last completed page", pages?.last);
  show("Current cursor", scan?.page?.cursor ?? page?.payload?.cursor);
  show("Current job", scan?.job);
  show("Job status", page?.status ?? (scan?.job ? "MISSING" : "-"));
  show("Job attempts", page?.attempts);
  show("Job available at", page?.available_at);
  show("Last error", page?.last_error ?? "None");

  print("\n---------- GENERATION BACKLOG ----------");
  show("Background requests", triggers);
  show("Unique members queued", members.size);
  show("Awaiting evaluation", members.size - queue.length);
  show("Queued regeneration", queue.length);
  show("From current scan", queue.filter(m => m.daily).length);
  show("Working jobs", jobs.filter(j => j.status === "working" && j.available_at > now).length);
  show("Priority requests", jobs.filter(j => j.status === "pending" && j.payload.priority).length);
  show("Failed jobs", q.countDocuments({ kind: { $in: kinds }, status: "failed", merged_into: { $exists: false } }));

  print("\n---------- CLEARANCE ESTIMATE ----------");
  show("Generation interval", interval / 60000 + " minutes");
  show("Maximum daily output", 86400000 / interval);
  show("Next permitted slot", gate?.next_at ?? "Unknown");
  if (paused) {
    show("Estimated clearance", "PAUSED");
  } else if (!gate?.next_at) {
    show("Estimated clearance", "Unknown - no throttle record");
  } else if (!queue.length) {
    show("Estimated clearance", "No confirmed regenerations waiting");
  } else {
    show("Time to last slot", duration(last - now));
    show("Last scheduled start", new Date(last));
  }

  print("\n---------- SUGGESTION ACTIVITY ----------");
  show("Total documents", stats.total ?? 0);
  show("Expired suggestions", stats.expired ?? 0);
  show("Generated last 24h", stats.generatedLast24h ?? 0);
  show("Last checked", stats.lastChecked);
  show("Last generated", stats.lastGenerated);

  const warnings = [];
  if (scan?.running && !page)
    warnings.push("Scan references a missing outbox job.");
  if (scan?.running && ["done", "failed", "cancelled"].includes(page?.status))
    warnings.push("Running scan references a terminal job.");
  if (scan?.running && page?.status === "working" && page.available_at < now)
    warnings.push("Scan worker lease has expired.");
  if (scan?.running && page?.status === "pending" && page.available_at < new Date(now - 900000))
    warnings.push("Scan page has been overdue for over 15 minutes.");
  if (!gate)
    warnings.push("Generation throttle record absent. Verify worker version.");
  if (paused)
    warnings.push("Ledger processing is paused.");

  print("\n---------- WARNINGS ----------");
  print(warnings.length ? warnings.join("\n") : "None");
  print("==============================================\n");
})();
