"""Bounded, durable public-content enrichment for the three surgeon libraries.

Progress and evidence live in Postgres. Local media exists only in the isolated
collector subprocess. No whole-catalogue sync, pruning or peer embeddings.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid
from tempfile import TemporaryDirectory

from social_metrics import observations, owner_scope_for, write_snapshot, tiktok_uploader_handle

ACCOUNTS = ("endobowelsurgeon", "drleewarren", "robotic.endosurgeon")
ROOT = Path(__file__).resolve().parent
POST_COLUMNS = "id,platform,platform_post_id,account_handle,owner_scope,post_url,posted_at,caption,transcript,metadata,updated_at"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _identity(handle, video_id):
    if handle not in ACCOUNTS or not re.fullmatch(r"[0-9]{5,25}", str(video_id)):
        raise ValueError("invalid surgeon video identity")
    return {"platform": "tiktok", "account_handle": handle,
            "owner_scope": owner_scope_for("tiktok", handle), "platform_post_id": str(video_id)}


def _canonical(handle, video_id):
    _identity(handle, video_id)
    return f"https://www.tiktok.com/@{handle}/video/{video_id}"


def catalogue_rows(client, handle):
    if handle not in ACCOUNTS:
        raise ValueError("unapproved account")
    rows = []
    while True:
        page = (client.table("content_posts").select(POST_COLUMNS).eq("platform", "tiktok")
                .eq("account_handle", handle).eq("owner_scope", f"peer:{handle}")
                .order("platform_post_id").range(len(rows), len(rows) + 999).execute().data or [])
        for row in page:
            identity = _identity(handle, row["platform_post_id"])
            if any(row.get(k) != v for k, v in identity.items()) or row.get("post_url") != _canonical(handle, row["platform_post_id"]):
                raise ValueError("catalogue identity mismatch")
        rows.extend(page)
        if len(page) < 1000:
            return rows


def _ensure_post(client, handle, video_id, posted_at=None):
    identity = _identity(handle, video_id)
    # Query by globally unique platform/id first to reject ownership conflicts.
    rows = (client.table("content_posts").select(POST_COLUMNS).eq("platform", "tiktok")
            .eq("platform_post_id", str(video_id)).limit(2).execute().data or [])
    if rows:
        if len(rows) != 1 or any(rows[0].get(k) != v for k, v in identity.items()):
            raise ValueError("existing post ownership conflict")
        if rows[0].get("post_url") != _canonical(handle, video_id):
            raise ValueError("existing post URL conflict")
        return rows[0]
    payload = {**identity, "post_url": _canonical(handle, video_id), "posted_at": posted_at,
               "metrics": {}, "metadata": {"source": "surgeon_inventory", "is_catalog_stub": True}}
    saved = client.table("content_posts").insert(payload).execute().data or []
    if len(saved) != 1:
        raise RuntimeError("catalogue insert was not verified")
    return saved[0]


def _yt_json(url, *, catalogue=False, max_posts=5000):
    command = [sys.executable, "-m", "yt_dlp", "--compat-options", "no-certifi", "--ignore-config", "--no-warnings",
               "--socket-timeout", "20", "--retries", "0", "--dump-single-json"]
    command += (["--flat-playlist", "--playlist-end", str(max_posts + 1)] if catalogue
                else ["--no-playlist", "--skip-download"])
    result = subprocess.run([*command, url], check=True, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=180 if catalogue else 60)
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise ValueError("invalid provider payload")
    return payload


def fetch_catalogue(handle):
    if handle not in ACCOUNTS:
        raise ValueError("unapproved account")
    payload = _yt_json(f"https://www.tiktok.com/@{handle}", catalogue=True)
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("empty or incomplete provider listing")
    uploader = tiktok_uploader_handle(payload)
    if uploader and uploader != handle:
        raise ValueError("provider owner mismatch")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("partial provider listing")
        video_id = str(entry.get("id") or "")
        expected = _canonical(handle, video_id)
        url = str(entry.get("webpage_url") or entry.get("url") or "")
        if url.startswith("http") and url.split("?", 1)[0].rstrip("/") != expected:
            raise ValueError("provider video owner mismatch")
        if not uploader and not url.startswith(expected):
            raise ValueError("unverified catalogue owner")
    expected_count = payload.get("playlist_count")
    complete = len(entries) <= 5000 and (not isinstance(expected_count, int) or expected_count <= len(entries))
    return entries[:5000], complete


def _record_run(client, name, metadata, *, status, seen=0, updated=0):
    row = {"job_name": name, "status": status, "metadata": metadata,
           "rows_seen": seen, "rows_updated": updated, "finished_at": _now()}
    result = client.table("data_ingestion_runs").insert(row).execute().data or []
    if len(result) != 1:
        raise RuntimeError("run record not saved")


def _reconcile_accounts(client, *, fetcher=fetch_catalogue, accounts=ACCOUNTS, seed_path=None):
    from enrichment_queue import enqueue_inventory, enqueue_post

    seed = json.loads(Path(seed_path or ROOT / "data/surgeon_inventory_seed.json").read_text())
    results = {}
    for handle in accounts:
        if handle not in ACCOUNTS:
            raise ValueError("unapproved account")
        before = catalogue_rows(client, handle)
        historical = seed.get("accounts", {}).get(handle, [])
        for row in historical:
            _ensure_post(client, handle, row["video_id"], row.get("posted_at"))
        known_before_discovery = {r["platform_post_id"] for r in before} | {r["video_id"] for r in historical}
        # Existing evidence must remain processable even during provider outages.
        enqueue_inventory(client, handle)
        observed, complete, error_type = [], False, None
        try:
            entries, complete = fetcher(handle)
            for entry in entries:
                video_id = str(entry["id"])
                posted_at = None
                timestamp = entry.get("timestamp")
                if type(timestamp) is int and 0 < timestamp < 4102444800:
                    posted_at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
                saved = _ensure_post(client, handle, video_id, posted_at)
                if video_id not in known_before_discovery:
                    enqueue_post(client, saved["id"], priority=100)
                observed.append(video_id)
            captured = _now()
            for observation in observations("tiktok", handle, entries):
                write_snapshot(client, "tiktok", handle, observation, captured)
        except Exception as exc:
            error_type = type(exc).__name__
            complete = False
        enqueue_inventory(client, handle)
        after = catalogue_rows(client, handle)
        after_ids = {r["platform_post_id"] for r in after}
        metadata = {"account": handle, "owner_scope": f"peer:{handle}", "evidence_version": 1,
                    "known_ids": sorted(after_ids), "observed_ids": sorted(set(observed)),
                    "known_not_in_listing": sorted(after_ids - set(observed)),
                    "listing_complete": complete, "historical_seed_sha256": seed.get("source_sha256"),
                    "error_type": error_type}
        _record_run(client, "surgeon_content_inventory", metadata,
                    status="success" if complete else "failed", seen=len(after), updated=len(after) - len(before))
        results[handle] = {"status": "ok" if complete else "incomplete", "known": len(after),
                           "observed": len(observed), "listing_complete": complete, "error_type": error_type}
    return results


def reconcile_inventory(client, *, fetcher=fetch_catalogue, accounts=ACCOUNTS, seed_path=None):
    outcomes = {}
    for account in accounts:
        if account not in ACCOUNTS:
            raise ValueError("unapproved account")
        try:
            outcomes.update(_reconcile_accounts(client, fetcher=fetcher, accounts=(account,), seed_path=seed_path))
        except Exception as exc:
            outcomes[account] = {"status": "failed", "error_type": type(exc).__name__}
    return outcomes


class CollectorFailedError(RuntimeError):
    def __init__(self, error_type):
        self.error_type = error_type
        super().__init__(error_type)


def collect_in_child(post, layer, *, timeout=480):
    # Parent owns cleanup even when a child is killed at its hard deadline.
    with TemporaryDirectory(prefix="surgeon-collector-") as work:
        with subprocess.Popen([sys.executable, str(ROOT / "peer_enrichment_collect.py"), "--collect", layer],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**os.environ, "TMPDIR": work}, start_new_session=True) as process:
            try:
                output, _ = process.communicate(json.dumps({"post": post, "layer": layer}).encode(), timeout=timeout)
            except subprocess.TimeoutExpired:
                # Terminate yt-dlp/ffmpeg descendants before removing temporary media.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise
            run = subprocess.CompletedProcess(process.args, process.returncode, stdout=output)
    try:
        result = json.loads(run.stdout)
    except (ValueError, UnicodeError):
        raise RuntimeError("invalid collector result") from None
    if run.returncode or not isinstance(result, dict) or "error" in result:
        reason = ((result.get("error") or {}).get("reason") if isinstance(result, dict) else None)
        reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,59}", reason) else "collector_failed"
        raise CollectorFailedError(reason)
    return result


def _drain_content_lane(client, result, *, max_jobs, started, deadline_seconds,
                        video_ids, collect, clock):
    """Claim one job immediately before collecting; never prefetch leased work."""
    from enrichment_queue import claim_jobs, complete_job, fail_job
    for _ in range(max_jobs):
        remaining = deadline_seconds - (clock() - started)
        if remaining < 30:
            result["stop_reason"] = "deadline"
            break
        jobs = claim_jobs(client, result["owner"], limit=1, lease_seconds=900, video_ids=video_ids)
        if not jobs:
            result["stop_reason"] = "queue_empty"
            break
        job = jobs[0]
        result["attempted"] += 1
        try:
            query = client.table("content_posts").select(POST_COLUMNS).eq("id", job["content_post_id"])
            for field, value in _identity(job["account_handle"], job["platform_post_id"]).items():
                query = query.eq(field, value)
            rows = query.limit(2).execute().data or []
            if len(rows) != 1:
                raise ValueError("no scoped source row")
            remaining = deadline_seconds - (clock() - started)
            if remaining <= 10:
                raise TimeoutError("enrichment batch deadline reached")
            evidence = collect(rows[0], job["layer"], timeout=max(1, min(480, int(remaining) - 10)))
            complete_job(client, job, evidence)
            result["completed"] += 1
        except Exception as exc:
            result["failed"] += 1
            try:
                fail_job(client, job, getattr(exc, "error_type", type(exc).__name__))
            except Exception:
                # Expired claims are recovered by the next drain; never publish late.
                pass
    if result["failed"]:
        result["status"] = "failed"


def drain_content(client, *, max_jobs=6, deadline_seconds=900, video_ids=None,
                  collect=collect_in_child, clock=time.monotonic, workers=1, client_factory=None):
    """Drain up to 24 layer jobs per lane, with at most two independent clients.

    Both lanes share the batch's wall-clock deadline. The caller's client is
    reserved for the single aggregate audit when a worker factory is used.
    The default one-lane call retains its original client and ownership.
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    if type(workers) is not int or workers < 1:
        raise ValueError("workers must be a positive integer")
    workers = min(workers, 2)
    max_jobs = max(0, min(max_jobs, 24))
    deadline_seconds = max(0, min(deadline_seconds, 900))
    started = clock()
    factory = client_factory
    if workers > 1 and factory is None:
        from common.supabase_client import create_worker_client
        factory = create_worker_client
    client_lock, owned_clients = Lock(), []

    def run_lane(index):
        result = {"lane": index, "owner": f"surgeon-worker-{uuid.uuid4()}",
                  "status": "ok", "attempted": 0, "completed": 0, "failed": 0,
                  "worker_failed": 0, "stop_reason": "job_limit"}
        lane_client, owned = client, False
        try:
            if factory is not None:
                # Factory invocation belongs inside the lane, never on the
                # scheduler thread. Keep references alive to detect reuse.
                lane_client = factory()
                with client_lock:
                    if lane_client is client or any(lane_client is previous for previous in owned_clients):
                        raise ValueError("each enrichment lane requires an independent client")
                    owned_clients.append(lane_client)
                    owned = True
            _drain_content_lane(lane_client, result, max_jobs=max_jobs, started=started,
                                deadline_seconds=deadline_seconds, video_ids=video_ids,
                                collect=collect, clock=clock)
        except Exception as exc:
            result.update(status="failed", worker_failed=1, stop_reason="worker_failure")
            error_type = type(exc).__name__
            result["error_type"] = (error_type if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", error_type)
                                    else "WorkerError")
        finally:
            if owned:
                try:
                    from common.supabase_client import close_worker_client
                    close_worker_client(lane_client)
                except Exception:
                    # Closing a lane's private transport must not discard
                    # already acknowledged queue progress or expose errors.
                    pass
            result["elapsed_seconds"] = round(max(0, clock() - started), 3)
        return result

    if workers == 1:
        lanes = [run_lane(1)]
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="surgeon-drain") as executor:
            futures = [executor.submit(run_lane, index + 1) for index in range(workers)]
            lanes = [future.result() for future in futures]
    result = {"status": "failed" if any(lane["status"] == "failed" for lane in lanes) else "ok",
              "workers": workers, "attempted": sum(lane["attempted"] for lane in lanes),
              "completed": sum(lane["completed"] for lane in lanes),
              "failed": sum(lane["failed"] for lane in lanes),
              "worker_failures": sum(lane["worker_failed"] for lane in lanes),
              "elapsed_seconds": round(max(0, clock() - started), 3), "lanes": lanes}
    result["total_attempted"] = result["attempted"]
    _record_run(client, "surgeon_content_enrichment", result, status="success" if result["status"] == "ok" else "failed",
                seen=result["attempted"], updated=result["completed"])
    return result


