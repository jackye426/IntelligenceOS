"""Queue adapter tests and opt-in real PostgreSQL fencing integration tests.

Run SQL integration with ENRICHMENT_TEST_DSN pointing at a disposable local
Postgres administrator connection. Each run creates and removes its own DB.
Never point this variable at production.
"""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from enrichment_queue import (
    ACCOUNTS, EvidenceReadbackError, LeaseLostError, claim_jobs,
    complete_job, enqueue_post, fail_job, validate_result,
)

MIGRATIONS = [Path(__file__).resolve().parents[2] / "sql" / name for name in (
    "018_surgeon_content_enrichment.sql", "019_surgeon_photo_slide_evidence.sql",
    "020_surgeon_source_outcomes.sql")]


def result(layer, text="verified"):
    packet = {"status": "present", "fields": {}, "metadata": {},
              "provenance": {"source": "fixture", "duration_sec": 3}}
    if layer in {"caption", "transcript"}:
        packet["fields"][layer] = text
    if layer == "transcript":
        packet["metadata"]["transcript_segments"] = [{"start": 0, "end": 1, "text": text}]
    if layer == "ocr":
        packet["metadata"]["ocr_evidence"] = {
            "frames": [0, 0.5, 1, 2], "sampling_complete": True,
            "results": [{"second": second, "text": text} for second in [0, 0.5, 1, 2]],
        }
    if layer == "components":
        packet["metadata"]["components"] = {"main_claim": text, "derived_annotation": True}
    return packet


@pytest.mark.parametrize("layer", ["caption", "transcript", "ocr", "components"])
def test_evidence_validation_accepts_complete_owned_layer(layer):
    packet = result(layer)
    assert validate_result(layer, packet) == packet
    validated = validate_result(layer, packet)
    validated["provenance"]["source"] = "changed"
    assert packet["provenance"]["source"] == "fixture"


@pytest.mark.parametrize("layer", ["caption", "transcript", "ocr", "components"])
def test_cross_layer_writes_are_rejected(layer):
    packet = result(layer)
    packet["metadata"]["comment_sample"] = [{"text": "must not enter queue"}]
    with pytest.raises(ValueError, match="cross-layer"):
        validate_result(layer, packet)


def test_incomplete_and_misordered_ocr_cannot_be_absence():
    for mutate in [lambda p: p["metadata"]["ocr_evidence"].pop("sampling_complete"),
                   lambda p: p["metadata"]["ocr_evidence"]["results"].pop(),
                   lambda p: p["metadata"]["ocr_evidence"]["frames"].reverse()]:
        packet = result("ocr")
        mutate(packet)
        with pytest.raises(ValueError):
            validate_result("ocr", packet)


def test_transcript_timing_and_provenance_errors_are_rejected():
    for start, end in [(-1, 1), (2, 1), (0, 50), (float("nan"), 1)]:
        packet = result("transcript")
        packet["metadata"]["transcript_segments"][0].update(start=start, end=end)
        with pytest.raises(ValueError):
            validate_result("transcript", packet)
    packet = result("caption")
    packet["provenance"]["raw_error"] = "provider response body"
    with pytest.raises(ValueError):
        validate_result("caption", packet)


def test_safe_absences_need_successfully_processed_samples():
    packet = result("ocr", text="")
    packet["status"] = "not_present"
    assert validate_result("ocr", packet)["status"] == "not_present"
    assert validate_result("transcript", {
        "status": "not_present", "fields": {"transcript": None},
        "metadata": {"transcript_segments": []}, "provenance": {"source": "fixture"},
    })["status"] == "not_present"


def photo_result(text="slide text", count=3):
    return {"status": "present" if text else "not_present", "fields": {},
            "metadata": {"ocr_evidence": {
                "scope": "photo_slides", "coordinate": "slide_index", "sampling_complete": True,
                "slide_count": count, "frames": list(range(count)),
                "results": [{"slide_index": index, "text": text} for index in range(count)],
            }}, "provenance": {"source": "photo_images+tesseract", "scope": "photo_slides",
                                "coordinate": "slide_index", "slide_count": count}}


