"""Exercise parallel drains with actual disposable PostgreSQL queue RPCs.

The DSN fixture refuses non-local hosts and creates its own temporary database.
Collectors return fixtures; no media, provider or production calls occur.
"""
from __future__ import annotations

from collections import Counter
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest

from enrichment_queue import enqueue_post
import surgeon_pipeline as pipeline
from test_enrichment_queue import ACCOUNTS, PgClient, db, post, postgres_database, result


class Table:
    """Small SQL table adapter around the real local database, not fake rows."""
    def __init__(self, connection, name):
        assert name in {"content_posts", "data_ingestion_runs"}
        self.connection, self.name = connection, name
        self.columns, self.filters, self.maximum, self.value = "*", [], None, None

    def select(self, columns):
        self.columns = columns
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, maximum):
        self.maximum = maximum
        return self

    def insert(self, value):
        self.value = value
        return self

    def execute(self):
        from psycopg import sql
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        values = []
        if self.value is not None:
            columns = list(self.value)
            query = sql.SQL("INSERT INTO public.{} ({}) VALUES ({}) RETURNING *").format(
                sql.Identifier(self.name), sql.SQL(",").join(map(sql.Identifier, columns)),
                sql.SQL(",").join(sql.Placeholder() for _ in columns))
            values = [Jsonb(self.value[key]) if isinstance(self.value[key], (dict, list))
                      else self.value[key] for key in columns]
        else:
            columns = sql.SQL("*") if self.columns == "*" else sql.SQL(",").join(
                sql.Identifier(column) for column in self.columns.split(","))
            query = sql.SQL("SELECT {} FROM public.{}").format(columns, sql.Identifier(self.name))
            if self.filters:
                query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
                    sql.SQL("{} = %s").format(sql.Identifier(key)) for key, _ in self.filters)
                values.extend(value for _, value in self.filters)
            if self.maximum is not None:
                query += sql.SQL(" LIMIT %s")
                values.append(self.maximum)
        with self.connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(query, values)
            return SimpleNamespace(data=cursor.fetchall())


class DrainClient(PgClient):
    def __init__(self, connection, track):
        super().__init__(connection)
        self.track = track

    def table(self, name):
        return Table(self.connection, name)

    def rpc(self, name, params):
        call = super().rpc(name, params)
        def execute():
            response = call.execute()
            with self.track["lock"]:
                if name == "surgeon_claim_content":
                    self.track["claims"].extend((row["id"], row["lease_owner"],
                        row["lease_generation"], self.connection.info.backend_pid) for row in response.data)
                elif name == "surgeon_complete_content":
                    self.track["completed"].append(params["p_job_id"])
                elif name == "surgeon_fail_content":
                    self.track["failed"].append(params["p_job_id"])
            return response
        return SimpleNamespace(execute=execute)

    def close(self):
        self.connection.close()


@pytest.fixture
def local_drain(db, postgres_database):
    import psycopg
    from psycopg.rows import dict_row
    connection, _client = db
    connection.execute("ALTER TABLE public.content_posts ADD COLUMN IF NOT EXISTS posted_at timestamptz")
    connection.execute("""CREATE TABLE IF NOT EXISTS public.data_ingestion_runs (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(), job_name text NOT NULL,
        status text NOT NULL, metadata jsonb NOT NULL, finished_at timestamptz,
        rows_seen integer, rows_updated integer)""")
    connection.execute("TRUNCATE public.data_ingestion_runs")
    track = {"lock": Lock(), "claims": [], "completed": [], "failed": [], "clients": []}
    parent = DrainClient(connection, track)
    def factory():
        client = DrainClient(psycopg.connect(postgres_database, autocommit=True,
                                            row_factory=dict_row), track)
        with track["lock"]:
            track["clients"].append(client)
        return client
    yield connection, parent, factory, track
    for client in track["clients"]:
        client.close()


def seed(connection, client, count):
    videos = []
    for index in range(count):
        video = str(1234567890 + index)
        enqueue_post(client, post(connection, account=ACCOUNTS[index % len(ACCOUNTS)], video=video))
        videos.append(video)
    return videos


def collector(*, fail_caption=None):
    gate, lock, state = Barrier(2), Lock(), {"calls": []}
    def collect(post_row, layer, *, timeout):
        key = (post_row["platform_post_id"], layer)
        with lock:
            state["calls"].append(key)
            first_two = len(state["calls"]) <= 2
        if first_two:
            gate.wait(timeout=5)  # Both actual worker lanes must be active.
        assert 0 < timeout <= 480
        if layer == "components":
            layers = post_row["metadata"]["enrichment"]["layers"]
            assert all(layers[name]["status"] == "present" for name in ("caption", "transcript", "ocr"))
            assert post_row["caption"] and post_row["transcript"]
            assert post_row["metadata"]["transcript_segments"]
            assert post_row["metadata"]["ocr_evidence"]
        if layer == "caption" and post_row["platform_post_id"] == fail_caption:
            raise TimeoutError("synthetic collector failure")
        return result(layer, text=f"Evidence for {post_row['platform_post_id']}")
    return collect, state