def refresh_catalogue_metrics(client, *, max_posts=60, deadline_seconds=600, fetcher=None, clock=time.monotonic):
    """Repair/refresh the saved inventory, independently of the latest-80 listing."""
    fetcher = fetcher or (lambda handle, vid: _yt_json(_canonical(handle, vid)))
    started, pending = clock(), []
    # Failed old IDs must not occupy the same first page forever. A small audit
    # history provides a four-hour attempt cooldown without changing evidence.
    recent = (client.table("data_ingestion_runs").select("metadata,finished_at")
              .eq("job_name", "surgeon_inventory_metrics").order("finished_at", desc=True).limit(24).execute().data or [])
    cooldown = set()
    for run in recent:
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(run["finished_at"].replace("Z", "+00:00"))).total_seconds()
            if 0 <= age < 4 * 3600:
                cooldown.update((run.get("metadata") or {}).get("attempted_ids") or [])
        except (KeyError, ValueError, TypeError):
            continue
    for handle in ACCOUNTS:
        view = "latest_social_metric_snapshots" if handle == "endobowelsurgeon" else "latest_public_tiktok_peer_metrics"
        posts = catalogue_rows(client, handle)
        snapshots = {}
        for offset in range(0, len(posts), 100):
            ids = [r["platform_post_id"] for r in posts[offset:offset + 100]]
            values = (client.table(view).select("platform_post_id,captured_at").eq("platform", "tiktok")
                      .eq("account_handle", handle).eq("owner_scope", f"peer:{handle}").eq("source", "yt_dlp")
                      .in_("platform_post_id", ids).execute().data or [])
            snapshots.update({r["platform_post_id"]: r["captured_at"] for r in values})
        for row in posts:
            if f"{handle}:{row['platform_post_id']}" in cooldown:
                continue
            captured = snapshots.get(row["platform_post_id"])
            if captured:
                try:
                    timestamp = datetime.fromisoformat(captured.replace("Z", "+00:00"))
                    age = (datetime.now(timezone.utc) - timestamp).total_seconds()
                    if 0 <= age < 24 * 3600:
                        continue
                except (ValueError, TypeError, AttributeError):
                    captured = None
            pending.append((captured or "", handle, row["platform_post_id"]))
    result = {"status": "ok", "attempted": 0, "saved": 0, "failed": 0, "remaining": len(pending), "attempted_ids": []}
    for _, handle, video_id in sorted(pending)[:max(0, min(max_posts, 180))]:
        if clock() - started >= deadline_seconds:
            break
        result["attempted"] += 1
        result["attempted_ids"].append(f"{handle}:{video_id}")
        try:
            payload = fetcher(handle, video_id)
            uploader = tiktok_uploader_handle(payload)
            if uploader and uploader != handle:
                raise ValueError("metric owner mismatch")
            if str(payload.get("id")) != video_id or payload.get("webpage_url") != _canonical(handle, video_id):
                raise ValueError("metric source mismatch")
            rows = list(observations("tiktok", handle, [payload]))
            if len(rows) != 1:
                raise ValueError("no observed public metrics")
            write_snapshot(client, "tiktok", handle, rows[0], _now())
            result["saved"] += 1
        except Exception:
            result["failed"] += 1
    result["remaining"] -= result["saved"]
    if result["failed"]:
        result["status"] = "failed"
    _record_run(client, "surgeon_inventory_metrics", result,
                status="success" if not result["failed"] else "failed", seen=result["attempted"], updated=result["saved"])
    return result