@pytest.mark.parametrize("text", ["slide text", ""])
def test_photo_ocr_has_slide_coordinates_without_invented_seconds(text):
    packet = photo_result(text)
    assert validate_result("ocr", packet) == packet
    assert all("second" not in row for row in packet["metadata"]["ocr_evidence"]["results"])


def _invalid_photo_packets():
    packet = photo_result()
    packet["metadata"]["ocr_evidence"]["results"].pop()
    yield packet
    packet = photo_result()
    packet["metadata"]["ocr_evidence"]["frames"] = [0, 2, 3]
    yield packet
    packet = photo_result()
    packet["metadata"]["ocr_evidence"]["results"][0]["second"] = 0
    yield packet
    packet = photo_result()
    packet["metadata"]["ocr_evidence"]["coordinate"] = "seconds"
    yield packet
    packet = photo_result(count=36)
    yield packet
    packet = photo_result()
    packet["metadata"]["ocr_evidence"]["sampling_complete"] = False
    yield packet


@pytest.mark.parametrize("packet", list(_invalid_photo_packets()))
def test_photo_ocr_rejects_partial_samples_and_fabricated_timestamps(packet):
    with pytest.raises(ValueError):
        validate_result("ocr", packet)


class PgClient:
    """Exercise the exact adapter through the actual SQL RPCs, without network APIs."""
    def __init__(self, connection):
        self.connection = connection

    def rpc(self, name, params):
        from psycopg.types.json import Jsonb
        from psycopg.rows import dict_row
        def execute():
            args = ",".join(f"{key} => %({key})s" for key in params)
            values = {key: Jsonb(value) if isinstance(value, dict) else value
                      for key, value in params.items()}
            table_rpc = name in {"surgeon_enqueue_content", "surgeon_claim_content"}
            query = f"select * from public.{name}({args})" if table_rpc else f"select public.{name}({args}) as result"
            with self.connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query, values)
                rows = cursor.fetchall()
            return SimpleNamespace(data=rows if table_rpc else rows[0]["result"])
        return SimpleNamespace(execute=execute)


