"""Bounded parallel orchestration with independent clients and a shared deadline."""
from copy import deepcopy
import json
from threading import Barrier, Lock, get_ident
from types import SimpleNamespace

import pytest

import enrichment_queue as queue
import surgeon_pipeline as pipeline
from common import supabase_client


def source(index):
    video = str(12345000 + index)
    return {"id": f"post-{index}", **pipeline._identity("drleewarren", video),
            "post_url": pipeline._canonical("drleewarren", video), "caption": "source fixture"}


def job(index):
    row = source(index)
    return {"id": f"job-{index}", "content_post_id": row["id"], "layer": "caption",
            **pipeline._identity("drleewarren", row["platform_post_id"])}


class Query:
    def __init__(self, client):
        self.client = client
        self.filters = {}
    def select(self, _fields):
        return self
    def eq(self, field, value):
        self.filters[field] = value
        return self
    def limit(self, _count):
        return self
    def execute(self):
        if self.client.before_read:
            self.client.before_read()
        rows = [deepcopy(row) for row in self.client.rows
                if all(row.get(field) == value for field, value in self.filters.items())]
        return SimpleNamespace(data=rows)


class Client:
    def __init__(self, rows, index=None, before_read=None):
        self.rows, self.index, self.before_read = rows, index, before_read
        self.created_on = get_ident()
        self.closed = False
    def table(self, name):
        assert name == "content_posts"
        return Query(self)
    def close(self):
        self.closed = True


@pytest.fixture
def audit(monkeypatch):
    records = []
    def record(client, name, metadata, **kwargs):
        records.append((client, name, deepcopy(metadata), kwargs, get_ident()))
    monkeypatch.setattr(pipeline, "_record_run", record)
    monkeypatch.setattr(supabase_client, "close_worker_client", lambda client: client.close(), raising=False)
    return records


def test_parallel_drain_caps_two_lanes_and_twenty_four_jobs_per_lane(monkeypatch, audit):
    parent_thread = get_ident()
    rows, pending = [source(index) for index in range(80)], [job(index) for index in range(80)]
    parent, clients, owners, completed = Client(rows), [], {}, []
    lock, first_collectors = Lock(), Barrier(2)
    active, peak, calls = 0, 0, 0
    def factory():
        with lock:
            client = Client(rows, len(clients))
            clients.append(client)
        return client
    def claim(client, owner, **kwargs):
        assert client is not parent and client.created_on == get_ident()
        assert kwargs == {"limit": 1, "lease_seconds": 900, "video_ids": ["12345000"]}
        with lock:
            owners.setdefault(client.index, set()).add(owner)
            return [pending.pop(0)] if pending else []
    def collect(_post, _layer, timeout):
        nonlocal active, peak, calls
        assert 1 <= timeout <= 480
        with lock:
            active += 1
            peak = max(peak, active)
            call = calls
            calls += 1
        if call < 2:
            first_collectors.wait(timeout=3)
        with lock:
            active -= 1
        return {"fixture": True}
    def complete(client, value, _evidence):
        assert client.created_on == get_ident()
        with lock:
            completed.append(value["id"])
    monkeypatch.setattr(queue, "claim_jobs", claim)
    monkeypatch.setattr(queue, "complete_job", complete)
    monkeypatch.setattr(queue, "fail_job", lambda *_: pytest.fail("unexpected failure"))
    result = pipeline.drain_content(parent, workers=99, max_jobs=1000, client_factory=factory,
                                    video_ids=["12345000"], collect=collect)
    assert result["workers"] == len(clients) == peak == 2
    assert result["completed"] == result["attempted"] == result["total_attempted"] == 48
    assert len(completed) == len(set(completed)) == 48 and len(pending) == 32
    assert all(lane["completed"] == 24 for lane in result["lanes"])
    assert len(set.union(*owners.values())) == 2 and all(len(values) == 1 for values in owners.values())
    assert all(client.closed and client.created_on != parent_thread for client in clients)
    assert parent.closed is False
    assert len(audit) == 1 and audit[0][0] is parent and audit[0][4] == parent_thread
    assert audit[0][3] == {"status": "success", "seen": 48, "updated": 48}
    assert all(not isinstance(value, (dict, list)) for lane in result["lanes"] for value in lane.values())


def test_one_lane_claim_failure_keeps_its_progress_and_other_lane_running(monkeypatch, audit):
    rows, clients = [source(index) for index in range(4)], []
    parent, lock, claimed = Client(rows), Lock(), {}
    def factory():
        with lock:
            client = Client(rows, len(clients))
            clients.append(client)
        return client
    def claim(client, _owner, **_kwargs):
        count = claimed.get(client.index, 0)
        claimed[client.index] = count + 1
        if client.index == 0:
            if count:
                raise ConnectionError("private provider detail")
            return [job(0)]
        return [job(count + 1)] if count < 3 else []
    monkeypatch.setattr(queue, "claim_jobs", claim)
    monkeypatch.setattr(queue, "complete_job", lambda *_: None)
    monkeypatch.setattr(queue, "fail_job", lambda *_: pytest.fail("claim failure has no leased job"))
    result = pipeline.drain_content(parent, workers=2, max_jobs=3, client_factory=factory,
                                    collect=lambda *_a, **_kw: {})
    assert result["completed"] == result["attempted"] == 4
    assert result["status"] == "failed" and result["worker_failures"] == 1 and result["failed"] == 0
    assert sorted(lane["completed"] for lane in result["lanes"]) == [1, 3]
    failed_lane = next(lane for lane in result["lanes"] if lane["worker_failed"])
    assert failed_lane["completed"] == 1 and failed_lane["error_type"] == "ConnectionError"
    assert all(client.closed for client in clients)
    assert "private provider detail" not in json.dumps(result)
    assert audit[0][3]["status"] == "failed" and len(audit) == 1


