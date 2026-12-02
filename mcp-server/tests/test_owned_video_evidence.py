"""Owned clips expose the same observed evidence channels as peer clips."""
from copy import deepcopy

import main
import tools.get_tiktok_video as owned
import tools.tiktok_metrics_layers as metrics_layers


def owned_row():
    provenance = {"status": "present", "processed_at": "2026-12-02T12:00:00Z",
                  "source": "public_media", "model": "evidence-model", "evidence_version": 1}
    return {
        "platform": "tiktok", "account_handle": "docmap", "owner_scope": "docmap",
        "platform_post_id": "123456", "post_url": "https://www.tiktok.com/@docmap/video/123456",
        "caption": "Creator caption", "transcript": "Observed speech", "format": "talking_head",
        "metrics": {"views": 100},
        "metadata": {
            "transcript_segments": [{"start": 0, "end": 2, "text": "Observed speech"}],
            "transcript_status": "transcribed",
            "ocr_evidence": {"scope": "opening_frames", "coordinate": "seconds",
                             "frames": [0, 0.5, 1, 2], "results": [{"second": 0, "text": "Observed text"}],
                             "sampling_complete": True, "model": "tesseract"},
            "enrichment": {"version": 1, "layers": {
                key: deepcopy(provenance) for key in ("caption", "transcript", "ocr", "components")
            }},
        },
    }


def serve(monkeypatch, row):
    monkeypatch.setattr(owned, "fetch_tiktok_post", lambda video_id: row if video_id == "123456" else None)
    monkeypatch.setattr(owned, "fetch_tiktok_posts", lambda: [row])
    monkeypatch.setattr(owned, "log_tool_call", lambda **kwargs: None)
    monkeypatch.setattr(metrics_layers, "fetch_latest_studio_insight", lambda video_id: None)


def test_owned_registered_tool_returns_actual_stored_timing_ocr_and_provenance(monkeypatch):
    row = owned_row()
    serve(monkeypatch, row)
    packet = main.get_tiktok_video_tool("123456")
    assert packet["found"] is True
    assert packet["caption"] == row["caption"]
    assert packet["transcript"] == row["transcript"]
    assert packet["transcript_segments"] == row["metadata"]["transcript_segments"]
    assert packet["transcript_status"] == "transcribed"
    assert packet["ocr_scope"] == "opening_frames"
    assert packet["ocr_coordinate"] == "seconds"
    assert packet["ocr_frames"] == [0, 0.5, 1, 2]
    assert packet["ocr_results"] == row["metadata"]["ocr_evidence"]["results"]
    assert packet["ocr_model"] == "tesseract"
    assert packet["ocr_sampling_complete"] is True
    assert packet["enrichment"]["layers"]["transcript"] == row["metadata"]["enrichment"]["layers"]["transcript"]


def test_owned_legacy_labels_never_manufacture_observed_ocr_or_timings(monkeypatch):
    row = owned_row()
    row["metadata"] = {
        "components": {"hook": {"onscreen_text": "Derived label"}},
        "hook_detail": {"onscreen_hook": "Another derived label"},
    }
    serve(monkeypatch, row)
    packet = main.get_tiktok_video_tool("123456")
    assert packet["transcript_segments"] == []
    assert packet["transcript_status"] == "unknown"
    assert packet["ocr_results"] == []
    assert packet["ocr_frames"] == []
    assert packet["ocr_sampling_complete"] is None
    assert packet["enrichment"]["stored_version"] is None
    assert all(layer["status"] == "unknown" for layer in packet["enrichment"]["layers"].values())
    assert packet["components_available"] is True


def test_owned_successful_absence_is_preserved(monkeypatch):
    row = owned_row()
    row["transcript"] = None
    row["metadata"]["transcript_segments"] = []
    del row["metadata"]["transcript_status"]
    row["metadata"]["enrichment"]["layers"]["transcript"]["status"] = "not_present"
    serve(monkeypatch, row)
    packet = main.get_tiktok_video_tool("123456")
    assert packet["transcript_status"] == "not_present"
    assert packet["transcript_segments"] == []
    assert packet["enrichment"]["layers"]["transcript"]["status"] == "not_present"


def test_missing_or_peer_video_id_returns_no_owned_evidence(monkeypatch):
    serve(monkeypatch, owned_row())
    assert main.get_tiktok_video_tool("peer-id") == {"found": False, "video_id": "peer-id"}


def test_owned_restored_timings_expose_historical_provenance_without_fresh_alignment_claim(monkeypatch):
    row = owned_row()
    del row["metadata"]["enrichment"]
    del row["metadata"]["transcript_status"]
    provenance = {
        "source": "committed_docmap_export", "source_sha256": "a" * 64,
        "source_commit": "b" * 40, "model": "historical-whisper", "transcript_md5": "c" * 32,
        "source_duration_sec": 10, "final_segment_end": 10.5, "duration_consistent": False,
        "validation": "restored_source_text_and_nonoverlap_only", "media_alignment_revalidated": False,
    }
    row["metadata"]["transcript_timing_restore"] = {
        **provenance, "unreviewed_extra": "excluded", "raw_provider_payload": {"anything": "excluded"},
    }
    serve(monkeypatch, row)
    packet = main.get_tiktok_video_tool("123456")
    assert packet["transcript_timing_restore"] == provenance
    assert packet["transcript_segments"] == row["metadata"]["transcript_segments"]
    assert packet["transcript_status"] == "unknown"
    assert packet["enrichment"]["stored_version"] is None
    assert packet["enrichment"]["layers"]["transcript"]["status"] == "unknown"


def test_owned_timing_restore_provenance_is_null_when_absent_and_bounded(monkeypatch):
    row = owned_row()
    serve(monkeypatch, row)
    assert main.get_tiktok_video_tool("123456")["transcript_timing_restore"] is None
    row["metadata"]["transcript_timing_restore"] = {
        "source": "committed_docmap_export", "validation": "x" * 4097,
        "model": {"arbitrary": "metadata"},
    }
    assert main.get_tiktok_video_tool("123456")["transcript_timing_restore"] == {
        "source": "committed_docmap_export",
    }
