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
