"""Plan an exact, fenced repair of the captured87 failures; never connect to a DB.

Input is a private JSON snapshot, not post bodies or comments. SQL generation
requires an explicit job selection and a passed repair-validation manifest.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID

ACCOUNTS = {"endobowelsurgeon", "drleewarren", "robotic.endosurgeon"}
BASELINE = {"completed": 1623, "failed": 87, "pending": 74, "processing": 0, "retry": 0}
CATEGORIES = {
    "word_alignment_crosses_previous_segment": "alignment",
    "word_alignment_text_mismatch": "alignment", "word_alignment_empty": "alignment",
    "invalid_transcript_timing": "alignment", "speech_quality_rejected": "speech_quality",
    "invalid_media_size": "media", "provider_command_failed": "provider",
}
JOB_KEYS = {"id", "content_post_id", "platform", "account_handle", "owner_scope",
            "platform_post_id", "post_url", "layer", "evidence_version", "status",
            "attempts", "max_attempts", "lease_generation", "updated_at", "last_error_type",
            "lease_owner", "lease_expires_at"}


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("UTC timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError("UTC timestamp required")
    return parsed.astimezone(timezone.utc)


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("canonical UUID required")
    return value


def load_snapshot(path: Path) -> tuple[dict, str]:
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or set(data) - {"schema_version", "captured_at", "counts", "jobs", "baseline_digests"}:
        raise ValueError("unexpected snapshot fields")
    if (type(data.get("schema_version")) is not int or data["schema_version"] != 1
            or data.get("counts") != BASELINE
            or any(type(value) is not int for value in data["counts"].values())):
        raise ValueError("snapshot is not the captured1623/87/74 repair baseline")
    captured = _utc(data.get("captured_at"))
    jobs = data.get("jobs")
    if not isinstance(jobs, list) or len(jobs) != BASELINE["failed"]:
        raise ValueError("snapshot must contain the exact87 failed jobs")
    ids, identities = set(), set()
    for job in jobs:
        if not isinstance(job, dict) or set(job) - JOB_KEYS:
            raise ValueError("snapshot contains unsupported job fields")
        identifier, post_id = _uuid(job.get("id")), _uuid(job.get("content_post_id"))
        handle, video, layer = job.get("account_handle"), job.get("platform_post_id"), job.get("layer")
        if (handle not in ACCOUNTS or job.get("platform") != "tiktok"
                or job.get("owner_scope") != f"peer:{handle}"
                or not isinstance(video, str) or not re.fullmatch(r"[0-9]{5,25}", video)
                or job.get("post_url") != f"https://www.tiktok.com/@{handle}/video/{video}"
                or layer not in {"caption", "transcript", "ocr"}
                or type(job.get("evidence_version")) is not int or job["evidence_version"] != 1
                or job.get("status") != "failed" or job.get("attempts") != 5 or job.get("max_attempts") != 5
                or type(job.get("lease_generation")) is not int or job["lease_generation"] < 1
                or job.get("lease_owner") is not None or job.get("lease_expires_at") is not None
                or job.get("last_error_type") not in CATEGORIES or _utc(job.get("updated_at")) > captured):
            raise ValueError("invalid baseline job identity, exhaustion or lease")
        category = CATEGORIES[job["last_error_type"]]
        if category in {"alignment", "speech_quality"} and layer != "transcript":
            raise ValueError("failure category does not belong to the captured layer")
        if category == "media" and layer not in {"transcript", "ocr"}:
            raise ValueError("media failure does not belong to the captured layer")
        identity = (post_id, handle, video, layer)
        if identifier in ids or identity in identities:
            raise ValueError("duplicate baseline job")
        ids.add(identifier)
        identities.add(identity)
    digests = data.get("baseline_digests", {})
    if not isinstance(digests, dict) or any(not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", k)
        or not isinstance(v, str) or not re.fullmatch(r"(?:[0-9a-f]{32}|[0-9a-f]{64})", v)
        for k, v in digests.items()):
        raise ValueError("baseline digests must be safe named hexadecimal hashes")
    return data, hashlib.sha256(raw).hexdigest()


def repair_plan(snapshot: dict, snapshot_sha256: str, proof: dict | None = None) -> dict:
    jobs = {job["id"]: job for job in snapshot["jobs"]}
    selected = []
    if proof is not None:
        keys = {"schema_version", "snapshot_sha256", "fix_commit", "status", "tests_passed",
                "tests_failed", "validated_categories", "job_ids", "validation_reference"}
        if (not isinstance(proof, dict) or set(proof) != keys
                or type(proof.get("schema_version")) is not int or proof["schema_version"] != 1
                or proof.get("snapshot_sha256") != snapshot_sha256 or proof.get("status") != "passed"
                or not isinstance(proof.get("fix_commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", proof["fix_commit"])
                or type(proof.get("tests_passed")) is not int or proof["tests_passed"] < 1
                or type(proof.get("tests_failed")) is not int or proof["tests_failed"] != 0
                or not isinstance(proof.get("validation_reference"), str)
                or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", proof["validation_reference"])):
            raise ValueError("passed repair validation for this exact snapshot required")
        selected, categories = proof["job_ids"], proof["validated_categories"]
        if (not isinstance(selected, list) or not selected or any(not isinstance(value, str) for value in selected)
                or len(selected) != len(set(selected))
                or any(identifier not in jobs for identifier in selected)
                or not isinstance(categories, list) or not categories
                or any(not isinstance(category, str) or category not in set(CATEGORIES.values()) for category in categories)
                or any(CATEGORIES[jobs[identifier]["last_error_type"]] not in categories for identifier in selected)):
            raise ValueError("repair selection is outside the baseline or an unvalidated failure category")
    return {"schema_version": 1, "state": "ready_for_guarded_requeue" if proof else "awaiting_verified_fixes",
        "snapshot_sha256": snapshot_sha256, "captured_at": snapshot["captured_at"], "baseline_counts": snapshot["counts"],
        "baseline_digests": snapshot.get("baseline_digests", {}),
        "baseline_job_ids": sorted(jobs), "selected_job_ids": sorted(selected),
        "held_job_ids": sorted(set(jobs) - set(selected)),
        "failed_by_category": dict(sorted(Counter(CATEGORIES[job["last_error_type"]] for job in jobs.values()).items())),
        "selected_expected_updated_at": {identifier: jobs[identifier]["updated_at"] for identifier in sorted(selected)},
        "proof": proof}


def render_requeue_sql(plan: dict) -> str:
    if plan.get("state") != "ready_for_guarded_requeue" or not plan.get("selected_job_ids"):
        raise ValueError("verified fixes and an explicit job selection required before SQL generation")
    literal = lambda value: "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"
    ids = ",".join(literal(identifier) + "::uuid" for identifier in plan["selected_job_ids"])
    guards = literal(json.dumps(plan["selected_expected_updated_at"], sort_keys=True)) + "::jsonb"
    reason = "public_source_outcome_repair_v1_" + plan["snapshot_sha256"][:16] + "_" + plan["proof"]["fix_commit"][:12]
    return (f"-- snapshot_sha256: {plan['snapshot_sha256']}\n-- fix_commit: {plan['proof']['fix_commit']}\n"
        f"-- validation_reference: {plan['proof']['validation_reference']}\n"
        "BEGIN;\nSELECT public.surgeon_requeue_failed_content(\n"
        f"  p_job_ids => ARRAY[{ids}],\n  p_expected_updated_at => {guards},\n"
        f"  p_reason => {literal(reason)});\nCOMMIT;\n")


def render_coverage_sql() -> str:
    """Independent evidence accounting, rather than queue-completed counters."""
    return """WITH layers AS (
  SELECT p.id, p.account_handle, p.caption, p.transcript, l.layer,
    (p.owner_scope = 'peer:' || p.account_handle AND p.platform_post_id ~ '^[0-9]{5,25}$'
      AND p.post_url = 'https://www.tiktok.com/@' || p.account_handle || '/video/' || p.platform_post_id) AS valid_identity,
    p.post_url, p.metadata,
    COALESCE(p.metadata #> ARRAY['enrichment','layers',l.layer], '{}'::jsonb) AS state,
    CASE WHEN jsonb_typeof(p.metadata->'transcript_segments') = 'array'
      THEN p.metadata->'transcript_segments' ELSE '[]'::jsonb END AS segments,
    CASE WHEN jsonb_typeof(p.metadata #> '{ocr_evidence,frames}') = 'array'
      THEN p.metadata #> '{ocr_evidence,frames}' ELSE '[]'::jsonb END AS frames,
    CASE WHEN jsonb_typeof(p.metadata #> '{ocr_evidence,results}') = 'array'
      THEN p.metadata #> '{ocr_evidence,results}' ELSE '[]'::jsonb END AS ocr_results
  FROM public.content_posts p CROSS JOIN (VALUES ('caption'),('transcript'),('ocr'),('components')) l(layer)
  WHERE p.platform = 'tiktok'
    AND p.account_handle IN ('endobowelsurgeon','drleewarren','robotic.endosurgeon')
), checks AS (
  SELECT *, CASE layer
    WHEN 'caption' THEN CASE WHEN state->>'status' = 'present' THEN COALESCE(btrim(caption),'') <> ''
      ELSE COALESCE(btrim(caption),'') = '' END
    WHEN 'transcript' THEN CASE WHEN state->>'status' = 'present'
      THEN COALESCE(btrim(transcript),'') <> '' AND jsonb_array_length(segments) > 0
      ELSE COALESCE(btrim(transcript),'') = '' AND metadata->'transcript_segments' = '[]'::jsonb END
    WHEN 'ocr' THEN metadata #> '{ocr_evidence,sampling_complete}' = 'true'::jsonb
      AND jsonb_array_length(frames) > 0 AND jsonb_array_length(frames) = jsonb_array_length(ocr_results)
      AND (state->>'status' = 'present') = EXISTS (
        SELECT 1 FROM jsonb_array_elements(ocr_results) frame WHERE COALESCE(btrim(frame->>'text'),'') <> '')
    WHEN 'components' THEN CASE WHEN state->>'status' = 'present'
      THEN jsonb_typeof(metadata->'components') = 'object' AND metadata->'components' <> '{}'::jsonb
      ELSE metadata->'components' = '{}'::jsonb END END AS raw_evidence_matches,
    (state->>'status' = 'unavailable' AND state->>'evidence_version' = '1'
      AND state->>'source' = 'tiktok_public_page' AND state->'source_status_code' = '10204'::jsonb
      AND ((state->>'reason' = 'source_reported_deleted' AND state->>'source_status_message' = 'status_deleted')
        OR (state->>'reason' = 'source_reported_restricted' AND state->>'source_status_message' = 'status_self_see'))
      AND state->>'source_url' = post_url
      AND state->>'captured_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+]00:00)$') AS verified_unavailable
  FROM layers
), per_post AS (
  SELECT id, account_handle,
    bool_and(COALESCE(valid_identity,false)) AS valid_identity,
    bool_and(COALESCE(state->>'evidence_version' = '1'
      AND state->>'status' IN ('present','not_present') AND raw_evidence_matches,false)) AS all_content_layers_complete,
    bool_or(COALESCE(verified_unavailable,false)) AS verified_unavailable
  FROM checks GROUP BY id,account_handle
)
SELECT account_handle, count(*) AS inventory_posts,
  count(*) FILTER (WHERE valid_identity AND NOT verified_unavailable AND all_content_layers_complete) AS accessible_content_complete,
  count(*) FILTER (WHERE valid_identity AND verified_unavailable) AS verified_source_unavailable,
  count(*) FILTER (WHERE NOT valid_identity OR NOT verified_unavailable AND NOT all_content_layers_complete) AS unresolved_posts,
  count(*) FILTER (WHERE NOT valid_identity) AS invalid_identity_posts,
  count(*) FILTER (WHERE NOT (valid_identity AND verified_unavailable)) AS accessible_or_unresolved_denominator
FROM per_post GROUP BY account_handle ORDER BY account_handle;
"""


def write_private(path: Path, value: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as output:
        output.write(value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--repair-proof", type=Path)
    parser.add_argument("--output-manifest", type=Path)
    parser.add_argument("--output-sql", type=Path)
    parser.add_argument("--output-coverage-sql", type=Path)
    args = parser.parse_args()
    snapshot, digest = load_snapshot(args.snapshot)
    proof = json.loads(args.repair_proof.read_text()) if args.repair_proof else None
    plan = repair_plan(snapshot, digest, proof)
    if args.output_sql and proof is not None:
        revision = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[1]),
            "cat-file", "-e", proof["fix_commit"] + "^{commit}"], capture_output=True)
        if revision.returncode:
            parser.error("fix_commit must exist locally before generating requeue SQL")
    sql = render_requeue_sql(plan) if args.output_sql else None
    if args.output_manifest:
        write_private(args.output_manifest, json.dumps(plan, indent=2, sort_keys=True) + "\n")
    if args.output_sql:
        write_private(args.output_sql, sql)
    if args.output_coverage_sql:
        write_private(args.output_coverage_sql, render_coverage_sql())
    print(json.dumps({key: plan[key] for key in ("state", "snapshot_sha256", "baseline_counts", "failed_by_category")} | {
        "selected_jobs": len(plan["selected_job_ids"]), "held_jobs": len(plan["held_job_ids"]), "database_connected": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