def queue_health(client):
    """Persist per-account coverage/age signals for operations and release checks."""
    from enrichment_queue import TABLE
    summary = {}
    overall = "ok"
    for handle in ACCOUNTS:
        counts, oldest, oldest_new, offset = {}, 0, 0, 0
        while True:
            rows = (client.table(TABLE).select("status,priority,created_at,last_error_type")
                    .eq("account_handle", handle).eq("owner_scope", f"peer:{handle}")
                    .order("id").range(offset, offset + 999).execute().data or [])
            for row in rows:
                counts[row["status"]] = counts.get(row["status"], 0) + 1
                if row["status"] in {"pending", "retry", "processing"}:
                    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                    age = max(0, int((datetime.now(timezone.utc) - created).total_seconds()))
                    oldest = max(oldest, age)
                    if row["priority"] == 100:
                        oldest_new = max(oldest_new, age)
            offset += len(rows)
            if len(rows) < 1000:
                break
        failed = counts.get("failed", 0)
        status = "failed" if failed or oldest_new > 24 * 3600 else "ok"
        summary[handle] = {"status": status, "job_counts": counts, "oldest_pending_seconds": oldest,
                           "oldest_new_pending_seconds": oldest_new, "failed_jobs": failed}
        if status == "failed":
            overall = "failed"
    result = {"status": overall, "accounts": summary}
    _record_run(client, "surgeon_content_health", result, status="success" if overall == "ok" else "failed")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inventory", "drain", "metrics", "health"))
    parser.add_argument("--max-jobs", type=int, default=6)
    parser.add_argument("--video-id", action="append", dest="video_ids")
    args = parser.parse_args()
    from common.supabase_client import get_client
    client = get_client()
    if args.command == "inventory":
        result = reconcile_inventory(client)
        ok = all(r["status"] == "ok" for r in result.values())
    elif args.command == "metrics":
        result = refresh_catalogue_metrics(client)
        ok = result["status"] == "ok"
    elif args.command == "health":
        result = queue_health(client)
        ok = result["status"] == "ok"
    else:
        result = drain_content(client, max_jobs=args.max_jobs, video_ids=args.video_ids)
        ok = result["status"] == "ok"
    print(json.dumps(result))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
