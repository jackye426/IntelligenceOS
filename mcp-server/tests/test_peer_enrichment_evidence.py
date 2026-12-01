"""Evidence presented to the content-analysis LLM, including valid absence."""
from copy import deepcopy

import pytest

import main
from tools import peer_library as pl
from tools import tiktok_shared as ts


ACCOUNTS = ("endobowelsurgeon", "drleewarren", "robotic.endosurgeon")


def evidence_post(account, video_id="123456"):
    layer = {"status": "present", "processed_at": "2026-12-01T12:00:00Z",
             "source": "public_media", "evidence_version": 1}
    return {
        "platform": "tiktok", "account_handle": account,
        "owner_scope": f"peer:{account}", "platform_post_id": video_id,
        "post_url": f"https://www.tiktok.com/@{account}/video/{video_id}",
        "posted_at": "2026-11-30T12:00:00Z", "caption": "Creator caption",
        "transcript": "Spoken evidence", "metrics": {"views": 100},
        "metadata": {
            "transcript_segments": [{"start": 0, "end": 1.5, "text": "Spoken evidence"}],
            "transcript_status": "transcribed",
            "ocr_evidence": {"frames": [0, 0.5, 1, 2], "model": "tesseract",
                             "results": [{"second": 0, "text": "Opening text"}]},
            "components": {"extraction": {"schema_version": "generic-clinician"}},
            "enrichment": {"version": 1, "layers": {
                name: {**layer, "model": name + "-model"} for name in pl.ENRICHMENT_LAYERS
            }},
        },
    }


def serve(monkeypatch, rows):
    monkeypatch.setattr(pl, "_all_rows", lambda account: [r for r in rows if r["account_handle"] == account])
    monkeypatch.setattr(pl, "log_tool_call", lambda **kwargs: None)


@pytest.mark.parametrize("account", ACCOUNTS)
def test_registered_peer_packet_preserves_evidence_and_provenance(monkeypatch, account):
    row = evidence_post(account)
    row["metadata"]["enrichment"]["layers"]["ocr"]["raw_error"] = "must never be released"
    serve(monkeypatch, [row])
    result = main.get_peer_content_batch_tool(account, ["123456"])
    packet = result["posts"][0]
    assert result["account"] == account
    assert packet["caption"] == row["caption"]
    assert packet["transcript_segments"] == row["metadata"]["transcript_segments"]
    assert packet["ocr_results"] == row["metadata"]["ocr_evidence"]["results"]
    assert packet["enrichment"]["stored_version"] == 1
    assert packet["enrichment"]["layers"]["ocr"] == {
        "status": "present", "processed_at": "2026-12-01T12:00:00Z",
        "source": "public_media", "model": "ocr-model", "evidence_version": 1,
    }


def test_valid_absence_is_distinct_from_pending_and_processing_failure(monkeypatch):
    row = evidence_post(ACCOUNTS[0])
    row.update(caption=None, transcript=None)
    meta = row["metadata"]
    meta["transcript_segments"] = []
    meta["ocr_evidence"]["results"] = []
    meta["enrichment"]["layers"]["transcript"]["status"] = "not_present"
    meta["enrichment"]["layers"]["ocr"].update(status="processing_failed", error_type="TimeoutError")
    del meta["enrichment"]["layers"]["caption"]
    serve(monkeypatch, [row])
    packet = pl.get_peer_content_batch(ACCOUNTS[0], ["123456"])["posts"][0]
    layers = packet["enrichment"]["layers"]
    assert layers["caption"]["status"] == "pending"
    assert layers["transcript"]["status"] == "not_present"
    assert layers["ocr"]["status"] == "processing_failed"
    assert layers["ocr"]["error_type"] == "TimeoutError"


def test_legacy_evidence_does_not_claim_successful_processing(monkeypatch):
    row = evidence_post(ACCOUNTS[0])
    del row["metadata"]["enrichment"]
    row["metadata"]["ocr_evidence"] = {}
    serve(monkeypatch, [row])
    layers = pl.get_peer_content_batch(ACCOUNTS[0], ["123456"])["posts"][0]["enrichment"]["layers"]
    assert layers["transcript"] == {"status": "unknown", "processed_at": None, "source": None}
    assert layers["ocr"]["status"] == "pending"
    assert all(layer["status"] != "not_present" for layer in layers.values())


def test_coverage_counts_account_evidence_and_separates_page_from_corpus(monkeypatch):
    first = evidence_post(ACCOUNTS[0], "123456")
    second = deepcopy(first)
    second["platform_post_id"] = "123457"
    second["metadata"]["transcript_segments"] = [{"start": 2, "end": 1, "text": "invalid"}]
    second["metadata"]["ocr_evidence"]["results"] = []
    serve(monkeypatch, [first, second, evidence_post(ACCOUNTS[1])])
    manifest = pl.get_peer_corpus_manifest(ACCOUNTS[0], limit=1)
    assert manifest["coverage"]["captions"] == 2
    assert manifest["coverage"]["timed_transcripts"] == 1
    assert manifest["coverage"]["opening_ocr"] == 1
    assert manifest["field_coverage"]["caption"] == 1
    assert manifest["coverage"]["enrichment_layers"]["caption"]["present"] == 2
    assert manifest["posts"][0]["has_timed_transcript"] is True
    assert "caption" not in manifest["posts"][0]
    brief = pl.get_peer_library_brief(ACCOUNTS[0])
    assert brief["coverage"]["timed_transcripts"] == 1
    assert brief["coverage"]["opening_ocr"] == 1


