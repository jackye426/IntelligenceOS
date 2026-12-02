"""Generate guarded SQL to restore existing DocMap transcript timings; never connect to a DB."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "marketing-pipeline/tiktok/data/exports/tiktok_marketing_dataset.json"


def load_candidates(source: Path = SOURCE, *, commit: str | None = None) -> list[dict]:
    raw = source.read_bytes()
    dataset = json.loads(raw)
    videos = dataset.get("videos") if isinstance(dataset, dict) else None
    if not isinstance(videos, dict) or not videos:
        raise ValueError("nonempty videos mapping required")
    digest = hashlib.sha256(raw).hexdigest()
    if commit is not None and not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("source commit must be a full Git SHA")
    records = []
    for video_id, record in sorted(videos.items()):
        if not isinstance(video_id, str) or not re.fullmatch(r"[0-9]{5,25}", video_id) or not isinstance(record, dict):
            raise ValueError("invalid source video identity")
        post, speech = record.get("post"), record.get("transcript")
        if (not isinstance(post, dict) or not isinstance(speech, dict)
                or post.get("video_id") != video_id or speech.get("video_id") != video_id
                or post.get("url") != f"https://www.tiktok.com/@docmap/video/{video_id}"):
            raise ValueError("source must contain matching canonical DocMap videos")
        text, segments, model = speech.get("full_text"), speech.get("segments"), speech.get("model")
        if not isinstance(text, str) or not text.strip() or not isinstance(segments, list) or not segments:
            raise ValueError("source transcript text and segments required")
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 128):
            raise ValueError("invalid source transcript model")
        duration = post.get("duration_sec")
        if duration is None:
            duration = (post.get("metrics") or {}).get("duration_sec")
        if duration is not None and (type(duration) not in (int, float)
                                     or not math.isfinite(duration) or duration <= 0):
            raise ValueError("invalid reported source duration")
        clean, previous_end = [], -1.0
        for segment in segments:
            if not isinstance(segment, dict):
                raise ValueError("invalid transcript segment")
            start, end, words = segment.get("start"), segment.get("end"), segment.get("text")
            if (any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end))
                    or not 0 <= start < end or start < previous_end
                    or not isinstance(words, str) or not words.strip()):
                raise ValueError("invalid transcript segment timing or text")
            clean.append({"start": start, "end": end, "text": words})
            previous_end = end
        normalize = lambda value: " ".join(value.split())
        if normalize(text) != normalize(" ".join(segment["text"] for segment in clean)):
            raise ValueError("source transcript does not match its segments")
        records.append({"video_id": video_id, "transcript_md5": hashlib.md5(text.encode()).hexdigest(),
            "segments": clean, "provenance": {"source": "committed_docmap_export",
                "source_file": source.name, "source_sha256": digest, "source_commit": commit,
                "model": model, "transcript_md5": hashlib.md5(text.encode()).hexdigest(),
                "source_duration_sec": duration, "final_segment_end": previous_end,
                "duration_consistent": previous_end <= duration if duration is not None else None,
                "validation": "restored_source_text_and_nonoverlap_only",
                "media_alignment_revalidated": False}})
    return records


def _literal(value: str) -> str:
    return "E'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def render_sql(records: list[dict], *, readonly: bool = False, provenance_only: bool = False) -> str:
    if not records:
        raise ValueError("no timing candidates")
    values = ",\n".join("(" + ",".join((
        _literal(row["video_id"]), _literal(row["transcript_md5"]),
        _literal(json.dumps(row["segments"], ensure_ascii=False, allow_nan=False)) + "::jsonb",
        _literal(json.dumps(row["provenance"], ensure_ascii=False, allow_nan=False)) + "::jsonb",
    )) + ")" for row in records)
    cte = "WITH candidates(video_id, transcript_md5, segments, provenance) AS (VALUES\n" + values + "\n)\n"
    identity = """p.platform = 'tiktok' AND p.account_handle = 'docmap' AND p.owner_scope = 'docmap'
  AND p.platform_post_id = c.video_id
  AND p.post_url = 'https://www.tiktok.com/@docmap/video/' || c.video_id"""
    empty = """(p.metadata IS NULL OR jsonb_typeof(p.metadata) = 'object')
  AND (NOT COALESCE(p.metadata, '{}'::jsonb) ? 'transcript_segments'
       OR p.metadata->'transcript_segments' = '[]'::jsonb)"""
    if provenance_only:
        eligible = f"""{identity}
  AND md5(p.transcript) = c.transcript_md5
  AND p.metadata #>> '{{transcript_timing_restore,source_sha256}}' = c.provenance->>'source_sha256'
  AND p.metadata #>> '{{transcript_timing_restore,transcript_md5}}' = c.transcript_md5
  AND p.metadata->'transcript_segments' = c.segments
  AND jsonb_typeof(p.metadata->'transcript_timing_restore') = 'object'"""
        if readonly:
            return cte + "SELECT count(*) AS eligible_provenance_rows FROM candidates c JOIN public.content_posts p ON " + eligible + ";\n"
        return "BEGIN;\n" + cte + f"""UPDATE public.content_posts p
