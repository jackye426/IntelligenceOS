import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from types import SimpleNamespace
import urllib.error

import pytest

import peer_enrichment_collect as collector


def _verified_audio_details(duration):
    return {"duration_sec": duration, "audio_present": True,
            "_source_audio_verified": True, "_source_audio_basis": "muxed_post_video"}


def _fake_component_provider(monkeypatch, *, content='{"hook": "example"}',
                             finish="stop", refusal=None, choices=None, error=None):
    from marketing_pipeline import config
    import openai
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "fixture-key")
    observed = {"closed": False}
    if choices is None:
        choices = [SimpleNamespace(finish_reason=finish,
                   message=SimpleNamespace(content=content, refusal=refusal))]
    def create(**kwargs):
        observed["request"] = kwargs
        if error:
            raise error
        return SimpleNamespace(choices=choices)
    def close():
        observed["closed"] = True
    def constructor(**kwargs):
        observed["client"] = kwargs
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
    monkeypatch.setattr(openai, "OpenAI", constructor)
    return observed


def test_component_completion_requests_bounded_json_and_requires_complete_choice(monkeypatch):
    observed = _fake_component_provider(monkeypatch)
    assert collector._component_completion("system", "user", "configured-model") == '{"hook": "example"}'
    assert observed["request"]["model"] == "configured-model"
    assert observed["request"]["max_tokens"] == 8000
    assert observed["request"]["response_format"] == {"type": "json_object"}
    assert observed["client"]["timeout"] == 60 and observed["client"]["max_retries"] == 0
    assert observed["closed"] is True


@pytest.mark.parametrize("finish,expected", [
    ("length", "components_response_truncated"),
    ("content_filter", "components_response_incomplete"),
    ("tool_calls", "components_response_incomplete"),
    (None, "components_response_incomplete"),
])
def test_component_completion_rejects_unfinished_responses_without_exposing_text(monkeypatch, finish, expected):
    observed = _fake_component_provider(monkeypatch, finish=finish, content="private-provider-text")
    with pytest.raises(collector.EnrichmentError) as failure:
        collector._component_completion("system", "user", "configured-model")
    assert str(failure.value) == expected
    assert "private-provider-text" not in str(failure.value)
    assert observed["closed"] is True


@pytest.mark.parametrize("content", [None, "", "   "])
def test_component_completion_empty_stopped_response_remains_failure(monkeypatch, content):
    observed = _fake_component_provider(monkeypatch, content=content)
    with pytest.raises(collector.EnrichmentError, match="components_response_empty"):
        collector._component_completion("system", "user", "configured-model")
    assert observed["closed"] is True


def test_component_completion_refusal_is_not_absent_content(monkeypatch):
    observed = _fake_component_provider(monkeypatch, refusal="provider refusal")
    with pytest.raises(collector.EnrichmentError, match="components_response_incomplete"):
        collector._component_completion("system", "user", "configured-model")
    assert observed["closed"] is True


@pytest.mark.parametrize("count", [0, 2])
def test_component_completion_requires_exactly_one_choice(monkeypatch, count):
    choices = [SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="{}", refusal=None))] * count
    observed = _fake_component_provider(monkeypatch, choices=choices)
    with pytest.raises(collector.EnrichmentError, match="components_response_incomplete"):
        collector._component_completion("system", "user", "configured-model")
    assert observed["closed"] is True


def test_component_completion_provider_error_closes_client_without_retry(monkeypatch):
    observed = _fake_component_provider(monkeypatch, error=TimeoutError("fixture timeout"))
    with pytest.raises(TimeoutError):
        collector._component_completion("system", "user", "configured-model")
    assert observed["client"]["max_retries"] == 0 and observed["closed"] is True


@pytest.fixture(autouse=True)
def no_asr_model_download(monkeypatch):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: object())
    monkeypatch.setattr(collector, "_decode_source_audio", lambda _path, media: (media, 4))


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
    assert result["provenance"]["processor_version"] == 2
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


