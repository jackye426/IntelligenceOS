"""A partial local export must never erase richer production evidence."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from marketing_pipeline import config
from marketing_pipeline.tiktok.sync import supabase as sync


ACCOUNT = "endobowelsurgeon"
VIDEO = "7650000000000000001"


def payload(**overrides):
    result = {
        "platform": "tiktok", "platform_post_id": VIDEO,
        "account_handle": ACCOUNT, "owner_scope": f"peer:{ACCOUNT}",
        "post_url": f"https://www.tiktok.com/@{ACCOUNT}/video/{VIDEO}",
        "title": "Existing caption", "caption": "Existing caption",
        "transcript": "A complete spoken explanation.", "hook": "A spoken hook",
        "posted_at": "2026-11-01T00:00:00+00:00", "topic": "surgery", "format": "video",
        "metrics": {"views": 22, "comments": 3},
        "metadata": {"source": "marketing_pipeline", "is_catalog_stub": False},
    }
    result.update(overrides)
    return result


def row(**overrides):
    return {**payload(), "id": "post-1", "updated_at": "2026-12-01T00:00:00+00:00", **overrides}


class Query:
    def __init__(self, db):
        self.db, self.filters, self.action, self.value, self.maximum = db, {}, "select", None, None

    def select(self, _columns):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, maximum):
        self.maximum = maximum
        return self

    def update(self, value):
        self.action, self.value = "update", deepcopy(value)
        return self

    def insert(self, value):
        self.action, self.value = "insert", deepcopy(value)
        return self

    def delete(self):
        self.action = "delete"
        return self

    def execute(self):
        self.db.operations.append((self.action, dict(self.filters)))
        if self.action == "update" and self.db.before_update:
            callback, self.db.before_update = self.db.before_update, None
            callback()
        matches = [r for r in self.db.rows if all(r.get(k) == v for k, v in self.filters.items())]
        if self.maximum is not None:
            matches = matches[:self.maximum]
        if self.action == "insert":
            if any((r["platform"], r["platform_post_id"]) ==
                   (self.value["platform"], self.value["platform_post_id"]) for r in self.db.rows):
                raise RuntimeError("duplicate platform post")
            saved = {**self.value, "id": "inserted", "updated_at": "2026-12-01T00:00:00+00:00"}
            self.db.rows.append(saved)
            matches = [saved]
        elif self.action == "update":
            if self.db.suppress_update:
                matches = []
            for saved in matches:
                saved.update(self.value)
        elif self.action == "delete":
            self.db.rows = [r for r in self.db.rows if r not in matches]
        result = deepcopy(matches)
        if self.action == "select":
            self.db.selects += 1
            if self.db.selects > 1 and self.db.corrupt_readback and result:
                result[0]["caption"] = "unexpected text"
        return SimpleNamespace(data=result)


class DB:
    def __init__(self, rows=()):
        self.rows, self.operations, self.selects = deepcopy(list(rows)), [], 0
        self.before_update = None
        self.suppress_update = self.corrupt_readback = False

    def table(self, name):
        assert name == "content_posts"
        return Query(self)


@pytest.fixture
def database(monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", ACCOUNT)
    db = DB([row()])
    monkeypatch.setattr(sync, "get_client", lambda: db)
    return db


@pytest.mark.parametrize("bad", [
    {"owner_scope": "docmap"}, {"account_handle": "docmap"},
    {"post_url": f"https://www.tiktok.com/@drleewarren/video/{VIDEO}"},
    {"platform": "instagram"}, {"platform_post_id": "strategy_state"},
])
def test_invalid_input_identity_never_reaches_database(database, bad):
    with pytest.raises(ValueError):
        sync._upsert_post(payload(**bad), skip_embed=True)
    assert database.operations == []


def test_update_and_readback_use_full_identity_and_optimistic_guard(database):
    assert sync._upsert_post(payload(caption="Updated caption"), skip_embed=True) == ("post-1", False, 0)
    identity = {k: payload()[k] for k in
                ("platform", "account_handle", "owner_scope", "platform_post_id", "post_url")}
    write = next(filters for operation, filters in database.operations if operation == "update")
    assert write == {**identity, "id": "post-1", "updated_at": "2026-12-01T00:00:00+00:00"}
    assert database.operations[-1] == ("select", {**identity, "id": "post-1"})
    assert database.rows[0]["caption"] == "Updated caption"


def test_mismatched_existing_owner_cannot_be_relabelled(database):
    database.rows[0]["owner_scope"] = "docmap"
    original = deepcopy(database.rows)
    with pytest.raises(RuntimeError, match="duplicate"):
        sync._upsert_post(payload(), skip_embed=True)
    assert database.rows == original
    assert not any(operation == "update" for operation, _ in database.operations)


def test_insert_is_verified_before_success(database):
    database.rows = []
    assert sync._upsert_post(payload(), skip_embed=True) == ("inserted", True, 0)
    assert database.operations[-1][0] == "select"
    assert database.rows[0]["owner_scope"] == f"peer:{ACCOUNT}"


def test_stub_preserves_rich_fields_and_unknown_metadata(database):
    metadata = {
        "transcript_segments": [{"start": 0, "end": 2, "text": "A complete spoken explanation."}],
        "transcript_status": "transcribed", "whisper_model": "small",
        "ocr_evidence": {"frames": [0, 0.5, 1, 2], "results": [{"second": 0, "text": "SURGERY"}]},
        "components": {"hook": {"text": "A spoken hook"}},
        "enrichment": {"version": 1, "layers": {"transcript": {"status": "present"}}},
        "custom": {"keep": "valuable metadata"}, "is_catalog_stub": False,
    }
    database.rows[0]["metadata"] = deepcopy(metadata)
    before = deepcopy(database.rows[0])
    stub = sync._catalog_stub_payload(VIDEO, {"title": "Stale title", "view_count": None})
    sync._upsert_post(stub, skip_embed=True)
    saved = database.rows[0]
    for key in ("title", "caption", "transcript", "topic", "hook", "posted_at"):
        assert saved[key] == before[key]
    for key, value in metadata.items():
        assert saved["metadata"][key] == value
    assert saved["metrics"]["views"] == 22
    assert saved["metrics"]["comments"] == 3


def test_nonempty_old_export_cannot_replace_queue_owned_evidence(database):
    database.rows[0]["metadata"] = {
        "transcript_segments": [{"start": 0, "end": 2, "text": "A complete spoken explanation."}],
        "enrichment": {"version": 1, "layers": {"transcript": {"status": "present"}}},
        "components": {"schema_version": "current", "hook": "actual hook"},
        "ocr_evidence": {"frames": [0, 1], "results": [{"second": 1, "text": "CURRENT"}]},
    }
    before = deepcopy(database.rows[0])
    sync._upsert_post(payload(caption="Old caption", transcript="Old words", metadata={
        "transcript_segments": [{"start": 0, "end": 1, "text": "Old words"}],
        "ocr_evidence": {"frames": [0], "results": []}, "components": {"hook": "old hook"},
        "enrichment": {"version": 0},
    }), skip_embed=True)
    assert database.rows[0]["caption"] == before["caption"]
    assert database.rows[0]["transcript"] == before["transcript"]
    assert database.rows[0]["metadata"] == before["metadata"]


def test_race_cannot_overwrite_a_newly_completed_layer(database):
    def concurrent_writer():
        database.rows[0]["metadata"]["ocr_evidence"] = {"results": [{"text": "JUST FINISHED"}]}
        database.rows[0]["updated_at"] = "2026-12-01T00:01:00+00:00"
    database.before_update = concurrent_writer
    with pytest.raises(RuntimeError, match="changed concurrently"):
        sync._upsert_post(payload(caption="Stale caption"), skip_embed=True)
    assert database.rows[0]["caption"] == "Existing caption"
    assert database.rows[0]["metadata"]["ocr_evidence"]["results"][0]["text"] == "JUST FINISHED"


def test_missing_write_guard_fails_without_mutation(database):
    del database.rows[0]["updated_at"]
    with pytest.raises(RuntimeError, match="write guard"):
        sync._upsert_post(payload(), skip_embed=True)
    assert not any(operation == "update" for operation, _ in database.operations)


@pytest.mark.parametrize("failure", ["suppress_update", "corrupt_readback"])
def test_zero_row_update_or_bad_readback_never_reports_success(database, failure, monkeypatch):
    setattr(database, failure, True)
    monkeypatch.setattr(sync, "upsert_embedding_chunks", lambda **_: pytest.fail("embedding unverified evidence"))
    with pytest.raises(RuntimeError):
        sync._upsert_post(payload(), skip_embed=False)


def test_pruning_requires_explicit_complete_catalogue(database):
    with pytest.raises(ValueError, match="catalog_complete"):
        sync._prune_stale_tiktok(set(), account=ACCOUNT)
    with pytest.raises(ValueError, match="catalog_complete"):
        sync.run_sync(prune_complete_catalog=True)
    assert database.operations == []


def test_explicit_prune_is_scoped_and_guarded(database):
    other = row(id="wrong-scope", owner_scope="docmap")
    database.rows.append(other)
    assert sync._prune_stale_tiktok(set(), account=ACCOUNT, catalog_complete=True) == 1
    assert database.rows == [other]
    filters = next(f for operation, f in database.operations if operation == "delete")
    assert filters["account_handle"] == ACCOUNT
    assert filters["owner_scope"] == f"peer:{ACCOUNT}"
    assert filters["platform_post_id"] == VIDEO
    assert filters["updated_at"] == "2026-12-01T00:00:00+00:00"


def test_partial_sync_never_prunes_posts_or_embeddings(monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT", "docmap")
    monkeypatch.setattr(sync, "load_dataset", lambda _: SimpleNamespace(videos={}))
    monkeypatch.setattr(sync, "load_catalog", lambda _: {})
    monkeypatch.setattr(sync, "start_run", lambda *_: "run")
    monkeypatch.setattr(sync, "finish_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync, "write_strategy_brief", lambda _: None)
    monkeypatch.setattr(sync, "build_strategy_brief", lambda _: {})
    monkeypatch.setattr(sync, "_sync_strategy_state", lambda **_: 0)
    monkeypatch.setattr(sync, "compute_tiers", lambda *_args, **_kwargs: {})
    def forbidden(*_args, **_kwargs):
        pytest.fail("partial sync must not prune anything")
    monkeypatch.setattr(sync, "_prune_stale_tiktok", forbidden)
    monkeypatch.setattr(sync, "delete_orphan_tiktok_embeddings", forbidden)
    counts = sync.run_sync(skip_embed=True)
    assert counts["rows_pruned"] == counts["embeddings_pruned"] == 0


def test_unknown_metric_is_not_fabricated_as_zero():
    assert sync._catalog_metrics({})["views"] is None
    assert sync._catalog_metrics({"view_count": 0})["views"] == 0
