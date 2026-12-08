"""The archive mirror must preserve source data and keep credentials private."""

import json
import sqlite3
from urllib.error import HTTPError

import pytest

import personal_x_sync as sync
from personal_x_archive import _schema


def seed(path, posts=1):
    with sqlite3.connect(path) as db:
        _schema(db)
        db.execute("pragma journal_mode=wal")
        db.execute("insert into accounts values(?,?,?,?,?)", (
            "swyx", "123", "page_cap", "possible_gap", "2026-12-01T17:00:00+00:00",
        ))
        for number in range(posts):
            db.execute("insert into posts values(?,?,?,?,?,?,?)", (
                str(number), "swyx", "123", "2026-12-01T10:00:00+00:00",
                f"https://x.com/swyx/status/{number}", "A useful post ☀", "original",
            ))
            db.execute("insert into metrics values(?,?,?,?,?)", (
                str(number), "2026-12-01", "2026-12-01T17:00:00+00:00",
                "twitterapi.io", '{"viewCount":0,"likeCount":4}',
            ))


def test_sync_preserves_missing_counts_gaps_and_source_file(tmp_path):
    archive = tmp_path / "archive.sqlite"
    seed(archive)
    calls = []
    send = lambda url, key, table, conflict, payload: calls.append((table, conflict, json.loads(payload)))
    before = archive.read_bytes()
    result = sync.sync_archive(archive, "https://example.supabase.co/", "secret", send=send)
    assert result == {"accounts": 1, "posts": 1, "metrics": 1}
    assert [c[0] for c in calls] == ["personal_x_accounts", "personal_x_posts", "personal_x_metrics"]
    assert calls[0][2][0]["last_status"] == "possible_gap"
    assert calls[1][2][0]["text"] == "A useful post ☀"
    assert calls[2][1] == "post_id,day"
    assert calls[2][2][0]["public_counts"] == {"viewCount": 0, "likeCount": 4}
    assert archive.read_bytes() == before
    repeat = []
    sync.sync_archive(archive, "https://example.supabase.co", "secret", send=lambda *a: repeat.append(a))
    assert [(r[2], r[3], json.loads(r[4])) for r in repeat] == calls


def test_batches_bounded_and_snapshot_stable_while_archive_changes(tmp_path, monkeypatch):
    archive = tmp_path / "archive.sqlite"
    seed(archive, posts=5)
    monkeypatch.setattr(sync, "MAX_BATCH_ROWS", 2)
    calls = []

    def send(url, key, table, conflict, payload):
        calls.append((table, json.loads(payload)))
        if table == "personal_x_accounts":
            with sqlite3.connect(archive) as db:
                db.execute("insert into posts values(?,?,?,?,?,?,?)", (
                    "later", "swyx", "123", "2026-12-01T10:00:00+00:00",
                    "https://x.com/swyx/status/later", "Changed during sync", "original",
                ))

    assert sync.sync_archive(archive, "https://example.supabase.co", "secret", send=send)["posts"] == 5
    assert all(len(rows) <= 2 for _, rows in calls)
    assert "later" not in {r["id"] for table, rows in calls if table == "personal_x_posts" for r in rows}


@pytest.mark.parametrize("url", [
    "http://example.supabase.co", "https://example.supabase.co.evil.com",
    "https://example.supabase.co:443", "https://user@example.supabase.co",
    "https://example.supabase.co/rest/v1", "https://example.supabase.co?token=x", "",
])
def test_rejects_unsafe_credential_destinations_before_opening_archive(tmp_path, url):
    with pytest.raises(ValueError, match="Supabase HTTPS"):
        sync.sync_archive(tmp_path / "absent.db", url, "secret")


def test_missing_source_not_created_and_empty_key_rejected(tmp_path):
    path = tmp_path / "absent.db"
    with pytest.raises(FileNotFoundError):
        sync.sync_archive(path, "https://example.supabase.co", "secret")
    assert not path.exists()
    with pytest.raises(ValueError, match="SERVICE_ROLE_KEY"):
        sync.sync_archive(path, "https://example.supabase.co", "")


def test_http_failures_stop_sync_without_disclosing_secrets(monkeypatch):
    class Opener:
        def open(self, req, timeout):
            assert req.headers["Apikey"] == "TOP-SECRET"
            assert req.headers["Authorization"] == "Bearer TOP-SECRET"
            assert req.headers["Prefer"] == "resolution=merge-duplicates,return=minimal"
            assert "post_id%2Cday" in req.full_url
            raise HTTPError(req.full_url, 403, "TOP-SECRET body", {}, None)

    monkeypatch.setattr(sync, "build_opener", lambda handler: Opener())
    with pytest.raises(RuntimeError) as error:
        sync._upsert("https://example.supabase.co", "TOP-SECRET", "personal_x_metrics", "post_id,day", b"[]")
    assert str(error.value) == "personal X sync HTTP 403"


def test_http_redirects_disabled():
    assert sync.NoSyncRedirect().redirect_request(None, None, None, None, None, None) is None


def test_partial_sync_failure_retry_has_stable_payloads(tmp_path):
    archive = tmp_path / "archive.sqlite"
    seed(archive)
    partial = []

    def fail(url, key, table, conflict, payload):
        partial.append((table, payload))
        if table == "personal_x_metrics":
            raise RuntimeError("network failure")

    with pytest.raises(RuntimeError):
        sync.sync_archive(archive, "https://example.supabase.co", "secret", send=fail)
    repeated = []
    sync.sync_archive(archive, "https://example.supabase.co", "secret", send=lambda *a: repeated.append((a[2], a[4])))
    assert repeated == partial


def test_payload_bytes_bounded_independently_of_row_count(tmp_path, monkeypatch):
    archive = tmp_path / "archive.sqlite"
    seed(archive, posts=5)
    monkeypatch.setattr(sync, "MAX_BATCH_BYTES", 400)
    calls = []
    sync.sync_archive(archive, "https://example.supabase.co", "secret", send=lambda *a: calls.append(a[4]))
    assert all(len(payload) <= 400 for payload in calls)
    assert sum(len(json.loads(payload)) for payload in calls) == 11


def test_invalid_counter_values_are_never_uploaded(tmp_path):
    archive = tmp_path / "archive.sqlite"
    seed(archive)
    with sqlite3.connect(archive) as db:
        db.execute("update metrics set public_counts=?", ('{"viewCount":false}',))
    tables = []
    with pytest.raises(ValueError, match="metric counts"):
        sync.sync_archive(archive, "https://example.supabase.co", "secret", send=lambda *a: tables.append(a[2]))
    assert "personal_x_metrics" not in tables
