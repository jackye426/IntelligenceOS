"""Mirror the personal X SQLite archive to private, MCP-readable Supabase tables.

Only copies already-collected public-post data. It makes no calls to X and never
changes or deletes the source archive. Safe to retry after collection or sync
failures: each batch upserts stable archive keys.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


TABLES = (
    ("accounts", "personal_x_accounts", "handle"),
    ("posts", "personal_x_posts", "id"),
    ("metrics", "personal_x_metrics", "post_id,day"),
)
MAX_BATCH_ROWS = 200
MAX_BATCH_BYTES = 900_000


class NoSyncRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _base_url(value: str) -> str:
    """Restrict the credential-bearing destination to a Supabase HTTPS origin."""
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not re.fullmatch(r"[a-z0-9-]+\.supabase\.co", parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.netloc != parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("a Supabase HTTPS project origin is required")
    return f"https://{parsed.hostname}"


def _upsert(url: str, key: str, table: str, conflict: str, payload: bytes) -> None:
    request = Request(
        f"{url}/rest/v1/{table}?{urlencode({'on_conflict': conflict})}",
        data=payload,
        method="POST",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
    )
    try:
        with build_opener(NoSyncRedirect()).open(request, timeout=45) as response:
            if response.status not in (200, 201, 204):
                raise RuntimeError(f"personal X sync HTTP {response.status}")
            # return=minimal should be empty; do not load unexpected response data.
            response.read(1024)
    except HTTPError as exc:
        # Do not print provider bodies, URLs, request headers, or credentials.
        raise RuntimeError(f"personal X sync HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("personal X sync network failure") from None


def sync_archive(path, url: str, key: str, *, send=_upsert) -> dict[str, int]:
    """Upsert a consistent read snapshot; missing/empty archives are never created.

    The destination SQL preserves newer account checks and same-day metric
    observations if an older snapshot is retried after a later one.
    """
    url = _base_url(url)
    if not isinstance(key, str) or not key.strip() or any(c in key for c in "\r\n"):
        raise ValueError("PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY is required")
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("personal X archive must be a file")
    counts: dict[str, int] = {}
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Start the snapshot before any network I/O, including across all tables.
        db.execute("SELECT count(*) FROM accounts").fetchone()
        for source, target, conflict in TABLES:
            cursor = db.execute(f"SELECT * FROM {source}")
            batch: list[bytes] = []
            size = 2
            count = 0
            for row in cursor:
                record = dict(row)
                if source == "metrics":
                    counters = json.loads(record["public_counts"])
                    if not isinstance(counters, dict) or any(
                        type(value) is not int or value < 0 for value in counters.values()
                    ):
                        raise ValueError("invalid archived metric counts")
                    record["public_counts"] = counters
                encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                if len(encoded) + 2 > MAX_BATCH_BYTES:
                    raise ValueError("archived row is too large to sync")
                if batch and (len(batch) >= MAX_BATCH_ROWS or size + len(encoded) + 1 > MAX_BATCH_BYTES):
                    send(url, key, target, conflict, b"[" + b",".join(batch) + b"]")
                    count += len(batch)
                    batch, size = [], 2
                batch.append(encoded)
                size += len(encoded) + 1
            if batch:
                send(url, key, target, conflict, b"[" + b",".join(batch) + b"]")
                count += len(batch)
            counts[source] = count
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = sync_archive(
            args.archive,
            os.environ.get("PERSONAL_X_SUPABASE_URL", ""),
            os.environ.get("PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY", ""),
        )
    except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"Personal X sync stopped: {type(exc).__name__}\n")
    print(json.dumps({"synced": result}))


if __name__ == "__main__":
    main()
