"""Guarded recovery uses creator transcript evidence only and never changes text."""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/restore_docmap_timings.py"
spec = importlib.util.spec_from_file_location("restore_docmap_timings", SCRIPT)
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)

# Reuse only the existing explicitly-local, disposable database fixture.
from test_enrichment_queue import db, postgres_database


def dataset(video="1234567890", text="Doctor's \\ explanation — clearly."):
    return {"videos": {video: {"post": {"video_id": video,
        "url": f"https://www.tiktok.com/@docmap/video/{video}"},
        "transcript": {"video_id": video, "full_text": text, "model": "small",
            "segments": [{"start": 0, "end": 2, "text": text}]},
        "comments": [{"text": "AUDIENCE_TEXT_MUST_NEVER_ENTER_SQL"}]}}}


def source(tmp_path, data=None):
    path = tmp_path / "export.json"
    path.write_text(json.dumps(data or dataset()), encoding="utf-8")
    return path


def test_source_hash_exact_text_hash_and_provenance(tmp_path):
    path = source(tmp_path)
    row = restore.load_candidates(path, commit="a" * 40)[0]
    body = dataset()["videos"][row["video_id"]]["transcript"]["full_text"]
    assert row["transcript_md5"] == hashlib.md5(body.encode()).hexdigest()
    assert row["provenance"]["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert row["provenance"]["source_commit"] == "a" * 40
    assert row["provenance"]["model"] == "small"
    assert "AUDIENCE_TEXT" not in restore.render_sql([row])


@pytest.mark.parametrize("change", [
    lambda row: row["post"].update(url="https://www.tiktok.com/@drleewarren/video/1234567890"),
    lambda row: row["transcript"].update(video_id="9876543210"),
    lambda row: row["transcript"].update(full_text="Different speech"),
    lambda row: row["transcript"].update(segments=[]),
    lambda row: row["transcript"]["segments"][0].update(start=-1),
    lambda row: row["transcript"]["segments"][0].update(start=True),
    lambda row: row["transcript"]["segments"][0].update(end=float("nan")),
    lambda row: row["transcript"]["segments"][0].update(end=0),
])
def test_invalid_or_inconsistent_source_is_rejected(tmp_path, change):
    data = dataset()
    change(data["videos"]["1234567890"])
    with pytest.raises(ValueError):
        restore.load_candidates(source(tmp_path, data))


def test_unordered_segments_are_rejected(tmp_path):
    data = dataset(text="One. Two.")
    data["videos"]["1234567890"]["transcript"]["segments"] = [
        {"start": 2, "end": 3, "text": "One."}, {"start": 1, "end": 2, "text": "Two."}]
    with pytest.raises(ValueError):
        restore.load_candidates(source(tmp_path, data))


def test_ordered_but_overlapping_segments_are_rejected(tmp_path):
    data = dataset(text="One. Two.")
    data["videos"]["1234567890"]["transcript"]["segments"] = [
        {"start": 0, "end": 2, "text": "One."}, {"start": 1, "end": 3, "text": "Two."}]
    with pytest.raises(ValueError, match="segment"):
        restore.load_candidates(source(tmp_path, data))


@pytest.mark.parametrize("duration", [True, "3", float("nan"), float("inf"), -1, 0])
def test_malformed_reported_durations_are_rejected(tmp_path, duration):
    data = dataset()
    data["videos"]["1234567890"]["post"]["duration_sec"] = duration
    with pytest.raises(ValueError, match="duration"):
        restore.load_candidates(source(tmp_path, data))


def test_duration_disagreement_is_explicit_and_timings_are_never_clamped(tmp_path):
    data = dataset()
    data["videos"]["1234567890"]["post"]["duration_sec"] = 1
    row = restore.load_candidates(source(tmp_path, data))[0]
    assert row["segments"][0]["end"] == 2
    assert row["provenance"]["source_duration_sec"] == 1
    assert row["provenance"]["duration_consistent"] is False
    assert row["provenance"]["media_alignment_revalidated"] is False
    assert row["provenance"]["validation"] == "restored_source_text_and_nonoverlap_only"


def test_default_cli_only_reports_local_candidates(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), "--source", str(source(tmp_path))],
                            capture_output=True, text=True, check=True)
    output = json.loads(result.stdout)
    assert output["validated_candidates"] == 1
    assert output["database_connected"] is False
    assert output["sql_file"] is None
    assert output["source_commit"] is None