def test_factory_failure_is_visible_without_stopping_other_worker(monkeypatch, audit):
    rows, lock, calls = [source(0)], Lock(), []
    parent = Client(rows)
    def factory():
        with lock:
            index = len(calls)
            calls.append(index)
        if index == 0:
            raise RuntimeError("private initialization data")
        return Client(rows)
    pending = [job(0)]
    monkeypatch.setattr(queue, "claim_jobs", lambda *_a, **_k: [pending.pop()] if pending else [])
    monkeypatch.setattr(queue, "complete_job", lambda *_: None)
    result = pipeline.drain_content(parent, workers=2, client_factory=factory, collect=lambda *_a, **_k: {})
    assert result["status"] == "failed" and result["worker_failures"] == result["completed"] == 1
    assert "private initialization data" not in json.dumps(result)
    assert len(audit) == 1


def test_both_lanes_use_batch_deadline_instead_of_resetting_their_own_clock(monkeypatch, audit):
    parent, lock, calls = Client([]), Lock(), 0
    def clock():
        nonlocal calls
        with lock:
            calls += 1
            return 0 if calls == 1 else 880
    monkeypatch.setattr(queue, "claim_jobs", lambda *_a, **_k: pytest.fail("deadline leaves less than30seconds"))
    result = pipeline.drain_content(parent, workers=2, client_factory=lambda: Client([]), clock=clock)
    assert result["attempted"] == 0 and result["elapsed_seconds"] == 880
    assert all(lane["stop_reason"] == "deadline" for lane in result["lanes"])


def test_collector_timeout_excludes_factory_and_database_time(monkeypatch, audit):
    rows, clock_state, timeouts = [source(0)], {"now": 0}, []
    parent, clock_lock = Client(rows), Lock()
    def clock():
        with clock_lock:
            return clock_state["now"]
    def advance(value):
        with clock_lock:
            clock_state["now"] = max(value, clock_state["now"])
    def factory():
        advance(600)
        return Client(rows, before_read=lambda: advance(610))
    monkeypatch.setattr(queue, "claim_jobs", lambda *_a, **_k: [job(0)])
    monkeypatch.setattr(queue, "complete_job", lambda *_: None)
    def collect(_post, _layer, timeout):
        timeouts.append(timeout)
        return {}
    result = pipeline.drain_content(parent, workers=2, max_jobs=1, client_factory=factory,
                                    collect=collect, clock=clock)
    assert result["completed"] == 2 and timeouts == [280, 280]
    assert result["elapsed_seconds"] == 610


def test_single_worker_default_keeps_existing_client_and_does_not_close_it(monkeypatch, audit):
    parent, pending, used = Client([source(0)]), [job(0)], []
    def claim(client, _owner, **_kwargs):
        used.append(client)
        return [pending.pop()] if pending else []
    monkeypatch.setattr(queue, "claim_jobs", claim)
    monkeypatch.setattr(queue, "complete_job", lambda *_: None)
    monkeypatch.setattr(supabase_client, "create_worker_client", lambda: pytest.fail("unexpected freshclient"), raising=False)
    result = pipeline.drain_content(parent, collect=lambda *_a, **_k: {})
    assert result["workers"] == result["completed"] == 1
    assert all(client is parent for client in used) and parent.closed is False
    assert len(audit) == 1


def test_pool_refuses_parent_client_reuse_without_closing_parent(monkeypatch, audit):
    parent = Client([])
    monkeypatch.setattr(queue, "claim_jobs", lambda *_a, **_k: pytest.fail("reused client must not claim"))
    result = pipeline.drain_content(parent, workers=2, client_factory=lambda: parent)
    assert result["status"] == "failed" and result["worker_failures"] == 2
    assert parent.closed is False and result["attempted"] == 0


def test_cleanup_failure_does_not_erase_successful_acknowledgements(monkeypatch, audit):
    parent, pending = Client([source(0)]), [job(0)]
    monkeypatch.setattr(queue, "claim_jobs", lambda *_a, **_k: [pending.pop()] if pending else [])
    monkeypatch.setattr(queue, "complete_job", lambda *_: None)
    def close(_client):
        raise RuntimeError("private cleanup detail")
    monkeypatch.setattr(supabase_client, "close_worker_client", close)
    result = pipeline.drain_content(parent, workers=2, client_factory=lambda: Client([source(0)]),
                                    collect=lambda *_a, **_k: {})
    assert result["status"] == "ok" and result["completed"] == 1
    assert "private cleanup detail" not in json.dumps(result)


@pytest.mark.parametrize("workers", [0, -1, True, "2"])
def test_invalid_worker_count_is_rejected(workers, audit):
    with pytest.raises(ValueError, match="positive integer"):
        pipeline.drain_content(Client([]), workers=workers)
