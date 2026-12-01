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
VERSION = 1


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


def _metadata(handle: str, video_id: str, url: str) -> dict:
    payload = _json(_run([*_yt_args(), "--dump-single-json", "--skip-download", url], timeout=60))
    uploader = tiktok_uploader_handle(payload)
    if (str(payload.get("id") or "") != video_id or payload.get("webpage_url") != url
            or uploader != handle):
        raise EnrichmentError("provider_identity_mismatch")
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
    endpoints = {url, f"https://www.tiktok.com/@{handle}/photo/{video_id}"}
    raw = _public_bytes(url, max_bytes=4 * 1024**2, allowed=lambda candidate: candidate in endpoints)
    try:
        html = raw.decode("utf-8")
        match = re.search(r'<script\b(?=[^>]*\bid=[\'"]__UNIVERSAL_DATA_FOR_REHYDRATION__[\'"])[^>]*>(.*?)</script>',
                          html, re.S)
        if match is None:
            raise ValueError("no public structured source")
        detail = json.loads(match[1])["__DEFAULT_SCOPE__"]["webapp.video-detail"]
        item = detail["itemInfo"]["itemStruct"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise EnrichmentError("photo_source_unavailable") from None
    if (detail.get("statusCode") != 0 or str(item.get("id") or "") != video_id
            or (item.get("author") or {}).get("uniqueId") != handle
            or any(item.get(flag) for flag in ("privateItem", "secret", "forFriend", "isProhibited", "takeDown"))):
        raise EnrichmentError("photo_source_identity_mismatch")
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


def _media(path: Path, payload: dict, url: str, *, require_video: bool = True) -> tuple[Path, dict]:
    _run([*_yt_args(), "-f", "b[vcodec!=none][acodec!=none]/bv*+ba/b",
          "--merge-output-format", "mp4", "--max-filesize", "80M",
          "-o", str(path / "media.%(ext)s"), url], timeout=180)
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
    audio = any(row.get("codec_type") == "audio" for row in streams)
    if not visual and not audio:
        raise EnrichmentError("missing_media_streams")
    advertised = _advertised_audio(payload)
    if not audio and advertised is not False:
        raise EnrichmentError("expected_audio_missing" if advertised else "audio_presence_unknown")
    return media[0], {"duration_sec": duration, "audio_present": audio,
                      "media_sha256": hashlib.sha256(media[0].read_bytes()).hexdigest()}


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
                "provenance": {"source": "ffprobe", "reason": "verified_no_audio_stream", **details}}
    # A decoder failure must never become an assertion that there was no speech.
    _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
          "-i", str(media), "-map", "0:a:0", "-f", "null", "-"], timeout=90)
    try:
        from marketing_pipeline import config
        from marketing_pipeline.tiktok.stages import transcribe_video as asr
        asr._get_model(config.WHISPER_MODEL)
    except Exception as exc:
        raise _asr_error("model_init", exc) from None
    original_filter = asr.is_garbage_transcript
    asr.is_garbage_transcript = _checked_peer_speech_filter(original_filter)
    try:
        segments, text = asr.transcribe_media(media, video_id, caption_hint=payload.get("description"), out_dir=path)
    except EnrichmentError:
        raise
    except Exception as exc:
        raise _asr_error("inference", exc) from None
    finally:
        asr.is_garbage_transcript = original_filter
    original_segments = segments
    word_aligned = False
    try:
        segments = _validate_segments(segments, text, details["duration_sec"])
    except EnrichmentError as exc:
        if exc.reason != "invalid_transcript_timing" or not _final_alignment_eligible(segments, text, details["duration_sec"]):
            raise
        aligned_final = _align_final_segment(asr, config.WHISPER_MODEL, media)
        segments = _repair_final_word_alignment(segments, text, details["duration_sec"], aligned_final)
        word_aligned = True
    timing_adjusted = any(original.get("end") != normalized["end"]
                          for original, normalized in zip(original_segments, segments))
    status = "present" if segments else "not_present"
    return {"status": status, "fields": {"transcript": text.strip()},
            "metadata": {"transcript_segments": segments, "transcript_status": status},
            "provenance": {"source": "faster_whisper", "model": config.WHISPER_MODEL,
                           "language": "en",
                           "reason": ("speech_detected_word_aligned_final_segment" if word_aligned
                                      else "speech_detected_boundary_normalized" if timing_adjusted else "speech_detected")
                           if segments else "no_usable_speech", **details}}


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


def _components(post: dict, video_id: str) -> dict:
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
                                  "provenance": {"source": "yt_dlp", "reason": "creator_caption"}}
                    elif layer == "ocr" and _only_audio_formats(payload):
                        result = _photo_ocr(root, handle, video_id, url)
                    else:
                        media, details = _media(root, payload, url, require_video=layer == "ocr")
                        result = (_transcript(root, media, payload, details, video_id) if layer == "transcript"
                                  else _ocr(root, media, details))
        result["provenance"].update({"version": VERSION, "processor_version": VERSION,
            "account_handle": handle, "video_id": video_id, "post_url": url,
            "captured_at": datetime.now(timezone.utc).isoformat()})
        return result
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
