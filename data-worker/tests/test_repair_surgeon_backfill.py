"""Repair planning is read-only, scoped and tied to a frozen failure snapshot."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys
from uuid import uuid4

import pytest

from test_enrichment_queue import claim_jobs, complete_job, db, enqueue_post, post, postgres_database, result

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/repair_surgeon_backfill.py"
spec = importlib.util.spec_from_file_location("repair_surgeon_backfill", SCRIPT)
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)


def snapshot():
    jobs = []
    for index in range(87):
        account = "drleewarren" if index < 75 else "robotic.endosurgeon"
        video = str(1234567890 + index)
        jobs.append({"id": str(uuid4()), "content_post_id": str(uuid4()), "platform": "tiktok",
            "account_handle": account, "owner_scope": f"peer:{account}", "platform_post_id": video,
            "post_url": f"https://www.tiktok.com/@{account}/video/{video}", "layer": "transcript",
            "evidence_version": 1, "status": "failed", "attempts": 5, "max_attempts": 5,
            "lease_generation": 5, "updated_at": "2026-12-02T07:00:00+00:00",
            "last_error_type": "word_alignment_text_mismatch", "lease_owner": None, "lease_expires_at": None})
    return {"schema_version": 1, "captured_at": "2026-12-02T07:05:21+00:00",
            "counts": deepcopy(repair.BASELINE), "jobs": jobs,
            "baseline_digests": {"completed_evidence": "a" * 64}}


def save(tmp_path, data):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def proof(data, digest, selected=None):
    return {"schema_version": 1, "snapshot_sha256": digest, "fix_commit": "b" * 40,
        "status": "passed", "tests_passed": 12, "tests_failed": 0,
        "validated_categories": ["alignment"],
        "job_ids": selected or [data["jobs"][0]["id"]],
        "validation_reference": "local_postgres_and_alignment_regression_v1"}


def test_default_plan_freezes_all_87_and_never_generates_requeue_without_verified_fixes(tmp_path):
    data, digest = repair.load_snapshot(save(tmp_path, snapshot()))
    plan = repair.repair_plan(data, digest)
    assert len(plan["baseline_job_ids"]) == len(plan["held_job_ids"]) == 87
    assert plan["selected_job_ids"] == []
    assert plan["state"] == "awaiting_verified_fixes"
    with pytest.raises(ValueError):
        repair.render_requeue_sql(plan)


@pytest.mark.parametrize("mutate", [
    lambda data: data["counts"].update(completed=1624),
    lambda data: data["counts"].update(processing=False),
    lambda data: data["jobs"].pop(),
    lambda data: data["jobs"][0].update(account_handle="docmap"),
    lambda data: data["jobs"][0].update(owner_scope="docmap"),
    lambda data: data["jobs"][0].update(evidence_version=2),
    lambda data: data["jobs"][0].update(status="completed"),
    lambda data: data["jobs"][0].update(attempts=4),
    lambda data: data["jobs"][0].update(lease_owner="active-worker"),
    lambda data: data["jobs"][0].update(post_url="https://example.com/"),
    lambda data: data["jobs"][0].update(last_error_type="provider text or secret"),
    lambda data: data["jobs"][0].update(updated_at="2026-12-03T00:00:00Z"),
    lambda data: data["jobs"][0].update(caption="creator text does not belong in a control snapshot"),
    lambda data: data["jobs"].__setitem__(1, deepcopy(data["jobs"][0])),
])
def test_wrong_baseline_identity_lease_or_raw_payload_is_rejected(tmp_path, mutate):
    data = snapshot()
    mutate(data)
    with pytest.raises(ValueError):
        repair.load_snapshot(save(tmp_path, data))


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(snapshot_sha256="c" * 64),
    lambda value: value.update(status="failed"),
    lambda value: value.update(tests_failed=1),
    lambda value: value.update(tests_passed=0),
    lambda value: value.update(validated_categories=["media"]),
    lambda value: value.update(job_ids=[str(uuid4())]),
    lambda value: value.update(job_ids=[value["job_ids"][0]] * 2),
    lambda value: value.update(fix_commit="uncommitted"),
    lambda value: value.update(raw_comments=["must not be saved"]),
])
def test_sql_requires_exact_validated_selection(tmp_path, mutate):
    data, digest = repair.load_snapshot(save(tmp_path, snapshot()))
    validation = proof(data, digest)
    mutate(validation)
    with pytest.raises(ValueError):
        repair.repair_plan(data, digest, validation)


def test_targeted_sql_uses_rpc_and_exact_baseline_timestamp_guards(tmp_path):
    data, digest = repair.load_snapshot(save(tmp_path, snapshot()))
    chosen = [row["id"] for row in data["jobs"][:2]]
    plan = repair.repair_plan(data, digest, proof(data, digest, chosen))
    sql = repair.render_requeue_sql(plan)
    assert "public.surgeon_requeue_failed_content" in sql
    assert "p_expected_updated_at" in sql and "2026-12-02T07:00:00+00:00" in sql
    assert all(identifier in sql for identifier in chosen)
    assert all(row["id"] not in sql for row in data["jobs"][2:])
    assert "UPDATE" not in sql and "DELETE" not in sql and "INSERT" not in sql
    assert len(plan["held_job_ids"]) == 85


def test_cli_without_proof_is_read_only_and_manifest_is_private(tmp_path):
    source = save(tmp_path, snapshot())
    manifest = tmp_path / "manifest.json"
    response = subprocess.run([sys.executable, str(SCRIPT), str(source), "--output-manifest", str(manifest)],
                              text=True, capture_output=True, check=True)
    assert json.loads(response.stdout)["database_connected"] is False
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    assert json.loads(manifest.read_text())["state"] == "awaiting_verified_fixes"
    with pytest.raises(FileExistsError):
        repair.write_private(manifest, "must not overwrite the frozen manifest")


def test_cli_refuses_sql_for_a_fix_commit_that_does_not_exist(tmp_path):
    snapshot_path = save(tmp_path, snapshot())
    data, digest = repair.load_snapshot(snapshot_path)
    validation = proof(data, digest)
    validation["fix_commit"] = "0" * 40
    proof_path, output = tmp_path / "proof.json", tmp_path / "repair.sql"
    proof_path.write_text(json.dumps(validation))
    response = subprocess.run([sys.executable, str(SCRIPT), str(snapshot_path),
        "--repair-proof", str(proof_path), "--output-sql", str(output)], capture_output=True, text=True)
    assert response.returncode != 0 and not output.exists()
    assert "fix_commit must exist locally" in response.stderr


def test_coverage_separates_accessible_content_absence_from_verified_unavailable(db):
    from psycopg.types.json import Jsonb
    connection, _client = db
    def insert(video, states, **raw):
        metadata = {"enrichment": {"version": 1, "layers": states}, "transcript_segments": [],
            "ocr_evidence": {"sampling_complete": True, "frames": [0], "results": [{"second": 0, "text": ""}]},
            "components": {}}
        metadata.update(raw.pop("metadata", {}))
        connection.execute("""INSERT INTO public.content_posts
            (platform,account_handle,owner_scope,platform_post_id,post_url,caption,transcript,metadata)
            VALUES ('tiktok','drleewarren','peer:drleewarren',%s,%s,%s,%s,%s)""",
            [video, f"https://www.tiktok.com/@drleewarren/video/{video}", raw.get("caption"), raw.get("transcript"), Jsonb(metadata)])
    absence = {name: {"status": "not_present", "evidence_version": 1} for name in ("caption", "transcript", "ocr", "components")}
    insert("1234567890", absence)
    unavailable = {"caption": {"status": "unavailable", "evidence_version": 1,
        "source": "tiktok_public_page", "source_status_code": 10204,
        "source_status_message": "status_deleted", "reason": "source_reported_deleted",
        "captured_at": "2026-12-02T07:00:00Z",
        "source_url": "https://www.tiktok.com/@drleewarren/video/1234567891"}}
    insert("1234567891", unavailable)
    unverified = deepcopy(unavailable)
    unverified["caption"]["source"] = "provider_command_failed"
    unverified["caption"]["source_url"] = "https://www.tiktok.com/@drleewarren/video/1234567892"
    insert("1234567892", unverified)
    insert("1234567893", {name: {"status": "present", "evidence_version": 1} for name in absence})
    summary = connection.execute(repair.render_coverage_sql()).fetchone()
    assert summary["inventory_posts"] == 4
    assert summary["accessible_content_complete"] == 1
    assert summary["verified_source_unavailable"] == 1
    assert summary["unresolved_posts"] == 2
    assert summary["accessible_or_unresolved_denominator"] == 3


def failed_snapshot_job(connection, client, video):
    identifier = post(connection, account="drleewarren", video=video)
    enqueue_post(client, identifier)
    caption = claim_jobs(client, "fixture", limit=1)[0]
    assert caption["layer"] == "caption"
    complete_job(client, caption, result("caption"))
    failed = connection.execute("""UPDATE public.surgeon_content_enrichment_jobs
        SET status='failed',attempts=5,lease_generation=5,last_error_type='word_alignment_text_mismatch',
            lease_owner=null,lease_expires_at=null,updated_at=clock_timestamp()
        WHERE content_post_id=%s AND layer='transcript' RETURNING *""", [identifier]).fetchone()
    job = {key: failed[key] for key in repair.JOB_KEYS if key in failed}
    job.update(id=str(failed["id"]), content_post_id=str(failed["content_post_id"]),
               updated_at=failed["updated_at"].isoformat(), post_url=f"https://www.tiktok.com/@drleewarren/video/{video}")
    return job


def real_repair_plan(tmp_path, connection, jobs):
    from datetime import timedelta
    data = snapshot()
    captured = connection.execute("select clock_timestamp() as captured").fetchone()["captured"]
    data["captured_at"] = captured.isoformat()
    for job in data["jobs"]:
        job["updated_at"] = (captured - timedelta(seconds=1)).isoformat()
    data["jobs"][:len(jobs)] = jobs
    data, digest = repair.load_snapshot(save(tmp_path, data))
    return repair.repair_plan(data, digest, proof(data, digest, [job["id"] for job in jobs]))


def test_generated_exact_requeue_sql_preserves_completed_jobs_and_all_evidence(db, tmp_path):
    connection, client = db
    connection.execute((SCRIPT.parents[1] / "sql/020_surgeon_source_outcomes.sql").read_text())
    job = failed_snapshot_job(connection, client, "1234567890")
    plan = real_repair_plan(tmp_path, connection, [job])
    evidence_before = connection.execute("select * from public.content_posts order by id").fetchall()
    completed_before = connection.execute("select * from public.surgeon_content_enrichment_jobs where status='completed' order by id").fetchall()
    connection.execute(repair.render_requeue_sql(plan))
    saved = connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone()
    assert saved["status"] == "pending" and saved["attempts"] == 0
    assert saved["lease_generation"] == job["lease_generation"] + 1
    previous = saved["recovery_history"][-1]
    assert previous["previous_attempts"] == 5 and previous["previous_error_type"] == job["last_error_type"]
    assert plan["snapshot_sha256"][:16] in previous["reason"]
    assert plan["proof"]["fix_commit"][:12] in previous["reason"]
    assert connection.execute("select * from public.content_posts order by id").fetchall() == evidence_before
    assert connection.execute("select * from public.surgeon_content_enrichment_jobs where status='completed' order by id").fetchall() == completed_before
    with pytest.raises(Exception, match="targeted_requeue_state_changed"):
        connection.execute(repair.render_requeue_sql(plan))
    connection.execute("ROLLBACK")
    assert connection.execute("select * from public.surgeon_content_enrichment_jobs where id=%s", [job["id"]]).fetchone() == saved


def test_generated_batch_rejects_a_stale_revision_without_resetting_any_selected_job(db, tmp_path):
    connection, client = db
    connection.execute((SCRIPT.parents[1] / "sql/020_surgeon_source_outcomes.sql").read_text())
    first = failed_snapshot_job(connection, client, "1234567890")
    # Do not claim from the first post while creating the independent completed
    # caption fixture: only the selected exhausted transcript should be repaired.
    connection.execute("update public.surgeon_content_enrichment_jobs set next_attempt_at=clock_timestamp()+interval '1 hour' where status='pending'")
    second = failed_snapshot_job(connection, client, "1234567891")
    plan = real_repair_plan(tmp_path, connection, [first, second])
    connection.execute("update public.surgeon_content_enrichment_jobs set updated_at=clock_timestamp() where id=%s", [second["id"]])
    before = connection.execute("select * from public.surgeon_content_enrichment_jobs order by id").fetchall()
    with pytest.raises(Exception, match="targeted_requeue_revision_changed"):
        connection.execute(repair.render_requeue_sql(plan))
    connection.execute("ROLLBACK")
    assert connection.execute("select * from public.surgeon_content_enrichment_jobs order by id").fetchall() == before
