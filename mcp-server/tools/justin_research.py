"""Read Justin's public creator research export from the private pilot bucket."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import time
from contextlib import closing
from functools import lru_cache
from threading import Lock
from typing import Literal


KEY = "portfolio/v1/claude/research-v1.json.gz"
_lock = Lock()
_cached = None
_etag = None
_check_after = 0.0
_last_refresh_failed = False

Scope = Literal["archive", "all", "study", "starter", "catalog"]
Order = Literal["relative_views", "views", "recent", "lowest_relative_views"]


@lru_cache(maxsize=1)
def storage():
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=os.environ["JUSTIN_RESEARCH_S3_ENDPOINT"],
                        region_name=os.environ["JUSTIN_RESEARCH_S3_REGION"],
                        aws_access_key_id=os.environ["JUSTIN_RESEARCH_S3_KEY"],
                        aws_secret_access_key=os.environ["JUSTIN_RESEARCH_S3_SECRET"],
                        config=Config(s3={"addressing_style": "virtual"}, connect_timeout=4, read_timeout=15,
                                      retries={"mode": "standard", "total_max_attempts": 3}))


def download(client, bucket, head):
    size = head["ContentLength"]
    if not 0 < size <= 128 * 1024 * 1024:
        raise ValueError("Invalid Justin archive size")
    packed = bytearray()
    for start in range(0, size, 2 * 1024 * 1024):
        end = min(start + 2 * 1024 * 1024, size) - 1
        response = client.get_object(Bucket=bucket, Key=KEY, Range=f"bytes={start}-{end}", IfMatch=head["ETag"])
        with closing(response["Body"]) as stream:
            chunk = stream.read()
        if len(chunk) != end - start + 1:
            raise ValueError("Incomplete Justin archive")
        packed.extend(chunk)
    if hashlib.sha256(packed).hexdigest() != head["Metadata"].get("sha256"):
        raise ValueError("Justin archive checksum mismatch")
    data = json.loads(gzip.decompress(packed))
    if data["schema"] != 1 or not data["coverage"] or not data["posts"]:
        raise ValueError("Invalid Justin research export")
    # Editors can identify a place the automated captions misheard. Index the exact cited post.
    labels = {}
    for brief_text in data.get("briefs", {}).values():
        for title, url in re.findall(r"\[([^\]\n]+)\]\((https://[^\s)]+)\)", brief_text):
            labels.setdefault(url.rstrip("/"), set()).add(title)
    for post in data["posts"]:
        names = labels.get((post.get("url") or "").rstrip("/"))
        if names:
            post["labels_from_project_briefs"] = sorted(names)
    return data


def snapshot():
    global _cached, _etag, _check_after, _last_refresh_failed
    with _lock:
        if time.monotonic() >= _check_after:
            try:
                client = storage()
                bucket = os.environ["JUSTIN_RESEARCH_S3_BUCKET"]
                head = client.head_object(Bucket=bucket, Key=KEY)
                if head["ETag"] != _etag:
                    _cached = download(client, bucket, head)
                    _etag = head["ETag"]
                _last_refresh_failed = False
                _check_after = time.monotonic() + 120
            except Exception as exc:
                _last_refresh_failed = True
                _check_after = time.monotonic() + 10
                logging.getLogger(__name__).warning("Justin archive refresh failed (%s)", type(exc).__name__)
        if _cached is None:
            raise RuntimeError("Justin's research export is temporarily unavailable. Retry shortly.")
        return _cached, {"exported_at": _cached["exported_at"], "study_published_at": _cached["study_published_at"],
                         "study_release": _cached["release"], "serving_last_known_copy": _last_refresh_failed}


def in_topic(item, topic):
    if not topic:
        return True
    term = topic.strip().casefold()
    aliases = {"fashion": "SF fashion and thrift", "thrift": "SF fashion and thrift",
               "haight": "SF fashion and thrift", "vlog": "SF day vlogs", "day vlog": "SF day vlogs",
               "laundry": "Family laundromat", "tutoring": "Adult-led tutoring",
               "learning center": "Adult-led tutoring"}
    return aliases.get(term, term).casefold() in item["topic"].casefold()


def overview(topic: str | None = None):
    data, freshness = snapshot()
    coverage = [r for r in data["coverage"] if in_topic(r, topic)]
    fields = ("topic", "creator", "tiktok_handle", "tiktok_native_entries", "instagram_verified_video_posts",
              "archived_tiktok", "archived_instagram", "timed_transcripts", "component_cards")
    starters = [{"creator": s["creator"], "topic": s["lane"], "platform": s["platform"], "owner": s["owner"],
                 "anchor_ids": list(s["examples"])} for s in data["starters"] if in_topic({"topic": s["lane"]}, topic)]
    rows = [p for p in data["posts"] if in_topic(p, topic)]
    in_study = [p for p in rows if p.get("study")]
    return {"project": "Justin Lee's SF creator and family-business research", "freshness": freshness,
            "counts": {"searchable_posts": len(rows), "verified_archive_videos": sum(p["collection"] == "archive" for p in rows),
                       "historical_study_videos": len(in_study),
                       "timed_transcripts_at_study_release": sum(r["timed_transcripts"] for r in coverage),
                       "study_videos_with_timed_transcripts_now": sum(bool(p.get("cues")) for p in in_study),
                       "searchable_posts_with_timed_transcripts": sum(bool(p.get("cues")) for p in rows)},
            "historical_creator_coverage": [{k: r[k] for k in fields} for r in coverage],
            "starter_references": starters,
            "available_briefs": list(data["briefs"]),
            "format_results": [r for r in data["format_tests"] if in_topic(r, topic)],
            "reading_notes": "Study ratios use the views recorded for that study and the median of up to 40 neighboring dated posts "
                             "from the same creator and platform, with at least five peers. Eligible posts were at least seven days old. "
                             "Check eligible_ratios and below before calling a format consistent. Daily observations may be newer. "
                             "Starter references have a narrower evidence base. OCR covers sampled opening frames only."}


def brief(name: str, offset: int = 0):
    data, freshness = snapshot()
    if name not in data["briefs"] or offset < 0:
        raise ValueError("Choose a brief from the overview and a nonnegative character offset")
    body = data["briefs"][name]
    end = offset + 8000
    return {"name": name, "freshness": freshness, "text": body[offset:end],
            "next_offset": end if end < len(body) else None}


def preview(p):
    fields = ("platform", "owner", "post_id", "creator", "topic", "collection", "media_type", "url", "published",
              "seconds", "latest_views", "views_observed_at", "transcript_source")
    result = {f: p.get(f) for f in fields}
    if p.get("labels_from_project_briefs"):
        result["labels_from_project_briefs"] = p["labels_from_project_briefs"]
    result.update(caption_preview=(p.get("caption") or "")[:220], timed_cue_count=len(p.get("cues", [])))
    if p.get("study"):
        result["study"] = {k: p["study"][k] for k in ("views", "measured_at", "relative_views", "neighbor_median",
                                                          "eligible", "format", "hook", "payoff")}
    return result


def search(topic: str | None = None, creator: str | None = None, platform: str | None = None, query: str | None = None,
           scope: Scope = "archive", order: Order = "relative_views", with_transcript: bool = False,
           limit: int = 8, offset: int = 0):
    if not 1 <= limit <= 30 or offset < 0:
        raise ValueError("Use a limit from 1 through 30 and a nonnegative offset")
    data, freshness = snapshot()
    handle = (creator or "").strip().lstrip("@").casefold()
    terms = (query or "").casefold().split()
    results = []
    for p in data["posts"]:
        if not in_topic(p, topic) or (platform and platform.casefold() != p["platform"]):
            continue
        if handle and handle not in p["owner"].casefold() and handle not in p["creator"].casefold():
            continue
        if scope == "study" and not p.get("study"):
            continue
        if scope == "starter" and not (p.get("starter_angle") or p["collection"] == "starter"):
            continue
        if scope in ("archive", "catalog") and scope != p["collection"]:
            continue
        if with_transcript and not p.get("cues"):
            continue
        if terms:
            study = p.get("study", {})
            labels = [p["creator"], p["topic"], p.get("caption"), p.get("starter_angle"),
                      *p.get("labels_from_project_briefs", []), *[study.get(k) for k in ("format","hook","payoff","note")],
                      *(c[2] for c in p.get("cues", [])), *(f.get("text") for f in p.get("opening_ocr", []))]
            body = " ".join(str(v) for v in labels if v).replace("_", " ").casefold()
            if not all(t.replace("_", " ") in body for t in terms):
                continue
        results.append(p)
    def rank(p):
        if order == "recent":
            return (p.get("published") or "", p["post_id"])
        if order == "views":
            val = p.get("latest_views")
        else:
            study = p.get("study", {})
            val = study.get("relative_views") if study.get("eligible") else None
        if val is not None and order == "lowest_relative_views":
            val = -val
        return (val is not None, val if val is not None else 0, p.get("published") or "", p["post_id"])
    results.sort(key=rank, reverse=True)
    return {"freshness": freshness, "total_matches": len(results), "offset": offset,
            "next_offset": offset + limit if offset + limit < len(results) else None,
            "posts": [preview(p) for p in results[offset:offset + limit]]}


def video(platform: str, post_id: str, owner: str | None = None, cue_offset: int = 0, cue_limit: int = 50):
    if cue_offset < 0 or not 1 <= cue_limit <= 120:
        raise ValueError("Use a nonnegative cue_offset and a cue_limit from 1 through 120")
    data, freshness = snapshot()
    hits = [p for p in data["posts"] if p["platform"] == platform.lower() and p["post_id"] == post_id and
            (not owner or owner.lstrip("@").casefold() == p["owner"].casefold())]
    if len(hits) != 1:
        return {"found": False, "matching_owners": [r["owner"] for r in hits], "freshness": freshness}
    p = hits[0]
    cues = p.get("cues", [])
    return {"found": True, "freshness": freshness, "post": preview(p), "caption": p.get("caption"),
            "study": p.get("study"), "starter_angle": p.get("starter_angle"),
            "metric_observations": p["observations"][-30:], "total_observations": len(p["observations"]),
            "metric_fields": "Each observation contains only the public counters available at its timestamp. Missing counts are unknown.",
            "opening_ocr": p.get("opening_ocr", []), "transcript_source": p.get("transcript_source"),
            "total_cues": len(cues), "cue_offset": cue_offset,
            "next_cue_offset": cue_offset + cue_limit if cue_offset + cue_limit < len(cues) else None,
            "transcript": [{"start_seconds": start, "end_seconds": end, "text": words}
                           for start, end, words in cues[cue_offset:cue_offset + cue_limit]]}