def test_verified_audio_only_media_can_be_transcribed_but_is_not_a_video(monkeypatch, tmp_path):
    def run(command, **kwargs):
        if command[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "60"}}).encode()
        (tmp_path / "media.m4a").write_bytes(b"audio")
        return b""

    monkeypatch.setattr(collector, "_run", run)
    metadata = {"formats": [{"vcodec": "none", "acodec": "aac"}]}
    media, details = collector._media(tmp_path, metadata, "https://www.tiktok.com/", require_video=False)
    assert media.suffix == ".m4a"
    assert details["duration_sec"] == 60
    assert details["audio_present"] is True
    with pytest.raises(collector.EnrichmentError, match="unsupported_visual_media"):
        collector._media(tmp_path, metadata, "https://www.tiktok.com/")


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
    monkeypatch.setattr(collector, "_decode_source_audio", failed)
    with pytest.raises(collector.EnrichmentError, match="provider_command_failed"):
        collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(3), "12345")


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


def test_asr_centisecond_boundary_rounding_is_clamped_to_real_duration():
    segments = [{"start": 0, "end": 1.01, "text": "Stop."}]
    clean = collector._validate_segments(segments, "Stop.", 1.004)
    assert clean == [{"start": 0, "end": 1.004, "text": "Stop.",
                      "model_end": 1.01, "timing_adjustment": "clipped_to_media_end"}]
    assert segments[0]["end"] == 1.01


@pytest.mark.parametrize("segment", [
    {"start": 0, "end": 1.255, "text": "Stop."},
    {"start": 1.004, "end": 1.01, "text": "Stop."},
    {"start": 1.005, "end": 1.01, "text": "Stop."},
])
def test_boundary_normalization_never_accepts_gross_overshoot_or_outside_start(segment):
    with pytest.raises(collector.EnrichmentError, match="invalid_transcript_timing"):
        collector._validate_segments([segment], "Stop.", 1.004)


def test_ordered_speech_segments_may_have_small_real_overlap():
    segments = [{"start": 0, "end": 0.7, "text": "Bowel"},
                {"start": 0.68, "end": 1, "text": "surgery."}]
    assert collector._validate_segments(segments, "Bowel surgery.", 1.004) == segments


def test_measured_final_asr_tail_is_clipped_with_original_boundary_retained():
    duration = 67.268005
    segments = [{"start": 0, "end": 3, "text": "Public speech."},
                {"start": 64, "end": 67.48, "text": "Closing speech."}]
    clean = collector._validate_segments(segments, "Public speech. Closing speech.", duration)
    assert clean[0] == segments[0]
    assert clean[1] == {"start": 64, "end": duration, "text": "Closing speech.",
                        "model_end": 67.48, "timing_adjustment": "clipped_to_media_end"}


def test_nonfinal_out_of_bounds_segment_is_never_clipped():
    segments = [{"start": 0, "end": 1.01, "text": "First."},
                {"start": 0.8, "end": 1.01, "text": "Last."}]
    with pytest.raises(collector.EnrichmentError, match="invalid_transcript_timing"):
        collector._validate_segments(segments, "First. Last.", 1.004)


def test_short_speech_keeps_timed_segments(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper("Stop."))
    result = collector._transcript(tmp_path, tmp_path / "media.mp4", {}, _verified_audio_details(3), "12345")
    assert result["status"] == "present"
    assert result["fields"]["transcript"] == "Stop."
    assert result["metadata"]["transcript_segments"][0]["end"] == 1


def test_fresh_word_boundaries_are_never_clamped(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper("Stop.", end=1.01))
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._transcript(tmp_path, tmp_path / "media.mp4", {}, _verified_audio_details(1.004), "12345")


def test_completed_speech_processing_can_find_no_speech(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper(""))
    result = collector._transcript(tmp_path, tmp_path / "media.mp4", {}, _verified_audio_details(3), "12345")
    assert result["status"] == "not_present"
    assert result["provenance"]["reason"] == "no_detected_speech"
    assert result["provenance"]["vad_speech_seconds"] == 0


@pytest.mark.parametrize("exception,code", [
    (PermissionError("/private/cache/path SECRET"), "asr_model_init_cache_permission_permissionerror"),
    (ModuleNotFoundError("missing SECRET dependency"), "asr_model_init_dependency_modulenotfounderror"),
    (MemoryError("SECRET out of memory"), "asr_model_init_out_of_memory_memoryerror"),
    (RuntimeError("certificate verify failed for SECRET URL"), "asr_model_init_tls_runtimeerror"),
])
def test_model_initialization_errors_have_safe_stage_classification(monkeypatch, tmp_path, exception, code):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")

    def fail(_):
        raise exception

    monkeypatch.setattr(transcribe_video, "_get_model", fail)
    with pytest.raises(collector.EnrichmentError) as captured:
        collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(3), "12345")
    assert captured.value.reason == code
    assert "SECRET" not in str(captured.value)


