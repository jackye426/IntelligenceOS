# Surgeon content pipeline rollout

The worker enriches `endobowelsurgeon`, `drleewarren` and `robotic.endosurgeon` through a backend-only Postgres queue. Apply migrations 018, 019 and 020 before enabling the full backlog. Public metrics remain in the existing snapshot tables. Comments are fetched and reviewed through `get_peer_top_comments_tool`, without a raw-comment archive.

## Exhausted backlog repair — 2 December 2026 (UTC)

**Status: 441 of 442 accessible known posts have complete content evidence.** Four
additional Lee posts are verified deleted/restricted and remain in the inventory.
One Lee soundtrack still needs a listening review; catalogue completion is not certified.

| Account | Accessible content complete | Verified unavailable | Known inventory |
| --- | ---: | ---: | ---: |
| `endobowelsurgeon` | 11 / 11 | 0 | 11 |
| `drleewarren` | 377 / 378 | 4 | 382 |
| `robotic.endosurgeon` | 53 / 53 | 0 | 53 |

Independent SQL validates stored raw evidence and layer states, rather than counting
four completed jobs as an accessible post. All **442 accessible posts have public
metric snapshots within 48 hours**; the four unavailable Lee posts have no public
snapshot and are not assigned zero counters. The queue has **1,782 completed layers,
one transcript on retry and its one dependent component pending**, with no processing
or exhausted jobs at the final check.

| Live component | Source / deployment |
| --- | --- |
| Worker processor 2 | `81b76734ee017bd12fb325da1ea67ddd2d57bf9a`; `3330f436-43e4-447a-af2a-4eb4b6225615`, `SUCCESS` at **08:38:31 UTC** |
| MCP | `e6c0b87d283bc09f72ac526e0c33da1ae21a2779`; `354d36e0-d092-4e53-b0fa-4b94fcaadf1b`, `SUCCESS` at **08:24:29 UTC** |
| Immutable marketing package | `81a05b2b0b9900be621d98c97e912f7b0e9eb7fc` |

The **08:38:47 UTC** runtime preflight confirms full rollout, two independent
enrichment lanes, 24 jobs per lane and the five-minute cadence. The existing single
worker replica now runs in **US East**, retaining its four-vCPU/four-GB cap. The prior
European instance was removed before retries were resumed. TikTok returned `10231`
for a public Lee video from the European worker while the US source check returned
the matching public item. The US worker subsequently completed all four content layers
for that video. Migration 020 is applied with backend-only completion/recovery RPCs.

The baseline held 1,623 completed layers, 87 exhausted failures and 74 dependent
components. The failures included 52 word-alignment errors, 13 rejected speech
decodes, two timing errors, two oversized-media failures and 18 provider errors.
Processor 2 validates a fresh word-timestamped transcript against its own words,
uses verified source audio, independently decodes/counts complete PCM before VAD,
and preserves honest failure or absence outcomes. Source parsing has one bounded
locale retry with the same identity checks. Media selection uses source-advertised
TikTok playback fallbacks after failing CDN addresses and verified original AudioInfo
after a native audio download failure. It retains full resolution, the size bound,
source identity and complete decode checks. Region errors are not deletion evidence.

Exactly 87 captured failures were revision-guarded and requeued at **07:58:32 UTC**,
with prior attempts preserved. Audit `surgeon_backfill_repair` records the snapshot
and selected-manifest hashes, fix commit and protected evidence digests. No completed
job was reset. Three unavailable posts were completed through normal scoped claim,
lease and completion RPCs using independently captured strict `10204` public-page
proofs (audit `surgeon_verified_unavailable_repair`). The final deleted post retried
through the US worker after a revision-guarded scheduling adjustment of only its
three inactive raw jobs; attempts and prior errors were preserved. Audit
`surgeon_retry_schedule_repair` records that adjustment, which local PostgreSQL tests
also checked for stale replay, fencing and evidence preservation. The worker recorded
all four layers unavailable at **08:45:32 UTC**.

Validation: **471 worker tests** with PostgreSQL integration, **199 MCP tests** and
**three SQL permission checks** passed. The deployed worker commit's Python and SQL
GitHub workflows passed. Authenticated **ten-video repair readback passed at
08:41:21 UTC**, including the nine-minute Lee video (10,223 transcript characters,
136 timed segments), the recovered public video (1,419 characters, 18 segments), all
seven robotic-surgeon slides, verified speech absences and unavailable-source evidence.
The protected 1,623-layer digest remains `7425216a2ab5def8fe1e5602f5b3fd6c`; the fresh
DocMap repair baseline remains `d954210a29ea1f09a2b970ea63a317e1`.