SET metadata = jsonb_set(p.metadata, '{{transcript_timing_restore}}',
    (p.metadata->'transcript_timing_restore') || jsonb_build_object(
      'source_duration_sec', c.provenance->'source_duration_sec',
      'final_segment_end', c.provenance->'final_segment_end',
      'duration_consistent', c.provenance->'duration_consistent',
      'validation', c.provenance->'validation',
      'media_alignment_revalidated', false)), updated_at = clock_timestamp()
FROM candidates c WHERE {eligible}
RETURNING p.platform_post_id;
COMMIT;
"""
    if readonly:
        return cte + f"""SELECT count(*) AS source_candidates, count(p.id) AS scoped_rows,
  count(*) FILTER (WHERE md5(p.transcript) = c.transcript_md5) AS exact_transcript_matches,
  count(*) FILTER (WHERE md5(p.transcript) = c.transcript_md5 AND {empty}) AS eligible_rows
FROM candidates c LEFT JOIN public.content_posts p ON {identity};
"""
    return "BEGIN;\n" + cte + f"""UPDATE public.content_posts p
SET metadata = COALESCE(p.metadata, '{{}}'::jsonb) || jsonb_build_object(
    'transcript_segments', c.segments, 'transcript_timing_restore', c.provenance),
    updated_at = clock_timestamp()
FROM candidates c
WHERE {identity}
  AND md5(p.transcript) = c.transcript_md5 AND {empty}
RETURNING p.platform_post_id, jsonb_array_length(p.metadata->'transcript_segments') AS segment_count;
COMMIT;
"""


def source_commit(source: Path) -> str | None:
    try:
        relative = source.resolve().relative_to(ROOT)
        revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        committed = subprocess.check_output(["git", "-C", str(ROOT), "show", f"{revision}:{relative}"], stderr=subprocess.DEVNULL)
        return revision if committed == source.read_bytes() else None
    except (ValueError, OSError, subprocess.CalledProcessError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--output-sql", type=Path)
    parser.add_argument("--readonly-sql", action="store_true", help="Generate a database preflight SELECT instead of DML")
    parser.add_argument("--provenance-only", action="store_true", help="Annotate an already restored matching source; preserve existing timings")
    args = parser.parse_args()
    records = load_candidates(args.source, commit=source_commit(args.source))
    if args.output_sql:
        args.output_sql.write_text(render_sql(records, readonly=args.readonly_sql,
                                             provenance_only=args.provenance_only), encoding="utf-8")
    print(json.dumps({"validated_candidates": len(records), "database_connected": False,
        "sql_file": str(args.output_sql) if args.output_sql else None,
        "sql_kind": "select" if args.readonly_sql else "guarded_update" if args.output_sql else None,
        "source_sha256": records[0]["provenance"]["source_sha256"],
        "reported_duration_mismatches": sum(row["provenance"]["duration_consistent"] is False for row in records),
        "reported_duration_missing": sum(row["provenance"]["source_duration_sec"] is None for row in records),
        "source_commit": records[0]["provenance"]["source_commit"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