def assert_one_audit(connection, batch):
    audits = connection.execute("select * from public.data_ingestion_runs").fetchall()
    assert len(audits) == 1
    audit = audits[0]
    assert audit["job_name"] == "surgeon_content_enrichment"
    assert audit["rows_seen"] == batch["attempted"]
    assert audit["rows_updated"] == batch["completed"]
    assert audit["status"] == ("failed" if batch["failed"] else "success")


def assert_distinct_fenced_claims(track):
    claims = track["claims"]
    assert len(claims) == len({row[0] for row in claims})
    assert len({row[1] for row in claims}) == 2
    assert len({row[3] for row in claims}) == 2
    assert all(row[2] == 1 for row in claims)
    assert len(track["completed"]) == len(set(track["completed"]))
    assert len(track["clients"]) == 2
    assert all(client.connection.closed for client in track["clients"])


def test_parallel_lanes_persist_all_layers_once_with_real_component_dependencies(local_drain):
    connection, parent, factory, track = local_drain
    seed(connection, parent, 3)
    collect, state = collector()
    batch = pipeline.drain_content(parent, workers=2, max_jobs=24, client_factory=factory, collect=collect)
    assert batch["status"] == "ok"
    assert batch["attempted"] == batch["completed"] == 12 and batch["failed"] == 0
    assert len(state["calls"]) == len(set(state["calls"])) == 12
    assert_distinct_fenced_claims(track)
    rows = connection.execute("select * from public.content_posts").fetchall()
    for row in rows:
        assert set(row["metadata"]["enrichment"]["layers"]) == {"caption", "transcript", "ocr", "components"}
        assert row["metadata"]["other"] == {"keep": True}
    assert connection.execute("select count(*) n from public.surgeon_content_enrichment_jobs where status='completed'").fetchone()["n"] == 12
    assert_one_audit(connection, batch)
    assert not connection.closed  # The parent audit connection is not lane-owned.


def test_each_lane_has_a_24_job_cap_for_48_total_distinct_completions(local_drain):
    connection, parent, factory, track = local_drain
    seed(connection, parent, 20)  # Enough eligible raw jobs to keep both lanes busy.
    collect, _state = collector()
    batch = pipeline.drain_content(parent, workers=2, max_jobs=999, client_factory=factory, collect=collect)
    assert batch["attempted"] == batch["completed"] == 48 and batch["failed"] == 0
    assert sorted(Counter(row[1] for row in track["claims"]).values()) == [24, 24]
    assert_distinct_fenced_claims(track)
    assert_one_audit(connection, batch)


def test_one_collector_failure_does_not_stop_either_lane_or_other_posts(local_drain):
    connection, parent, factory, track = local_drain
    videos = seed(connection, parent, 3)
    collect, _state = collector(fail_caption=videos[0])
    batch = pipeline.drain_content(parent, workers=2, max_jobs=24, client_factory=factory, collect=collect)
    assert batch["status"] == "failed" and batch["failed"] == 1
    assert batch["completed"] == 10 and batch["attempted"] == 11
    assert_distinct_fenced_claims(track)
    rows = connection.execute("select platform_post_id,layer,status from public.surgeon_content_enrichment_jobs").fetchall()
    assert next(row for row in rows if row["platform_post_id"] == videos[0] and row["layer"] == "caption")["status"] == "retry"
    assert next(row for row in rows if row["platform_post_id"] == videos[0] and row["layer"] == "components")["status"] == "pending"
    assert all(row["status"] == "completed" for row in rows if row["platform_post_id"] != videos[0])
    assert_one_audit(connection, batch)


def test_canary_filter_is_applied_to_both_real_claim_lanes(local_drain):
    connection, parent, factory, track = local_drain
    videos = seed(connection, parent, 3)
    collect, _state = collector()
    batch = pipeline.drain_content(parent, workers=2, max_jobs=24, video_ids=[videos[0]],
                                   client_factory=factory, collect=collect)
    assert batch["completed"] == batch["attempted"] == 4 and batch["failed"] == 0
    assert_distinct_fenced_claims(track)
    untouched = connection.execute("select attempts,status from public.surgeon_content_enrichment_jobs where platform_post_id<>%s", [videos[0]]).fetchall()
    assert len(untouched) == 8 and all(row["attempts"] == 0 and row["status"] == "pending" for row in untouched)
    assert_one_audit(connection, batch)


def test_expired_shared_deadline_never_claims_work_in_either_lane(local_drain):
    connection, parent, factory, track = local_drain
    seed(connection, parent, 3)
    lock, ticks = Lock(), []
    def clock():
        with lock:
            value = 0 if not ticks else 1000
            ticks.append(value)
            return value
    batch = pipeline.drain_content(parent, workers=2, max_jobs=24, deadline_seconds=900,
                                   client_factory=factory, clock=clock,
                                   collect=lambda *_args, **_kwargs: pytest.fail("expired batch collected work"))
    assert batch["attempted"] == batch["completed"] == batch["failed"] == 0
    assert track["claims"] == []
    assert len(track["clients"]) == 2 and all(client.connection.closed for client in track["clients"])
    assert connection.execute("select count(*) n from public.surgeon_content_enrichment_jobs where attempts>0").fetchone()["n"] == 0
    assert_one_audit(connection, batch)