def test_model_download_http_error_reports_numeric_status_without_url(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    import httpx
    secret_url = "https://provider.invalid/model?token=SECRET"
    error = httpx.HTTPStatusError("Download failed from " + secret_url,
        request=httpx.Request("GET", secret_url), response=httpx.Response(403))
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: (_ for _ in ()).throw(error))
    with pytest.raises(collector.EnrichmentError) as captured:
        collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(3), "12345")
    assert captured.value.reason == "asr_model_init_http_httpstatuserror_http403"
    assert "SECRET" not in captured.value.reason


def test_inference_errors_are_distinct_from_model_loading(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    previous_filter = transcribe_video.is_garbage_transcript
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: SimpleNamespace(transcribe=lambda *_a, **_k:
                        (_ for _ in ()).throw(RuntimeError("SECRET inference failed"))))
    with pytest.raises(collector.EnrichmentError) as captured:
        collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(3), "12345")
    assert captured.value.reason == "asr_inference_runtime_runtimeerror"
    assert transcribe_video.is_garbage_transcript is previous_filter


def test_known_api_keyword_has_safe_diagnostics_and_reason():
    error = TypeError("open() got an unexpected keyword argument 'metadata_errors' SECRET")
    failure = collector._asr_error("inference", error)
    assert failure.reason == "asr_inference_runtime_typeerror_kw_metadata_errors"
    assert failure.diagnostics == {"unexpected_keyword": "metadata_errors"}
    assert len(failure.reason) <= 60
    assert "SECRET" not in json.dumps(failure.diagnostics)


def test_safe_traceback_location_never_releases_full_path_or_message():
    namespace = {}
    exec(compile("def decode_audio():\n    raise TypeError(\"open() got an unexpected keyword argument 'metadata_errors' SECRET\")",
                 "/private/SECRET/audio.py", "exec"), namespace)
    try:
        namespace["decode_audio"]()
    except TypeError as error:
        failure = collector._asr_error("inference", error)
    assert failure.diagnostics["locations"] == [{"file": "audio.py", "function": "decode_audio", "line": 2}]
    assert "SECRET" not in json.dumps(failure.diagnostics)


def _fake_whisper(text, *, end=1, avg_logprob=-0.2, no_speech_prob=0.1):
    def transcribe(*_args, **_kwargs):
        words = [SimpleNamespace(start=0, end=end, word=" " + text)]
        segments = [SimpleNamespace(start=0, end=end, text=text, words=words,
            avg_logprob=avg_logprob, no_speech_prob=no_speech_prob, compression_ratio=1.1)] if text else []
        return iter(segments), SimpleNamespace(duration=4, duration_after_vad=1 if text else 0, language="en")
    return SimpleNamespace(transcribe=transcribe)


def test_meaningful_full_speech_with_closing_outro_is_preserved(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    speech = "Bowel endometriosis can affect the bowel wall. Thanks for watching."
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper(speech))
    with collector._peer_context("endobowelsurgeon", tmp_path / "isolated"):
        result = collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(4), "12345")
    assert result["status"] == "present"
    assert result["fields"]["transcript"] == speech
    assert result["metadata"]["transcript_segments"][0]["text"] == speech


@pytest.mark.parametrize("speech", ["Music music music", "Thanks for watching.", "Uh, yeah, um."])
def test_rejected_nonempty_asr_is_processing_failure_not_silence(monkeypatch, tmp_path, speech):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper(speech, avg_logprob=-1.3, no_speech_prob=0.8))
    with collector._peer_context("endobowelsurgeon", tmp_path / "isolated"):
        with pytest.raises(collector.EnrichmentError, match="asr_acoustic_quality_rejected"):
            collector._transcript(tmp_path, tmp_path / "media.mp4", {},
                _verified_audio_details(4), "12345")