Fresh ordinary live acceptance also passed at **08:41:21 UTC**, checking exact raw
content readback, fresh public metrics and original comment strings/likes/source URLs
for all three accounts. Returned / fetched comments were Simon **1 / 2**, Lee
**15 / 52**, and the robotic surgeon **13 / 45**. This repeated the three-account pass
at **08:28:37 UTC**. Model-counted redaction offsets were replaced by exact quoted
substrings located deterministically. A valid redaction leaving no meaningful text
omits that comment; malformed or inexact reviews still fail closed.

The one unresolved post is Lee `7529183101080161566`, a single image with the
“M83 Solitude” soundtrack. Verified complete PCM is 28.3037 seconds; VAD retains only
0.72 seconds. Multiple decodes return no reliable words or conflicting low-confidence
tokens. No transcript or speech absence was asserted. Audit
`surgeon_audio_review_required` records the diagnostic counts; the listening question
is pending. This leaves **86 of the original 87 failed raw jobs resolved**, with
73 of 74 dependent components complete. The 48-hour observation, new-post gates and
legacy DocMap timing/source review remain open.

Comments still use the separate on-demand tool: at most 150 top-level comments
fetched per selected video, full-sample review, and at most 15 returned. This repair
does not create an account-wide or exhaustive comment archive.

## Production release record — 1 December 2026

**Status:** The authenticated three-account canary passed. Full backfill is enabled;
its first startup batch finished with 23 completed layer jobs and one failed attempt
queued for retry. Independent queue counts confirm backfill beyond the canaries;
catalogue-wide completion is open.

| Release evidence | Observed result |
| --- | --- |
| Application / MCP source | `1f4649195ed990027529354841120b06e91014ad` |
| Installed immutable marketing package | `81a05b2b0b9900be621d98c97e912f7b0e9eb7fc` |
| Evidence / inventory version | `1`; migrations 018 and 019 applied |
| Authenticated canary acceptance | All three accounts passed through live MCP at **23:18:32 UTC** |
| Full rollout configuration | Accepted at **23:22:59 UTC**; `SURGEON_ENRICHMENT_ROLLOUT=full`, 24 jobs per run |
| Initial full worker deployment | `d8ae7d24-a199-4ecd-8d9f-8eff9f757ca4`, terminal `SUCCESS` at **23:24:03 UTC** |
| Final worker / MCP deployment | `4e1203e6-1c56-48e7-acc9-50e75e972e30` / `baac86d7-3ac2-4bce-93fe-8466e17870fe`, terminal `SUCCESS` at **23:44:17 / 23:43:36 UTC** |
| Runtime confirmation | `surgeon_runtime_preflight` succeeded at **23:44:43 UTC**, reporting full rollout and the application/package commits above; live MCP health reports the same application commit |
| Reconciled known inventory | **446 posts:** Simon 11, Lee 382, robotic surgeon 53; all three inventory runs reported complete current public listings |

A production queue snapshot at approximately **23:26 UTC** showed completed layer jobs
of Lee 9, Simon 9 and the robotic surgeon 8, with one additional job processing. The
remaining jobs were pending; none were in retry or failed state at that snapshot.
The 26 completions exceed the original 12 canary layer jobs, confirming that full
backfill is processing all three accounts. These are layer-job counts, not completed
post counts. Final local validation passed 262 worker tests with all Postgres integration
enabled and no skips, 148 MCP tests, 157 marketing-pipeline tests, and three SQL checks.

The first full startup drain finished at **23:27:15 UTC**: **24 attempted, 23 completed,
1 failed**. Lee video `7692816388234202398` failed component extraction with
`invalid_components_response` on attempt 1 and was queued to retry at **23:32:10 UTC**.
Its successful raw layers remain preserved. The backlog still requires a successful
retry and completion of the remaining work. The first failed component job subsequently
completed on attempt 3 at **23:45:14 UTC**; the second completed on attempt 2 at
**23:45:51 UTC**, with raw content preserved.

