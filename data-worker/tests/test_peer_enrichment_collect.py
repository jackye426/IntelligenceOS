import json
from pathlib import Path
import subprocess
import sys

import pytest

import peer_enrichment_collect as collector


@pytest.fixture
def post():
    return {"id": "row-id", "platform": "tiktok", "account_handle": "endobowelsurgeon",
            "owner_scope": "peer:endobowelsurgeon", "platform_post_id": "7714027087039909142",
            "post_url": "https://www.tiktok.com/@endobowelsurgeon/video/7714027087039909142",
            "metadata": {}, "metrics": {}}


def test_caption_is_verbatim_scoped_and_temporary(monkeypatch, post):
    roots = []

    def metadata(handle, video_id, url):
        from marketing_pipeline import config
        assert config.ACCOUNT == handle
        roots.append(config.DATA_ROOT)
        assert handle == "endobowelsurgeon"
        assert video_id == post["platform_post_id"]
        assert url == post["post_url"]
        return {"description": "Caption\n#surgery", "id": video_id}

    monkeypatch.setattr(collector, "_metadata", metadata)
    result = collector.collect_layer(post, "caption")
    assert result["fields"] == {"caption": "Caption\n#surgery"}
    assert result["status"] == "present"
    assert result["provenance"]["post_url"] == post["post_url"]
    assert result["provenance"]["processor_version"] == 1
    assert roots and not roots[0].exists()


@pytest.mark.parametrize("field,value", [
    ("account_handle", "docmap"), ("account_handle", "someoneelse"),
    ("owner_scope", "docmap"), ("platform", "instagram"),
    ("post_url", "https://example.com/video/12345"),
    ("platform_post_id", "../../credentials"),
])
def test_scope_failure_never_fetches(monkeypatch, post, field, value):
    post[field] = value
    monkeypatch.setattr(collector, "_metadata", lambda *_: pytest.fail("unexpected provider call"))
    with pytest.raises(collector.EnrichmentError):
        collector.collect_layer(post, "caption")


@pytest.mark.parametrize("changes", [{"id": "999999"}, {"uploader_id": "docmap"},
                                      {"uploader_id": None}, {"webpage_url": "https://elsewhere.com"}])
def test_provider_identity_must_match_all_fields(monkeypatch, post, changes):
    payload = {"id": post["platform_post_id"], "uploader_id": "endobowelsurgeon",
               "webpage_url": post["post_url"], **changes}
    monkeypatch.setattr(collector, "_run", lambda *_args, **_kw: json.dumps(payload).encode())
    with pytest.raises(collector.EnrichmentError, match="provider_identity_mismatch"):
        collector._metadata("endobowelsurgeon", post["platform_post_id"], post["post_url"])


def test_no_caption_is_a_valid_negative(monkeypatch, post):
    monkeypatch.setattr(collector, "_metadata", lambda *_: {"description": ""})
    result = collector.collect_layer(post, "caption")
    assert result["status"] == "not_present"
    assert result["fields"]["caption"] == ""


def test_real_provider_numeric_author_id_is_not_the_username(monkeypatch, post):
    payload = {"id": post["platform_post_id"], "uploader_id": "7668278147507307552",
               "uploader": "endobowelsurgeon", "webpage_url": post["post_url"],
               "description": "Observed creator caption"}
    monkeypatch.setattr(collector, "_run", lambda *_args, **_kw: json.dumps(payload).encode())
    assert collector._metadata("endobowelsurgeon", post["platform_post_id"], post["post_url"]) == payload
    payload["uploader"] = "docmap"
    with pytest.raises(collector.EnrichmentError, match="provider_identity_mismatch"):
        collector._metadata("endobowelsurgeon", post["platform_post_id"], post["post_url"])


@pytest.mark.parametrize("payload", [{}, {"description": None}, {"description": 123}])
def test_missing_caption_is_not_confirmed_absence(monkeypatch, post, payload):
    monkeypatch.setattr(collector, "_metadata", lambda *_: payload)
    with pytest.raises(collector.EnrichmentError, match="caption_not_observed"):
        collector.collect_layer(post, "caption")


@pytest.mark.parametrize("advertised,expected", [(True, "expected_audio_missing"),
                                                  (None, "audio_presence_unknown")])
