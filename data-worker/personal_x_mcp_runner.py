"""Preserve the Railway collector runner and publish its archive for MCP reads.

The first successful execution only mirrors the existing archive. A durable
marker records that bootstrap, so the next scheduled execution collects as
before and then mirrors even when collection reports a partial failure.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import types


ARCHIVE = Path("/data/personal-x.sqlite")
BOOTSTRAP_MARKER = ".personal-x-mcp-bootstrap-v1"


def _sync_from_source(path, url, key, source):
    module = types.ModuleType("personal_x_sync")
    exec(compile(source, "personal_x_sync.py", "exec"), module.__dict__)
    return module.sync_archive(path, url, key)


def run(*, archive=ARCHIVE, environ=None, sync=None, mount_check=os.path.ismount, emit=print):
    """Return the collector/sync exit status without changing its runtime code."""
    env = os.environ if environ is None else environ
    archive = Path(archive)
    marker = archive.parent / BOOTSTRAP_MARKER
    if not mount_check(str(archive.parent)):
        emit("PERSONAL_X_MCP_ERROR persistent mount missing", flush=True)
        return 1

    bootstrap = not marker.is_file()
    collector_exit = 0
    if not bootstrap:
        # The original runner defines paced() with module globals. A single
        # namespace for globals and locals is required to preserve that behavior.
        namespace = {"__name__": "personal_x_original_runner"}
        try:
            exec(compile(env["PERSONAL_X_RUNNER"], "personal_x_original_runner.py", "exec"), namespace)
        except SystemExit as exc:
            collector_exit = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
        except Exception as exc:
            collector_exit = 1
            emit("PERSONAL_X_MCP_COLLECTION_ERROR " + type(exc).__name__, flush=True)

    try:
        if sync is None:
            counts = _sync_from_source(
                archive,
                env.get("PERSONAL_X_SUPABASE_URL", ""),
                env.get("PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY", ""),
                env["PERSONAL_X_SYNC_SOURCE"],
            )
        else:
            counts = sync(
                archive,
                env.get("PERSONAL_X_SUPABASE_URL", ""),
                env.get("PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY", ""),
            )
        if bootstrap:
            # File creation is atomic and happens only after all batches succeed.
            # A crash before this retries only the idempotent mirror, never X.
            marker.touch(mode=0o600, exist_ok=True)
        emit("PERSONAL_X_MCP_SYNC " + json.dumps({
            "mode": "bootstrap" if bootstrap else "scheduled",
            "synced": counts,
            "collector_exit": collector_exit,
        }), flush=True)
    except Exception as exc:
        emit("PERSONAL_X_MCP_SYNC_ERROR " + type(exc).__name__, flush=True)
        return collector_exit or 1
    return collector_exit


if __name__ == "__main__":
    raise SystemExit(run())
