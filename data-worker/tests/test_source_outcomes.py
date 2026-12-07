"""Verified source outcomes preserve evidence; repair resets only exact failed jobs."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest

from enrichment_queue import LeaseLostError, claim_jobs, complete_job, enqueue_post, validate_result
from test_enrichment_queue import db, postgres_database, post, result, _enrich_all


def unavailable(video="1234567890", handle="endobowelsurgeon", message="status_deleted"):
    return {"status": "unavailable", "fields": {}, "metadata": {}, "provenance": {
        "source": "tiktok_public_page", "source_status_code": 10204,
        "source_status_message": message,
        "reason": "source_reported_deleted" if message == "status_deleted" else "source_reported_restricted",
        "source_url": f"https://www.tiktok.com/@{handle}/video/{video}",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "account_handle": handle, "video_id": video,
        "post_url": f"https://www.tiktok.com/@{handle}/video/{video}",
    }}


@pytest.mark.parametrize("layer", ["caption", "transcript", "ocr", "components"])
@pytest.mark.parametrize("message", ["status_deleted", "status_self_see"])
def test_verified_source_outcomes_are_valid_for_every_layer(layer, message):
    packet = unavailable(message=message)
    assert validate_result(layer, packet) == packet


def bad_outcomes():
    for key, value in [("source", "yt_dlp"), ("source_status_code", 0),
                       ("source_status_code", 10204.0), ("source_status_message", "captcha"),
                       ("reason", "provider_command_failed"), ("captured_at", "yesterday"),
                       ("captured_at", "2026-12-02T12:00:00"),
                       ("captured_at", "2026-12-02T12:00:00+01:00"),
                       ("source_url", "https://example.com/unavailable"),
                       ("account_handle", "drleewarren")]:
        packet = unavailable()
        packet["provenance"][key] = value
        yield packet
    packet = unavailable()
    packet["provenance"].pop("captured_at")
    yield packet
    packet = unavailable()
    packet["fields"] = {"caption": "must not modify held text"}
    yield packet
    packet = unavailable()
    packet["metadata"] = {"components": {}}
    yield packet


@pytest.mark.parametrize("packet", list(bad_outcomes()))
def test_unverified_errors_or_mutating_outcomes_are_rejected(packet):
    with pytest.raises(ValueError):
        validate_result("caption", packet)


@pytest.mark.parametrize("message", ["status_deleted", "status_self_see"])
def test_sql_verified_unavailable_preserves_all_existing_evidence_and_metrics(db, message):
    connection, client = db
    identifier = post(connection)
    old = _enrich_all(connection, client, identifier)
    connection.execute("update public.content_posts set metrics='{" + '"views":123,"likes":5' + "}' where id=%s", [identifier])
    old = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    client.rpc("surgeon_enqueue_content", {"p_content_post_id": str(identifier),
               "p_evidence_version": 2, "p_priority": 100}).execute()
    for _ in range(4):
        job = claim_jobs(client, "source-check", limit=1)[0]
        packet = unavailable(message=message)
        reply = complete_job(client, job, packet)
        state = reply["post"]["metadata"]["enrichment"]["layers"][job["layer"]]
        previous = old["metadata"]["enrichment"]["layers"][job["layer"]]
        assert state["status"] == "unavailable" and state["source_status_code"] == 10204
        assert state["source_status_message"] == message
        assert state["previous_success"]["status"] == previous["status"]
        assert state["previous_success"]["processed_at"] == previous["processed_at"]
        assert state["previous_success"]["source"] == previous["source"]
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["caption"] == old["caption"] and saved["transcript"] == old["transcript"]
    assert saved["metrics"] == old["metrics"]
    for key in ("transcript_segments", "transcript_status", "ocr_evidence", "components"):
        assert saved["metadata"][key] == old["metadata"][key]
    assert connection.execute("select count(*) n from public.surgeon_content_enrichment_jobs where evidence_version=2 and status='completed'").fetchone()["n"] == 4


def test_sql_unavailable_on_catalogue_stub_does_not_fabricate_absent_content(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    for _ in range(4):
        job = claim_jobs(client, "source-check", limit=1)[0]
        complete_job(client, job, unavailable())
    saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    assert saved["caption"] is None and saved["transcript"] is None
    assert "transcript_status" not in saved["metadata"]
    assert saved["metadata"]["is_catalog_stub"] is True
    assert all(layer["status"] == "unavailable" for layer in saved["metadata"]["enrichment"]["layers"].values())


def test_sql_unavailable_readback_rejects_trigger_changes_to_held_evidence(db):
    connection, client = db
    identifier = post(connection, caption="held caption", transcript="held speech")
    enqueue_post(client, identifier)
    job = claim_jobs(client, "source-check", limit=1)[0]
    connection.execute("""CREATE FUNCTION public.test_corrupt_held_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN NEW.transcript := 'unexpected replacement'; NEW.metrics := '{"views":0}'::jsonb; RETURN NEW; END $$;
      CREATE TRIGGER zz_corrupt_held_evidence BEFORE UPDATE ON public.content_posts
      FOR EACH ROW EXECUTE FUNCTION public.test_corrupt_held_evidence();""")
    try:
        with pytest.raises(Exception, match="readback_mismatch"):
            complete_job(client, job, unavailable())
        saved = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
        assert saved["caption"] == "held caption" and saved["transcript"] == "held speech"
        assert saved["metrics"] == {}
        assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()["status"] == "processing"
    finally:
        connection.execute("drop trigger zz_corrupt_held_evidence on public.content_posts; drop function public.test_corrupt_held_evidence()")


def test_zero_vad_outcome_is_not_the_same_as_source_unavailable(db):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "decoded-speech") if job["layer"] == "transcript")
    packet = {"status": "not_present", "fields": {"transcript": ""},
              "metadata": {"transcript_segments": []}, "provenance": {
                  "source": "faster_whisper", "reason": "no_detected_speech", "vad_model": "silero",
                  "vad_speech_seconds": 0, "source_duration_sec": 3,
                  "asr_method": "full_vad_word_asr", "audio_source_verified": True,
                  "audio_source_basis": "muxed_post_video"}}
    response = complete_job(client, job, packet)
    state = response["post"]["metadata"]["enrichment"]["layers"]["transcript"]
    assert state["status"] == "not_present" and state["reason"] == "no_detected_speech"
    assert state["vad_speech_seconds"] == 0


@pytest.mark.parametrize("change", [
    {"audio_source_verified": False}, {"audio_source_verified": "true"},
    {"audio_source_basis": "unverified_music_track"}, {"audio_source_basis": None},
    {"vad_speech_seconds": 2},
])
def test_zero_vad_absence_requires_a_verified_source_at_both_boundaries(db, change):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = next(job for job in claim_jobs(client, "decoded-speech") if job["layer"] == "transcript")
    packet = {"status": "not_present", "fields": {"transcript": ""},
              "metadata": {"transcript_segments": []}, "provenance": {
                  "source": "faster_whisper", "reason": "no_detected_speech", "vad_model": "silero",
                  "vad_speech_seconds": 0, "source_duration_sec": 3,
                  "asr_method": "full_vad_word_asr", "audio_source_verified": True,
                  "audio_source_basis": "muxed_post_video", **change}}
    with pytest.raises(ValueError):
        validate_result("transcript", packet)
    with pytest.raises(Exception):
        client.rpc("surgeon_complete_content", {"p_job_id": job["id"], "p_owner": job["lease_owner"],
                   "p_generation": job["lease_generation"], "p_result": packet}).execute()
    assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()["status"] == "processing"


@pytest.mark.parametrize("packet", list(bad_outcomes()))
def test_sql_rejects_unverified_source_outcomes_without_acknowledgement(db, packet):
    connection, client = db
    identifier = post(connection)
    enqueue_post(client, identifier)
    job = claim_jobs(client, "source-check", limit=1)[0]
    with pytest.raises(Exception):
        client.rpc("surgeon_complete_content", {"p_job_id": job["id"], "p_owner": job["lease_owner"],
                   "p_generation": job["lease_generation"], "p_result": packet}).execute()
    assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()["status"] == "processing"
    assert connection.execute("select metadata from public.content_posts where id=%s", [identifier]).fetchone()["metadata"]["is_catalog_stub"] is True


def exhausted(connection, client, video="1234567890"):
    identifier = post(connection, video=video)
    enqueue_post(client, identifier)
    job = claim_jobs(client, "old-worker", limit=1)[0]
    connection.execute("""update public.surgeon_content_enrichment_jobs set status='failed',attempts=max_attempts,
        lease_owner=null,lease_expires_at=null,last_error_type='provider_command_failed',
        updated_at=clock_timestamp() where id=%s""", [job["id"]])
    saved = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()
    return identifier, job, saved


def requeue(client, jobs, expected=None):
    return client.rpc("surgeon_requeue_failed_content", {
        "p_job_ids": [job["id"] for job in jobs],
        "p_expected_updated_at": expected if expected is not None else {
            str(job["id"]): job["updated_at"].isoformat() for job in jobs},
        "p_reason": "public_source_outcome_repair_v1_deadbeef00001111_abcdef012345",
    }).execute().data


def test_sql_targeted_requeue_preserves_content_and_audits_prior_failure(db):
    connection, client = db
    identifier, old_lease, failed = exhausted(connection, client)
    before = connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone()
    reply = requeue(client, [failed])
    assert reply["status"] == "requeued" and reply["count"] == 1
    queued = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [failed["id"]]).fetchone()
    assert queued["status"] == "pending" and queued["attempts"] == 0
    assert queued["lease_generation"] == failed["lease_generation"] + 1
    assert queued["last_error_type"] is None and queued["lease_owner"] is None
    history = queued["recovery_history"][-1]
    assert history["previous_attempts"] == 5 and history["previous_error_type"] == "provider_command_failed"
    assert history["previous_generation"] == failed["lease_generation"]
    assert "deadbeef00001111_abcdef012345" in history["reason"]
    assert connection.execute("select * from public.content_posts where id=%s", [identifier]).fetchone() == before
    with pytest.raises(LeaseLostError):
        complete_job(client, old_lease, result(old_lease["layer"]))
    fresh = claim_jobs(client, "new-worker", limit=1)[0]
    assert fresh["id"] == failed["id"] and fresh["attempts"] == 1
    assert complete_job(client, fresh, unavailable())["status"] == "completed"


def test_sql_requeue_is_atomic_for_stale_or_missing_ids(db):
    connection, client = db
    _identifier, _old, first = exhausted(connection, client)
    _identifier, _old, second = exhausted(connection, client, "1234567891")
    expected = {str(job["id"]): job["updated_at"].isoformat() for job in (first, second)}
    connection.execute("update public.surgeon_content_enrichment_jobs set updated_at=clock_timestamp() where id=%s", [second["id"]])
    with pytest.raises(Exception, match="revision_changed"):
        requeue(client, [first, second], expected)
    assert connection.execute("select attempts from public.surgeon_content_enrichment_jobs where id=%s", [first["id"]]).fetchone()["attempts"] == 5
    assert connection.execute("select recovery_history from public.surgeon_content_enrichment_jobs where id=%s", [first["id"]]).fetchone()["recovery_history"] == []
    missing = {**first, "id": uuid4()}
    with pytest.raises(Exception, match="job_missing"):
        requeue(client, [first, missing])
    assert connection.execute("select status from public.surgeon_content_enrichment_jobs where id=%s", [first["id"]]).fetchone()["status"] == "failed"


def test_sql_requeue_cannot_reset_completed_unexhausted_or_wrong_scope_jobs(db):
    connection, client = db
    identifier, _old, failed = exhausted(connection, client)
    for changes in ("status='completed'", "status='failed',attempts=4", "status='failed',attempts=5,evidence_version=2"):
        connection.execute(f"update public.surgeon_content_enrichment_jobs set {changes} where id=%s", [failed["id"]])
        current = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [failed["id"]]).fetchone()
        with pytest.raises(Exception, match="state_changed"):
            requeue(client, [current])
    connection.execute("update public.surgeon_content_enrichment_jobs set evidence_version=1 where id=%s", [failed["id"]])
    connection.execute("update public.content_posts set owner_scope='docmap' where id=%s", [identifier])
    current = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [failed["id"]]).fetchone()
    with pytest.raises(Exception, match="identity_changed"):
        requeue(client, [current])


def test_sql_requeue_privileges_and_manifest_bounds(db):
    connection, client = db
    _identifier, _old, failed = exhausted(connection, client)
    for role in ("anon", "authenticated"):
        connection.execute(f"set role {role}")
        try:
            with pytest.raises(Exception, match="permission denied"):
                requeue(client, [failed])
        finally:
            connection.execute("reset role")
    for jobs, expected in (([failed, failed], None), ([], {}),
                           ([failed], {str(failed["id"]): failed["updated_at"].isoformat(), str(uuid4()): "extra"})):
        with pytest.raises(Exception, match="invalid_targeted_requeue_manifest"):
            requeue(client, jobs, expected)
    secure = connection.execute("""select prosecdef, proconfig from pg_proc
        where oid='public.surgeon_requeue_failed_content(uuid[],jsonb,text)'::regprocedure""").fetchone()
    assert secure["prosecdef"] is False and 'search_path=""' in secure["proconfig"]
    connection.execute("set role service_role")
    try:
        assert requeue(client, [failed])["count"] == 1
    finally:
        connection.execute("reset role")