@pytest.fixture(scope="module")
def postgres_database():
    dsn = os.environ.get("ENRICHMENT_TEST_DSN")
    if not dsn:
        pytest.skip("set ENRICHMENT_TEST_DSN for local PostgreSQL integration")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    options = conninfo_to_dict(dsn)
    if options.get("host") not in {"localhost", "127.0.0.1", "::1"}:
        pytest.fail("integration DSN must target an explicit local host")
    database = "surgeon_queue_test_" + uuid4().hex
    admin = psycopg.connect(dsn, autocommit=True)
    for role in ("anon", "authenticated", "service_role"):
        bypass = " BYPASSRLS" if role == "service_role" else ""
        admin.execute(f"DO $$ BEGIN CREATE ROLE {role} NOLOGIN{bypass}; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    test_dsn = make_conninfo(dsn, dbname=database)
    with psycopg.connect(test_dsn, autocommit=True) as connection:
        connection.execute("""CREATE TABLE public.content_posts (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), platform text NOT NULL,
            account_handle text NOT NULL, owner_scope text NOT NULL, platform_post_id text,
            post_url text, caption text, transcript text, metrics jsonb NOT NULL DEFAULT '{}',
            metadata jsonb NOT NULL DEFAULT '{}', updated_at timestamptz NOT NULL DEFAULT now());
            ALTER TABLE public.content_posts ENABLE ROW LEVEL SECURITY;
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.content_posts TO service_role;""")
        for migration in MIGRATIONS:
            connection.execute(migration.read_text())
        # Match the production trigger's significant behavior: a stub cannot
        # replace an existing caption, even when supplied a different caption.
        connection.execute("""CREATE FUNCTION public.test_preserve_stub_caption() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
              IF COALESCE((NEW.metadata->>'is_catalog_stub')::boolean,false)
                  AND COALESCE(OLD.caption,'') <> '' THEN NEW.caption := OLD.caption; END IF;
              RETURN NEW; END $$;
            CREATE TRIGGER test_preserve_stub_caption BEFORE UPDATE ON public.content_posts
            FOR EACH ROW EXECUTE FUNCTION public.test_preserve_stub_caption();""")
    try:
        yield test_dsn
    finally:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
        admin.close()


@pytest.fixture
def db(postgres_database):
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(postgres_database, autocommit=True, row_factory=dict_row) as connection:
        connection.execute("TRUNCATE public.content_posts CASCADE")
        yield connection, PgClient(connection)


def post(connection, account=ACCOUNTS[0], video="1234567890", **extras):
    from psycopg.types.json import Jsonb
    values = {"platform": "tiktok", "account_handle": account, "owner_scope": f"peer:{account}",
              "platform_post_id": video, "post_url": f"https://www.tiktok.com/@{account}/video/{video}",
              "metadata": Jsonb({"source": "legacy", "is_catalog_stub": True, "other": {"keep": True}}), **extras}
    columns = ",".join(values)
    slots = ",".join(f"%({key})s" for key in values)
    return connection.execute(f"INSERT INTO public.content_posts({columns}) VALUES ({slots}) RETURNING id", values).fetchone()["id"]


def test_sql_enqueue_is_scoped_and_idempotent(db):
    connection, client = db
    identifier = post(connection)
    assert len(enqueue_post(client, identifier)) == 4
    assert len(enqueue_post(client, identifier, priority=90)) == 4
    assert connection.execute("select count(*) n from public.surgeon_content_enrichment_jobs").fetchone()["n"] == 4
    for extras in [{"account_handle": "docmap"}, {"owner_scope": "docmap"},
                   {"post_url": "https://example.com/"}]:
        invalid = post(connection, video=str(1234567891 + len(extras)), **extras)
        with pytest.raises(Exception, match="invalid_enrichment_identity"):
            enqueue_post(client, invalid)


def test_sql_late_workers_cannot_complete_or_fail_replacement_lease(db):
    connection, client = db
    enqueue_post(client, post(connection))
    first = claim_jobs(client, "old", limit=1)[0]
    connection.execute("update public.surgeon_content_enrichment_jobs set lease_expires_at=clock_timestamp()-interval '1 second' where id=%s", [first["id"]])
    second = claim_jobs(client, "new", limit=1)[0]
    assert first["id"] == second["id"] and second["lease_generation"] == first["lease_generation"] + 1
    for action in [lambda: complete_job(client, first, result(first["layer"])),
                   lambda: fail_job(client, first, "TimeoutError")]:
        with pytest.raises(LeaseLostError):
            action()
    assert complete_job(client, second, result(second["layer"]))["status"] == "completed"


def test_sql_completed_layers_merge_and_components_wait_for_raw(db):
    connection, client = db
    identifier = post(connection, caption="old caption")
    enqueue_post(client, identifier)
    jobs = claim_jobs(client, "worker")
    assert {job["layer"] for job in jobs} == {"caption", "transcript", "ocr"}
    for job in jobs:
        complete_job(client, job, result(job["layer"]))
    component = claim_jobs(client, "worker", limit=1)[0]
    assert component["layer"] == "components"
    complete_job(client, component, result("components"))
    stored = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert stored["caption"] == "verified" and stored["transcript"] == "verified"
    assert stored["metadata"]["other"] == {"keep": True}
    assert stored["metadata"]["source"] == "legacy"
    assert stored["metadata"]["transcript_status"] == "transcribed"
    assert set(stored["metadata"]["enrichment"]["layers"]) == {"caption", "transcript", "ocr", "components"}
    assert claim_jobs(client, "worker") == []
    enqueue_post(client, identifier)
    assert claim_jobs(client, "worker") == []


def test_sql_retry_backoff_exhaustion_and_error_safety(db):
    connection, client = db
    enqueue_post(client, post(connection))
    first = claim_jobs(client, "worker", limit=1)[0]
    with pytest.raises(ValueError, match="safe exception"):
        fail_job(client, first, "provider leaked secret body")
    response = fail_job(client, first, "TimeoutError")
    assert response["status"] == "retry"
    saved = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [first["id"]]).fetchone()
    assert saved["next_attempt_at"] > saved["last_attempt_at"]
    assert saved["last_error_type"] == "TimeoutError" and saved["lease_owner"] is None
    connection.execute("update public.surgeon_content_enrichment_jobs set next_attempt_at=clock_timestamp(),attempts=max_attempts-1 where id=%s", [first["id"]])
    retry = claim_jobs(client, "worker", limit=1)[0]
    assert retry["id"] == first["id"]
    assert fail_job(client, retry, "TimeoutError")["status"] == "failed"
    assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [first["id"]]).fetchone()["status"] == "failed"


