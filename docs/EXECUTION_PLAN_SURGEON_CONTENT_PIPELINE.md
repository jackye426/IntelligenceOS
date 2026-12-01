# Surgeon TikTok Content Pipeline Implementation Plan

**Status:** Implemented in code. Production rollout and live acceptance are in progress.
**Date:** 1 December 2026.
**Accounts:** Simon `@endobowelsurgeon`, Lee Warren `@drleewarren`, and `@robotic.endosurgeon`.

Deliver an automatic, account-isolated pipeline that gives the analysis LLM the actual content of each video, public performance metrics, and individual comments where available. Completion requires authenticated evidence through the production MCP, complete accounting of the backfill, and proof that newly discovered videos follow the same path automatically.

For these three accounts, this plan replaces the sampled enrichment scope in [the earlier peer library plan](EXECUTION_PLAN_PEER_LIBRARY.md). The one-video proof in [the evidence rollout document](tiktok-peer-evidence-proof.md) becomes an integration gate, rather than the completed implementation. Its comment review and release boundaries remain applicable.

## Production baseline

Initial baseline verified against production on 1 December 2026, before implementation. Fresh metrics means a timestamped public observation captured within 48 hours.

| Account | Stored posts | Captions | Plain transcripts | Fresh metrics |
| --- | ---: | ---: | ---: | ---: |
| DocMap | 205 | 204 | 58 | 80 |
| Simon | 11 | 0 | 0 | 11 |
| Lee Warren | 111 | 17 | 0 | 81 |
| robotic.endosurgeon | 53 | 0 | 0 | 53 |

All four accounts have zero stored structured transcript segments and zero opening-frame OCR evidence. DocMap has 58 component records and 42 comment summaries; the three surgeon accounts have neither. Lee also has 12 stale metric snapshots and 18 posts without a snapshot. Inline cached counts do not establish freshness.

The initial surgeon backlog is **175 stored posts**, not a verified full historical catalogue. The [peer ingest postmortem](PEER_INGEST_POSTMORTEM.md) records 262 Lee posts in an earlier ingest. Reconcile historical IDs and current public listings before claiming full catalogue coverage. A smaller latest listing must never delete previously known posts.

The deployed worker enriches only DocMap and pins `marketing-pipeline` to `98ae735`, whose sync omits account scope, timed segments and OCR evidence. The current MCP peer content reader supports these fields when populated; the comments tool supplies summaries only. `/health` succeeds, but authenticated live tool readback is still outstanding.

## Required evidence contract

Use one versioned contract for all three surgeons and the shared DocMap collectors. Preserve existing consumer fields where possible.

| Layer | Required output | Completion rule |
| --- | --- | --- |
| Identity | Platform, handle, owner scope, video ID, canonical source URL and publish time when observed | Every read, write and queue operation uses the matching identity. Unknown publish time stays null. |
| Caption | Original creator caption and capture provenance | Store the full observed caption. A successfully confirmed empty caption is a valid absence. |
| Speech | Full transcript, ordered `{start, end, text}` segments, language, model and processing version | Timing is non-negative, ordered and within the playable duration. Confirmed silence is distinct from failed processing. |
| On-screen text | Recognised text, source coordinates, OCR model/version and sampling coverage | For videos, sample 0, 0.5, 1 and 2 seconds where frames exist. For shorter videos, sample all distinct valid timestamps. For photo posts, process every slide using slide indices, never invented seconds. |
| Public metrics | Available views, likes, comments, shares and saves, with source, capture time and freshness | Missing counters stay null. Keep observations in the existing snapshot tables. Never replace unknown values with zero. |
| Components | The shared versioned component schema for speaker, hook, topic, claim, supporting explanation, CTA, format and funnel | Extract after raw evidence exists using a generic clinician prompt. Mark results as derived annotations and retain extraction provenance. Never manufacture peer A/B experiments. |
| Individual comments | Up to 15 eligible top-level comments with text, likes, date when available, source URL and sample provenance | Fetch for a named verified video when an analysis requests comments. Apply the review/ranking rules below. A summary or numeric count cannot satisfy this layer. |

Persist content in `content_posts.caption`, `content_posts.transcript`, `metadata.transcript_segments`, `metadata.ocr_evidence` and existing component fields. Add versioned per-layer state and provenance rather than inferring success from nonempty metadata. Return the same information through MCP.

Content layer states are `pending`, `processing`, `present`, `not_present`, `processing_failed` and `unavailable`. Record attempts, last attempt, model/version, safe error category and next retry when applicable. `not_present` requires successful processing. `unavailable` requires a verified reason such as a removed or restricted video; provider throttling, authentication failures and decoder errors remain unresolved failures. Preserve previous successful evidence during a failed refresh and expose its age.