def test_truly_empty_asr_is_a_valid_negative(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video
    monkeypatch.setattr(collector, "_run", lambda *_a, **_k: b"")
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper(""))
    with collector._peer_context("endobowelsurgeon", tmp_path / "isolated"):
        result = collector._transcript(tmp_path, tmp_path / "media.mp4", {},
            _verified_audio_details(4), "12345")
    assert result["status"] == "not_present"
    assert result["fields"]["transcript"] == ""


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

    def media(path, payload, url, **kwargs):
        target = path / "media.mp4"
        target.write_bytes(b"media")
        source_details = {"duration_sec": 3, "audio_present": True, "media_sha256": "0" * 64}
        if kwargs.get("require_video") is False:
            source_details.update(_verified_audio_details(3))
        return target, source_details

    def run(command, **kwargs):
        if command[0] == "ffmpeg" and command[-1].endswith(".png"):
            Path(command[-1]).write_bytes(b"frame")
        return b"A banner" if command[0] == "tesseract" else b""

    monkeypatch.setattr(collector, "_media", media)
    monkeypatch.setattr(collector, "_run", run)
    monkeypatch.setattr(transcribe_video, "_get_model", lambda _: _fake_whisper("Stop."))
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


def photo_html(post, *, count=2, **overrides):
    item = {"id": post["platform_post_id"], "author": {"uniqueId": post["account_handle"]},
        "imagePost": {"images": [{"imageWidth": 1080, "imageHeight": 1920,
            "imageURL": {"urlList": [f"https://p16-sign.tiktokcdn-us.com/slide-{i}.jpeg"]}}
            for i in range(count)]}, **overrides}
    detail = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": 0,
              "itemInfo": {"itemStruct": item}}}}
    return ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + json.dumps(detail) + '</script>').encode()


def test_photo_structured_source_validates_identity_and_all_slides(monkeypatch, post):
    monkeypatch.setattr(collector, "_public_bytes", lambda *_a, **_kw: photo_html(post, count=6))
    images = collector._photo_source(post["account_handle"], post["platform_post_id"], post["post_url"])
    assert len(images) == 6
    assert [row["url"].rsplit('/', 1)[1] for row in images] == [f"slide-{i}.jpeg" for i in range(6)]


def test_photo_page_redirect_is_limited_to_same_handle_and_id(monkeypatch, post):
    def public_bytes(url, *, allowed, **kwargs):
        assert allowed(url)
        assert allowed(f"https://www.tiktok.com/@{post['account_handle']}/photo/{post['platform_post_id']}")
        assert not allowed(f"https://www.tiktok.com/@docmap/photo/{post['platform_post_id']}")
        assert not allowed("https://www.tiktok.com/@robotic.endosurgeon/photo/9999999")
        return photo_html(post)

    monkeypatch.setattr(collector, "_public_bytes", public_bytes)
    collector._photo_source(post["account_handle"], post["platform_post_id"], post["post_url"])


@pytest.mark.parametrize("override", [{"id": "999999"}, {"author": {"uniqueId": "docmap"}},
                                       {"privateItem": True}])
def test_photo_source_rejects_wrong_identity_or_private_content(monkeypatch, post, override):
    monkeypatch.setattr(collector, "_public_bytes", lambda *_a, **_kw: photo_html(post, **override))
    with pytest.raises(collector.EnrichmentError, match="photo_source_identity_mismatch"):
        collector._photo_source(post["account_handle"], post["platform_post_id"], post["post_url"])


@pytest.mark.parametrize("image_post", [{"images": []}, {"images": [{}]},
    {"images": [{"imageWidth": 1080, "imageHeight": 1920,
                 "imageURL": {"urlList": ["http://127.0.0.1/secret"]}}]}])
def test_missing_or_untrusted_photo_source_is_not_empty_ocr(monkeypatch, post, image_post):
    monkeypatch.setattr(collector, "_public_bytes", lambda *_a, **_kw: photo_html(post, imagePost=image_post))
    with pytest.raises(collector.EnrichmentError):
        collector._photo_source(post["account_handle"], post["platform_post_id"], post["post_url"])


def test_photo_source_has_bounded_slide_count(monkeypatch, post):
    monkeypatch.setattr(collector, "_public_bytes", lambda *_a, **_kw: photo_html(post, count=36))
    with pytest.raises(collector.EnrichmentError, match="photo_slide_limit_exceeded"):
        collector._photo_source(post["account_handle"], post["platform_post_id"], post["post_url"])