def test_sql_only_sets_metadata_and_write_timestamp(tmp_path):
    rows = restore.load_candidates(source(tmp_path))
    sql = restore.render_sql(rows)
    assert "p.platform = 'tiktok'" in sql and "p.account_handle = 'docmap'" in sql
    assert "p.owner_scope = 'docmap'" in sql
    assert "md5(p.transcript) = c.transcript_md5" in sql
    set_clause = sql.split("SET metadata =", 1)[1].split("FROM candidates", 1)[0]
    for field in ("caption", "transcript =", "components", "metrics"):
        assert field not in set_clause
    assert "'transcript_segments' = '[]'::jsonb" in sql
    preview = restore.render_sql(rows, readonly=True)
    assert "UPDATE" not in preview and "eligible_rows" in preview


def test_committed_source_has_58_valid_creator_transcripts():
    rows = restore.load_candidates()
    assert len(rows) == 58
    assert all(row["segments"] for row in rows)
    assert sum(row["provenance"]["duration_consistent"] is False for row in rows) == 38
    assert sum(row["provenance"]["source_duration_sec"] is None for row in rows) == 1


def test_provenance_only_sql_requires_existing_exact_source_and_keeps_segments(tmp_path):
    sql = restore.render_sql(restore.load_candidates(source(tmp_path)), provenance_only=True)
    assert "{transcript_timing_restore,source_sha256}" in sql
    assert "{transcript_timing_restore,transcript_md5}" in sql
    assert "p.metadata->'transcript_segments' = c.segments" in sql
    set_clause = sql.split("SET metadata =", 1)[1].split("FROM candidates", 1)[0]
    assert "'transcript_segments'" not in set_clause
    assert "'media_alignment_revalidated', false" in set_clause


def test_generated_sql_restores_only_exact_owned_missing_timings_and_is_idempotent(db, tmp_path):
    from psycopg.types.json import Jsonb
    connection, _client = db
    rows = restore.load_candidates(source(tmp_path))
    body = dataset()["videos"]["1234567890"]["transcript"]["full_text"]
    metadata = {"components": {"keep": True}, "other": {"also": "keep"}}
    cases = [
        ("docmap", "docmap", body, metadata),
        ("drleewarren", "peer:drleewarren", body, metadata),
        ("docmap", "docmap", "Changed speech", metadata),
        ("docmap", "docmap", body, {**metadata, "transcript_segments": [{"start": 0, "end": 1, "text": "existing"}]}),
    ]
    identifiers = []
    for account, scope, text, meta in cases:
        identifier = connection.execute("""INSERT INTO public.content_posts
            (platform,account_handle,owner_scope,platform_post_id,post_url,caption,transcript,metadata,metrics)
            VALUES ('tiktok',%s,%s,'1234567890',%s,'untouched caption',%s,%s,'{"views":42}') RETURNING id""",
            [account, scope, f"https://www.tiktok.com/@{account}/video/1234567890", text, Jsonb(meta)]).fetchone()["id"]
        identifiers.append(identifier)
    baseline = {row["id"]: deepcopy(row) for row in connection.execute("select * from public.content_posts").fetchall()}
    preview = connection.execute(restore.render_sql(rows, readonly=True)).fetchone()
    assert preview["eligible_rows"] == 1
    connection.execute(restore.render_sql(rows))
    after = {row["id"]: row for row in connection.execute("select * from public.content_posts").fetchall()}
    changed = after[identifiers[0]]
    assert changed["metadata"]["transcript_segments"] == rows[0]["segments"]
    assert changed["metadata"]["components"] == metadata["components"]
    for key in ("caption", "transcript", "metrics"):
        assert changed[key] == baseline[identifiers[0]][key]
    for identifier in identifiers[1:]:
        assert after[identifier] == baseline[identifier]
    assert connection.execute(restore.render_sql(rows, readonly=True)).fetchone()["eligible_rows"] == 0
    connection.execute(restore.render_sql(rows))
    repeated = {row["id"]: row for row in connection.execute("select * from public.content_posts").fetchall()}
    assert repeated == after