@pytest.mark.parametrize("field,value", [
    ("owner_scope", "docmap"), ("owner_scope", None),
    ("account_handle", "drleewarren"), ("platform", "instagram"),
    ("platform_post_id", "654321"),
])
def test_defensive_validation_rejects_wrong_identity(field, value):
    row = evidence_post(ACCOUNTS[0])
    row[field] = value
    with pytest.raises(RuntimeError, match="refusing mixed output"):
        ts._validate_account_rows([row], ACCOUNTS[0], video_id="123456")


def photo_post():
    row = evidence_post("robotic.endosurgeon")
    row["metadata"]["ocr_evidence"] = {
        "scope": "photo_slides", "coordinate": "slide_index", "frames": [0, 1],
        "results": [{"slide_index": 0, "text": "First slide"},
                    {"slide_index": 1, "text": "Second slide"}],
        "sampling_complete": True, "slide_count": 2, "model": "tesseract",
    }
    return row


def test_photo_packet_uses_complete_slide_indices_never_video_seconds(monkeypatch):
    row = photo_post()
    row["format"] = "video"
    row["metrics"]["duration_sec"] = 60
    serve(monkeypatch, [row])
    packet = main.get_peer_content_batch_tool("robotic.endosurgeon", ["123456"])["posts"][0]
    assert packet["ocr_scope"] == "photo_slides"
    assert packet["ocr_coordinate"] == "slide_index"
    assert packet["ocr_frames"] == [0, 1]
    assert packet["ocr_slide_count"] == 2
    assert packet["ocr_sampling_complete"] is True
    assert packet["format"] == "photo_slideshow"
    assert packet["duration_sec"] is None
    assert packet["transcript_segments"] == row["metadata"]["transcript_segments"]
    assert packet["ocr_results"] == row["metadata"]["ocr_evidence"]["results"]
    assert "all observed photo slides" in packet["ocr_note"]
    assert "not seconds" in packet["ocr_note"]
    assert "editing are not established" in packet["ocr_note"]
    manifest = pl.get_peer_corpus_manifest("robotic.endosurgeon")
    assert manifest["coverage"]["onscreen_ocr"] == 1
    assert manifest["coverage"]["photo_ocr"] == 1
    assert manifest["coverage"]["opening_ocr"] == 0
    assert manifest["posts"][0]["has_photo_ocr"] is True
    assert manifest["posts"][0]["has_opening_ocr"] is False
    assert pl.get_peer_library_brief("robotic.endosurgeon")["coverage"]["photo_ocr"] == 1


@pytest.mark.parametrize("patch", [
    {"slide_count": 3}, {"slide_count": True}, {"frames": [1, 2]},
    {"frames": [False, 1]}, {"sampling_complete": False}, {"coordinate": "seconds"},
    {"results": [{"slide_index": 0, "text": "only first slide"}]},
    {"results": [{"slide_index": 0, "text": "First", "second": 0},
                 {"slide_index": 1, "text": "Second"}]},
    {"results": [{"slide_index": 0, "text": "First"},
                 {"slide_index": 0, "text": "Repeated index"}]},
])
def test_malformed_photo_evidence_is_excluded_and_reports_processing_failure(monkeypatch, patch):
    row = photo_post()
    row["metadata"]["ocr_evidence"].update(patch)
    serve(monkeypatch, [row])
    packet = pl.get_peer_content_batch("robotic.endosurgeon", ["123456"])["posts"][0]
    assert packet["ocr_scope"] == "photo_slides"
    assert packet["ocr_sampling_complete"] is False
    assert packet["ocr_frames"] == []
    assert packet["ocr_results"] == []
    assert packet["enrichment"]["layers"]["ocr"]["status"] == "processing_failed"
    manifest = pl.get_peer_corpus_manifest("robotic.endosurgeon")
    assert manifest["coverage"]["onscreen_ocr"] == 0
    assert manifest["coverage"]["photo_ocr"] == 0
    assert manifest["coverage"]["opening_ocr"] == 0


def test_video_ocr_retains_opening_scope_and_elapsed_seconds(monkeypatch):
    row = evidence_post("endobowelsurgeon")
    row["format"] = "talking_head"
    row["metrics"]["duration_sec"] = 30
    serve(monkeypatch, [row])
    packet = pl.get_peer_content_batch("endobowelsurgeon", ["123456"])["posts"][0]
    assert packet["ocr_scope"] == "opening_frames"
    assert packet["ocr_coordinate"] == "seconds"
    assert packet["format"] == "talking_head"
    assert packet["duration_sec"] == 30
    assert packet["ocr_frames"] == [0, 0.5, 1, 2]
    assert packet["ocr_results"] == [{"second": 0, "text": "Opening text"}]
    assert "hook timestamps" in packet["ocr_note"]
    coverage = pl.get_peer_corpus_manifest("endobowelsurgeon")["coverage"]
    assert coverage["opening_ocr"] == coverage["onscreen_ocr"] == 1
    assert coverage["photo_ocr"] == 0


def test_complete_text_free_photos_remain_valid_absence(monkeypatch):
    row = photo_post()
    for item in row["metadata"]["ocr_evidence"]["results"]:
        item["text"] = ""
    row["metadata"]["enrichment"]["layers"]["ocr"]["status"] = "not_present"
    serve(monkeypatch, [row])
    packet = pl.get_peer_content_batch("robotic.endosurgeon", ["123456"])["posts"][0]
    assert packet["ocr_sampling_complete"] is True
    assert packet["enrichment"]["layers"]["ocr"]["status"] == "not_present"
    assert len(packet["ocr_results"]) == 2
    coverage = pl.get_peer_library_brief("robotic.endosurgeon")["coverage"]
    assert coverage["onscreen_ocr"] == 0
    assert coverage["enrichment_layers"]["ocr"]["not_present"] == 1