Video OCR supports opening-text analysis only. Do not describe it as evidence of full-video captions, editing rhythm or visual content. Photo OCR declares `scope=photo_slides` and `coordinate=slide_index`, records the full slide count, and requires every slide to finish. A photo post's music duration is not its visual presentation duration. Private watch time, retention, demographics and conversion metrics require creator-authorised access and are outside this public pipeline release.

## Implementation sequence

### Phase 1 Establish the inventory and release contract

Create a versioned inventory per account from current rows, recoverable historical IDs and paginated public discovery. Record canonical URLs, discovery time, source, accessibility, and listing completeness. Preserve all known IDs and explain additions, missing IDs and verified removals. An incomplete listing must be reported as incomplete.

Implement the evidence schema and safe build identity reporting. Record the worker application commit, installed marketing package commit, MCP commit and evidence schema version. Establish authenticated tool discovery and read access from an authorised execution environment without exposing credentials in logs or the plan.

**Acceptance:** All starting 175 rows appear in the inventory with correct scope; historical differences have an explicit reconciliation record; discovery can reach beyond 80 entries; wrong URL/handle/scope combinations are rejected; deployed package versions are observable. An unresolved inventory gap blocks a claim of complete history, but does not block processing known videos.

### Phase 2 Add durable jobs and preserve stored evidence

Add a dedicated enrichment queue for the `content_posts` corpus. Do not repurpose `creator_deep_jobs`, which belongs to a separate store and reader. Key each job by scoped content post, layer and evidence version. Include lease owner/expiry, a monotonically increasing claim generation, attempt count, next attempt, priority, timestamps and safe error category. Claim work atomically and allow expired leases to be reclaimed. Require the current lease owner, generation and an unexpired claim when publishing evidence and acknowledging completion; an expired worker cannot publish after its replacement takes over. Restrict queue access to the backend; enable RLS if the table is in an exposed Supabase schema.

Seed jobs for missing or outdated layers from the inventory. New discovery inserts the catalogue row and enqueues work idempotently; a reconciliation sweep repairs any enqueue gap. Prioritise new posts while draining historical work fairly across accounts.

Write one layer at a time with a scoped, atomic merge or optimistic concurrency check. Preserve unrelated metadata and previous successful layers. Require exactly one updated row and a matching database readback before acknowledging the job. A crash after the write but before acknowledgement must be safe to replay. Disable catalogue pruning in this path.

**Acceptance:** Duplicate discovery creates one active job per layer/version; two workers cannot own the same lease; an expired worker finishing late cannot overwrite its replacement's result; restart resumes unfinished work; replay does not duplicate snapshots or repeat completed media work; concurrent updates cannot erase each other; a metrics refresh, partial catalogue sync or retry cannot erase captions, timings, OCR or components. Completed evidence and queue progress survive deployment without relying on local files.

### Phase 3 Implement automatic content enrichment

Reuse the media, speech, OCR and component collectors with an explicit account context. Run account work in isolated child processes to avoid the existing mutable global paths and imported-path leaks. Set account context before importing stages. Use bounded temporary downloads, clean them after processing, and keep successful outputs and progress in the database.

Bypass the old peer sample-plan gate for these three allowlisted accounts. Process every accessible inventoried video. Verify downloaded streams against the source: if the source genuinely has no audio track, record speech as `not_present` after successful verification; if audio is expected but missing from the downloaded rendition, record `processing_failed`. Retain valid short speech and non-DocMap topics. Run OCR before publishing the final evidence update. Component extraction follows persisted raw evidence and must not prevent the raw packet from being readable if extraction fails.

Keep enrichment separate from the existing metric capture job. Proposed starting limits are one active enrichment worker, six posts per run, at most two per account, a 15-minute run budget, and a drain every 30 minutes. Use bounded stage timeouts and request budgets; defer remaining work without marking it successful. Tune these limits from the first measured batch.

**Acceptance:** The same collector path handles backfill and new discovery; no sample membership is required; captioned speech, short speech, silent, genuinely audio-free, text-free, animated opening-caption and short-duration fixtures yield correct states; a downloaded rendition missing expected audio and partial OCR produce failures; valid peer speech is not filtered by DocMap subject keywords. Attempted work cannot be reported as completed work.

### Phase 4 Complete metrics and individual comments

Refresh metrics for all accessible inventoried videos, including older IDs beyond the latest 80. Preserve the existing public snapshot authority and isolate missing-coverage repair from the current daily jobs. The proposed freshness target is a public snapshot within 48 hours for every accessible inventoried video. Benchmark the provider budget before enabling the full recurring sweep; disclose and resolve any capacity gap rather than silently accepting a reduced denominator.