def test_provenance_only_update_preserves_segments_and_unrelated_fields(db, tmp_path):
    from psycopg.types.json import Jsonb
    connection, _client = db
    rows = restore.load_candidates(source(tmp_path))
    body = dataset()["videos"]["1234567890"]["transcript"]["full_text"]
    provenance = {key: value for key, value in rows[0]["provenance"].items()
                  if key in {"source", "source_sha256", "transcript_md5", "model"}}
    metadata = {"transcript_segments": rows[0]["segments"], "transcript_timing_restore": provenance,
                "components": {"keep": True}}
    identifier = connection.execute("""INSERT INTO public.content_posts
        (platform,account_handle,owner_scope,platform_post_id,post_url,transcript,metadata)
        VALUES ('tiktok','docmap','docmap','1234567890',
        'https://www.tiktok.com/@docmap/video/1234567890',%s,%s) RETURNING id""",
        [body, Jsonb(metadata)]).fetchone()["id"]
    connection.execute(restore.render_sql(rows, provenance_only=True))
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["transcript"] == body
    assert saved["metadata"]["transcript_segments"] == metadata["transcript_segments"]
    assert saved["metadata"]["components"] == metadata["components"]
    assert saved["metadata"]["transcript_timing_restore"]["media_alignment_revalidated"] is False


@pytest.mark.parametrize("change", ["unrelated_metadata", "transcript"])
def test_concurrent_metadata_is_preserved_and_transcript_hash_is_rechecked(db, postgres_database, tmp_path, change):
    from concurrent.futures import ThreadPoolExecutor
    import time
    from uuid import uuid4
    import psycopg
    from psycopg.types.json import Jsonb
    connection, _client = db
    rows = restore.load_candidates(source(tmp_path))
    body = dataset()["videos"]["1234567890"]["transcript"]["full_text"]
    identifier = connection.execute("""INSERT INTO public.content_posts
        (platform,account_handle,owner_scope,platform_post_id,post_url,transcript)
        VALUES ('tiktok','docmap','docmap','1234567890',
        'https://www.tiktok.com/@docmap/video/1234567890',%s) RETURNING id""", [body]).fetchone()["id"]
    application = "timing_restore_" + uuid4().hex
    def apply():
        with psycopg.connect(postgres_database, autocommit=True, application_name=application) as competing:
            competing.execute(restore.render_sql(rows))
    with ThreadPoolExecutor(max_workers=1) as executor:
        with connection.transaction():
            if change == "unrelated_metadata":
                connection.execute("update public.content_posts set metadata=%s where id=%s",
                                   [Jsonb({"concurrent": {"keep": True}}), identifier])
            else:
                connection.execute("update public.content_posts set transcript='New speech' where id=%s", [identifier])
            future = executor.submit(apply)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                connection.execute("select pg_stat_clear_snapshot()")
                waiting = connection.execute("select wait_event_type from pg_stat_activity where application_name=%s", [application]).fetchone()
                if waiting and waiting["wait_event_type"] == "Lock":
                    break
                time.sleep(0.02)
            else:
                pytest.fail("restore did not reach the concurrent row lock")
        future.result(timeout=5)
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    if change == "unrelated_metadata":
        assert saved["metadata"]["concurrent"] == {"keep": True}
        assert saved["metadata"]["transcript_segments"] == rows[0]["segments"]
    else:
        assert saved["transcript"] == "New speech"
        assert "transcript_segments" not in saved["metadata"]
