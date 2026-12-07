"""One scoped public-video enrichment layer, with temporary media only.

The scheduler runs this module in a disposable child process. No database writes,
catalogue refresh, embedding, or DocMap data-directory access happens here.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import urllib.error
import urllib.parse
import urllib.request
from social_metrics import tiktok_uploader_handle

ACCOUNTS = frozenset({"endobowelsurgeon", "drleewarren", "robotic.endosurgeon"})
LAYERS = frozenset({"caption", "transcript", "ocr", "components"})
OPENING_SECONDS = (0.0, 0.5, 1.0, 2.0)
MAX_MEDIA_BYTES = 80 * 1024**2
MAX_DURATION_SECONDS = 1800
ASR_FINAL_TAIL_TOLERANCE_SECONDS = 0.25
MAX_PHOTO_SLIDES = 35
MAX_IMAGE_BYTES = 8 * 1024**2
VERSION = 2


class EnrichmentError(RuntimeError):
    """A stable reason code, never a provider response or command output."""

    def __init__(self, reason: str, *, diagnostics: dict | None = None):
        self.reason = reason
        self.diagnostics = diagnostics or {}
        super().__init__(reason)


def _identity(post: dict) -> tuple[str, str, str]:
    if not isinstance(post, dict):
        raise EnrichmentError("invalid_post")
    handle = post.get("account_handle")
    video_id = post.get("platform_post_id")
    if (post.get("platform") != "tiktok" or handle not in ACCOUNTS
            or post.get("owner_scope") != f"peer:{handle}"
            or not isinstance(video_id, str) or not re.fullmatch(r"[0-9]{5,25}", video_id)):
        raise EnrichmentError("invalid_scope")
    url = f"https://www.tiktok.com/@{handle}/video/{video_id}"
    if post.get("post_url") != url:
        raise EnrichmentError("invalid_url")
    return handle, video_id, url


def _run(command: list[str], *, timeout: int, max_bytes: int = 4 * 1024**2) -> bytes:
    try:
        output = subprocess.run(command, check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        raise EnrichmentError("provider_timeout") from None
    except (subprocess.CalledProcessError, OSError):
        raise EnrichmentError("provider_command_failed") from None
    if len(output) > max_bytes:
        raise EnrichmentError("provider_output_too_large")
    return output


def _json(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise EnrichmentError("invalid_provider_json") from None
    if not isinstance(value, dict):
        raise EnrichmentError("invalid_provider_json")
    return value


def _yt_args() -> list[str]:
    return [sys.executable, "-m", "yt_dlp", "--compat-options", "no-certifi", "--ignore-config", "--no-playlist",
            "--no-warnings", "--socket-timeout", "20", "--retries", "0",
            "--fragment-retries", "0"]


class SourceUnavailable(EnrichmentError):
    """Only a canonical public-page status can establish unavailability."""
    def __init__(self, proof: dict):
        self.proof = proof
        super().__init__(proof["reason"])


def _public_source(handle: str, video_id: str, url: str) -> dict:
    if (handle not in ACCOUNTS and handle != "docmap" or not re.fullmatch(r"[0-9]{5,25}", str(video_id))
            or url != f"https://www.tiktok.com/@{handle}/video/{video_id}"):
        raise EnrichmentError("invalid_public_source_identity")
    photo_url = f"https://www.tiktok.com/@{handle}/photo/{video_id}"
    endpoints = {url, photo_url, url + "?lang=en", photo_url + "?lang=en"}
    for index, request_url in enumerate((url, url + "?lang=en")):
        try:
            raw = _public_bytes(request_url, max_bytes=4 * 1024**2,
                                allowed=lambda candidate: candidate in endpoints)
            return _public_source_item(raw, handle, video_id, url)
        except SourceUnavailable:
            raise
        except EnrichmentError as exc:
            # A single locale query can recover an empty/inconsistent public
            # response. Every response still needs the exact source identity;
            # explicit access flags and unsafe redirects are never bypassed.
            if index or exc.reason in {"public_source_url_rejected", "public_source_access_flags"}:
                raise
    raise EnrichmentError("public_structured_source_unavailable")


def _public_source_item(raw: bytes, handle: str, video_id: str, url: str) -> dict:
    try:
        match = re.search(r'<script\b(?=[^>]*\bid=[\'"]__UNIVERSAL_DATA_FOR_REHYDRATION__[\'"])[^>]*>(.*?)</script>',
                          raw.decode("utf-8"), re.S)
        detail = json.loads(match[1])["__DEFAULT_SCOPE__"]["webapp.video-detail"]
        if not isinstance(detail, dict):
            raise ValueError()
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise EnrichmentError("public_structured_source_unavailable") from None
    status, message = detail.get("statusCode"), detail.get("statusMsg")
    if (handle == "docmap" and type(status) is int and status == 10204 and message == "item doesn't exist"
            and not (detail.get("itemInfo") or {}).get("itemStruct")):
        raise SourceUnavailable({"source": "tiktok_public_page", "source_status_code": status,
            "source_status_message": message, "reason": "source_reported_missing", "source_url": url,
            "captured_at": datetime.now(timezone.utc).isoformat()})
    if type(status) is int and status == 10204 and message in ("status_deleted", "status_self_see"):
        raise SourceUnavailable({"source": "tiktok_public_page", "source_status_code": status,
            "source_status_message": message,
            "reason": "source_reported_deleted" if message == "status_deleted" else "source_reported_restricted",
            "source_url": url, "captured_at": datetime.now(timezone.utc).isoformat()})
    item_info = detail.get("itemInfo")
    item = item_info.get("itemStruct") if isinstance(item_info, dict) else None
    author = item.get("author") if isinstance(item, dict) else None
    diagnostics = {"source_status_code": status if type(status) is int and 0 <= status <= 999999 else None,
        "source_status_code_type": type(status).__name__ if type(status) in (int, str, bool, float, dict, list, type(None)) else "other",
        "source_status_message": message if message in ("status_deleted", "status_self_see", "") else "other",
        "source_item_present": isinstance(item, dict),
        "source_video_matches": isinstance(item, dict) and str(item.get("id") or "") == video_id,
        "source_author_matches": isinstance(author, dict) and author.get("uniqueId") == handle}
    if type(status) is not int or status != 0:
        reason = f"public_source_status_{status}" if type(status) is int and 0 <= status <= 999999 else "public_source_status_unverified"
    elif not isinstance(item, dict):
        reason = "public_source_missing_item"
    elif not diagnostics["source_video_matches"]:
        reason = "public_source_video_mismatch"
    elif not diagnostics["source_author_matches"]:
        reason = "public_source_owner_mismatch"
    elif any(item.get(flag) for flag in ("privateItem", "secret", "forFriend", "isProhibited", "takeDown")):
        reason = "public_source_access_flags"
    else:
        return item
    raise EnrichmentError(reason, diagnostics=diagnostics)


def _media_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443) and not parsed.fragment
                and any(host.endswith(suffix) for suffix in (
                    ".tiktok.com", ".tiktokcdn.com", ".tiktokcdn-us.com", ".tiktokcdn-eu.com")))
    except (ValueError, TypeError):
        return False


def _same_media_identity(left: str, right: str) -> bool:
    """Match an opaque object path or explicit media IDs, never an endpoint alone."""
    try:
        a, b = urllib.parse.urlsplit(left), urllib.parse.urlsplit(right)
        if not _media_url(left) or not _media_url(right) or a.path != b.path:
            return False
        keys = {"video_id", "item_id", "music_id", "file_id"}
        aq, bq = urllib.parse.parse_qs(a.query), urllib.parse.parse_qs(b.query)
        identifiers = keys & (set(aq) | set(bq))
        if identifiers:
            return all(aq.get(key) and aq.get(key) == bq.get(key) for key in identifiers)
        # Signed CDN objects carry a long content token in their path. Generic
        # /aweme/v1/play endpoints require the identity parameters above.
        return any(re.fullmatch(r"[A-Za-z0-9_-]{16,}(?:\.[A-Za-z0-9]{2,5})?", part)
                   for part in a.path.split("/") if part)
    except (TypeError, ValueError):
        return False


def _source_formats(item: dict) -> list[dict]:
    video, formats = item.get("video") or {}, []
    for index, row in enumerate(video.get("bitrateInfo") or []):
        addr = row.get("PlayAddr") or {}
        urls = addr.get("UrlList") or []
        fallback_urls = []
        direct_urls = []
        for candidate_url in urls:
            if not isinstance(candidate_url, str) or not _media_url(candidate_url):
                continue
            parsed = urllib.parse.urlsplit(candidate_url)
            if parsed.hostname == "www.tiktok.com" and parsed.path.rstrip("/") == "/aweme/v1/play":
                query = urllib.parse.parse_qs(parsed.query)
                file_id = addr.get("FileId") or row.get("FileId")
                if (query.get("item_id") == [str(item.get("id"))]
                        and (not file_id or query.get("file_id") == [str(file_id)])
                        and (not addr.get("Uri") or query.get("video_id") == [str(addr["Uri"])])
                        ):
                    fallback_urls.append(candidate_url)
            else:
                direct_urls.append(candidate_url)
        candidate = next(iter(fallback_urls or direct_urls), None)
        if candidate:
            formats.append({"format_id": f"public-video-{index}", "url": candidate, "ext": "mp4",
                "vcodec": row.get("CodecType") or "h264", "acodec": "unknown",
                "width": addr.get("Width"), "height": addr.get("Height"),
                "filesize": _number(addr.get("DataSize")), "tbr": (_number(row.get("Bitrate")) or 0) / 1000})
    if not formats and isinstance(video.get("playAddr"), str) and _media_url(video["playAddr"]):
        formats.append({"format_id": "public-video", "url": video["playAddr"], "ext": "mp4",
            "vcodec": "h264", "acodec": "unknown", "width": video.get("width"),
            "height": video.get("height"), "filesize": _number(video.get("size"))})
    for index, row in enumerate(video.get("bitrateAudioInfo") or []):
        urls = row.get("UrlList") or {}
        ordered_urls = []
        for key in ("FallbackUrl", "MainUrl", "BackupUrl"):
            candidate_url = urls.get(key)
            if not isinstance(candidate_url, str) or not _media_url(candidate_url):
                continue
            if key == "FallbackUrl":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(candidate_url).query)
                if query.get("item_id") != [str(item.get("id"))]:
                    continue
                if row.get("FileId") and query.get("file_id") != [str(row["FileId"])]:
                    continue
            ordered_urls.append(candidate_url)
        candidate = next(iter(ordered_urls), None)
        if candidate:
            formats.append({"format_id": f"public-source-audio-{index}", "url": candidate,
                "ext": "m4a", "vcodec": "none", "acodec": "aac",
                "filesize": _number(row.get("AudioDataSize")), "abr": (_number(row.get("Bitrate")) or 0) / 1000})
    return formats


def _public_metadata(item: dict, handle: str, video_id: str, url: str) -> dict:
    formats = _source_formats(item)
    is_photo = bool((item.get("imagePost") or {}).get("images"))
    music = item.get("music") or {}
    # Photo music is its advertised soundtrack, not an assertion of speech.
    if is_photo and isinstance(music.get("playUrl"), str) and _media_url(music["playUrl"]):
        formats.append({"format_id": "public-photo-audio", "url": music["playUrl"],
                        "ext": "mp3", "vcodec": "none", "acodec": "mp3"})
    return {"id": video_id, "webpage_url": url, "uploader_id": handle,
            "description": item.get("desc"), "duration": (item.get("video") or {}).get("duration"),
            "formats": formats, "_public_item": item, "_public_photo": is_photo,
            "_public_source_observed_at": datetime.now(timezone.utc).isoformat(),
            "_public_photo_audio_verified": bool(is_photo and any(row.get("format_id") == "public-photo-audio" for row in formats)),
            "confirmed_audio_absent": bool(is_photo and not formats and str(music.get("id")) == "0"
                and music.get("playUrl") == "" and (item.get("video") or {}).get("playAddr") == ""
                and (item.get("video") or {}).get("downloadAddr") == ""),
            "_verified_no_audio": bool(is_photo and not formats and str(music.get("id")) == "0"
                and music.get("playUrl") == "" and (item.get("video") or {}).get("playAddr") == ""
                and (item.get("video") or {}).get("downloadAddr") == "")}


def _metadata(handle: str, video_id: str, url: str) -> dict:
    try:
        payload = _json(_run([*_yt_args(), "--dump-single-json", "--skip-download", url], timeout=60))
    except EnrichmentError:
        return _public_metadata(_public_source(handle, video_id, url), handle, video_id, url)
    uploader = tiktok_uploader_handle(payload)
    if (str(payload.get("id") or "") != video_id or payload.get("webpage_url") != url
            or uploader != handle):
        raise EnrichmentError("provider_identity_mismatch")
    for key in ("_public_item", "_public_photo", "confirmed_audio_absent", "_verified_no_audio", "_public_source_observed_at", "_public_photo_audio_verified"):
        payload.pop(key, None)
    if _only_audio_formats(payload):
        try:
            public_item = _public_source(handle, video_id, url)
        except SourceUnavailable:
            raise
        except EnrichmentError:
            return payload  # Audio identity remains unverified until source evidence exists.
        if isinstance((public_item.get("imagePost") or {}).get("images"), list) and public_item["imagePost"]["images"]:
            verified = _public_metadata(public_item, handle, video_id, url)
            music_url = (public_item.get("music") or {}).get("playUrl")
            music_source = music_url if isinstance(music_url, str) and _media_url(music_url) else None
            matched = [row for row in payload.get("formats") or [] if isinstance(row, dict)
                       and row.get("vcodec") == "none" and row.get("acodec") not in (None, "none")
                       and isinstance(row.get("url"), str) and _media_url(row["url"])
                       and music_source and _same_media_identity(row["url"], music_source)]
            if matched:
                verified["formats"] = matched
                verified["_public_photo_audio_verified"] = True
            return verified
    return payload


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _advertised_audio(payload: dict) -> bool | None:
    """Unknown audio is not proof of a silent/no-audio source."""
    formats = payload.get("formats") or [payload]
    declarations = [row.get("acodec") for row in formats if isinstance(row, dict)]
    if any(value and value != "none" for value in declarations):
        return True
    if declarations and all(value == "none" for value in declarations):
        return False
    return None


def _only_audio_formats(payload: dict) -> bool:
    formats = payload.get("formats") or [payload]
    return bool(formats) and all(isinstance(row, dict) and row.get("vcodec") == "none"
                                 for row in formats) and _advertised_audio(payload) is True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _image_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443) and not parsed.fragment
                and any(host.endswith(suffix) for suffix in (
                    ".tiktokcdn.com", ".tiktokcdn-us.com", ".tiktokcdn-eu.com")))
    except (ValueError, TypeError):
        return False


def _public_bytes(url: str, *, max_bytes: int, allowed) -> bytes:
    """No cookies/login, bounded reads, and validate every redirect before opening."""
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(4):
        if not isinstance(url, str) or not allowed(url):
            raise EnrichmentError("public_source_url_rejected")
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with opener.open(request, timeout=20) as response:
                raw = response.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location")
            code = exc.code
            exc.close()
            if code in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location)
                continue
            raise EnrichmentError("public_source_unavailable") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise EnrichmentError("public_source_fetch_failed") from None
        if len(raw) > max_bytes:
            raise EnrichmentError("public_source_too_large")
        if not raw:
            raise EnrichmentError("public_source_empty")
        return raw
    raise EnrichmentError("public_source_redirect_limit")


def _photo_source(handle: str, video_id: str, url: str) -> list[dict]:
    try:
        item = _public_source(handle, video_id, url)
    except EnrichmentError as exc:
        if exc.reason in {"public_source_identity_mismatch", "public_source_video_mismatch", "public_source_owner_mismatch", "public_source_access_flags"}:
            raise EnrichmentError("photo_source_identity_mismatch") from None
        raise
    images = (item.get("imagePost") or {}).get("images")
    if not isinstance(images, list) or not images:
        raise EnrichmentError("unsupported_visual_media")
    if len(images) > MAX_PHOTO_SLIDES:
        raise EnrichmentError("photo_slide_limit_exceeded")
    verified = []
    for image in images:
        if not isinstance(image, dict):
            raise EnrichmentError("incomplete_photo_source")
        urls = (image.get("imageURL") or {}).get("urlList")
        width, height = _number(image.get("imageWidth")), _number(image.get("imageHeight"))
        if (not isinstance(urls, list) or not urls or not all(isinstance(value, str) for value in urls)
                or width is None or height is None or not 0 < width <= 8192 or not 0 < height <= 8192
                or width * height > 40_000_000):
            raise EnrichmentError("incomplete_photo_source")
        image_url = next((candidate for candidate in urls if _image_url(candidate)), None)
        if image_url is None:
            raise EnrichmentError("public_source_url_rejected")
        verified.append({"url": image_url, "width": width, "height": height})
    return verified


def _photo_ocr(path: Path, handle: str, video_id: str, url: str) -> dict:
    images = _photo_source(handle, video_id, url)
    results, hashes = [], []
    total_bytes = 0
    for index, image in enumerate(images):
        raw = _public_bytes(image["url"], max_bytes=MAX_IMAGE_BYTES, allowed=_image_url)
        total_bytes += len(raw)
        if total_bytes > MAX_MEDIA_BYTES:
            raise EnrichmentError("photo_media_limit_exceeded")
        source = path / f"slide-{index}.image"
        source.write_bytes(raw)
        probe = _json(_run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)], timeout=20))
        streams = probe.get("streams") or []
        if len(streams) != 1 or streams[0].get("codec_type") != "video":
            raise EnrichmentError("invalid_photo_media")
        width, height = _number(streams[0].get("width")), _number(streams[0].get("height"))
        if (width is None or height is None or not 0 < width <= 8192 or not 0 < height <= 8192
                or width * height > 40_000_000):
            raise EnrichmentError("invalid_photo_dimensions")
        frame = path / f"slide-{index}.png"
        _run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-frames:v", "1",
              "-vf", "scale='min(1080,iw)':-2", "-y", str(frame)], timeout=30)
        if not frame.is_file() or not frame.stat().st_size:
            raise EnrichmentError("photo_frame_missing")
        try:
            text = _run(["tesseract", str(frame), "stdout"], timeout=30, max_bytes=256 * 1024).decode("utf-8").strip()
        except UnicodeDecodeError:
            raise EnrichmentError("invalid_ocr_text") from None
        results.append({"slide_index": index, "text": text})
        hashes.append(hashlib.sha256(raw).hexdigest())
    return {"status": "present" if any(row["text"] for row in results) else "not_present", "fields": {},
        "metadata": {"ocr_evidence": {"scope": "photo_slides", "coordinate": "slide_index",
            "model": "tesseract", "frames": list(range(len(images))), "results": results,
            "sampling_complete": True, "slide_count": len(images)}},
        "provenance": {"source": "public_tiktok_photo", "model": "tesseract", "source_url": url,
            "sample_scope": "photo_slides", "coordinate": "slide_index", "slide_count": len(images),
            "media_sha256": hashlib.sha256("".join(hashes).encode()).hexdigest()}}


def _original_audio_fallback(path: Path, payload: dict, url: str) -> bool:
    match = re.fullmatch(r"https://www\.tiktok\.com/@([^/]+)/video/([0-9]{5,25})", url)
    if match is None:
        raise EnrichmentError("invalid_public_source_identity")
    item = payload.get("_public_item")
    if not isinstance(item, dict):
        item = _public_source(match[1], match[2], url)
    elif (str(item.get("id")) != match[2] or (item.get("author") or {}).get("uniqueId") != match[1]
          or any(item.get(flag) for flag in ("privateItem", "secret", "forFriend", "isProhibited", "takeDown"))):
        raise EnrichmentError("public_source_identity_mismatch")
    audio_rows = [row for row in _source_formats(item) if row.get("vcodec") == "none"
                  and (_number(row.get("filesize")) is None
                       or 0 < _number(row["filesize"]) <= MAX_MEDIA_BYTES)]
    if not audio_rows:
        return False
    audio_row = max(audio_rows, key=lambda row: _number(row.get("abr")) or 0)
    audio_bytes = _public_bytes(audio_row["url"], max_bytes=MAX_MEDIA_BYTES, allowed=_media_url)
    for failed_media in path.glob("media.*"):
        if failed_media.is_file():
            failed_media.unlink()
    (path / "media.m4a").write_bytes(audio_bytes)
    return True


def _probe_media(path: Path, source_duration: float | None, require_video: bool) -> tuple[Path, float, bool, bool]:
    media = [p for p in path.glob("media.*") if p.suffix in {
        ".mp4", ".webm", ".mov", ".mkv", ".m4a", ".aac", ".mp3", ".ogg", ".opus"}]
    if len(media) != 1 or not 0 < media[0].stat().st_size <= MAX_MEDIA_BYTES:
        raise EnrichmentError("invalid_media_size")
    probe = _json(_run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
                        "-of", "json", str(media[0])], timeout=30))
    streams = probe.get("streams") or []
    visual = any(row.get("codec_type") == "video" for row in streams)
    if require_video and not visual:
        raise EnrichmentError("unsupported_visual_media")
    duration = _number((probe.get("format") or {}).get("duration"))
    if duration is None or not 0 < duration <= MAX_DURATION_SECONDS:
        raise EnrichmentError("invalid_media_duration")
    if source_duration and abs(source_duration - duration) > 2:
        raise EnrichmentError("source_media_duration_mismatch")
    audio = any(row.get("codec_type") == "audio" for row in streams)
    if not visual and not audio:
        raise EnrichmentError("missing_media_streams")
    return media[0], duration, audio, visual


def _media(path: Path, payload: dict, url: str, *, require_video: bool = True, allow_video_without_audio: bool = False) -> tuple[Path, dict]:
    formats = [row for row in payload.get("formats") or [] if isinstance(row, dict)]
    source_duration = _number(payload.get("duration"))
    source_audio = []
    def fits(row):
        size = _number(row.get("filesize"))
        return size is not None and 0 < size <= MAX_MEDIA_BYTES
    combined = [row for row in formats if row.get("vcodec") != "none" and row.get("acodec") != "none"]
    fitting_combined = [row for row in combined if fits(row) and row.get("acodec") not in (None, "unknown")]
    if not require_video and not fitting_combined and not payload.get("_public_photo"):
        item = payload.get("_public_item")
        if item is None:
            match = re.fullmatch(r"https://www\.tiktok\.com/@([^/]+)/video/([0-9]{5,25})", url)
            try:
                item = _public_source(match[1], match[2], url) if match else None
            except SourceUnavailable:
                raise
            except EnrichmentError:
                item = None
        if item:
            source_audio = [row for row in _source_formats(item) if row.get("vcodec") == "none"]
    use_source_audio = not require_video and not fitting_combined and bool(source_audio)
    candidates = ([row for row in formats if row.get("vcodec") != "none"] if require_video
                  else fitting_combined or source_audio or combined)
    if not require_video and payload.get("_public_photo"):
        candidates = [row for row in formats if row.get("vcodec") == "none" and row.get("acodec") != "none"]
    candidates = [row for row in candidates if isinstance(row.get("url"), str) and _media_url(row["url"])
                  and (_number(row.get("filesize")) is None or fits(row))]
    def quality(row):
        pixels = (_number(row.get("width")) or 0) * (_number(row.get("height")) or 0)
        return (pixels, _number(row.get("abr" if use_source_audio else "tbr")) or 0)
    if candidates:
        selected = max(candidates, key=quality)
        if require_video:
            max_pixels = max((quality(row)[0] for row in formats if row.get("vcodec") != "none"), default=0)
            if quality(selected)[0] < max_pixels:
                raise EnrichmentError("visual_quality_bound_exceeded")
        suffix = selected.get("ext") if selected.get("ext") in {"mp4", "webm", "mov", "mkv", "m4a", "mp3", "aac", "ogg", "opus"} else "mp4"
        target = path / f"media.{suffix}"
        if str(selected.get("format_id", "")).startswith("public-"):
            target.write_bytes(_public_bytes(selected["url"], max_bytes=MAX_MEDIA_BYTES, allowed=_media_url))
        else:
            try:
                _run([*_yt_args(), "-f", str(selected["format_id"]), "--max-filesize", "80M",
                      "-o", str(path / "media.%(ext)s"), url], timeout=180)
            except EnrichmentError as exc:
                if require_video or exc.reason != "provider_command_failed":
                    raise
                # A failed CDN download is not evidence that the source lacks
                # audio. Recover only source-advertised original AudioInfo,
                # never the extractor's generic music rendition.
                if not _original_audio_fallback(path, payload, url):
                    raise exc
                use_source_audio = True
    else:
        use_source_audio = False
        _run([*_yt_args(), "-f", "b[vcodec!=none][acodec!=none]/bv*+ba/b",
              "--merge-output-format", "mp4", "--max-filesize", "80M",
              "-o", str(path / "media.%(ext)s"), url], timeout=180)
    media, duration, audio, visual = _probe_media(path, source_duration, require_video)
    advertised = _advertised_audio(payload)
    if (not require_video and not audio and advertised is not False
            and _original_audio_fallback(path, payload, url)):
        use_source_audio = True
        media, duration, audio, visual = _probe_media(path, source_duration, require_video)
    if not allow_video_without_audio and not audio and advertised is not False:
        raise EnrichmentError("expected_audio_missing" if advertised else "audio_presence_unknown")
    details = {"duration_sec": duration, "audio_present": audio,
               "media_sha256": hashlib.sha256(media.read_bytes()).hexdigest()}
    if not require_video:
        verified_photo_audio = payload.get("_public_photo_audio_verified") is True
        details["_source_audio_verified"] = bool(audio and (visual or use_source_audio or verified_photo_audio))
        details["_source_audio_basis"] = ("muxed_post_video" if visual else "verified_original_audio"
                                          if use_source_audio else "photo_source_audio"
                                          if verified_photo_audio else None)
    return media, details


def _validate_segments(segments, transcript: str, duration: float) -> list[dict]:
    if not isinstance(segments, list) or not isinstance(transcript, str):
        raise EnrichmentError("invalid_transcription")
    if not segments and not transcript.strip():
        return []
    if not segments or not transcript.strip():
        raise EnrichmentError("incomplete_transcription")
    clean = []
    previous_start = -1.0
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            raise EnrichmentError("invalid_transcript_timing")
        start, end = _number(segment.get("start")), _number(segment.get("end"))
        text = segment.get("text")
        # ASR may place the last estimated boundary just beyond physical media
        # (observed: 67.48 versus 67.268005 seconds). Bound only that final tail,
        # retaining the model's estimate explicitly. Earlier overruns are errors.
        overrun = end - duration if end is not None else 0
        if (start is None or end is None or not 0 <= start < duration or end <= start
                or overrun > ASR_FINAL_TAIL_TOLERANCE_SECONDS + 1e-9
                or overrun > 0 and index != len(segments) - 1
                or start < previous_start or not isinstance(text, str) or not text.strip()):
            raise EnrichmentError("invalid_transcript_timing")
        row = {"start": start, "end": min(end, duration), "text": text.strip()}
        if overrun > 0:
            row.update({"model_end": end, "timing_adjustment": "clipped_to_media_end"})
        clean.append(row)
        previous_start = start
    if " ".join(row["text"] for row in clean).strip() != transcript.strip():
        raise EnrichmentError("transcript_text_mismatch")
    return clean


def _final_alignment_eligible(segments, transcript: str, duration: float) -> bool:
    """Only an otherwise valid recording with one excessive final tail qualifies."""
    if not isinstance(segments, list) or not segments or not isinstance(transcript, str):
        return False
    previous = -1.0
    for index, row in enumerate(segments):
        if not isinstance(row, dict):
            return False
        start, end, text = _number(row.get("start")), _number(row.get("end")), row.get("text")
        if (start is None or end is None or not 0 <= start < duration or end <= start
                or start < previous or not isinstance(text, str) or not text.strip()):
            return False
        if index < len(segments) - 1 and end > duration:
            return False
        previous = start
    return (_number(segments[-1]["end"]) - duration > ASR_FINAL_TAIL_TOLERANCE_SECONDS
            and " ".join(row["text"].strip() for row in segments) == transcript.strip())


def _repair_final_word_alignment(segments, transcript: str, duration: float, aligned_final: dict) -> list[dict]:
    """Retain text and earlier segments; recover only a word-verified final bound."""
    if not _final_alignment_eligible(segments, transcript, duration) or not isinstance(aligned_final, dict):
        raise EnrichmentError("invalid_transcript_timing")
    original = segments[-1]
    normalize = lambda value: re.sub(r"\s+", " ", value).strip()
    aligned_text = aligned_final.get("text")
    words = aligned_final.get("words")
    if (not isinstance(aligned_text, str) or normalize(aligned_text) != normalize(original["text"])
            or not isinstance(words, list) or not words):
        raise EnrichmentError("word_alignment_text_mismatch")
    verified = []
    previous_start = previous_end = -1.0
    for word in words:
        if not isinstance(word, dict):
            raise EnrichmentError("invalid_word_alignment")
        start, end, text = _number(word.get("start")), _number(word.get("end")), word.get("word")
        if (start is None or end is None or not 0 <= start <= end <= duration
                or start < previous_start or end < previous_end
                or not isinstance(text, str) or not text.strip()):
            raise EnrichmentError("invalid_word_alignment")
        verified.append({"start": start, "end": end, "word": text})
        previous_start, previous_end = start, end
    if normalize("".join(word["word"] for word in verified)) != normalize(original["text"]):
        raise EnrichmentError("word_alignment_text_mismatch")
    if segments[:-1] and verified[0]["start"] < max(_number(row["end"]) for row in segments[:-1]):
        raise EnrichmentError("word_alignment_crosses_previous_segment")
    repaired = [dict(row) for row in segments]
    repaired[-1].update({"start": verified[0]["start"], "end": verified[-1]["end"]})
    validated = _validate_segments(repaired, transcript, duration)
    validated[-1].update({"model_start": _number(original["start"]), "model_end": _number(original["end"]),
        "timing_adjustment": "word_aligned_final_segment", "alignment_words": verified})
    return validated


def _align_final_segment(asr, model_size: str, media: Path) -> dict:
    """A second pass with the same cached model/options, adding word alignment."""
    try:
        generated, _ = asr._get_model(model_size).transcribe(str(media), language="en", beam_size=5,
            condition_on_previous_text=True, vad_filter=False, word_timestamps=True)
        final = None
        for segment in generated:
            final = {"text": segment.text.strip(), "words": [
                {"start": word.start, "end": word.end, "word": word.word}
                for word in (segment.words or [])]}
        if final is None:
            raise EnrichmentError("word_alignment_empty")
        return final
    except EnrichmentError:
        raise
    except Exception as exc:
        raise _asr_error("word_alignment", exc) from None


def _asr_error(stage: str, error: Exception) -> EnrichmentError:
    """Classify internally, releasing no exception message, URL, or response body."""
    name = re.sub(r"[^a-z0-9_]", "", type(error).__name__.lower())[:48] or "exception"
    status = None
    try:
        candidate = getattr(getattr(error, "response", None), "status_code", None)
        if type(candidate) is int and 400 <= candidate <= 599:
            status = candidate
    except Exception:
        pass
    try:
        message = str(error).lower()[:4096]
    except Exception:
        message = ""
    if isinstance(error, (ImportError, ModuleNotFoundError)):
        category = "dependency"
    elif isinstance(error, PermissionError) or any(token in message for token in ("permission denied", "read-only file", "access is denied")):
        category = "cache_permission"
    elif isinstance(error, MemoryError) or any(token in message for token in ("out of memory", "cannot allocate memory", "bad_alloc")):
        category = "out_of_memory"
    elif any(token in message for token in ("certificate verify", "ssl certificate", "certificate_verify_failed")):
        category = "tls"
    elif status is not None:
        category = "http"
    elif isinstance(error, TimeoutError) or any(token in name.lower() for token in ("timeout", "connection", "connecterror")):
        category = "network"
    elif any(token in message for token in ("huggingface", "hugging face", "download", "localentrynotfound")):
        category = "model_download"
    else:
        category = "runtime"
    suffix = f"_http{status}" if status is not None else ""
    diagnostics = {}
    keyword = re.search(r"unexpected keyword argument ['\"]([A-Za-z_][A-Za-z0-9_]{0,39})['\"]", message)
    known_keywords = {"metadata_errors", "language", "beam_size", "condition_on_previous_text",
                      "vad_filter", "cpu_threads", "compute_type", "device"}
    if keyword and keyword[1] in known_keywords:
        diagnostics["unexpected_keyword"] = keyword[1]
        suffix = f"_kw_{keyword[1]}"
    locations = []
    trace = error.__traceback__
    while trace is not None:
        filename = Path(trace.tb_frame.f_code.co_filename).name
        if filename in {"audio.py", "transcribe.py", "transcribe_video.py", "peer_enrichment_collect.py", "core.py"}:
            function = re.sub(r"[^A-Za-z0-9_]", "", trace.tb_frame.f_code.co_name)[:40]
            locations.append({"file": filename, "function": function, "line": trace.tb_lineno})
        trace = trace.tb_next
    if locations:
        diagnostics["locations"] = locations[-3:]
    prefix = f"asr_{stage}_{category}_"
    reason = (prefix + name[:max(0, 60 - len(prefix) - len(suffix))] + suffix)[:60]
    return EnrichmentError(reason, diagnostics=diagnostics)


_OUTRO = re.compile(r"today'?s video|see you (guys )?in the next|peace out|thanks for watching", re.I)


def _checked_peer_speech_filter(original):
    def check(full_text, *, caption_hint=None, **kwargs):
        text = (full_text or "").strip()
        if not text:
            return True
        if not original(text, caption_hint=caption_hint, **kwargs):
            return False
        # The shared historical filter rejects an entire recording if an outro
        # phrase appears anywhere. Evaluate the meaningful remainder instead,
        # while retaining the original complete speech and its segment timings.
        residual = _OUTRO.sub("", text).strip(" .,!?:;-")
        if (residual != text and len(re.findall(r"\b\w+\b", residual)) >= 4
                and not original(residual, caption_hint=caption_hint, **kwargs)):
            return False
        # Nonempty rejected ASR is indeterminate, rather than proof of silence.
        raise EnrichmentError("speech_quality_rejected")
    return check


@contextmanager
def _peer_context(handle: str, root: Path):
    # Import config only after setting a disposable root; stage imports follow
    # activation so DocMap topic gates and paths cannot leak into peer work.
    account_env = f"MARKETING_PEER_DATA_DIR_{handle.upper()}"
    prior_env = {key: os.environ.get(key) for key in ("MARKETING_DATA_DIR", "MARKETING_PEER_DATA_DIR", account_env)}
    os.environ["MARKETING_DATA_DIR"] = str(root / "owned-unused")
    os.environ["MARKETING_PEER_DATA_DIR"] = str(root / "peers")
    os.environ[account_env] = str(root / "peers" / handle)
    from marketing_pipeline import config
    previous_account, previous_root = config.ACCOUNT, config.DATA_ROOT
    try:
        config.activate_account(handle)
        yield config
    finally:
        config.ACCOUNT = previous_account
        config._apply_data_root(previous_root)
        for key, value in prior_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _transcript(path: Path, media: Path, payload: dict, details: dict, video_id: str) -> dict:
    if not details["audio_present"]:
        return {"status": "not_present", "fields": {"transcript": ""},
                "metadata": {"transcript_segments": [], "transcript_status": "not_present"},
                "provenance": {"source": "ffprobe", "reason": "verified_no_audio_stream",
                    **{key: details[key] for key in ("duration_sec", "media_sha256", "audio_present") if key in details}}}
    if details.get("_source_audio_verified") is not True:
        raise EnrichmentError("source_audio_unverified")
    # Count a complete independent PCM decode before ASR/VAD. Container video
    # duration need not equal its audio track, and a short partial ASR decode
    # must never establish absence over the remainder of the source.
    decoded_media, expected_audio_duration = _decode_source_audio(path, media)
    try:
        from marketing_pipeline import config
        from marketing_pipeline.tiktok.stages import transcribe_video as asr
        model = asr._get_model(config.WHISPER_MODEL)
    except Exception as exc:
        raise _asr_error("model_init", exc) from None
    # Each candidate is a complete decode of verified source audio. A failed,
    # never-published coarse candidate is not a text constraint on a fresh ASR
    # result: word alignment can change segmentation, punctuation and decoding.
    retryable = {"invalid_word_alignment", "word_alignment_text_mismatch", "invalid_transcript_timing",
                 "asr_acoustic_quality_rejected", "speech_detected_but_untranscribed", "asr_decode_text_invalid"}
    independent = False
    for previous_text in (True, False):
        rows, info = _decode_vad_words(model, decoded_media, previous_text=previous_text)
        try:
            segments, text, decoded_duration, vad_seconds = _validate_vad_words(rows, info, details["duration_sec"],
                expected_audio_duration=expected_audio_duration)
            independent = not previous_text
            break
        except EnrichmentError as exc:
            if not previous_text or exc.reason not in retryable:
                raise
    status = "present" if segments else "not_present"
    basis = details.get("_source_audio_basis")
    if basis not in {"muxed_post_video", "verified_original_audio", "photo_source_audio"}:
        raise EnrichmentError("source_audio_basis_invalid")
    return {"status": status, "fields": {"transcript": text.strip()},
            "metadata": {"transcript_segments": segments, "transcript_status": status},
            "provenance": {"source": "faster_whisper", "model": config.WHISPER_MODEL,
                           "language": "en", "duration_sec": decoded_duration,
                           "source_duration_sec": expected_audio_duration,
                           "vad_model": "silero_vad_v6", "vad_speech_seconds": vad_seconds,
                           "asr_method": "vad_word_timestamps_independent_v1" if independent else "vad_word_timestamps_v1",
                           "sample_scope": "complete_source_audio", "audio_status": basis,
                           "audio_source_verified": True, "audio_source_basis": basis,
                           "audio_present": True, "media_sha256": details.get("media_sha256"),
                           "reason": ("speech_detected_independent_vad_decode" if independent else "speech_detected_vad_word_timestamps")
                           if segments else "no_detected_speech"}}


def _decode_source_audio(path: Path, media: Path) -> tuple[Path, float]:
    import wave
    target = path / "source-audio-16k.wav"
    _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
          "-i", str(media), "-map", "0:a:0", "-ac", "1", "-ar", "16000",
          "-c:a", "pcm_s16le", "-f", "wav", "-y", str(target)], timeout=90)
    try:
        if not target.is_file() or not 0 < target.stat().st_size <= MAX_MEDIA_BYTES:
            raise EnrichmentError("invalid_decoded_audio")
        with wave.open(str(target), "rb") as source:
            frames, rate = source.getnframes(), source.getframerate()
            if (source.getnchannels() != 1 or source.getsampwidth() != 2 or rate != 16000
                    or source.getcomptype() != "NONE" or not 0 < frames / rate <= MAX_DURATION_SECONDS + 1):
                raise EnrichmentError("invalid_decoded_audio")
            observed = 0
            while chunk := source.readframes(rate * 10):
                observed += len(chunk)
            if observed != frames * 2:
                raise EnrichmentError("incomplete_audio_decode")
        return target, frames / rate
    except EnrichmentError:
        raise
    except (wave.Error, EOFError, OSError):
        raise EnrichmentError("invalid_decoded_audio") from None


def _decode_vad_words(model, media: Path, *, previous_text: bool) -> tuple[list[dict], dict]:
    """Exhaust one bounded candidate, using the bundled Silero v6 preset."""
    try:
        generated, info = model.transcribe(str(media), language="en", beam_size=5,
            condition_on_previous_text=previous_text, vad_filter=True, word_timestamps=True,
            vad_parameters={"threshold": 0.5, "min_speech_duration_ms": 0,
                            "min_silence_duration_ms": 2000, "speech_pad_ms": 400})
        rows = []
        for segment in generated:
            rows.append({"start": segment.start, "end": segment.end, "text": segment.text,
                "avg_logprob": getattr(segment, "avg_logprob", None),
                "no_speech_prob": getattr(segment, "no_speech_prob", None),
                "compression_ratio": getattr(segment, "compression_ratio", None),
                "words": [{"start": word.start, "end": word.end, "word": word.word}
                          for word in (segment.words or [])]})
        return rows, {"duration_sec": getattr(info, "duration", None),
                      "vad_speech_seconds": getattr(info, "duration_after_vad", None)}
    except EnrichmentError:
        raise
    except Exception as exc:
        raise _asr_error("inference", exc) from None


def _validate_vad_words(rows: list[dict], info: dict, source_duration: float,
                        *, expected_audio_duration: float | None = None) -> tuple[list[dict], str, float, float]:
    duration, vad_seconds = _number(info.get("duration_sec")), _number(info.get("vad_speech_seconds"))
    source_duration = _number(source_duration)
    if (duration is None or not 0 < duration <= MAX_DURATION_SECONDS + 1
            or source_duration is None or source_duration <= 0 or vad_seconds is None
            or not 0 <= vad_seconds <= duration):
        raise EnrichmentError("invalid_vad_evidence")
    expected = _number(source_duration if expected_audio_duration is None else expected_audio_duration)
    if expected is None or expected <= 0 or abs(duration - expected) > 1 / 16000 + 1e-9:
        raise EnrichmentError("incomplete_audio_decode")
    if not isinstance(rows, list):
        raise EnrichmentError("invalid_transcription")
    if vad_seconds == 0:
        if rows:
            raise EnrichmentError("inconsistent_vad_evidence")
        return [], "", duration, vad_seconds
    if not rows:
        raise EnrichmentError("speech_detected_but_untranscribed")
    bound = min(duration, source_duration)
    normalize = lambda value: re.sub(r"\s+", " ", value).strip()
    clean, previous_start, previous_word_start, previous_word_end = [], -1.0, -1.0, -1.0
    for raw in rows:
        if not isinstance(raw, dict) or not isinstance(raw.get("text"), str) or not raw["text"].strip():
            raise EnrichmentError("asr_decode_text_invalid")
        words, text = raw.get("words"), raw["text"].strip()
        if not isinstance(words, list) or not words:
            raise EnrichmentError("invalid_word_alignment")
        confidence = {key: _number(raw.get(key)) for key in ("avg_logprob", "no_speech_prob", "compression_ratio")}
        if (any(value is None for value in confidence.values()) or not 0 <= confidence["no_speech_prob"] <= 1
                or confidence["compression_ratio"] < 0):
            raise EnrichmentError("asr_confidence_unavailable")
        if (confidence["compression_ratio"] > 2.4
                or confidence["avg_logprob"] < -1.0 and confidence["no_speech_prob"] > 0.6):
            raise EnrichmentError("asr_acoustic_quality_rejected")
        verified = []
        for word in words:
            if not isinstance(word, dict):
                raise EnrichmentError("invalid_word_alignment")
            start, end, token = _number(word.get("start")), _number(word.get("end")), word.get("word")
            if (start is None or end is None or not 0 <= start <= end <= bound
                    or start < previous_word_start or end < previous_word_end
                    or not isinstance(token, str) or not token.strip()):
                raise EnrichmentError("invalid_word_alignment")
            verified.append({"start": start, "end": end, "word": token})
            previous_word_start, previous_word_end = start, end
        if normalize("".join(word["word"] for word in verified)) != normalize(text):
            raise EnrichmentError("word_alignment_text_mismatch")
        start, end = verified[0]["start"], verified[-1]["end"]
        if not 0 <= start < end <= bound or start < previous_start:
            raise EnrichmentError("invalid_transcript_timing")
        model_start, model_end = _number(raw.get("start")), _number(raw.get("end"))
        if model_start is None or model_end is None:
            raise EnrichmentError("invalid_transcript_timing")
        row = {"start": start, "end": end, "text": text, "alignment_words": verified,
               "timing_method": "complete_word_alignment", **confidence}
        if (model_start, model_end) != (start, end):
            row.update({"model_start": model_start, "model_end": model_end,
                        "timing_adjustment": "derived_from_complete_words"})
        clean.append(row)
        previous_start = start
    return clean, " ".join(row["text"] for row in clean), duration, vad_seconds


def _ocr(path: Path, media: Path, details: dict) -> dict:
    samples = [second for second in OPENING_SECONDS if second < details["duration_sec"]]
    frames = []
    for index, second in enumerate(samples):
        frame = path / f"opening-{index}.png"
        _run(["ffmpeg", "-nostdin", "-v", "error", "-ss", str(second), "-i", str(media),
              "-frames:v", "1", "-vf", "scale='min(1080,iw)':-2", "-y", str(frame)], timeout=30)
        if not frame.is_file() or not frame.stat().st_size:
            raise EnrichmentError("opening_frame_missing")
        raw = _run(["tesseract", str(frame), "stdout"], timeout=30, max_bytes=256 * 1024)
        try:
            text = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise EnrichmentError("invalid_ocr_text") from None
        frames.append({"second": second, "text": text})
    return {"status": "present" if any(row["text"] for row in frames) else "not_present",
            "fields": {}, "metadata": {"ocr_evidence": {"scope": "opening_frames", "model": "tesseract",
                "sampling_complete": True, "duration_sec": details["duration_sec"],
                "frames": samples, "results": frames}},
            "provenance": {"source": "ffmpeg+tesseract", "model": "tesseract", **details}}


def _component_completion(system: str, user: str, model: str) -> str:
    from marketing_pipeline import config
    from openai import OpenAI
    if not config.OPENROUTER_API_KEY:
        raise EnrichmentError("components_provider_unconfigured")
    client = OpenAI(api_key=config.OPENROUTER_API_KEY, base_url="https://openrouter.ai/api/v1",
                    timeout=60, max_retries=0)
    try:
        reply = client.chat.completions.create(model=model, messages=[
            {"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=8000, response_format={"type": "json_object"})
        if len(reply.choices) != 1:
            raise EnrichmentError("components_response_incomplete")
        choice = reply.choices[0]
        if choice.finish_reason == "length":
            raise EnrichmentError("components_response_truncated")
        if choice.finish_reason != "stop" or getattr(choice.message, "refusal", None):
            raise EnrichmentError("components_response_incomplete")
        content = choice.message.content
    finally:
        client.close()
    if not isinstance(content, str) or not content.strip():
        raise EnrichmentError("components_response_empty")
    return content


def _stored_unavailable_proof(post: dict) -> dict | None:
    states = ((post.get("metadata") or {}).get("enrichment") or {}).get("layers") or {}
    for name in ("caption", "transcript", "ocr"):
        state = states.get(name) or {}
        if state.get("status") != "unavailable":
            continue
        message = state.get("source_status_message")
        reason = {"status_deleted": "source_reported_deleted", "status_self_see": "source_reported_restricted"}.get(message)
        try:
            timestamp = datetime.fromisoformat(state["captured_at"].replace("Z", "+00:00"))
            valid_time = timestamp.tzinfo is not None and timestamp <= datetime.now(timezone.utc)
        except (KeyError, ValueError, TypeError, AttributeError):
            valid_time = False
        if (state.get("source") != "tiktok_public_page" or type(state.get("source_status_code")) is not int
                or state["source_status_code"] != 10204 or not reason or state.get("reason") != reason
                or state.get("source_url") != post.get("post_url") or not valid_time):
            raise EnrichmentError("invalid_stored_unavailability_proof")
        return {key: state[key] for key in ("source", "reason", "source_status_code",
                "source_status_message", "source_url", "captured_at")}
    return None


def _components(post: dict, video_id: str) -> dict:
    unavailable = _stored_unavailable_proof(post)
    if unavailable:
        return {"status": "unavailable", "fields": {}, "metadata": {}, "provenance": unavailable}
    from marketing_pipeline import config
    from marketing_pipeline.tiktok.models import TikTokVideoRecord
    from marketing_pipeline.tiktok.stages.extract_hooks import extract_hook
    from marketing_pipeline.tiktok.stages.extract_components import (
        _inputs_hash, _normalize_llm_payload, _strip_json, build_user_prompt, prompt_fingerprint, resolve_schema,
    )
    from marketing_pipeline.tiktok.stages.video_components_models import VideoComponents
    meta = post.get("metadata") or {}
    transcript, caption = post.get("transcript") or "", post.get("caption") or ""
    ocr = meta.get("ocr_evidence") or {}
    ocr_results = ocr.get("results") or []
    onscreen = next((row.get("text") for row in ocr_results if isinstance(row, dict) and row.get("text")), None)
    if not any((transcript.strip(), caption.strip(), onscreen)):
        return {"status": "not_present", "fields": {}, "metadata": {"components": {}},
                "provenance": {"source": "pipeline_llm", "reason": "no_source_content"}}
    layers = (meta.get("enrichment") or {}).get("layers") or {}
    is_photo = ocr.get("scope") == "photo_slides"
    duration = None if is_photo else _number((layers.get("transcript") or {}).get("duration_sec")
                       or (layers.get("ocr") or {}).get("duration_sec")
                       or (post.get("metrics") or {}).get("duration_sec"))
    duration_int = int(duration) if duration and duration > 0 else None
    hook = extract_hook(video_id, spoken_hook=None, transcript=transcript, caption=caption, onscreen_hook=onscreen)
    rec = TikTokVideoRecord.model_validate({"post": {"video_id": video_id, "url": post["post_url"],
        "caption": caption, "duration_sec": duration_int, "format_guess": "photo_slideshow" if is_photo else "video"},
        "transcript": {"video_id": video_id,
        "full_text": transcript, "segments": meta.get("transcript_segments") or []}, "hook": hook.model_dump()})
    schema, prompt = resolve_schema("generic-clinician")
    # Keep OCR separate from speech and explicitly restrict its coverage.
    ocr_label = ("Photo-slide OCR (ordered images, no video timestamps):" if is_photo
                 else "Opening-frame OCR (sampled evidence only):")
    user = build_user_prompt(video_id, rec) + "\n" + ocr_label + "\n" + json.dumps(ocr_results)[:12000]
    if is_photo:
        user += ("\nSpeech timestamps describe the accompanying audio track only. "
                 "The images have an order, with no measured presentation times or visual duration.\n")
    model = config.MODEL_COMPONENTS
    raw = _component_completion(prompt, user, model)
    try:
        data = _normalize_llm_payload(json.loads(_strip_json(raw)), video_id=video_id, duration=duration_int)
        fingerprint = prompt_fingerprint(prompt)
        digest = hashlib.sha256((_inputs_hash(transcript=transcript, caption=caption,
            hook_detail=hook.model_dump(), duration_sec=duration_int, schema=schema, prompt_hash=fingerprint)
            + json.dumps(ocr_results, sort_keys=True)).encode()).hexdigest()[:16]
        data["extraction"] = {"method": "batch_llm_v1", "model": model, "schema_version": schema,
            "prompt_fingerprint": fingerprint, "account_handle": post["account_handle"],
            "extracted_at": datetime.now(timezone.utc).isoformat(), "inputs_hash": digest,
            "confidence": 0.6, "needs_review": True}
        card = VideoComponents.model_validate(data).model_dump(mode="json")
        if not any((card["hook"]["text"].strip(), card["main_claim"]["text"].strip(),
                    card["supporting_explanation"]["summary"].strip())):
            raise ValueError("empty component extraction")
        # JSON NaN/Infinity are not evidence, even if a schema coerced them.
        json.dumps(card, allow_nan=False)
    except (ValueError, TypeError, AttributeError):
        raise EnrichmentError("invalid_components_response") from None
    provenance = {"source": "pipeline_llm", "model": model}
    if is_photo:
        provenance.update({"sample_scope": "photo_slides", "coordinate": "slide_index",
                           "slide_count": len(ocr_results)})
    return {"status": "present", "fields": {}, "metadata": {"components": card},
            "provenance": provenance}


def collect_layer(post: dict, layer: str) -> dict:
    handle, video_id, url = _identity(post)
    if layer not in LAYERS:
        raise EnrichmentError("invalid_layer")
    try:
        with TemporaryDirectory(prefix="peer-enrichment-") as work, redirect_stdout(sys.stderr):
            root = Path(work)
            with _peer_context(handle, root):
                if layer == "components":
                    result = _components(post, video_id)
                else:
                    payload = _metadata(handle, video_id, url)
                    if layer == "caption":
                        value = payload.get("description")
                        if not isinstance(value, str):
                            raise EnrichmentError("caption_not_observed")
                        result = {"status": "present" if value.strip() else "not_present",
                                  "fields": {"caption": value}, "metadata": {},
                                  "provenance": {"source": "tiktok_public_page" if "_public_item" in payload else "yt_dlp", "reason": "creator_caption",
                                      **({"captured_at": payload["_public_source_observed_at"]} if "_public_source_observed_at" in payload else {})}}
                    elif layer == "transcript" and payload.get("_verified_no_audio"):
                        result = {"status": "not_present", "fields": {"transcript": ""},
                            "metadata": {"transcript_segments": [], "transcript_status": "not_present"},
                            "provenance": {"source": "tiktok_public_page", "reason": "verified_no_audio_source",
                                           "source_url": url, "audio_present": False, "duration_sec": None,
                                           "captured_at": payload["_public_source_observed_at"]}}
                    elif layer == "ocr" and (payload.get("_public_photo") or _only_audio_formats(payload)):
                        result = _photo_ocr(root, handle, video_id, url)
                    else:
                        media, details = _media(root, payload, url, require_video=layer == "ocr",
                                                allow_video_without_audio=layer == "ocr")
                        result = (_transcript(root, media, payload, details, video_id) if layer == "transcript"
                                  else _ocr(root, media, details))
        result["provenance"].update({"version": VERSION, "processor_version": VERSION,
            "account_handle": handle, "video_id": video_id, "post_url": url})
        result["provenance"].setdefault("captured_at", datetime.now(timezone.utc).isoformat())
        return result
    except SourceUnavailable as exc:
        return {"status": "unavailable", "fields": {}, "metadata": {}, "provenance": {
            **exc.proof, "version": VERSION, "processor_version": VERSION,
            "account_handle": handle, "video_id": video_id, "post_url": url}}
    except EnrichmentError:
        raise
    except Exception:
        raise EnrichmentError("layer_processing_failed") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", choices=sorted(LAYERS), required=True)
    args = parser.parse_args()
    try:
        payload = sys.stdin.buffer.read(2 * 1024**2 + 1)
        if len(payload) > 2 * 1024**2:
            raise EnrichmentError("input_too_large")
        job = _json(payload)
        result = collect_layer(job.get("post", job), args.collect)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0
    except Exception as exc:
        reason = exc.reason if isinstance(exc, EnrichmentError) else "invalid_input"
        error = {"type": "EnrichmentError", "reason": reason}
        if isinstance(exc, EnrichmentError) and exc.diagnostics:
            error["diagnostics"] = exc.diagnostics
        print(json.dumps({"error": error}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
