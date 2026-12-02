from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

import peer_enrichment_collect as collector
from enrichment_queue import validate_result


def row(text="You", start=0.1, end=0.8):
    return {"start": start, "end": end, "text": text,
        "words": [{"start": start, "end": end, "word": " " + text}],
        "avg_logprob": -0.2, "no_speech_prob": 0.1, "compression_ratio": 1.1}


def info(duration=2, voice=1):
    return {"duration_sec": duration, "vad_speech_seconds": voice}


def details(duration=2):
    return {"duration_sec": duration, "audio_present": True, "media_sha256": "0" * 64,
            "_source_audio_verified": True, "_source_audio_basis": "muxed_post_video"}


def model_segment(value):
    return SimpleNamespace(**{**value, "words": [SimpleNamespace(**word) for word in value["words"]]})


def install(monkeypatch, candidates):
    from marketing_pipeline.tiktok.stages import transcribe_video as asr
    calls = []

    def transcribe(media, **kwargs):
        calls.append(kwargs)
        rows, result_info = candidates[min(len(calls) - 1, len(candidates) - 1)]
        return iter(model_segment(item) for item in rows), SimpleNamespace(
            duration=result_info["duration_sec"], duration_after_vad=result_info["vad_speech_seconds"])

    monkeypatch.setattr(asr, "_get_model", lambda _: SimpleNamespace(transcribe=transcribe))
    monkeypatch.setattr(asr, "transcribe_media", lambda *_a, **_kw: pytest.fail("failed coarse text is not a constraint"))
    monkeypatch.setattr(collector, "_run", lambda *_a, **_kw: b"")
    monkeypatch.setattr(collector, "_decode_source_audio", lambda _path, media: (media, candidates[0][1]["duration_sec"]))
    return calls


@pytest.mark.parametrize("text", ["You", "Thanks for watching.", "Bowel endometriosis.", "Today’s video."])
def test_valid_acoustic_short_speech_has_no_subject_outro_or_noise_word_filter(text):
    clean, transcript, _, _ = collector._validate_vad_words([row(text)], info(), 2)
    assert transcript == text
    assert clean[0]["alignment_words"][0]["word"] == " " + text


def test_word_evidence_is_validated_against_complete_fresh_candidate():
    candidate = row("Complete new speech.")
    original = deepcopy(candidate)
    clean, text, duration, voiced = collector._validate_vad_words([candidate], info(), 2)
    assert candidate == original
    assert text == "Complete new speech."
    assert duration == 2 and voiced == 1
    assert clean[0]["timing_method"] == "complete_word_alignment"


def test_zero_vad_and_complete_empty_decode_is_not_detected_speech():
    assert collector._validate_vad_words([], info(60.0004, 0), 60,
        expected_audio_duration=60.0004) == ([], "", 60.0004, 0)


def test_vad_positive_empty_asr_is_failed_not_absence():
    with pytest.raises(collector.EnrichmentError, match="speech_detected_but_untranscribed"):
        collector._validate_vad_words([], info(), 2)


def test_zero_vad_with_nonempty_asr_is_inconsistent_not_absence():
    with pytest.raises(collector.EnrichmentError, match="inconsistent_vad_evidence"):
        collector._validate_vad_words([row()], info(2, 0), 2)


@pytest.mark.parametrize("value", [None, float("nan"), -1, 3])
def test_invalid_vad_evidence_cannot_establish_absence(value):
    with pytest.raises(collector.EnrichmentError, match="invalid_vad_evidence"):
        collector._validate_vad_words([], info(2, value), 2)


def test_actual_decoded_duration_is_distinct_from_container_duration():
    clean, text, duration, voiced = collector._validate_vad_words([], info(51.8051, 0), 55.9,
        expected_audio_duration=51.8051)
    assert clean == [] and text == "" and duration == 51.8051 and voiced == 0


@pytest.mark.parametrize("duration,source,end", [(1, 2, 1.01), (2, 1, 1.01)])
def test_words_must_fit_both_decoded_audio_and_source(duration, source, end):
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._validate_vad_words([row(end=end)], info(duration, 0.5), source, expected_audio_duration=duration)


@pytest.mark.parametrize("field,value", [("start", float("nan")), ("end", float("inf")), ("start", -1)])
def test_nonfinite_or_negative_word_times_remain_failed(field, value):
    candidate = row()
    candidate["words"][0][field] = value
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._validate_vad_words([candidate], info(), 2)


def test_complete_word_text_cannot_omit_a_word():
    candidate = row("Two words.")
    candidate["words"][0]["word"] = " words."
    with pytest.raises(collector.EnrichmentError, match="word_alignment_text_mismatch"):
        collector._validate_vad_words([candidate], info(), 2)


def test_zero_length_word_point_does_not_discard_valid_speech():
    candidate = row("You can speak.", 0.1, 1)
    candidate["words"] = [{"start": 0.1, "end": 0.2, "word": " You"},
        {"start": 0.2, "end": 0.2, "word": " can"},
        {"start": 0.2, "end": 1, "word": " speak."}]
    clean, text, _, _ = collector._validate_vad_words([candidate], info(), 2)
    assert text == "You can speak."
    assert clean[0]["alignment_words"][1]["start"] == clean[0]["alignment_words"][1]["end"]


def test_backwards_word_stream_stays_failed():
    first, second = row("First.", 0.5, 1), row("Second.", 0.2, 0.4)
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._validate_vad_words([first, second], info(), 2)