An independent SQL check joined both public metric snapshot views by platform,
account, owner scope and video ID: **442 of 446** known posts had a public snapshot
within 48 hours. Coverage was Simon **11/11**, robotic surgeon **53/53**, and Lee
**378/382**. The four missing Lee snapshots were independently checked with two bounded
metadata probes and TikTok's structured public-page response. TikTok reported `10204`
with `status_deleted` for `7606328197503880478` and `7670542664466468127`, and
`status_self_see` for `7531047109525540127` and `7682741960267812126`. No media or public
counters were returned. These are source-reported deletion/restriction outcomes,
not zero counts. The observations are persisted in `surgeon_public_accessibility_review`
at **23:30:34 UTC**. The recurring metrics sweep remains enabled; historical counts
for these four posts cannot be reconstructed from this observation. The sustained
freshness gate remains open during the production observation period.

The inventory preserves the original 175 stored posts and the recoverable historical
Lee seed. Its 446 known IDs are the release denominator; this does not establish that
all historical public posts have been discovered or that their enrichment is complete.

The canary used `get_peer_content_batch_tool` and `get_peer_top_comments_tool` on the
following exact videos. Each content packet returned its persisted caption, timed
transcript, opening OCR, fresh public metrics and derived components. Comments passed
full-sample privacy review before ranking; counts below are returned / fetched.

| Account | Canary video ID | Individual comments |
| --- | --- | ---: |
| `endobowelsurgeon` | `7714027087039909142` | 1 / 2 |
| `drleewarren` | `7713926429225897247` | 15 / 20 |
| `robotic.endosurgeon` | `7595185714363485462` | 15 / 45 |

Authenticated live acceptance passed for all three accounts again at **23:27:38 UTC**
after the first full drain. Simon's newly enriched existing catalogue video
`7711429459957632278` returned the evidence packet and a successfully reviewed comment
sample of 0 returned / 1 fetched. This confirms backfill readback while the separate
new-to-catalogue production gate remains open.

Earlier canary failures were retained as failures. The deployed decoder uses
faster-whisper 1.2.1 with PyAV 18.1.1; the incompatible PyAV 19 decoder call was repaired.
The worker now uses a Railway reference to the MCP server's credential. No credential
value or rejected comment text is included in this record.

Enabled content writers use the application/package versions above: the scoped queue
collector and its atomic completion RPC, plus the compatible legacy marketing sync.
Public metric capture remains in the existing snapshot path. Individual comments are
read on demand by MCP and are not stored as a raw archive. The full drain now runs
separately from these metric and comment paths.

DocMap's original 205-row caption/transcript/metadata digest was
`9a392657b60a3ed1220b63aed6f82188` and remained unchanged through the surgeon canary.
A separate targeted repair then restored timed segments on **58 of 58** existing DocMap
transcripts. After excluding only `transcript_segments` and `transcript_timing_restore`
from the repaired metadata, the same digest still matches the original baseline.
This establishes preservation of the non-timing content; the restored timings' alignment
against the original media has **not** been reverified:
`media_alignment_revalidated=false` is recorded on all 58 repairs. Of those, 38 segment
arrays exceed the legacy stored duration and one post has no stored duration. These
legacy inconsistencies require source comparison; they are not certified alignment.
Fresh surgeon canary timings passed the new timing validation. Artifact-source
provenance and manual alignment review remain open. Surgeon collectors use isolated temporary paths;
this repair does not certify the remaining DocMap backlog.

The owned timing readback passed through authenticated `get_tiktok_video_tool` at
**23:33:13 UTC**, returning 19 exact stored segments and the unchanged legacy-alignment
warning. A later peer check exposed a 52-comment review validation failure and a
127.613991-second robotic-surgeon clip with a coarse final ASR end at 129.46 seconds.
These failures remained visible. The follow-up implementation adds one full-sample
review correction within the original 30-second budget, and a word-alignment pass only
for an otherwise valid final segment whose exact words match. Its observed aligned end
was 127.46 seconds; original text, previous segments and coarse model bounds are retained.
Component extraction requests JSON and an 8,000-token budget, rejecting incomplete output.
`SURGEON_ACCEPTANCE_VIDEO_IDS` pins the three live verification targets, including the
larger Lee comment sample, so later enrichment cannot silently substitute another clip.

The initial inventory's 92 unattempted priority-100 jobs across 23 posts were reassigned
to backfill priority 50 in `surgeon_initial_backfill_priority`. Existing leases, retries
and successful content were preserved. Later discoveries retain priority 100, so the
initial catalogue cannot delay genuinely new posts behind the same priority tier.

Production confirmed the word-aligned robotic-surgeon recovery at **23:45:38 UTC**:
all 1,783 transcript characters and 24 segments were persisted, with final bounds
124.12–127.46 seconds, original 124.06–129.46 model bounds and the word-alignment marker.
The OCR job interrupted by deployment, Simon `7707965778699570454`, was reclaimed after
lease expiry and completed at **23:45:44 UTC** with lease generation 2. These are actual
production retry/restart observations, in addition to the database integration tests.

