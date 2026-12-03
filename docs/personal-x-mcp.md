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
4. Run `sync_archive(archive_path, url, key)` once against the existing archive
   without collecting new posts. Append the same sync to the current daily
   runner. Preserve the `0 17 * * *` schedule, `NEVER` restart policy and volume.
   A collection error must still be reported even if syncing older data succeeds.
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

Prepared for rollout; no production schema, collector or MCP changes have been
applied yet. Direct Railway sign-in is needed to inspect the current runner,
identify the database and bootstrap and verify the live archive safely.
