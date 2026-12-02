"""Backend-only adapters for fenced, durable surgeon enrichment jobs.

The database owns identity checks, leases, readback and atomic layer merges.
No provider errors, comment text or credentials are accepted by this queue.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
import math
import re
from typing import Any
from uuid import UUID

ACCOUNTS = ("endobowelsurgeon", "drleewarren", "robotic.endosurgeon")
LAYERS = ("caption", "transcript", "ocr", "components")
EVIDENCE_VERSION = 1
TABLE = "surgeon_content_enrichment_jobs"


class LeaseLostError(RuntimeError):
    """The job no longer belongs to this worker generation."""


class EvidenceReadbackError(RuntimeError):
    """The RPC did not return the exact persisted evidence it acknowledged."""


def _account(value: str) -> str:
    handle = str(value).strip().lower().lstrip("@")
    if handle not in ACCOUNTS:
        raise ValueError("unapproved enrichment account")
    return handle


def _uuid(value: Any) -> str:
    return str(UUID(str(value)))


def _job(job: dict) -> None:
    _uuid(job["id"])
    _uuid(job["content_post_id"])
    handle = _account(job["account_handle"])
    if (job.get("platform") != "tiktok" or job.get("account_handle") != handle
            or job.get("owner_scope") != f"peer:{handle}"
            or not re.fullmatch(r"[0-9]{5,25}", str(job.get("platform_post_id", "")))
            or job.get("layer") not in LAYERS
            or type(job.get("evidence_version")) is not int
            or job["evidence_version"] < 1):
        raise ValueError("invalid scoped enrichment job")


def _rpc(client, name: str, params: dict):
    try:
        return client.rpc(name, params).execute().data
    except Exception as exc:
        if str(getattr(exc, "code", getattr(exc, "sqlstate", ""))) == "P0002":
            raise LeaseLostError("enrichment lease lost") from None
        raise


def enqueue_post(client, post_id: str, priority: int = 50) -> list[dict]:
    if type(priority) is not int or not 0 <= priority <= 100:
        raise ValueError("priority must be between zero and one hundred")
    rows = _rpc(client, "surgeon_enqueue_content", {
        "p_content_post_id": _uuid(post_id), "p_priority": priority,
        "p_evidence_version": EVIDENCE_VERSION,
    }) or []
    for row in rows:
        _job(row)
    if len(rows) != len(LAYERS) or {r["layer"] for r in rows} != set(LAYERS):
        raise EvidenceReadbackError("incomplete enqueue readback")
    return rows


def enqueue_inventory(client, account: str) -> dict:
    handle = _account(account)
    offset, posts, jobs = 0, 0, 0
    while True:
        rows = (client.table("content_posts").select("id,platform,account_handle,owner_scope")
                .eq("platform", "tiktok").eq("account_handle", handle)
                .eq("owner_scope", f"peer:{handle}").order("id")
                .range(offset, offset + 999).execute().data or [])
        for row in rows:
            if (row.get("platform"), row.get("account_handle"), row.get("owner_scope")) != (
                    "tiktok", handle, f"peer:{handle}"):
                raise ValueError("inventory scope mismatch")
            jobs += len(enqueue_post(client, row["id"]))
            posts += 1
        if len(rows) < 1000:
            break
        offset += len(rows)
    return {"account": handle, "posts": posts, "jobs": jobs}


def claim_jobs(client, owner: str, limit: int = 6, lease_seconds: int = 900,
               *, video_ids: list[str] | None = None) -> list[dict]:
    if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", owner):
        raise ValueError("invalid lease owner")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid claim limit")
    if type(lease_seconds) is not int or not 30 <= lease_seconds <= 3600:
        raise ValueError("invalid lease duration")
    if video_ids is not None and (not video_ids or len(video_ids) > 100
            or any(not isinstance(vid, str) or not re.fullmatch(r"[0-9]{5,25}", vid)
                   for vid in video_ids)):
        raise ValueError("invalid canary video IDs")
    rows = _rpc(client, "surgeon_claim_content", {
        "p_owner": owner, "p_limit": limit, "p_lease_seconds": lease_seconds,
        "p_video_ids": video_ids,
    }) or []
    for row in rows:
        _job(row)
        if row.get("lease_owner") != owner or type(row.get("lease_generation")) is not int:
            raise EvidenceReadbackError("claim ownership mismatch")
    return rows


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def validate_result(layer: str, result: dict) -> dict:
    """Reject incomplete or cross-layer packets before they reach PostgREST."""
    if layer not in LAYERS or not isinstance(result, dict):
        raise ValueError("invalid evidence result")
    if set(result) - {"status", "fields", "metadata", "provenance"}:
        raise ValueError("unexpected evidence keys")
    if result.get("status") not in {"present", "not_present", "unavailable"}:
        raise ValueError("invalid evidence outcome")
    fields, metadata = result.get("fields", {}), result.get("metadata", {})
    provenance = result.get("provenance", {})
    if not all(isinstance(obj, dict) for obj in (fields, metadata, provenance)):
        raise ValueError("evidence objects required")
    field_keys = {"caption": {"caption"}, "transcript": {"transcript"},
                  "ocr": set(), "components": set()}[layer]
    meta_keys = {"caption": set(), "transcript": {"transcript_segments", "transcript_status"},
                 "ocr": {"ocr_evidence"}, "components": {"components"}}[layer]
    if set(fields) - field_keys or set(metadata) - meta_keys:
        raise ValueError("cross-layer evidence write")
    if not isinstance(provenance.get("source"), str) or not provenance["source"].strip():
        raise ValueError("evidence source required")
    allowed_provenance = {"source", "model", "language", "duration_sec", "captured_at",
                          "processor_version", "sample_scope", "audio_status", "source_url",
                          "audio_present", "media_sha256", "reason", "version",
                          "account_handle", "video_id", "post_url", "observed_at", "processed_at",
                          "scope", "coordinate", "slide_count",
                          "source_status_code", "source_status_message",
                          "vad_model", "vad_speech_seconds", "source_duration_sec", "asr_method",
                          "audio_source_verified", "audio_source_basis"}
    if set(provenance) - allowed_provenance:
        raise ValueError("unsupported provenance field")
    for value in provenance.values():
        if value is not None and (type(value) not in (str, int, float, bool)
                                  or isinstance(value, str) and len(value) > 512):
            raise ValueError("invalid provenance value")
    audio_bases = {"muxed_post_video", "verified_original_audio", "photo_source_audio"}
    if (("audio_source_verified" in provenance and type(provenance["audio_source_verified"]) is not bool)
            or ("audio_source_basis" in provenance and provenance["audio_source_basis"] not in audio_bases)):
        raise ValueError("invalid audio source provenance")
    if (layer == "transcript" and result["status"] == "not_present"
            and provenance.get("reason") == "no_detected_speech"
            and (not _number(provenance.get("vad_speech_seconds")) or provenance["vad_speech_seconds"] != 0
                 or provenance.get("audio_source_verified") is not True
                 or provenance.get("audio_source_basis") not in audio_bases)):
        raise ValueError("verified audio source required for zero VAD outcome")
    if result["status"] == "unavailable":
        reasons = {"status_deleted": "source_reported_deleted",
                   "status_self_see": "source_reported_restricted"}
        source_url = provenance.get("source_url")
        identity = re.fullmatch(
            r"https://www\.tiktok\.com/@(endobowelsurgeon|drleewarren|robotic\.endosurgeon)/video/([0-9]{5,25})",
            source_url if isinstance(source_url, str) else "")
        if (result.get("fields") != {} or result.get("metadata") != {}
                or provenance.get("source") != "tiktok_public_page"
                or type(provenance.get("source_status_code")) is not int
                or provenance["source_status_code"] != 10204
                or provenance.get("source_status_message") not in reasons
                or provenance.get("reason") != reasons.get(provenance.get("source_status_message"))
                or identity is None):
            raise ValueError("verified public source outcome required")
        for name, expected in (("account_handle", identity[1]), ("video_id", identity[2]),
                               ("post_url", source_url)):
            if name in provenance and provenance[name] != expected:
                raise ValueError("source outcome identity mismatch")
        try:
            timestamp = provenance["captured_at"]
            captured = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if captured.tzinfo is None or captured.utcoffset().total_seconds() != 0:
                raise ValueError("source outcome timestamp must be UTC")
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ValueError("source outcome timestamp required") from None
        return json.loads(json.dumps(deepcopy(result), allow_nan=False))
    present = result["status"] == "present"
    if layer in {"caption", "transcript"}:
        value = fields.get(layer)
        if value is not None and not isinstance(value, str):
            raise ValueError("text evidence must be a string")
        if bool(value and value.strip()) != present:
            raise ValueError("text contradicts evidence outcome")
    if layer == "transcript":
        segments = metadata.get("transcript_segments", [])
        if not isinstance(segments, list) or bool(segments) != present:
            raise ValueError("timed transcript evidence required")
        previous = -1.0
        duration = provenance.get("duration_sec")
        for segment in segments:
            if (not isinstance(segment, dict)
                    or not _number(segment.get("start")) or not _number(segment.get("end"))
                    or segment["start"] < 0 or segment["end"] < segment["start"]
                    or segment["start"] < previous
                    or not isinstance(segment.get("text"), str) or not segment["text"].strip()
                    or _number(duration) and segment["end"] > duration + 0.5):
                raise ValueError("invalid timed transcript segment")
            previous = segment["start"]
    if layer == "ocr":
        evidence = metadata.get("ocr_evidence")
        if not isinstance(evidence, dict) or evidence.get("sampling_complete") is not True:
            raise ValueError("OCR evidence required")
        frames, results = evidence.get("frames"), evidence.get("results")
        if (not isinstance(frames, list) or not frames or not isinstance(results, list)
                or len(results) != len(frames)):
            raise ValueError("incomplete OCR samples")
        if evidence.get("scope") == "photo_slides":
            count = evidence.get("slide_count")
            if (evidence.get("coordinate") != "slide_index" or type(count) is not int
                    or not 1 <= count <= 35 or frames != list(range(count))
                    or any(type(index) is not int for index in frames)):
                raise ValueError("incomplete photo slide OCR")
            for index, frame in enumerate(results):
                if (not isinstance(frame, dict) or type(frame.get("slide_index")) is not int
                        or frame["slide_index"] != index or "second" in frame
                        or not isinstance(frame.get("text"), str)):
                    raise ValueError("invalid photo slide OCR")
        else:
            if (evidence.get("scope") not in (None, "opening_frames")
                    or not all(_number(x) and x >= 0 for x in frames)
                    or frames != sorted(set(frames))):
                raise ValueError("invalid OCR timestamps")
            for second, frame in zip(frames, results):
                if (not isinstance(frame, dict) or frame.get("second") != second
                        or "slide_index" in frame or not isinstance(frame.get("text"), str)):
                    raise ValueError("invalid OCR sample")
        if any(frame["text"].strip() for frame in results) != present:
            raise ValueError("OCR text contradicts evidence outcome")
    if layer == "components":
        components = metadata.get("components", {})
        if not isinstance(components, dict) or bool(components) != present:
            raise ValueError("components contradict evidence outcome")
    # Reject NaN, bytes and non-JSON payloads, then detach from caller mutation.
    return json.loads(json.dumps(deepcopy(result), allow_nan=False))


def complete_job(client, job: dict, result: dict) -> dict:
    _job(job)
    result = validate_result(job["layer"], result)
    if (result["status"] == "unavailable" and result["provenance"]["source_url"] !=
            f"https://www.tiktok.com/@{job['account_handle']}/video/{job['platform_post_id']}"):
        raise ValueError("source outcome identity mismatch")
    response = _rpc(client, "surgeon_complete_content", {
        "p_job_id": job["id"], "p_owner": job["lease_owner"],
        "p_generation": job["lease_generation"], "p_result": result,
    })
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise EvidenceReadbackError("completion was not verified")
    post = response.get("post") or {}
    for field in ("platform", "account_handle", "owner_scope", "platform_post_id"):
        if post.get(field) != job[field]:
            raise EvidenceReadbackError("completion scope mismatch")
    state = ((post.get("metadata") or {}).get("enrichment") or {}).get("layers", {}).get(job["layer"], {})
    if state.get("status") != result["status"] or state.get("evidence_version") != job["evidence_version"]:
        raise EvidenceReadbackError("layer completion readback mismatch")
    for key, value in result.get("fields", {}).items():
        if value not in (None, "") and post.get(key) != value:
            raise EvidenceReadbackError("text completion readback mismatch")
    for key, value in result.get("metadata", {}).items():
        if key != "transcript_status" and (post.get("metadata") or {}).get(key) != value:
            raise EvidenceReadbackError("metadata completion readback mismatch")
    return response


def fail_job(client, job: dict, error_type: str) -> dict:
    _job(job)
    if not isinstance(error_type, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", error_type):
        raise ValueError("only a safe exception class may be recorded")
    return _rpc(client, "surgeon_fail_content", {
        "p_job_id": job["id"], "p_owner": job["lease_owner"],
        "p_generation": job["lease_generation"], "p_error_type": error_type,
    })