def test_sql_canary_filter_and_account_fairness(db):
    connection, client = db
    for index, account in enumerate(ACCOUNTS):
        enqueue_post(client, post(connection, account, str(1234567890 + index)))
    chosen = claim_jobs(client, "canary", limit=1, video_ids=["1234567891"])[0]
    assert chosen["platform_post_id"] == "1234567891"
    complete_job(client, chosen, result(chosen["layer"]))
    handles = []
    for _ in range(3):
        job = claim_jobs(client, "worker", limit=1)[0]
        handles.append(job["account_handle"])
        complete_job(client, job, result(job["layer"]))
    assert set(handles) == set(ACCOUNTS)


def test_sql_wrong_identity_after_claim_cannot_write(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = claim_jobs(client, "worker", limit=1)[0]
    connection.execute("update public.content_posts set owner_scope='docmap' where id=%s", [identifier])
    with pytest.raises(Exception, match="identity_changed"):
        complete_job(client, job, result(job["layer"]))
    assert connection.execute("select caption from public.content_posts where id=%s", [identifier]).fetchone()["caption"] is None


def test_sql_failed_refresh_retains_previous_success(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = claim_jobs(client, "worker", limit=1)[0]
    complete_job(client, job, result(job["layer"]))
    # A new evidence version is an explicit refresh, not normal replay.
    client.rpc("surgeon_enqueue_content", {"p_content_post_id": str(identifier),
               "p_evidence_version": 2, "p_priority": 100}).execute()
    refresh = claim_jobs(client, "worker", limit=1)[0]
    assert refresh["layer"] == "caption" and refresh["evidence_version"] == 2
    fail_job(client, refresh, "TimeoutError")
    stored = connection.execute("select caption,metadata from public.content_posts where id=%s", [identifier]).fetchone()
    assert stored["caption"] == "verified"
    assert stored["metadata"]["enrichment"]["layers"]["caption"]["status"] == "present"
    assert stored["metadata"]["enrichment"]["layers"]["caption"]["last_error_type"] == "TimeoutError"


def test_sql_public_roles_cannot_read_queue_or_execute_rpcs(db):
    connection, client = db
    enqueue_post(client, post(connection))
    for role in ("anon", "authenticated"):
        connection.execute(f"set role {role}")
        try:
            for query in ["select * from public.surgeon_content_enrichment_jobs",
                          "select * from public.surgeon_claim_content('bad')"]:
                with pytest.raises(Exception, match="permission denied"):
                    connection.execute(query)
        finally:
            connection.execute("reset role")
    connection.execute("set role service_role")
    try:
        assert claim_jobs(client, "backend", limit=1)
    finally:
        connection.execute("reset role")


def test_sql_readback_mismatch_rolls_back_content_and_ack(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = claim_jobs(client, "worker", limit=1)[0]
    connection.execute("""CREATE FUNCTION public.test_corrupt_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN NEW.caption := 'corrupted'; RETURN NEW; END $$;
      CREATE TRIGGER test_corrupt_evidence BEFORE UPDATE ON public.content_posts
      FOR EACH ROW EXECUTE FUNCTION public.test_corrupt_evidence();""")
    try:
        with pytest.raises(Exception, match="readback_mismatch"):
            complete_job(client, job, result("caption"))
        assert connection.execute("select caption from public.content_posts where id=%s", [identifier]).fetchone()["caption"] is None
        assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()["status"] == "processing"
    finally:
        connection.execute("drop trigger test_corrupt_evidence on public.content_posts; drop function public.test_corrupt_evidence()")


def test_sql_skip_locked_claims_do_not_double_lease(db, postgres_database):
    import psycopg
    connection, client = db
    enqueue_post(client, post(connection))
    with psycopg.connect(postgres_database, autocommit=True) as competing:
        with connection.transaction():
            first = claim_jobs(client, "first", limit=1)[0]
            second = claim_jobs(PgClient(competing), "second", limit=1)[0]
            assert first["id"] != second["id"]


def test_sql_null_generation_cannot_bypass_fence(db):
    connection, client = db
    enqueue_post(client, post(connection))
    job = claim_jobs(client, "worker", limit=1)[0]
    job["lease_generation"] = None
    with pytest.raises(LeaseLostError):
        complete_job(client, job, result(job["layer"]))
    with pytest.raises(LeaseLostError):
        fail_job(client, job, "TimeoutError")


def test_sql_null_claim_arguments_cannot_remove_limits_or_expiry(db):
    connection, client = db
    enqueue_post(client, post(connection))
    for extra in ({"p_limit": None}, {"p_lease_seconds": None}):
        with pytest.raises(Exception, match="invalid_enrichment_claim"):
            client.rpc("surgeon_claim_content", {"p_owner": "worker", **extra}).execute()


def test_sql_all_actual_collector_packets_persist_through_rpc(db, monkeypatch):
    import json
    import peer_enrichment_collect as collector
    from marketing_pipeline.tiktok.stages import transcribe_video
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    monkeypatch.setattr(collector, "_metadata", lambda *_: {"description": "Stop."})
    def media(path, payload, url, **_kwargs):
        target = path / "media.mp4"
        target.write_bytes(b"media")
        details = {"duration_sec": 3, "audio_present": True, "media_sha256": "0" * 64}
        if not _kwargs.get("require_video", True):
            details.update(_source_audio_verified=True, _source_audio_basis="muxed_post_video")
        return target, details
    def run(command, **kwargs):
        if command[0] == "ffmpeg" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"frame")
        return b"A banner" if command[0] == "tesseract" else b""
    monkeypatch.setattr(collector, "_media", media)
    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(collector, "_decode_source_audio", lambda path, media: (media, 3))
    segment = SimpleNamespace(start=0, end=1, text="Stop.", avg_logprob=-0.2,
        no_speech_prob=0.1, compression_ratio=1.1,
        words=[SimpleNamespace(start=0, end=1, word=" Stop.")])
    model = SimpleNamespace(transcribe=lambda *_a, **_k:
        (iter([segment]), SimpleNamespace(duration=3, duration_after_vad=1)))
    monkeypatch.setattr(transcribe_video, "_get_model", lambda *_: model)
    monkeypatch.setattr(collector, "_component_completion", lambda *_: json.dumps({
        "hook": {"text": "Stop.", "type": "warning"}, "main_claim": {"text": "Stop."},
        "supporting_explanation": {"summary": "An instruction"}}))
    completed = set()
    for _ in range(4):
        job = claim_jobs(client, "worker", limit=1)[0]
        saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
        packet = collector.collect_layer(saved, job["layer"])
        assert complete_job(client, job, packet)["status"] == "completed"
        completed.add(job["layer"])
    assert completed == {"caption", "transcript", "ocr", "components"}


def test_sql_actual_confirmed_absences_persist_all_layers(db, monkeypatch):
    import peer_enrichment_collect as collector
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    monkeypatch.setattr(collector, "_metadata", lambda *_: {"description": ""})
    def media(path, payload, url, **_kwargs):
        target = path / "media.mp4"
        target.write_bytes(b"media")
        return target, {"duration_sec": 3, "audio_present": False, "media_sha256": "0" * 64}
    def run(command, **kwargs):
        if command[0] == "ffmpeg" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"frame")
        return b""
    monkeypatch.setattr(collector, "_media", media)
    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(collector, "_component_completion", lambda *_: pytest.fail("no source content"))
    for _ in range(4):
        job = claim_jobs(client, "worker", limit=1)[0]
        saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
        packet = collector.collect_layer(saved, job["layer"])
        assert packet["status"] == "not_present"
        assert complete_job(client, job, packet)["status"] == "completed"


def test_sql_simultaneous_claimers_never_reclaim_live_jobs(db, postgres_database):
    from concurrent.futures import ThreadPoolExecutor
    import psycopg
    connection, client = db
    for index in range(5):
        enqueue_post(client, post(connection, video=str(1234567890 + index)))
    def claim(index):
        with psycopg.connect(postgres_database, autocommit=True) as competing:
            return claim_jobs(PgClient(competing), f"worker-{index}", limit=1)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = [job for batch in executor.map(claim, range(24)) for job in batch]
    identifiers = [job["id"] for job in results]
    assert len(identifiers) == 15 and len(set(identifiers)) == 15
    assert all(job["attempts"] == 1 and job["lease_generation"] == 1 for job in results)


def _enrich_all(connection, client, identifier):
    enqueue_post(client, identifier)
    for _ in range(4):
        job = claim_jobs(client, "worker", limit=1)[0]
        complete_job(client, job, result(job["layer"]))
    return connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()


def test_sql_nonstub_legacy_full_export_cannot_erase_authoritative_evidence(db):
    from psycopg.types.json import Jsonb
    connection, client = db
    identifier = post(connection)
    old = _enrich_all(connection, client, identifier)
    destructive = {"source": "legacy-full-export", "is_catalog_stub": False,
                   "components": {"wrong": True}, "transcript_segments": [],
                   "transcript_status": "pending", "ocr_evidence": {},
                   "enrichment": {"version": 0, "layers": {}}}
    connection.execute("""update public.content_posts set caption='wrong caption',transcript=null,
        metadata=%s,metrics='{"views":999}' where id=%s""", [Jsonb(destructive), identifier])
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["caption"] == old["caption"] and saved["transcript"] == old["transcript"]
    for key in ("transcript_segments", "transcript_status", "ocr_evidence", "components", "enrichment"):
        assert saved["metadata"][key] == old["metadata"][key]
    assert saved["metadata"]["source"] == "legacy-full-export"
    assert saved["metrics"] == {"views": 999}


def test_sql_queue_replacement_and_failure_still_work_after_authority_guard(db):
    connection, client = db
    identifier = post(connection)
    old = _enrich_all(connection, client, identifier)
    client.rpc("surgeon_enqueue_content", {"p_content_post_id": str(identifier),
        "p_evidence_version": 2, "p_priority": 100}).execute()
    replacement = claim_jobs(client, "refresh", limit=1)[0]
    assert replacement["layer"] == "caption"
    complete_job(client, replacement, result("caption", "updated authoritative caption"))
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["caption"] == "updated authoritative caption"
    assert saved["metadata"]["ocr_evidence"] == old["metadata"]["ocr_evidence"]
    assert saved["metadata"]["enrichment"]["layers"]["caption"]["evidence_version"] == 2
    assert saved["metadata"]["enrichment"]["layers"]["caption"]["processed_at"] > old["metadata"]["enrichment"]["layers"]["caption"]["processed_at"]
    remaining = claim_jobs(client, "refresh", limit=1)[0]
    old_layer = saved["metadata"]["enrichment"]["layers"][remaining["layer"]]
    fail_job(client, remaining, "TimeoutError")
    failed = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    failed_layer = failed["metadata"]["enrichment"]["layers"][remaining["layer"]]
    assert failed_layer["status"] == old_layer["status"] == "present"
    assert failed_layer["processed_at"] == old_layer["processed_at"]
    assert failed_layer["last_error_type"] == "TimeoutError"
    assert failed["metadata"]["enrichment"]["layers"]["caption"] == saved["metadata"]["enrichment"]["layers"]["caption"]


def test_sql_stale_or_unrelated_markers_cannot_bypass_authority_guard(db):
    connection, client = db
    identifier = post(connection)
    old = _enrich_all(connection, client, identifier)
    completed = connection.execute("select * from public.surgeon_content_enrichment_jobs where content_post_id=%s limit 1", [identifier]).fetchone()
    other = post(connection, ACCOUNTS[1], "1234567891")
    enqueue_post(client, other)
    other_job = claim_jobs(client, "other", limit=1)[0]
    for marker in (f"{uuid4()}:1", f"{completed['id']}:{completed['lease_generation']}",
                   f"{other_job['id']}:{other_job['lease_generation']}", "invalid"):
        with connection.transaction():
            connection.execute("select set_config('intelligenceos.surgeon_job',%s,true)", [marker])
            connection.execute("update public.content_posts set caption='forged',metadata='{}' where id=%s", [identifier])
        saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
        assert saved["caption"] == old["caption"]
        assert saved["metadata"]["enrichment"] == old["metadata"]["enrichment"]


def test_sql_authoritative_identity_cannot_be_reassigned_by_full_export(db):
    connection, client = db
    identifier = post(connection)
    _enrich_all(connection, client, identifier)
    for column, value in (("owner_scope", "docmap"), ("account_handle", "docmap"),
                          ("platform_post_id", "99999999"), ("post_url", "https://example.com")):
        with pytest.raises(Exception, match="identity_is_immutable"):
            connection.execute(f"update public.content_posts set {column}=%s where id=%s", [value, identifier])


def test_sql_authority_guard_does_not_change_docmap_writer_behavior(db):
    from psycopg.types.json import Jsonb
    connection, _client = db
    identifier = post(connection, "docmap", owner_scope="docmap", metadata=Jsonb({
        "enrichment": {"version": 1, "layers": {}}, "is_catalog_stub": False}))
    connection.execute("update public.content_posts set caption='docmap still writes',metadata='{}' where id=%s", [identifier])
    saved = connection.execute("select caption,metadata from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["caption"] == "docmap still writes" and saved["metadata"] == {}


@pytest.mark.parametrize("text", ["slide text", ""])
def test_sql_photo_ocr_persists_all_slide_coordinates(db, text):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "worker") if job["layer"] == "ocr")
    packet = photo_result(text)
    response = complete_job(client, job, packet)
    assert response["post"]["metadata"]["ocr_evidence"] == packet["metadata"]["ocr_evidence"]
    state = response["post"]["metadata"]["enrichment"]["layers"]["ocr"]
    assert state["status"] == packet["status"]
    assert state["coordinate"] == "slide_index" and state["slide_count"] == 3
    assert all("second" not in row for row in response["post"]["metadata"]["ocr_evidence"]["results"])


