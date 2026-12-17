# Translation synchronization

Existing template synchronization preserves the first `published_at` of both
source and translation records. Post IDs, original URLs and publication history
remain intact; genuinely new posts still get their first publication on publish.

Long requests should use the authenticated preparation API instead of waiting
for a proxy timeout. All routes require the existing super-admin AccessKey and
site ownership; site-scoped credentials are not promoted.

1. `POST /api/sites/{site_id}/posts/translations/jobs` accepts the current source
   article, target `languages`, `overwrite_existing`, and an immutable
   `request_key`. It returns HTTP 202 with a durable job `id` immediately.
2. `GET .../jobs/{id}` returns `queued`, `running`, `prepared`, `published` or
   `failed_unknown`. Only `prepared` has all generated text ready for review.
   Generation never changes the public posts. Replay the same request key and
   identical payload after a lost response; do not create a new request key.
3. After content and layout review, `POST .../jobs/{id}/publish` with
   `expected_request_hash` and optional `reviewed_translations` atomically applies
   the accepted target texts. A reviewed map must contain exactly the prepared
   languages. The original generated version and reviewed SHA remain in the
   receipt. Replaying publication does not write posts again.

The source input must match the current CMS article. Source and target versions
are snapshotted at preparation and locked/rechecked at publish. Concurrent edits
return 409 and leave every post unchanged. An existing source is not rewritten.
New pages/targets are protected by the existing site/language/slug uniqueness.

Two preparation workers run per API process. Queue state and generated results
are stored in PostgreSQL, not in process memory. No database connection or HTTP
admission slot is held while waiting for the provider. Replayed queued work can
resume safely using an atomic claim. A running worker lost on restart is left
unresolved and is never automatically retried because the upstream charge or
completion may be unknown. Reconcile that job before any replacement request.

Deploy the additive table once with `PYTHONPATH=. python
scripts/create_translation_jobs.py` using the normal production database
configuration. Do not enable automatic schema creation. Preserve the running
production source modifications and image under a rollback tag before replacing
only the API service. No admin, gateway, authentication, pricing or model routes
need deployment changes. Check health, authenticated job routes and post identity
before continuing existing translation work.


## Bounded backfill worker

`backend/scripts/translation_backfill_worker.py --scope scope.json --workers 6` can drain a separately reviewed exact whitelist alongside the API workers. Scope contains only `site_id` and unique `request_keys`. It never publishes posts, retries an unknown/running job, or changes jobs outside that site and whitelist. The existing atomic queued claim prevents duplicate provider calls when the API also sees a job.

SIGTERM stops new claims and lets started requests finish. Safe per-phase receipts contain status, machine request IDs, integer token usage and nullable cost; no payload, endpoint, credential or raw provider response is logged. Three unknown failures in the rolling six terminal outcomes stop extra claims, drain in-flight work and exit 2. Inspect receipts and reconcile upstream before continuing; exit 0 alone does not mean every scoped job was generated, because an API worker may still own running jobs.

Deploy as a one-off container using the exact running API image plus this one script, with a read-only scope mount and existing service environment. Do not restart the live API or interrupt its running translations to add a worker. Record the script revision, image ID, manifest digest, container ID and terminal counts.