Add an account-scoped individual-comments tool for one verified video per call. Keep the current summary tool compatible and describe the distinction clearly in MCP instructions. An analysis requesting audience evidence should invoke the individual-comments path automatically; it must not depend on an operator running a separate script.

Use the existing public collector only after verifying that it works from the deployed environment. Fetch a bounded sample with pagination and explicit request/time limits. Review the entire fetched sample, then sort eligible comments by likes with deterministic tie-breaking, and cap at 15. Describe these as top comments within the fetched sample, not an exhaustive platform ranking.

Preserve the existing release boundary: omit usernames and replies, exclude private health disclosures, redact identifying details narrowly, and return no text if review fails. Do not create a bulk raw-comment archive, comment embeddings, or automatic peer sentiment/theme preprocessing. Queue and audit records must not retain raw comment text. Comments are fetched on demand, so a video that has never been requested reports `not_requested`; it must not claim zero comments.

Return `status`, `fetched_at`, source, source URL, fetched count, eligible count, returned count, and whether the fetched sample exhausted the source. Successful zero comments returns `ok` with zero fetched and returned. No eligible comments returns `ok` with the actual fetched count and zero returned. Fetch failure returns `fetch_failed` and an unknown fetched count when nothing was observed. Review failure returns `processing_failed`, the known fetched count, and no text. Partial fetches report partial coverage and the fetch outcome explicitly.

**Acceptance:** Lee's 12 stale and 18 snapshot-less rows are refreshed or have explicit unresolved outcomes; unsupported counters stay null; stale evidence is never labelled fresh. For each surgeon, a live verified video returns individual comments when available. A disabled or failing comments tool fails the comments gate. Comment fixture tests cover zero results, no releasable results, throttling, partial results, review failure and ranking after review. In the existing 30-comment fixture, safe high-like comments at positions 26 and 30 must rank ahead of lower-like eligible comments; the private disclosure is excluded.

### Phase 5 Expose evidence and coverage through MCP

Strengthen content reads to require account plus owner scope, matching the metric joins. Return per-layer state/provenance, structured timings, OCR coverage, public metrics and derived components in the existing bounded peer content packets. Extend manifests/coverage summaries with exact per-layer counts and oldest pending/retrying job age. Keep payload pagination explicit and retain the 25-video content batch limit.

Keep DocMap tools scoped to DocMap and peer tools explicitly scoped to the requested surgeon. Surgeon processing must not write DocMap playbooks, strategy state, A/B records, component files or embeddings. Reuse the shared contract to restore lost timed segments on the existing 58 DocMap transcripts where source artifacts remain available. Report any unrecoverable layers honestly; do not infer OCR from component labels. The remaining DocMap backlog remains visible separately from the surgeon release denominator.

**Acceptance:** Wrong-account, wrong-scope and cross-account video-ID requests return no evidence. Surgeon-only runs preserve an independently recorded digest of DocMap rows and artifacts. Intentional DocMap repair changes only the targeted layers. Coverage counts match independent SQL counts, with missing, absent, unavailable and failed outcomes separated. Individual comments are accessible through an authenticated registered MCP tool, rather than only through a local function.

### Phase 6 Release gradually and prove ongoing operation

Deploy additive schema changes and compatible MCP readers first. Inventory all active scheduled and manual content writers, and upgrade or disable every unscoped or evidence-replacing path before canary writes. Update the worker's marketing package pin to an immutable tested commit containing scoped writes, timings and OCR support. Deploy the worker with the new drain disabled; verify the installed package inside the built environment, not just the checkout. Keep metric refreshes running independently.

Before the first content mutation, snapshot the scoped target rows, their evidence and the inventory manifest. Test a restore that affects only the targeted rows/layers and preserves newer metric observations. Enforce evidence preservation at the write boundary so a legacy process cannot silently erase successful layers. The release record must identify each enabled writer and its compatible version.

Run one selected captioned, speaking, opening-text video per surgeon through the new jobs, then compare database/provider evidence with authenticated production MCP responses. Exercise comments on a suitable video per account. Expand to the initial backlog only after this integration gate passes, then include reconciled additional IDs.

Observe at least two normal discovery cycles and 48 hours of queue operation, including a worker restart during an active batch. Prove that one real video newly entering the catalogue for each account follows normal discovery, queueing, enrichment and live MCP readback without manual enrichment. Use already-public videos not previously inventoried or wait for new publications; a synthetic-only test cannot satisfy this production gate.

**Acceptance:** Every inventoried accessible surgeon video has verified successful outcomes for all required durable content layers, including components where source evidence supports extraction. Verified absences are acceptable; unresolved processing failures prevent full completion. Unavailable videos remain in the denominator and are separately explained. Reconciled pending inventory gaps prevent a full-history claim. New-video discovery and enrichment meet the operating targets below, and no cross-account regressions occur.

## Operating targets

