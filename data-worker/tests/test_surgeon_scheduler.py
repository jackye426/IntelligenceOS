"""A bounded drain must leave room for discovery, metrics and health checks."""
from datetime import datetime, timezone
from threading import Event, Thread

from apscheduler.schedulers.background import BackgroundScheduler
import pytest

import surgeon_pipeline as pipeline


@pytest.fixture
def worker(monkeypatch, tmp_path):
    import importlib
    # Import the real scheduler without creating production /app data paths.
    for name in ("MARKETING_DATA_DIR", "MARKETING_INSTAGRAM_DATA_DIR", "HF_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.setenv("WHISPER_MODEL", "small")
    return importlib.import_module("main")


def test_five_minute_drain_is_coalesced_and_cannot_start_overlapping_pools(worker):
    scheduler = BackgroundScheduler(timezone="UTC")
    worker._register_surgeon_jobs(scheduler)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == {f"surgeon_{kind}" for kind in ("inventory", "drain", "metrics", "verify", "health")}
    drain = jobs["surgeon_drain"]
    reference = datetime(2026, 12, 2, 0, 1, tzinfo=timezone.utc)
    first = drain.trigger.get_next_fire_time(None, reference)
    assert first == reference.replace(minute=5)
    assert drain.trigger.get_next_fire_time(first, first) == reference.replace(minute=10)
    assert all(job.max_instances == 1 and job.coalesce for job in jobs.values())
    assert jobs["surgeon_metrics"].trigger.get_next_fire_time(None, reference).minute == 45
    assert jobs["surgeon_inventory"].trigger.get_next_fire_time(None, reference).hour == 8


def test_metrics_can_run_during_drain_but_another_drain_is_skipped(monkeypatch, worker):
    monkeypatch.setenv("SURGEON_ENRICHMENT_ROLLOUT", "full")
    monkeypatch.setenv("SURGEON_WORKERS", "2")
    monkeypatch.setenv("SURGEON_MAX_JOBS_PER_RUN", "24")
    client, started, release = object(), Event(), Event()
    monkeypatch.setattr(worker, "get_client", lambda: client)
    seen, outcomes = [], []
    def drain(received, **kwargs):
        assert received is client
        seen.append(kwargs)
        started.set()
        assert release.wait(3)
        return {"status": "ok", "workers": 2}
    monkeypatch.setattr(pipeline, "drain_content", drain)
    monkeypatch.setattr(pipeline, "refresh_catalogue_metrics", lambda received: {"metrics_ran": received is client})
    thread = Thread(target=lambda: outcomes.append(worker._run_surgeon_job("drain")))
    thread.start()
    try:
        assert started.wait(3)
        assert worker._run_surgeon_job("drain") == {"status": "skipped_overlap"}
        assert worker._run_surgeon_job("metrics") == {"metrics_ran": True}
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert outcomes == [{"status": "ok", "workers": 2}]
    assert seen == [{"max_jobs": 24, "workers": 2, "video_ids": None}]


@pytest.mark.parametrize("value", ["0", "3", "invalid"])
def test_worker_configuration_rejects_unbounded_pool_sizes(monkeypatch, value, worker):
    monkeypatch.setenv("SURGEON_WORKERS", value)
    with pytest.raises(RuntimeError, match="must be 1 or 2"):
        worker._surgeon_worker_count()
