# Surgeon content pipeline rollout

The worker enriches `endobowelsurgeon`, `drleewarren` and `robotic.endosurgeon` through a backend-only Postgres queue. Apply `sql/018_surgeon_content_enrichment.sql` and `sql/019_surgeon_photo_slide_evidence.sql` before enabling the full backlog. Public metrics remain in the existing snapshot tables. Comments are fetched and reviewed through `get_peer_top_comments_tool`, without a raw-comment archive.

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

The scheduler explicitly uses UTC. Inventory runs at 08:30 UTC daily; the bounded drain runs every 30 minutes; full-inventory metrics run at minute 45 hourly; authenticated live checks run at 10:15 UTC daily. These jobs use a separate lock from the existing public metric jobs. Every outcome is persisted in `data_ingestion_runs`.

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
