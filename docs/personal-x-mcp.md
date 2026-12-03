# Personal X archive in Intelligence OS

The `personal-x-smoke` collector and the hosted MCP run in separate Railway
services. The collector's SQLite archive lives on its persistent `/data` volume;
that filesystem is not shared with the MCP. A private Supabase mirror makes the
collected posts readable without starting the collector or calling X on each MCP
request.

## Components

- Collector: `data-worker/personal_x_archive.py`, retained from
  `feat/personal-x-backfill` (`7f18c7732dabe5848799e15cd70909d09353ef65`).
- Mirror: `data-worker/personal_x_sync.py`. Copies accounts, posts and metric
  history from a consistent read-only SQLite snapshot. Stable keys make retries
  safe. It never deletes the archive or calls the timeline provider.
- Runtime wrapper: `data-worker/personal_x_mcp_runner.py`. Its first successful
  run mirrors existing data only, then creates `/data/.personal-x-mcp-bootstrap-v1`.
  Later runs execute the original runner unchanged and sync even after a
  collection failure, retaining a nonzero collection exit status.
- Database setup: `scripts/personal_x_archive_setup.sql`. Dedicated tables and a
  latest-metrics view are available to `service_role` only, with RLS enabled.
- MCP tools: archive status, filtered post listing and individual post detail.
  All use the existing MCP authentication. Data stays in
  `personal_x_research`, outside DocMap's semantic search and marketing tables.

Missing metrics remain missing. Returned counts include their provider and
capture timestamp. Account status exposes incomplete backfills and polling gaps;
archive coverage must not be described as a complete X history.

## Production targets

| Resource | ID / location |
| --- | --- |
| Railway project | `0c93ae76-9286-4d76-83e6-a42f16b2f65c` |
| Environment | `54bccab5-6e07-448e-a883-481465dd8a31` (`production`) |
| Collector | `cc6d3196-50fd-419a-b6c8-68d7384088f6` (`personal-x-smoke`) |
| Archive volume | `d4255ef2-2544-4fe3-b552-83d33812a727` (`personal-x-archive`) |
| Intelligence OS MCP | `8d2421d4-95bd-4d62-8f93-74e108ed8ad2` (Railway name `TikTok MCP`) |
| MCP endpoint | `https://mcp.docmap.co.uk/mcp` |

## Rollout

1. Read the collector's current `PERSONAL_X_RUNNER` and identify the actual
   SQLite filename under `/data`. Preserve its collection behavior and archive.
   Confirm the MCP's actual `SUPABASE_URL`; do not infer the database from a
   display name.
2. Apply the additive database setup to that project, check RLS and grants, and
   verify that anonymous and authenticated client roles cannot read the tables
   or view.
3. Set `PERSONAL_X_SUPABASE_URL` and
   `PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY` on the collector as references to the
   MCP service's corresponding variables. Keep values out of source, logs and
   command-line arguments.
4. Store the sync and wrapper sources as `PERSONAL_X_SYNC_SOURCE` and
   `PERSONAL_X_MCP_RUNNER`. Set the start command to
   `python -u -c "import os; exec(os.environ['PERSONAL_X_MCP_RUNNER'])"`.
   Preserve `PERSONAL_X_RUNNER`, `PERSONAL_X_COLLECTOR_SOURCE`, `PERSONAL_X_MODE`,
   the `0 17 * * *` schedule, `NEVER` restart policy and volume. Create a fresh
   source deployment (`railway redeploy --from-source`) to apply the runtime
   configuration; reusing an old deployment can retain its old runtime settings.
   Trigger one off-schedule cron run to bootstrap. Confirm a complete sync receipt
   and matching database counts before claiming availability.
5. Deploy the MCP changes on top of its observed production commit
   `e6c0b87d283bc09f72ac526e0c33da1ae21a2779`, avoiding unrelated branch changes.
6. Verify `/health`, authenticated `tools/list`, and all three personal-X tools
   against real mirrored records. Compare database counts and latest capture
   timestamps with the SQLite archive. Also check that unauthenticated MCP
   access remains denied and existing DocMap search remains scoped.

The mirror is batched rather than a transaction spanning all tables. If a sync
fails, its completed batches remain available; retry the entire mirror before
claiming that database coverage matches the source archive. Account `checked_at`
describes collection, not proof that the entire mirror completed.

## Rollback

Restore the original collector runner/start command and remove the sync-only
configuration, leaving its volume intact. Restore the prior MCP deployment.
The separate mirror tables can remain inaccessible to client roles; reverting
code does not remove them. Do not delete or move the archive volume.

## Verification status

Deployed and verified on 2026-12-03:

- Supabase project: `oewczjseteyvyvikxxaz` (DocMap), additive migration
  `personal_x_archive_mcp`. RLS and client-role denial were verified in production.
  The advisor's informational "RLS enabled, no policy" finding is expected:
  these tables deliberately have no client-role access; `service_role` bypasses RLS.
- MCP commit: `95a78c1b41eccad38c32fa72912c5212e684a71e`, pinned on
  `feat/personal-x-mcp`. Deployment: `32d5eaf4-d4ad-4fb7-a1d5-2c3c7cff4aab`.
- Collector deployment: `71b9d368-2efe-4c0a-8b35-b51ec5b0fe0f`. Successful
  bootstrap receipt: 10 accounts, 1,095 posts, 1,504 metric snapshots, exit 0.
  Production database counts match that source receipt.
- Authenticated `tools/list` exposes `get_personal_x_archive_status_tool`,
  `list_personal_x_posts_tool` and `get_personal_x_post_tool` (68 total tools).
  All three returned real archive data. A post-detail read returned post
  `2128327919437029440`, published 2026-12-03 03:18:13 UTC, with its observed
  metric timestamp and history. Unauthenticated MCP requests still return 401.
- Local checks: 32 collector/sync/wrapper tests, 26 MCP/search-isolation tests
  and two PGlite grant/retry scenarios passed.

Claude connection follow-up on 2026-12-03: requests carrying `Origin: https://claude.ai`
were rejected by the transport's empty origin allowlist even with a valid token.
`MCP_ALLOWED_ORIGINS` is now `https://claude.ai,https://chatgpt.com`; deployment
`8aebdcc7-e712-4713-9944-43241c473bab` retains the same pinned application commit.
Authenticated Claude-origin initialization, discovery of all 68 tools and a real
personal-X read passed. Missing credentials return 401; unapproved origins return
403. This is endpoint verification, not proof that the user's Claude account
supports the limited-beta Request headers option. See `mcp_team_setup.md` for
that restriction and the exact connection settings.

Before bootstrap, a run of the original collector reported a `ValueError` for
`swyx` while processing a provider response. Its prior saved data was preserved
and mirrored; its latest successful check is 2026-12-02 17:03:50 UTC. The archive
integrity check was `ok`, all ten accounts were seeded, and the other accounts
continued. This does not block archive reads. The latest bootstrap run succeeded;
it is not evidence that the provider validation issue has been repaired.
