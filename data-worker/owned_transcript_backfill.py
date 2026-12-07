"""Collect verified evidence for missing owned DocMap TikTok transcripts.

The input is a scoped database manifest. Collection does not write to the database.
Per-post receipts allow interrupted work to resume without repeating successful work.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import peer_enrichment_collect as public


def timestamp(value):
    parts = value.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("invalid timestamp")
    seconds = float(parts[-1])
    minutes = int(parts[-2])
    hours = int(parts[0]) if len(parts) == 3 else 0
    if not 0 <= seconds < 60 or not 0 <= minutes < 60 or hours < 0:
        raise ValueError("invalid timestamp")
    return 3600 * hours + 60 * minutes + seconds


def caption_evidence(item):
    video = item.get("video") or {}
    duration = public._number(video.get("duration"))
    for track in video.get("subtitleInfos") or []:
        language = str(track.get("LanguageCodeName") or "").lower().split("-")[0]
        if language not in ("en", "eng") or str(track.get("Format")).lower() != "webvtt" or not duration:
            continue
        try:
            raw = public._public_bytes(track["Url"], max_bytes=2 * 1024**2, allowed=public._media_url)
            vtt = raw.decode("utf-8-sig").replace("\r\n", "\n")
            if not vtt.startswith("WEBVTT"):
                continue
            rows = []
            for block in re.split(r"\n\s*\n", vtt.strip()):
                lines = block.splitlines()
                index = next((i for i, line in enumerate(lines) if " --> " in line), None)
                if index is None:
                    continue
                start, end = lines[index].split(" --> ", 1)
                words = html.unescape(re.sub(r"<[^>]+>", "", " ".join(lines[index + 1:]))).strip()
                rows.append({"start": timestamp(start.strip()), "end": timestamp(end.split()[0]), "text": words})
            if not rows:
                continue
            text = " ".join(row["text"] for row in rows)
            # The platform rounds video duration to whole seconds. Preserve native cue boundaries.
            rows = public._validate_segments(rows, text, duration + 1.0)
            return {"status": "present", "fields": {"transcript": text}, "metadata": {"transcript_segments": rows},
                    "provenance": {"source": "tiktok_native_webvtt", "language": track["LanguageCodeName"],
                                   "caption_source": track.get("Source"), "duration_sec": duration,
                                   "caption_sha256": hashlib.sha256(raw).hexdigest()}}
        except (ValueError, IndexError, KeyError, public.EnrichmentError):
            continue
    return None


def collect(target, destination, captions_only):
    post_id = target["platform_post_id"]
    if not re.fullmatch(r"[0-9]{5,25}", post_id):
        raise ValueError("invalid manifest ID")
    url = f"https://www.tiktok.com/@docmap/video/{post_id}"
    if target["post_url"] != url:
        raise ValueError("invalid manifest URL")
    dest = destination / (post_id + ".json")
    if dest.is_file():
        prior = json.loads(dest.read_text(encoding="utf-8"))
        if prior["status"] not in ("retry", "needs_audio"):
            return prior["status"]
    try:
        item = public._public_source("docmap", post_id, url)
        result = caption_evidence(item)
        payload = public._public_metadata(item, "docmap", post_id, url)
        music = item.get("music") or {}
        if not result and payload["_verified_no_audio"]:
            result = {"status": "not_present", "fields": {}, "metadata": {"transcript_segments": []},
                      "provenance": {"source": "tiktok_public_page", "reason": "photo_without_audio"}}
        if not result and payload["_public_photo"] and music.get("id") and music.get("authorName"):
            # A TikTok photo post has a single attached sound. Distinguish another
            # creator's soundtrack from an owned voiceover; do not call the track silent.
            author = str(music["authorName"]).lstrip("@").casefold()
            owner = item["author"]
            known_names = {str(owner.get(k) or "").lstrip("@").casefold() for k in ("uniqueId", "nickname")}
            if author not in known_names and str(music["id"]) != "0":
                result = {"status": "soundtrack_only", "fields": {}, "metadata": {"transcript_segments": []},
                          "provenance": {"source": "tiktok_public_page", "reason": "photo_with_external_soundtrack",
                                         "audio_attribution": music["authorName"], "sound_id": str(music["id"]),
                                         "slide_count": len(item["imagePost"]["images"])}}
        if not result and captions_only:
            result = {"status": "needs_audio", "provenance": {"source": "tiktok_public_page"}}
        if not result:
            with TemporaryDirectory() as tmp:
                folder = Path(tmp)
                media, details = public._media(folder, payload, url, require_video=False, allow_video_without_audio=True)
                result = public._transcript(folder, media, payload, details, post_id)
    except public.SourceUnavailable as exc:
        result = {"status": "unavailable", "provenance": dict(exc.proof)}
    except Exception as exc:
        result = {"status": "retry", "provenance": {"reason": getattr(exc, "reason", type(exc).__name__)}}
    result["provenance"].update({"post_url": url, "account_handle": "docmap", "video_id": post_id,
                                 "captured_at": datetime.now(timezone.utc).isoformat()})
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    temp.replace(dest)
    return result["status"]


def apply_existing(targets, destination, client):
    from collections import Counter
    counts = Counter()
    for target in targets:
        post_id = target["platform_post_id"]
        file = destination / (post_id + ".json")
        if not file.is_file():
            counts["pending"] += 1
            continue
        result = json.loads(file.read_text(encoding="utf-8"))
        status = result["status"]
        if status not in {"present", "not_present", "soundtrack_only", "unavailable"}:
            counts[status] += 1
            continue
        proof = result["provenance"]
        url = f"https://www.tiktok.com/@docmap/video/{post_id}"
        if (not re.fullmatch(r"[0-9]{5,25}", post_id) or target["post_url"] != url or
                proof["post_url"] != url or proof["account_handle"] != "docmap" or proof["video_id"] != post_id):
            raise ValueError("Inconsistent receipt identity")
        words = (result.get("fields") or {}).get("transcript") or ""
        segments = (result.get("metadata") or {}).get("transcript_segments", [])
        if ((status == "present") != bool(words.strip()) or
                " ".join(row["text"].strip() for row in segments) != words.strip()):
            raise ValueError("Inconsistent receipt text and timings")
        def scoped(query):
            return query.eq("platform", "tiktok").eq("account_handle", "docmap").eq(
                "owner_scope", "docmap").eq("platform_post_id", post_id).eq("post_url", url)
        for _ in range(3):
            rows = scoped(client.table("content_posts").select("id,updated_at,metadata,transcript")).limit(2).execute().data
            if len(rows) != 1:
                raise ValueError("Owned post identity missing")
            row = rows[0]
            metadata = dict(row["metadata"] or {})
            if metadata.get("transcript_backfill") == proof:
                counts["already_saved"] += 1
                break
            if (row["transcript"] or "").strip() or metadata.get("transcript_segments") or metadata.get("transcript_status") != "pending":
                counts["changed_before_write"] += 1
                break
            metadata.update(transcript_backfill=proof, transcript_segments=segments,
                            transcript_status="transcribed" if status == "present" else status,
                            is_catalog_stub=(status == "unavailable"))
            if proof["source"] == "faster_whisper":
                metadata["whisper_model"] = proof["model"]
            update = {"metadata": metadata, "updated_at": datetime.now(timezone.utc).isoformat()}
            if status == "present":
                update["transcript"] = words
            saved = scoped(client.table("content_posts").update(update)).eq("id", row["id"]).eq(
                "updated_at", row["updated_at"]).execute().data
            if len(saved) == 1 and saved[0]["metadata"].get("transcript_backfill") == proof:
                if (saved[0].get("transcript") or "") != words or saved[0]["metadata"]["transcript_segments"] != segments:
                    raise RuntimeError("Transcript evidence readback mismatch")
                counts["saved_" + status] += 1
                break
        else:
            raise RuntimeError("Owned post changed during all conditional writes")
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--captions-only", action="store_true")
    parser.add_argument("--apply-existing", action="store_true", help="Apply verified receipts to currently pending owned rows")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    targets = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    if args.apply_existing:
        from common.supabase_client import get_client
        print(apply_existing(targets, args.out, get_client()), flush=True)
        raise SystemExit(0)
    from collections import Counter
    with ThreadPoolExecutor(args.workers) as pool:
        print(dict(Counter(pool.map(lambda row: collect(row, args.out, args.captions_only), targets))), flush=True)