Final authenticated acceptance on the deployed `1f46491` build passed for all three
accounts at **23:48:33 UTC**. Pinned targets returned Simon **1/2**, Lee **15/52**
(`7692362968847191327`) and robotic surgeon **13/45** reviewed comments (returned/fetched).
Each review succeeded on its first attempt in that run. The exact stored caption,
timed transcript, OCR, components and fresh public metric packets matched live MCP.
Owned timing readback also passed again at **23:48:02 UTC**.

The final startup drain attempted 24 layer jobs and completed 23 at **23:48:00 UTC**.
One additional robotic-surgeon transcript, `7600510473791950102`, remains on bounded
retry because the aligned words do not match the original segment text. That unresolved
case is retained as `word_alignment_text_mismatch`; no substitute words or timestamps
were published. Full backfill and its source-review acceptance remain open.

Still required before completion:

- Finish and independently count every durable content layer across the 446 known IDs;
  explain inaccessible posts and unresolved failures separately.
- Verify inventory-wide public metric freshness, including older videos and Lee's gaps.
- Observe one genuinely new-to-catalogue video per account completing the automatic path.
- Observe two normal discovery cycles and 48 hours of production queue operation.
- Manually compare three varied source clips per surgeon, and verify restored DocMap
  timing alignment/provenance separately.

## Acceleration — 2 December 2026 (UTC)

**Status:** Deployed and processing with two workers on the five-minute configuration.
Worker application `3c3c525a676809b63270d62848931a4d13bf2abd` reached terminal `SUCCESS`
in deployment `65fc1d6d-2b97-4930-9fd2-925e685e0847` at **01:09:22 UTC**. MCP and the
immutable marketing package remain on the compatible versions recorded above.

Runtime preflight at **01:09:46 UTC** confirmed two workers, a five-minute drain interval
and 24 jobs per worker. Overlapping leases with two distinct owners were observed in
production. The first parallel batch finished at **01:13:13 UTC**: 48 attempted,
47 completed, one content-quality failure queued for retry, and zero worker failures.
Its lanes attempted 24 jobs each, completing 23 and 24 respectively. Elapsed batch
time was **201.857 seconds**. Independent SQL then counted 175 completed layer jobs,
1,607 pending and two retries, with no exhausted jobs. The service limit is 4 vCPU / 4 GB.
All 286 worker tests, including real PostgreSQL parallel drains, passed; Python CI is green.

The first normal five-minute scheduled pool claimed work at **01:15:00.922 UTC**,
after the startup pool had finished. Two new owners held simultaneous leases at
01:15:08, confirming both the cron trigger and the bounded pool without overlap.
At that release snapshot, all 11 Simon posts had completed their four content layers;
Lee had 16/382 complete and the robotic surgeon 15/53. Full catalogue sign-off remains open.

Four measured 24-attempt drains took approximately 3–5 minutes. Their mean drain span
was 3.4 minutes, leaving about 89% of the previous 30-minute interval outside a drain.
This is scheduler occupancy, rather than a measurement of CPU utilisation.

The accelerated design keeps one Railway `Data-worker` service replica and its sole
scheduler, with a pool of two enrichment workers inside that process. Each worker
uses its own database client and claim owner. Atomic database claims and lease-generation
checks continue to fence writes and prevent duplicate ownership.

| Setting | Deployed value |
| --- | --- |
| `SURGEON_WORKERS` | `2` |
| `SURGEON_MAX_JOBS_PER_RUN` | `24` **per worker**, up to 48 layer jobs per batch |
| Drain schedule | UTC cron `*/5`; every five minutes |
| Batch deadline | One shared 15-minute deadline across both workers |
| Scheduler overlap | `coalesce=True`, `max_instances=1`; one drain pool at a time |
| `WHISPER_CPU_THREADS` | `2` per ASR process; up to four configured ASR threads across the two workers |
| Railway service replicas | `1` |

A dedicated drain lock protects the worker pool. Inventory, full-inventory metrics,
live verification and health checks use a separate control lock so a busy drain does
not hold their lock. A drain that reaches its deadline defers remaining work with its
queue state preserved. Scheduler coalescing and the single-instance limit keep delayed
or overlapping triggers from creating additional pools.

