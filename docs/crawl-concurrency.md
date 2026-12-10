# Bounded crawl concurrency

The Docker worker and the systemd worker installed by `scripts/deploy.sh` use
Celery's thread pool. `CELERY_WORKER_CONCURRENCY` defaults to 3 job slots.
The old hard-coded `--concurrency=1` is removed from the Docker command and the
deployment installs a systemd drop-in so an old host command cannot override it.

`CRAWL_PROFILE_CONCURRENCY` defaults to 3. TikTok discovery verifies search and
indexed-search profiles in windows of up to 3, retaining result order, exclusion
rules, verification budgets and quotas. Each check owns its browser; search Page
objects never cross threads. Progress callbacks propagate into verification threads.
Batch collection also runs profiles in windows, preserving individual failures
and reusing verified snapshots. A shared semaphore bounds discovery profile checks,
batch profile collection and Celery deep-crawl browser calls in one process.

Both settings accept 1 for sequential execution and are capped at 4. Set them in
the server `.env` and restart API and worker services after changing them.
The semaphore is per process, not a distributed limit across API processes or
multiple worker hosts. Search-page browsers are separate from profile slots.
Existing task-start pacing remains in place; extra RAM does not remove source
rate limits or guarantee a specific speedup.

TikTok topic verification also runs in windows bounded by
`CRAWL_PROFILE_CONCURRENCY`, after each profile window releases its browser slots.
Topic checks preserve input order and progress context. An unavailable AI result
keeps only that candidate for manual review; other candidates in the window still
finish. Topic decisions are isolated from cached profile snapshots so another
keyword cannot inherit an earlier topic's auto-acceptance.

Native TikTok search and indexed fallback share the same per-job profile cache
and remaining verification budget. Fallback reuses checked profiles and cannot
start a second independent profile budget. These bounds limit work, not elapsed
time: provider timeouts and search navigation can still make a job take minutes.

Deployment prints memory/CPU capacity and checks the *running* worker's reported
pool concurrency through `python -m scripts.check_worker_concurrency` after restart.
No real social-media collection is started as part of this verification.

Small discovery requests size each profile/topic window to the remaining output
quota. A request for two creators starts with two checks; if one is rejected,
the next window checks only the missing creator. Verification budgets and source
fallbacks still apply. Fast verification collects up to 12 posts, matching the
live ingestion sample. A valid, recent topic verdict with quoted post evidence
is applied before the live crawler considers another AI review; enrichment and
Java ingestion still run. Batch summaries expose `discovery_ms` and
`total_elapsed_ms` alongside the existing profile-fetch latency metric.
