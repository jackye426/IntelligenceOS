"""Read back surgeon evidence through authenticated production MCP.

Runs inside the worker using its existing credential binding. Audit rows contain
IDs and checks only, never credentials, transcripts or audience comment text.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import re

import httpx

from surgeon_pipeline import ACCOUNTS, _record_run, catalogue_rows

DOCMAP_TIMING_VIDEO_ID = "7629626326927805718"
_TIMING_PROVENANCE_FIELDS = (
    "source", "source_sha256", "source_commit", "model", "transcript_md5",
    "source_duration_sec", "final_segment_end", "duration_consistent", "validation",
    "media_alignment_revalidated",
)


def _payload(response):
    response.raise_for_status()
    body = response.json()
    if "error" in body:
        raise RuntimeError("MCP protocol failure")
    result = body.get("result") or {}
    if result.get("isError"):
        raise RuntimeError("MCP tool failure")
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for content in result.get("content") or []:
        if content.get("type") == "text":
            value = json.loads(content["text"])
            if isinstance(value, dict):
                return value
    return result


def _call(connection, name, arguments):
    return _payload(connection.post("/mcp", json={"jsonrpc": "2.0", "id": name,
        "method": "tools/call", "params": {"name": name, "arguments": arguments}}))


def _error_fields(exc):
    result = {"error_type": type(exc).__name__}
    if isinstance(exc, httpx.HTTPStatusError):
        result["http_status"] = exc.response.status_code
    if isinstance(exc, CommentsEvidenceError):
        result.update(exc.details)
    return result


class CommentsEvidenceError(RuntimeError):
    def __init__(self, packet):
        self.details = {}
        for key in ("status", "failure_code", "failure_stage", "failure_type", "failure_reason"):
            value = packet.get(key)
            if isinstance(value, str) and len(value) <= 100 and all(c.isalnum() or c == "_" for c in value):
                self.details[f"comment_{key}"] = value
        for key in ("fetched_count", "eligible_count", "returned_count", "failure_http_status", "review_attempts"):
            value = packet.get(key)
            if type(value) is int and value >= 0:
                self.details[f"comment_{key}"] = value
        super().__init__("individual comment evidence unavailable")


def _verify_docmap_timing_restore(client, connection, tool_names):
    """Independent historical-timing readback; never changes the peer gate."""
    result = None
    try:
        rows = (client.table("content_posts")
            .select("platform,account_handle,owner_scope,platform_post_id,post_url,metadata")
            .eq("platform", "tiktok").eq("account_handle", "docmap").eq("owner_scope", "docmap")
            .eq("platform_post_id", DOCMAP_TIMING_VIDEO_ID).limit(2).execute().data or [])
        if not rows:
            return None
        row = rows[0]
        metadata = row.get("metadata") or {}
        segments = metadata.get("transcript_segments")
        provenance = metadata.get("transcript_timing_restore")
        # The owned backlog is separate. No restored evidence means no live
        # request or audit, rather than an extra condition on peer acceptance.
        if not isinstance(segments, list) or not segments or not isinstance(provenance, dict):
            return None
        result = {"video_id": DOCMAP_TIMING_VIDEO_ID}
        canonical = f"https://www.tiktok.com/@docmap/video/{DOCMAP_TIMING_VIDEO_ID}"
        if (len(rows) != 1 or row.get("platform") != "tiktok" or row.get("account_handle") != "docmap"
                or row.get("owner_scope") != "docmap" or row.get("platform_post_id") != DOCMAP_TIMING_VIDEO_ID
                or row.get("post_url") != canonical):
            raise RuntimeError("owned timing identity mismatch")
        expected = {key: provenance[key] for key in _TIMING_PROVENANCE_FIELDS if key in provenance}
        if expected.get("media_alignment_revalidated") is not False:
            raise RuntimeError("historical timing provenance required")
        if "get_tiktok_video_tool" not in tool_names:
            raise RuntimeError("owned video MCP tool unavailable")
        packet = _call(connection, "get_tiktok_video_tool", {"video_id": DOCMAP_TIMING_VIDEO_ID})
        if (packet.get("found") is not True or packet.get("video_id") != DOCMAP_TIMING_VIDEO_ID
                or packet.get("post_url") != canonical or packet.get("transcript_segments") != segments
                or packet.get("transcript_timing_restore") != expected
                or (packet.get("transcript_timing_restore") or {}).get("media_alignment_revalidated") is not False):
            raise RuntimeError("owned timing MCP readback mismatch")
        result.update(status="passed", segment_count=len(segments), media_alignment_revalidated=False)
    except Exception as exc:
        if result is None:
            logging.getLogger(__name__).warning("Owned timing evidence lookup unavailable: %s", type(exc).__name__)
            return None
        result = {"video_id": DOCMAP_TIMING_VIDEO_ID, "status": "failed", **_error_fields(exc)}
    try:
        _record_run(client, "docmap_timing_restore_acceptance", result,
                    status="success" if result["status"] == "passed" else "failed",
                    seen=1, updated=int(result["status"] == "passed"))
    except Exception as exc:
        # The separate audit can fail without resetting three completed peer
        # checks. Log only a type, never DB/provider text or clip evidence.
        logging.getLogger(__name__).warning("Owned timing acceptance audit unavailable: %s", type(exc).__name__)
    return result


def verify_live_acceptance(client, *, connection=None):
    token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if connection is None and not token:
        return {"status": "blocked", "reason": "authenticated_mcp_binding_required"}
    owned = connection is None
    if owned:
        connection = httpx.Client(base_url=os.getenv("SURGEON_MCP_BASE_URL", "https://mcp.docmap.co.uk"),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                     "MCP-Protocol-Version": "2025-03-26"}, timeout=100, follow_redirects=False)
    outcomes = {}
    stage = "initialize"
    try:
        _payload(connection.post("/mcp", json={"jsonrpc": "2.0", "id": "initialize", "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "surgeon-acceptance", "version": "1"}}}))
        stage = "tools/list"
        listing = _payload(connection.post("/mcp", json={"jsonrpc": "2.0", "id": "tools",
                                                      "method": "tools/list", "params": {}}))
        names = {t["name"] for t in listing.get("tools") or []}
        _verify_docmap_timing_restore(client, connection, names)
        if not {"get_peer_content_batch_tool", "get_peer_top_comments_tool"} <= names:
            raise RuntimeError("required MCP tools missing")
        selected = [value.strip() for value in os.getenv("SURGEON_ACCEPTANCE_VIDEO_IDS", "").split(",") if value.strip()]
        if selected and (len(selected) != len(ACCOUNTS) or len(set(selected)) != len(selected)
                         or any(not re.fullmatch(r"[0-9]{5,25}", value) for value in selected)):
            raise RuntimeError("invalid configured acceptance identities")
        for account in ACCOUNTS:
            vid = None
            try:
                stage = "evidence"
                rows = catalogue_rows(client, account)
                if selected:
                    rows = [row for row in rows if row["platform_post_id"] in selected]
                candidates = [row for row in rows if all(
                    ((row.get("metadata") or {}).get("enrichment", {}).get("layers", {}).get(layer) or {}).get("status") == "present"
                    for layer in ("caption", "transcript", "ocr", "components"))]
                if not candidates:
                    outcomes[account] = {"status": "pending", "reason": "configured_evidence_clip_required" if selected else "positive_evidence_clip_required"}
                    continue
                row = candidates[0]
                vid, meta = row["platform_post_id"], row.get("metadata") or {}
                packet = _call(connection, "get_peer_content_batch_tool", {"account": account, "video_ids": [vid]})
                posts = packet.get("posts") or []
                if packet.get("account") != account or len(posts) != 1:
                    raise RuntimeError("MCP scoped evidence mismatch")
                post = posts[0]
                if (post.get("video_id") != vid or post.get("caption") != row.get("caption")
                    or post.get("transcript") != row.get("transcript")
                    or post.get("transcript_segments") != meta.get("transcript_segments")
                    or post.get("ocr_results") != (meta.get("ocr_evidence") or {}).get("results")
                    or (post.get("derived_annotation") or {}).get("components") != meta.get("components")):
                    raise RuntimeError("MCP evidence readback mismatch")
                provenance = post.get("metrics_provenance") or {}
                captured = datetime.fromisoformat(str(provenance.get("captured_at") or "").replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - captured).total_seconds()
                if provenance.get("source") != "yt_dlp" or not 0 <= age <= 48 * 3600 or (post.get("metrics") or {}).get("views") is None:
                    raise RuntimeError("fresh public metrics required")
                stage = "comments"
                comments = _call(connection, "get_peer_top_comments_tool", {"account": account, "video_id": vid})
                if comments.get("status") != "ok":
                    raise CommentsEvidenceError(comments)
                fetched, eligible, returned = (comments.get(k) for k in ("fetched_count", "eligible_count", "returned_count"))
                released = comments.get("comments")
                if (comments.get("status") != "ok" or comments.get("account") != account
                    or comments.get("video_id") != vid or comments.get("owner_scope") != f"peer:{account}"
                    or any(type(n) is not int for n in (fetched, eligible, returned))
                    or not (0 <= returned <= 15 and returned <= eligible <= fetched)
                    or comments.get("source_video_url") != row.get("post_url")
                    or not comments.get("source") or not comments.get("observed_at")
                    or not isinstance(released, list) or len(released) != returned):
                    raise RuntimeError("individual comments readback failed")
                for comment in released:
                    if (not isinstance(comment.get("text"), str) or not comment["text"].strip()
                        or type(comment.get("likes")) is not int or comment["likes"] < 0
                        or comment.get("source_video_url") != row["post_url"]
                        or {"username", "user", "author"} & set(comment)):
                        raise RuntimeError("invalid individual comments evidence")
                outcomes[account] = {"status": "passed", "video_id": vid,
                    "comment_sample_fetched": comments.get("fetched_count"), "comments_returned": comments.get("returned_count"),
                    "comment_review_attempts": comments.get("review_attempts")}
            except Exception as exc:
                outcomes[account] = {"status": "failed", "stage": stage, **_error_fields(exc)}
                if vid is not None:
                    outcomes[account]["video_id"] = vid
    except Exception as exc:
        outcomes = {"status": "failed", "stage": stage, **_error_fields(exc)}
    finally:
        if owned:
            connection.close()
    passed = all(outcomes.get(account, {}).get("status") == "passed" for account in ACCOUNTS)
    result = {"status": "passed" if passed else "incomplete", "accounts": outcomes}
    _record_run(client, "surgeon_live_mcp_acceptance", result, status="success" if passed else "failed",
                seen=len(ACCOUNTS), updated=sum(outcomes.get(a, {}).get("status") == "passed" for a in ACCOUNTS))
    return result
