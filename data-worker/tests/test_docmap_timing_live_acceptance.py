"""Owned historical timing readback is separate from the three peer gates."""
from copy import deepcopy

import httpx
import pytest

import surgeon_live_acceptance as live
from test_surgeon_live_acceptance import Connection, candidates
from test_surgeon_pipeline import DB


def restored_owned_row():
    return {
        "platform": "tiktok", "account_handle": "docmap", "owner_scope": "docmap",
        "platform_post_id": live.DOCMAP_TIMING_VIDEO_ID,
        "post_url": f"https://www.tiktok.com/@docmap/video/{live.DOCMAP_TIMING_VIDEO_ID}",
        "metadata": {
            "transcript_segments": [{"start": 0, "end": 10.5, "text": "PRIVATE_TRANSCRIPT"}],
            "transcript_timing_restore": {
                "source": "committed_docmap_export", "source_sha256": "a" * 64,
                "source_commit": "b" * 40, "transcript_md5": "c" * 32, "model": "whisper",
                "source_duration_sec": 10, "final_segment_end": 10.5, "duration_consistent": False,
                "media_alignment_revalidated": False, "validation": "restored_source_text_and_nonoverlap_only",
                "source_file": "export.json",
            },
        },
    }


class OwnedConnection(Connection):
    def __init__(self, rows, owned_row, *, change=None, registered=True):
        super().__init__(rows)
        self.owned_row = owned_row
        self.change = change or {}
        self.registered = registered

    def post(self, path, *, json):
        if json.get("method") == "tools/list":
            response = super().post(path, json=json)
            body = response.json()
            if self.registered:
                body["result"]["tools"].append({"name": "get_tiktok_video_tool"})
            return httpx.Response(200, json=body, request=response.request)
        if json.get("method") == "tools/call" and json["params"]["name"] == "get_tiktok_video_tool":
            self.calls.append(deepcopy(json))
            assert json["params"]["arguments"] == {"video_id": live.DOCMAP_TIMING_VIDEO_ID}
            provenance = self.owned_row["metadata"]["transcript_timing_restore"]
            packet = {"found": True, "video_id": live.DOCMAP_TIMING_VIDEO_ID,
                "post_url": self.owned_row["post_url"],
                "transcript_segments": self.owned_row["metadata"]["transcript_segments"],
                "transcript_timing_restore": {key: provenance[key] for key in live._TIMING_PROVENANCE_FIELDS if key in provenance}}
            packet.update(deepcopy(self.change))
            return httpx.Response(200, json={"result": {"structuredContent": packet}},
                                  request=httpx.Request("POST", "https://mcp.fixture/mcp"))
        return super().post(path, json=json)


def test_restored_owned_timings_are_checked_through_registered_tool_and_audited_separately():
    rows, owned = candidates(), restored_owned_row()
    db = DB([*rows, owned])
    connection = OwnedConnection(rows, owned)
    result = live.verify_live_acceptance(db, connection=connection)
    assert result["status"] == "passed"
    assert set(result) == {"status", "accounts"}
    assert set(result["accounts"]) == set(live.ACCOUNTS)
    audits = db.rows["data_ingestion_runs"]
    owned_audit = next(run for run in audits if run["job_name"] == "docmap_timing_restore_acceptance")
    assert owned_audit["status"] == "success"
    assert owned_audit["rows_seen"] == owned_audit["rows_updated"] == 1
    assert owned_audit["metadata"]["media_alignment_revalidated"] is False
    assert "PRIVATE_TRANSCRIPT" not in str(audits)
    assert len([call for call in connection.calls if call["method"] == "initialize"]) == 1
    assert len(connection.calls) == 9


@pytest.mark.parametrize("change", [
    {"transcript_segments": []}, {"transcript_timing_restore": {}},
    {"transcript_timing_restore": {"media_alignment_revalidated": True}},
    {"video_id": "other"}, {"post_url": "https://wrong.example"}, {"found": False},
])
def test_owned_readback_mismatch_fails_own_audit_without_blocking_peer_gate(change):
    rows, owned = candidates(), restored_owned_row()
    db = DB([*rows, owned])
    result = live.verify_live_acceptance(db, connection=OwnedConnection(rows, owned, change=change))
    assert result["status"] == "passed"
    own = next(run for run in db.rows["data_ingestion_runs"] if run["job_name"] == "docmap_timing_restore_acceptance")
    assert own["status"] == "failed" and own["rows_updated"] == 0
    assert "PRIVATE_TRANSCRIPT" not in str(own)


def test_absent_restore_never_calls_owned_tool_or_adds_owned_acceptance_condition():
    rows, owned = candidates(), restored_owned_row()
    del owned["metadata"]["transcript_timing_restore"]
    db = DB([*rows, owned])
    connection = OwnedConnection(rows, owned)
    assert live.verify_live_acceptance(db, connection=connection)["status"] == "passed"
    assert len(connection.calls) == 8
    assert all(run["job_name"] != "docmap_timing_restore_acceptance" for run in db.rows["data_ingestion_runs"])


def test_owned_tool_absence_is_separate_failure_and_does_not_change_peer_success():
    rows, owned = candidates(), restored_owned_row()
    db = DB([*rows, owned])
    connection = OwnedConnection(rows, owned, registered=False)
    assert live.verify_live_acceptance(db, connection=connection)["status"] == "passed"
    assert len(connection.calls) == 8
    own = next(run for run in db.rows["data_ingestion_runs"] if run["job_name"] == "docmap_timing_restore_acceptance")
    assert own["status"] == "failed"
