from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

import peer_enrichment_collect as collector
from enrichment_queue import validate_result


@pytest.fixture
def source():
    return [{"start": 0, "end": 4, "text": "Original public speech."},
            {"start": 124.06, "end": 129.46, "text": "Closing public speech."}]


@pytest.fixture
def aligned():
    return {"text": "Closing public speech.", "words": [
        {"start": 124.12, "end": 125.28, "word": " Closing"},
        {"start": 125.28, "end": 126.64, "word": " public"},
        {"start": 126.64, "end": 127.46, "word": " speech."}]}


def test_measured_final_word_alignment_preserves_original_text_and_model_bounds(source, aligned):
    original = deepcopy(source)
    text = "Original public speech. Closing public speech."
    result = collector._repair_final_word_alignment(source, text, 127.613991, aligned)
    assert source == original
    assert result[0] == source[0]
    assert result[-1]["text"] == source[-1]["text"]
    assert (result[-1]["start"], result[-1]["end"]) == (124.12, 127.46)
    assert (result[-1]["model_start"], result[-1]["model_end"]) == (124.06, 129.46)
    assert result[-1]["timing_adjustment"] == "word_aligned_final_segment"
    assert result[-1]["alignment_words"] == aligned["words"]
    assert " ".join(row["text"] for row in result) == text


def test_word_alignment_accepts_whitespace_normalization_without_changing_original_text(source, aligned):
    source[-1]["text"] = "Closing  public speech."
    result = collector._repair_final_word_alignment(source,
        "Original public speech. Closing  public speech.", 127.613991, aligned)
    assert result[-1]["text"] == "Closing  public speech."


@pytest.mark.parametrize("field,value", [("text", "Different public speech."), ("words", []),
    ("words", [{"start": 124.12, "end": 127.46, "word": " Missing words."}])])
def test_missing_or_mismatched_aligned_text_stays_failed(source, aligned, field, value):
    aligned[field] = value
    with pytest.raises(collector.EnrichmentError, match="word_alignment_text_mismatch"):
        collector._repair_final_word_alignment(source,
            "Original public speech. Closing public speech.", 127.613991, aligned)


@pytest.mark.parametrize("field,value", [("start", float("nan")), ("end", float("inf")),
                                       ("end", 128), ("start", -1)])
def test_invalid_or_outside_word_bounds_stay_failed(source, aligned, field, value):
    aligned["words"][-1][field] = value
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._repair_final_word_alignment(source,
            "Original public speech. Closing public speech.", 127.613991, aligned)


def test_out_of_order_aligned_words_stay_failed(source, aligned):
    aligned["words"][1]["start"] = 124.0
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._repair_final_word_alignment(source,
            "Original public speech. Closing public speech.", 127.613991, aligned)


def test_recovered_final_boundary_never_moves_across_prior_content(source, aligned):
    source[0]["end"] = 124.5
    with pytest.raises(collector.EnrichmentError, match="word_alignment_crosses_previous_segment"):
        collector._repair_final_word_alignment(source,
            "Original public speech. Closing public speech.", 127.613991, aligned)


@pytest.mark.parametrize("mutation", ["interior_overrun", "nonfinite", "final_start_outside", "unordered"])
def test_only_final_coarse_tail_is_eligible(source, mutation):
    if mutation == "interior_overrun": source[0]["end"] = 128
    elif mutation == "nonfinite": source[-1]["end"] = float("nan")
    elif mutation == "final_start_outside": source[-1]["start"] = 128
    else: source[-1]["start"] = -1
    assert collector._final_alignment_eligible(source,
        "Original public speech. Closing public speech.", 127.613991) is False


def test_small_quantization_tail_uses_existing_annotated_clipping(source):
    source[-1]["end"] = 127.7
    assert collector._final_alignment_eligible(source,
        "Original public speech. Closing public speech.", 127.613991) is False


def test_fresh_complete_decode_is_independent_of_never_published_coarse_text(monkeypatch, tmp_path, source, aligned):
    from marketing_pipeline.tiktok.stages import transcribe_video as asr
    calls = []

    def transcribe(media, **kwargs):
        calls.append((media, kwargs))
        words = [SimpleNamespace(**word) for word in aligned["words"]]
        earlier = SimpleNamespace(start=0, end=4, text="Different earlier text.",
            words=[SimpleNamespace(start=0, end=4, word=" Different earlier text.")],
            avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.1)
        final = SimpleNamespace(start=124.12, end=127.46, text=aligned["text"], words=words,
            avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.1)
        return iter([earlier, final]), SimpleNamespace(duration=127.613991, duration_after_vad=80)

    monkeypatch.setattr(asr, "_get_model", lambda _: SimpleNamespace(transcribe=transcribe))
    monkeypatch.setattr(asr, "transcribe_media", lambda *_a, **_kw: pytest.fail("coarse candidate is not authoritative"))
    monkeypatch.setattr(collector, "_run", lambda *_a, **_kw: b"")
    monkeypatch.setattr(collector, "_decode_source_audio", lambda _path, media: (media, 127.613991))
    result = collector._transcript(tmp_path, Path("source.mp4"), {},
        {"duration_sec": 127.613991, "audio_present": True,
         "_source_audio_verified": True, "_source_audio_basis": "muxed_post_video"}, "12345")
    assert result["fields"]["transcript"] == "Different earlier text. Closing public speech."
    assert result["metadata"]["transcript_segments"][0]["text"] == "Different earlier text."
    assert result["metadata"]["transcript_segments"][-1]["end"] == 127.46
    assert result["provenance"]["reason"] == "speech_detected_vad_word_timestamps"
    assert calls == [("source.mp4", {"language": "en", "beam_size": 5,
        "condition_on_previous_text": True, "vad_filter": True, "word_timestamps": True,
        "vad_parameters": {"threshold": 0.5, "min_speech_duration_ms": 0,
                           "min_silence_duration_ms": 2000, "speech_pad_ms": 400}})]
    assert validate_result("transcript", result) == result


def test_invalid_fresh_word_candidates_never_publish_interior_violations(monkeypatch, tmp_path, source):
    from marketing_pipeline.tiktok.stages import transcribe_video as asr
    bad = SimpleNamespace(start=0, end=128, text="Invalid timing.",
        words=[SimpleNamespace(start=0, end=128, word=" Invalid timing.")],
        avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.1)
    model = SimpleNamespace(transcribe=lambda *_a, **_kw:
        (iter([bad]), SimpleNamespace(duration=127.613991, duration_after_vad=80)))
    monkeypatch.setattr(asr, "_get_model", lambda _: model)
    monkeypatch.setattr(collector, "_run", lambda *_a, **_kw: b"")
    monkeypatch.setattr(collector, "_decode_source_audio", lambda _path, media: (media, 127.613991))
    with pytest.raises(collector.EnrichmentError, match="invalid_word_alignment"):
        collector._transcript(tmp_path, Path("source.mp4"), {},
            {"duration_sec": 127.613991, "audio_present": True,
             "_source_audio_verified": True, "_source_audio_basis": "muxed_post_video"}, "12345")
