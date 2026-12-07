import json

import owned_transcript_backfill as backfill


def test_native_captions_require_english_and_valid_timing(monkeypatch):
    item = {"video": {"duration": 4, "subtitleInfos": [
        {"LanguageCodeName": "eng-US", "Url": "test", "Format": "webvtt", "Source": "ASR"}]}}
    monkeypatch.setattr(backfill.public, "_public_bytes", lambda *a, **k: b"WEBVTT\n\n00:00:00.000 --> 00:00:02.340\nAn example\n")
    result = backfill.caption_evidence(item)
    assert result["fields"]["transcript"] == "An example"
    assert result["metadata"]["transcript_segments"] == [{"start": 0, "end": 2.34, "text": "An example"}]
    monkeypatch.setattr(backfill.public, "_public_bytes", lambda *a, **k: b"WEBVTT\n\n00:00:50.000 --> 00:00:52.000\nInvalid\n")
    assert backfill.caption_evidence(item) is None


def test_external_soundtrack_is_not_classified_as_silence(tmp_path, monkeypatch):
    item = {"id": "12345", "author": {"uniqueId": "docmap", "nickname": "DocMap"},
            "imagePost": {"images": [{}, {}]}, "music": {"id": "22", "authorName": "Artist"}}
    monkeypatch.setattr(backfill.public, "_public_source", lambda *a: item)
    target = {"platform_post_id": "12345", "post_url": "https://www.tiktok.com/@docmap/video/12345"}
    assert backfill.collect(target, tmp_path, True) == "soundtrack_only"
    saved = json.loads((tmp_path / "12345.json").read_text())
    assert saved["provenance"]["slide_count"] == 2 and saved["fields"] == {}