These are proposed release targets, to be measured during the canary. Any change must be explicit in the release record.

| Measure | Target |
| --- | --- |
| New public-video discovery | Within 24 hours of public visibility under normal provider availability |
| Durable content enrichment | Within 24 hours of discovery; new work takes priority over historical backlog |
| Public metric freshness | Captured within 48 hours for accessible inventoried videos; preserve and label stale data on failure |
| Retry handling | Bounded retries with backoff and provider cooldown; exhausted attempts remain visible for repair |
| Initial backfill completion | Estimate from measured clip throughput, provider budgets and reconciled inventory after the canary; do not promise a date from the 175-row count alone |
| Comments | Bounded request completes or returns an explicit failure/partial state within its configured timeout; no silent background requirement for the caller |

Alert on missed discovery runs, no queue progress across two scheduled drains with pending work, new jobs older than 24 hours, failed/exhausted jobs, stale metric coverage and an unexpected decrease in inventory. Record per-account throughput, oldest job age, failures by stage, and verified readback counts. A top-level `ok` is forbidden when a required attempted stage failed.

## Test and release evidence

| Test level | Required cases |
| --- | --- |
| Unit | Identity validation; state transitions; timestamp validation; confirmed absence versus failure; null counters; comment review before ranking; component provenance; short valid speech |
| Database integration | Duplicate enqueue; atomic leases; lease expiry; expired worker publishing late; concurrent layer writes; crash after write before acknowledgement; exact row-count checks; scoped updates; no pruning from partial listings; targeted restore |
| Installed worker | Tested immutable package is actually installed; all three account contexts use isolated paths; audio is present; outputs retain timings/OCR; restart preserves jobs and stored evidence |
| MCP regression | Registered tool discovery; wrong-scope rejection; DocMap isolation; bounded payloads; truthful coverage/freshness; existing summary consumers remain compatible |
| Production | One positive evidence packet plus individual comments per surgeon; backfill accounting; new-to-catalogue automatic processing per surgeon; two discovery cycles and 48-hour observation |

Manually check three varied accessible clips per surgeon against the source, covering speech, short speech or longer content, animated text, and silence/text absence where available. Confirm intelligible medical terminology, materially faithful wording, timing alignment and visible opening text. Record discrepancies and reprocess failed layers before sign-off.

The release record must contain application/package/MCP commits, evidence version, inventory version and counts, canary video IDs, authenticated MCP tool names and response evidence, independent SQL coverage, per-layer failure/unavailable reasons, observed timing targets, and restart/idempotency results. Exclude credentials and raw rejected comments. Preserve the initial 175 IDs in reconciliation even if the live public catalogue changes.

## Completion checklist

- [ ] Runtime package pin and installed implementation agree; scoped timing/OCR sync is proven.
- [ ] All three accounts have reconciled inventories and durable automatic enrichment.
- [ ] Every accessible inventoried video has a verified durable evidence outcome; remaining unavailable videos have verified reasons, and no unresolved failures are hidden.
- [ ] Individual comments return through live MCP for each account where available, using the full-sample review and top-15 contract.
- [ ] Public metric freshness covers the inventory, including Lee's original gaps and videos beyond the discovery window.
- [ ] Authenticated live MCP returns actual caption, timed speech, opening text, metrics and components for each surgeon.
- [ ] Newly discovered videos from each account reach the same evidence contract automatically within the operating targets.
- [ ] Restart, replay, concurrent updates and surgeon-only runs preserve evidence and DocMap isolation.
- [ ] Independent coverage reports and the production observation period pass.

A healthy endpoint, fixture tests, an ingestion success log, or three manually enriched clips alone cannot close this work. If rollback is needed, pause the new drain, preserve queue/evidence state and keep metric capture running. Do not roll the worker back to the old unscoped writer while surgeon data remains active.

## Code targets

- `data-worker/main.py`: queue drain scheduling, discovery enqueue, truthful stage reporting and independent metrics cadence.
- `data-worker/requirements.txt`: immutable marketing package version.
- New worker enrichment modules and queue migration: scoped jobs, leases, retries, durable readback and account process isolation. Inspect the live schema before authoring the migration.
- `marketing-pipeline/src/marketing_pipeline/config.py` and TikTok media/transcription/OCR/component stages: explicit account setup, reusable collectors and peer-safe transcription.
- `marketing-pipeline/src/marketing_pipeline/tiktok/sync/supabase.py`: scoped layer preservation and verification; prevent stale catalogue writes from erasing richer evidence.
- `mcp-server/tools/tiktok_shared.py`, `peer_library.py` and `mcp-server/main.py`: scope checks, evidence/coverage contract, individual-comments registration and instructions.
- Existing pipeline, worker and MCP test suites: meaningful regressions described above, including the historical failures in the postmortem.