Production verification must confirm the deployed application commit and these settings,
two distinct worker lanes making durable progress, the 48-attempt ceiling and shared
deadline, and continued control-job execution. Record observed throughput, CPU/memory
use and failure rates before estimating completion. Catalogue-wide content completion,
sustained metric freshness, new-post proof, manual source review and the 48-hour
observation period remain open.

## Original comments for model analysis — 2 December 2026 (UTC)

The registered tool is `get_peer_top_comments_tool(account, video_id, limit=15)`.
It returns individual original comment wording in `comments[].text`, with likes,
creation time when observed, redaction flag and source-video URL. It supports
`endobowelsurgeon`, `drleewarren` and `robotic.endosurgeon`. Comments are fetched on
demand for a selected video; `get_peer_content_batch_tool` does not include them.
The older `get_peer_comments_tool` returns historical summaries only.

MCP commit `ec10f3920ac827534b4edf476f386b5839c38c92`, deployed in
`f118782d-d925-4b62-853b-f9bcc7c145b4` at **07:08:17 UTC**, makes that routing explicit
in both tool descriptions and server instructions. Audience-comment analysis must
use the original-comment tool rather than substitute historical summaries. All
150 MCP tests passed, including actual registry/schema guidance checks.

Allowed wording is preserved except narrow identifying-detail redactions. Private
health disclosures are excluded. The tool reviews the entire fetched sample before
ranking up to 15 eligible comments; it does not generate sentiment or theme summaries.
No usernames, replies or bulk raw-comment archive are returned or retained. Fetch or
review failures return no comment text and an explicit failure status.

A fresh check at **07:10:59 UTC** returned original text for Simon and the robotic
surgeon, but the Lee 52-comment sample exhausted the review deadline and returned no
text. The follow-up collector reviews chunks of at most 25 comments concurrently,
with at most three judge requests across the MCP process. All chunks and their
controlled retries share the original 30-second review deadline and 90-second total
request budget. Every chunk must validate before any text is released; likes ranking
then uses the whole sample and original source order. The 60,000-character sample
budget and all privacy rules remain in force. All 162 MCP tests passed, including
52/150-comment coverage, global concurrency bounds, deadline and fail-closed cases.

That follow-up is live on MCP commit `4c5e1b8b36eb686f9c52b15435d1ac9b1c21cb29`,
deployment `83da241a-1148-47b6-8a98-dcf9bbfc47ac`, terminal `SUCCESS` at **07:21:29 UTC**.
Authenticated live calls passed at **07:23:42 UTC**, validating nonempty individual
text, likes and matching source URLs for every returned item:

| Account | Verified video | Returned / fetched comments |
| --- | --- | ---: |
| `endobowelsurgeon` | `7714027087039909142` | 1 / 2 |
| `drleewarren` | `7692362968847191327` | 15 / 52 |
| `robotic.endosurgeon` | `7595185714363485462` | 15 / 45 |

All three reviews succeeded without correction retries in that run. This proves
original comment text is delivered through the live MCP for each account, rather
than merely confirming a tool name, a summary or a successful zero-comment response.

Separate from comment availability, the content backfill is blocked as of **07:05 UTC**:
372/446 posts have all four stored content layers complete (Simon 11/11, Lee 318/382,
robotic surgeon 43/53). There are 87 exhausted layer jobs and 74 unattempted component
jobs whose raw dependencies failed, with no runnable work. Of the exhausted failures,
52 concern word alignment, 13 speech-quality rejection, two transcript timing, two
media size and 18 provider failures across six videos. Four source restrictions were
already verified; the other two provider cases require classification. These need
cause-specific repair and targeted requeueing; additional workers alone cannot close them.

## Deployment order

1. Apply the additive migration and verify backend-only grants and RLS.
2. Deploy MCP, including the evidence reader and individual-comments tool. `/health` reports `surgeon_evidence_contract=1` and the application commit.
3. Deploy the worker with the tested immutable marketing package pin and `SURGEON_ENRICHMENT_ROLLOUT=off`.
4. Record a scoped snapshot of the target content rows and the DocMap baseline before first enrichment writes. Retain it in restricted deployment artifacts, outside Git. Compare DocMap after the canary. Restore only targeted evidence layers if needed; preserve metric snapshots.
5. Set `SURGEON_ENRICHMENT_ROLLOUT=canary` and `SURGEON_CANARY_VIDEO_IDS` to a comma-separated list containing one suitable known video per surgeon. The queue only leases those IDs. Start with `SURGEON_MAX_JOBS_PER_RUN=6`; successful raw jobs precede component extraction.
6. Observe `surgeon_live_mcp_acceptance` records. Each account needs a captioned, speaking, opening-text clip with component evidence and successful individual-comment readback. A zero-comment result is valid only after successful fetching. A failed fetch/review is a failed gate.
7. Set `SURGEON_ENRICHMENT_ROLLOUT=full` only after all three live integration checks pass. Reconcile the historical seed and complete public listings, then drain all accessible known IDs. Keep the 48-hour production observation and new-video checks in the implementation plan open until observed.