def test_missing_audio_is_not_reported_as_silence(monkeypatch, tmp_path, advertised, expected):
    def run(command, **kwargs):
        if command[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "3"}}).encode()
        (tmp_path / "media.mp4").write_bytes(b"media")
        return b""

    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(collector, "_advertised_audio", lambda _: advertised)
    with pytest.raises(collector.EnrichmentError, match=expected):
        collector._media(tmp_path, {}, "https://www.tiktok.com/")


def test_verified_no_audio_skips_whisper(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: pytest.fail("decoder not needed"))
    result = collector._transcript(tmp_path, tmp_path / "media.mp4", {},
        {"duration_sec": 3, "audio_present": False}, "12345")
    assert result["status"] == "not_present"
    assert result["provenance"]["reason"] == "verified_no_audio_stream"
    assert result["metadata"]["transcript_segments"] == []


def test_decoder_failure_does_not_become_no_speech(monkeypatch, tmp_path):
    def failed(*_args, **_kw):
        raise collector.EnrichmentError("provider_command_failed")

    monkeypatch.setattr(collector, "_run", failed)
    with pytest.raises(collector.EnrichmentError, match="provider_command_failed"):
        collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            {"duration_sec": 3, "audio_present": True}, "12345")


@pytest.mark.parametrize("segment", [
    {"start": float("nan"), "end": 1, "text": "Stop."},
    {"start": 0, "end": float("inf"), "text": "Stop."},
    {"start": -1, "end": 1, "text": "Stop."},
    {"start": 0, "end": 11, "text": "Stop."},
    {"start": 2, "end": 1, "text": "Stop."},
    {"start": True, "end": 1, "text": "Stop."},
])
def test_invalid_timing_is_rejected(segment):
    with pytest.raises(collector.EnrichmentError, match="invalid_transcript_timing"):
        collector._validate_segments([segment], "Stop.", 10)


def test_short_speech_keeps_timed_segments(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "transcribe_media", lambda *_a, **_k:
                        ([{"start": 0, "end": 1, "text": "Stop."}], "Stop."))
    result = collector._transcript(tmp_path, tmp_path / "media.mp4", {},
        {"duration_sec": 3, "audio_present": True}, "12345")
    assert result["status"] == "present"
    assert result["fields"]["transcript"] == "Stop."
    assert result["metadata"]["transcript_segments"][0]["end"] == 1


def test_completed_speech_processing_can_find_no_speech(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "transcribe_media", lambda *_a, **_k: ([], ""))
    result = collector._transcript(tmp_path, tmp_path / "media.mp4", {},
        {"duration_sec": 3, "audio_present": True}, "12345")
    assert result["status"] == "not_present"
    assert result["provenance"]["reason"] == "no_usable_speech"


@pytest.mark.parametrize("text", [b"Visible banner", b""])
def test_ocr_samples_only_valid_opening_times_and_records_complete_sampling(monkeypatch, tmp_path, text):
    def run(command, **kwargs):
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"image")
            return b""
        return text

    monkeypatch.setattr(collector, "_run", run)
    result = collector._ocr(tmp_path, tmp_path / "media.mp4", {"duration_sec": 0.8, "audio_present": True})
    evidence = result["metadata"]["ocr_evidence"]
    assert evidence["frames"] == [0, 0.5]
    assert evidence["sampling_complete"] is True
    assert [row["second"] for row in evidence["results"]] == [0, 0.5]
    assert result["status"] == ("present" if text else "not_present")


def test_missing_ocr_frame_is_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    with pytest.raises(collector.EnrichmentError, match="opening_frame_missing"):
        collector._ocr(tmp_path, tmp_path / "media.mp4", {"duration_sec": 3, "audio_present": True})