@pytest.mark.parametrize("packet", list(_invalid_photo_packets()))
def test_sql_photo_ocr_rejects_partial_or_timed_packets_without_ack(db, packet):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "worker") if job["layer"] == "ocr")
    # Bypass Python validation deliberately to prove the database boundary.
    with pytest.raises(Exception):
        client.rpc("surgeon_complete_content", {"p_job_id": job["id"],
                   "p_owner": job["lease_owner"], "p_generation": job["lease_generation"],
                   "p_result": packet}).execute()
    assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()["status"] == "processing"
    assert "ocr_evidence" not in connection.execute("select metadata from public.content_posts where id=%s", [identifier]).fetchone()["metadata"]


@pytest.mark.parametrize("text", ["photo slide text", ""])
def test_sql_actual_photo_collector_persists_slide_evidence(db, monkeypatch, text):
    import json
    import peer_enrichment_collect as collector
    connection, client = db
    identifier = post(connection, "robotic.endosurgeon")
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "worker") if job["layer"] == "ocr")
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    monkeypatch.setattr(collector, "_metadata", lambda *_: {
        "formats": [{"vcodec": "none", "acodec": "aac"}], "description": "photo caption"})
    monkeypatch.setattr(collector, "_photo_source", lambda *_: [
        {"url": f"https://images.tiktokcdn.com/{index}.jpg", "width": 100, "height": 100}
        for index in range(3)])
    monkeypatch.setattr(collector, "_public_bytes", lambda *_a, **_k: b"image")
    def run(command, **kwargs):
        if command[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "video", "width": 100, "height": 100}]}).encode()
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"frame")
        return text.encode() if command[0] == "tesseract" else b""
    monkeypatch.setattr(collector, "_run", run)
    packet = collector.collect_layer(saved, "ocr")
    response = complete_job(client, job, packet)
    evidence = response["post"]["metadata"]["ocr_evidence"]
    assert evidence["scope"] == "photo_slides" and evidence["slide_count"] == 3
    assert evidence["results"] == [{"slide_index": index, "text": text} for index in range(3)]


def test_sql_photo_source_url_must_keep_the_same_creator_and_post(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "worker") if job["layer"] == "ocr")
    packet = photo_result(count=35)
    packet["provenance"]["source_url"] = f"https://www.tiktok.com/@someoneelse/photo/{job['platform_post_id']}"
    with pytest.raises(Exception, match="invalid_enrichment_provenance"):
        complete_job(client, job, packet)
    packet["provenance"]["source_url"] = f"https://www.tiktok.com/@{job['account_handle']}/photo/{job['platform_post_id']}"
    assert complete_job(client, job, packet)["status"] == "completed"