`RUN_SURGEON_ON_START=true` runs inventory, one bounded drain, and live verification during worker startup. The default is false. `SURGEON_MCP_BASE_URL` defaults to `https://mcp.docmap.co.uk`; the worker reads its existing `MCP_AUTH_TOKEN` binding and never logs its value. No token needs to be copied into a command or document.

After initial reconciliation, `SURGEON_INVENTORY_ON_START=false` lets a restart resume queued work immediately; the daily discovery job continues normally. Bind the worker's `MCP_AUTH_TOKEN` to `${{TikTok MCP.MCP_AUTH_TOKEN}}` so its authenticated checks use the deployed reader's credential without copying a secret.

The immutable marketing package pins faster-whisper 1.2.1 with PyAV 18.1.1. PyAV 19 removed `metadata_errors`, which that Whisper decoder still uses. CI runs a real PCM decoding regression test with the production media dependencies. Model initialization and inference failures have separate safe diagnostic codes.

## Scheduled jobs

The scheduler explicitly uses UTC. Inventory runs at 08:30 UTC daily; full-inventory metrics run at minute 45 hourly; authenticated live checks run at 10:15 UTC daily. The drain runs on `*/5` with two workers, scheduler coalescing and `max_instances=1`. A dedicated drain lock and separate control lock keep enrichment from holding the inventory/metrics/verification/health lock. Every outcome is persisted in `data_ingestion_runs`.

From the worker environment, the equivalent operator commands are:

```sh
python surgeon_pipeline.py inventory
python surgeon_pipeline.py drain --max-jobs 6 --video-id VIDEO_ID
python surgeon_pipeline.py metrics
```

The inventory preserves known IDs when listing fails, never prunes, and bootstraps 262 historical Lee IDs from the committed catalogue. Listing completeness and known IDs absent from the current listing are recorded explicitly. Genuine provider failures stay unresolved, rather than becoming claims of removed videos or absent content.

## Verification queries

```sql
select account_handle, layer, status, count(*)
from public.surgeon_content_enrichment_jobs
group by 1, 2, 3 order by 1, 2, 3;

select job_name, status, finished_at, metadata
from public.data_ingestion_runs
where job_name in ('surgeon_content_inventory', 'surgeon_content_enrichment',
                   'surgeon_inventory_metrics', 'surgeon_live_mcp_acceptance')
order by finished_at desc limit 20;
```

Content responses retain the existing caption/transcript/OCR fields and add `enrichment.layers` for provenance and outcomes. A completed job means atomic persistence and readback succeeded. Failed or exhausted jobs remain visible. The comments tool returns fetched/eligible/returned counts, observed time, source URL, and whether its bounded sample exhausted the source; it ranks eligible comments after reviewing the whole observed sample.

Photo posts use `ocr_scope=photo_slides` and `ocr_coordinate=slide_index`. Every observed slide must be processed, up to the provider's supported 35-slide cap. A music track may supply audio transcription, but neither its duration nor its timestamps describe the presentation timing of the slides. A missing video stream is not treated as an empty photo post.

## Pause and recovery

Set `SURGEON_ENRICHMENT_ROLLOUT=off` to pause the new jobs while existing metric capture continues. Jobs, lease generations and successful evidence remain in Postgres. Expired leases can be reclaimed; an old worker cannot publish after a replacement takes over. Temporary media is deleted even when the collector deadline kills its process group.

Do not redeploy the old unscoped marketing writer. The database guard preserves queue-owned evidence against stale catalogue updates, and the current legacy writer also uses scoped optimistic writes. Diagnose `last_error_type` and retry state before requeueing failures; never reset all completed jobs to pending as a recovery shortcut.

## Local verification

```sh
cd data-worker
ENRICHMENT_TEST_DSN=postgresql://postgres:PASSWORD@127.0.0.1:55432/postgres python -m pytest tests -q
cd ../marketing-pipeline
python -m pytest tests -q
cd ../mcp-server
python -m pytest tests -q
```

The database test connection must point to a disposable local or CI Postgres administrator database. Tests create and remove isolated databases and must never use a production connection.