@pytest.mark.parametrize("changes", [{"compression_ratio": 3.5}, {"avg_logprob": -1.3, "no_speech_prob": 0.8}])
def test_acoustic_or_repetition_ambiguity_stays_failed(changes):
    candidate = {**row(), **changes}
    with pytest.raises(collector.EnrichmentError, match="asr_acoustic_quality_rejected"):
        collector._validate_vad_words([candidate], info(), 2)


def test_real_decode_path_publishes_fresh_candidate_without_coarse_matching(monkeypatch, tmp_path):
    calls = install(monkeypatch, [([row("Fresh complete speech.")], info())])
    result = collector._transcript(tmp_path, Path("source.mp4"), {}, details(), "12345")
    assert result["fields"]["transcript"] == "Fresh complete speech."
    assert result["provenance"]["reason"] == "speech_detected_vad_word_timestamps"
    assert calls[0]["vad_filter"] is True and calls[0]["word_timestamps"] is True
    assert calls[0]["vad_parameters"]["min_speech_duration_ms"] == 0
    assert validate_result("transcript", result) == result


def test_verified_no_detected_speech_records_both_durations(monkeypatch, tmp_path):
    install(monkeypatch, [([], info(51.8051, 0))])
    result = collector._transcript(tmp_path, Path("source.mp4"), {}, details(55.9), "12345")
    assert result["status"] == "not_present"
    assert result["provenance"]["reason"] == "no_detected_speech"
    assert result["provenance"]["vad_speech_seconds"] == 0
    assert result["provenance"]["duration_sec"] == 51.8051
    assert result["provenance"]["source_duration_sec"] == 51.8051
    assert result["provenance"]["vad_model"] == "silero_vad_v6"
    assert validate_result("transcript", result) == result


def test_unverified_soundtrack_cannot_establish_no_speech(monkeypatch, tmp_path):
    monkeypatch.setattr(collector, "_run", lambda *_a, **_kw: pytest.fail("unverified source"))
    with pytest.raises(collector.EnrichmentError, match="source_audio_unverified"):
        collector._transcript(tmp_path, Path("soundtrack.m4a"), {}, {"duration_sec": 60, "audio_present": True}, "12345")


def test_independent_decode_can_recover_a_failed_word_candidate(monkeypatch, tmp_path):
    failed = row("Failed text.")
    failed["words"][0]["word"] = " mismatch."
    calls = install(monkeypatch, [([failed], info()), ([row("New valid speech.")], info())])
    result = collector._transcript(tmp_path, Path("source.mp4"), {}, details(), "12345")
    assert result["fields"]["transcript"] == "New valid speech."
    assert result["provenance"]["asr_method"] == "vad_word_timestamps_independent_v1"
    assert [call["condition_on_previous_text"] for call in calls] == [True, False]


def test_two_voice_positive_empty_candidates_stay_failed(monkeypatch, tmp_path):
    calls = install(monkeypatch, [([], info())])
    with pytest.raises(collector.EnrichmentError, match="speech_detected_but_untranscribed"):
        collector._transcript(tmp_path, Path("source.mp4"), {}, details(), "12345")
    assert len(calls) == 2


def test_interrupted_generator_never_returns_partial_transcript(monkeypatch, tmp_path):
    from marketing_pipeline.tiktok.stages import transcribe_video as asr

    def partial():
        yield model_segment(row())
        raise RuntimeError("SECRET incomplete generator")

    model = SimpleNamespace(transcribe=lambda *_a, **_kw: (partial(), SimpleNamespace(duration=2, duration_after_vad=1)))
    monkeypatch.setattr(asr, "_get_model", lambda _: model)
    monkeypatch.setattr(collector, "_run", lambda *_a, **_kw: b"")
    monkeypatch.setattr(collector, "_decode_source_audio", lambda _path, media: (media, 2))
    with pytest.raises(collector.EnrichmentError) as error:
        collector._transcript(tmp_path, Path("source.mp4"), {}, details(), "12345")
    assert error.value.reason == "asr_inference_runtime_runtimeerror"
    assert "SECRET" not in str(error.value)


@pytest.mark.parametrize("rows,voice", [([], 0), ([row()], 0.8)])
def test_truncated_asr_decode_cannot_publish_presence_or_absence(rows, voice):
    with pytest.raises(collector.EnrichmentError, match="incomplete_audio_decode"):
        collector._validate_vad_words(rows, info(1, voice), 78)


def test_pcm_decode_counts_all_source_samples_independently(monkeypatch, tmp_path):
    def run(command, **kwargs):
        assert command[0] == "ffmpeg" and "-xerror" in command
        with wave.open(command[-1], "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 16001)
        return b""
    monkeypatch.setattr(collector, "_run", run)
    path, seconds = collector._decode_source_audio(tmp_path, Path("verified-source.mp4"))
    assert path.is_file() and seconds == 16001 / 16000


def test_truncated_pcm_payload_never_establishes_completeness(monkeypatch, tmp_path):
    def run(command, **kwargs):
        with wave.open(command[-1], "wb") as output:
            output.setnchannels(1); output.setsampwidth(2); output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 16000)
        target = Path(command[-1])
        target.write_bytes(target.read_bytes()[:-100])
        return b""
    monkeypatch.setattr(collector, "_run", run)
    with pytest.raises(collector.EnrichmentError, match="incomplete_audio_decode"):
        collector._decode_source_audio(tmp_path, Path("verified-source.mp4"))