def test_cdn_redirect_outside_allowlist_is_rejected_before_request(monkeypatch):
    opened = []

    def open_(request, **kwargs):
        opened.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 302, "Redirect",
                                     {"Location": "http://127.0.0.1/private"}, None)

    monkeypatch.setattr(collector.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_))
    with pytest.raises(collector.EnrichmentError, match="public_source_url_rejected"):
        collector._public_bytes("https://p16-sign.tiktokcdn-us.com/source.jpeg", max_bytes=100,
                                allowed=collector._image_url)
    assert len(opened) == 1


def test_source_download_checks_byte_limit(monkeypatch):
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self, limit):
            assert limit == 101
            return b"x" * limit

    monkeypatch.setattr(collector.urllib.request, "build_opener", lambda *_:
                        SimpleNamespace(open=lambda *_a, **_kw: Response()))
    with pytest.raises(collector.EnrichmentError, match="public_source_too_large"):
        collector._public_bytes("https://p16-sign.tiktokcdn-us.com/source.jpeg", max_bytes=100,
                                allowed=collector._image_url)


@pytest.mark.parametrize("text", [b"A source slide", b""])
def test_photo_collector_returns_ordered_slides_without_invented_timestamps(monkeypatch, post, text):
    from enrichment_queue import validate_result
    monkeypatch.setattr(collector, "_metadata", lambda *_: {"description": "Photo post",
        "formats": [{"vcodec": "none", "acodec": "aac"}]})

    def public_bytes(url, **kwargs):
        if url == post["post_url"]:
            return photo_html(post)
        assert kwargs["max_bytes"] == collector.MAX_IMAGE_BYTES
        assert collector._image_url(url)
        return b"source image"

    def run(command, **kwargs):
        if command[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "video", "width": 1080, "height": 1920}]}).encode()
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"frame")
            return b""
        return text

    monkeypatch.setattr(collector, "_public_bytes", public_bytes)
    monkeypatch.setattr(collector, "_run", run)
    result = collector.collect_layer(post, "ocr")
    evidence = result["metadata"]["ocr_evidence"]
    assert evidence["scope"] == "photo_slides"
    assert evidence["coordinate"] == "slide_index"
    assert evidence["frames"] == [0, 1]
    assert evidence["slide_count"] == 2
    assert all("second" not in row for row in evidence["results"])
    assert [row["slide_index"] for row in evidence["results"]] == [0, 1]
    assert result["status"] == ("present" if text else "not_present")
    assert "duration_sec" not in result["provenance"]
    assert validate_result("ocr", result) == result


def test_partial_photo_collection_is_processing_failure(monkeypatch, post, tmp_path):
    monkeypatch.setattr(collector, "_photo_source", lambda *_: [{"url": "one"}, {"url": "two"}])
    monkeypatch.setattr(collector, "_public_bytes", lambda url, **kwargs:
                        b"image" if url == "one" else (_ for _ in ()).throw(collector.EnrichmentError("public_source_unavailable")))

    def run(command, **kwargs):
        if command[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "video", "width": 1080, "height": 1920}]}).encode()
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"frame")
        return b"text"

    monkeypatch.setattr(collector, "_run", run)
    with pytest.raises(collector.EnrichmentError, match="public_source_unavailable"):
        collector._photo_ocr(tmp_path, post["account_handle"], post["platform_post_id"], post["post_url"])


def test_photo_component_prompt_does_not_use_audio_duration_as_video_timing(monkeypatch, post):
    post["caption"] = "Slides about surgery"
    post["metadata"] = {"enrichment": {"layers": {"transcript": {"duration_sec": 60}}},
        "ocr_evidence": {"scope": "photo_slides", "results": [{"slide_index": 0, "text": "Surgery"}]}}

    def complete(system, user, model):
        assert "format_guess: photo_slideshow" in user
        assert "Photo-slide OCR (ordered images, no video timestamps)" in user
        assert "duration_sec: None" in user
        return json.dumps({"hook": {"text": "Surgery", "type": "other"},
            "main_claim": {"text": "Surgery"}, "supporting_explanation": {"summary": "Slides"}})

    monkeypatch.setattr(collector, "_component_completion", complete)
    card = collector.collect_layer(post, "components")["metadata"]["components"]
    assert card["length_sec"] is None