def test_component_prompt_uses_generic_schema_and_keeps_ocr_separate(monkeypatch, post):
    post["caption"] = "Bowel surgery explained"
    post["transcript"] = "Stop."
    post["metadata"] = {"transcript_segments": [{"start": 0, "end": 1, "text": "Stop."}],
        "enrichment": {"layers": {"transcript": {"duration_sec": 3}}},
        "ocr_evidence": {"results": [{"second": 0, "text": "BOWEL SURGERY"}]}}

    def complete(system, user, model):
        assert "clinician-educator" in system
        assert "DocMap TikTok" not in system
        assert "Opening-frame OCR (sampled evidence only)" in user
        assert "[0.0-1.0] Stop." in user
        return json.dumps({"hook": {"text": "Stop.", "type": "warning", "channel": "spoken"},
            "main_claim": {"text": "Bowel surgery"}, "supporting_explanation": {"summary": "Explained"}})

    monkeypatch.setattr(collector, "_component_completion", complete)
    result = collector.collect_layer(post, "components")
    assert result["status"] == "present"
    assert result["metadata"]["components"]["extraction"]["schema_version"] == "generic-clinician"
    assert result["metadata"]["components"]["extraction"]["account_handle"] == "endobowelsurgeon"
    assert result["metadata"]["components"]["extraction"]["method"] == "batch_llm_v1"
    assert result["metadata"]["components"]["length_sec"] == 3


@pytest.mark.parametrize("layer", ["caption", "transcript", "ocr", "components"])
def test_actual_collector_packets_pass_queue_validation(monkeypatch, post, layer):
    from enrichment_queue import validate_result
    from marketing_pipeline.tiktok.stages import transcribe_video

    monkeypatch.setattr(collector, "_metadata", lambda *_: {"description": "Stop."})

    def media(path, payload, url):
        target = path / "media.mp4"
        target.write_bytes(b"media")
        return target, {"duration_sec": 3, "audio_present": True, "media_sha256": "0" * 64}

    def run(command, **kwargs):
        if command[0] == "ffmpeg" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"frame")
        return b"A banner" if command[0] == "tesseract" else b""

    monkeypatch.setattr(collector, "_media", media)
    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(transcribe_video, "transcribe_media", lambda *_a, **_k:
                        ([{"start": 0, "end": 1, "text": "Stop."}], "Stop."))
    post["caption"], post["transcript"] = "Stop.", "Stop."
    monkeypatch.setattr(collector, "_component_completion", lambda *_: json.dumps({
        "hook": {"text": "Stop.", "type": "warning"}, "main_claim": {"text": "Stop."},
        "supporting_explanation": {"summary": "An instruction"}}))
    result = collector.collect_layer(post, layer)
    assert validate_result(layer, result) == result


def test_component_without_source_content_does_not_call_model(monkeypatch, post):
    monkeypatch.setattr(collector, "_component_completion", lambda *_: pytest.fail("no source evidence"))
    result = collector.collect_layer(post, "components")
    assert result["status"] == "not_present"
    assert result["metadata"]["components"] == {}


@pytest.mark.parametrize("raw", ["not JSON", "{}"])
def test_empty_or_invalid_components_are_processing_failures(monkeypatch, post, raw):
    post["caption"] = "Bowel surgery explained"
    monkeypatch.setattr(collector, "_component_completion", lambda *_: raw)
    with pytest.raises(collector.EnrichmentError, match="invalid_components_response"):
        collector.collect_layer(post, "components")


def test_peer_context_ignores_per_account_override_and_restores_config(monkeypatch, tmp_path):
    from marketing_pipeline import config
    account, root = config.ACCOUNT, config.DATA_ROOT
    override = "MARKETING_PEER_DATA_DIR_ENDOBOWELSURGEON"
    monkeypatch.setenv(override, "/definitely-not-a-permitted-output")
    with collector._peer_context("endobowelsurgeon", tmp_path):
        assert config.DATA_ROOT == tmp_path / "peers" / "endobowelsurgeon"
    assert (config.ACCOUNT, config.DATA_ROOT) == (account, root)
    assert collector.os.environ[override] == "/definitely-not-a-permitted-output"


def test_provider_error_output_is_never_exposed(monkeypatch):
    def fail(*_args, **_kwargs):
        raise subprocess.CalledProcessError(1, ["provider"], output=b"SECRET", stderr=b"SECRET")

    monkeypatch.setattr(collector.subprocess, "run", fail)
    with pytest.raises(collector.EnrichmentError) as exc:
        collector._run(["provider"], timeout=1)
    assert str(exc.value) == "provider_command_failed"
    assert "SECRET" not in str(exc.value)


def test_cli_invalid_scope_returns_safe_json():
    result = subprocess.run([sys.executable, str(Path(collector.__file__)), "--collect", "caption"],
        input=json.dumps({"post": {"account_handle": "docmap"}}), text=True, capture_output=True, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"error": {"type": "EnrichmentError", "reason": "invalid_scope"}}
    assert "Traceback" not in result.stderr
