import json
import os

from marketing_pipeline import config
from marketing_pipeline.tiktok.orchestrator import run_refresh_comments
from marketing_pipeline.tiktok.stages import collect_comments as stage


def test_refresh_with_cursor_and_prior_completion(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    raw.mkdir()
    for key, value in {"COMMENTS_RAW_DIR": raw, "ANALYSIS_DIR": tmp_path / "analysis",
                       "CATALOG_DIR": tmp_path, "EXPORTS_DIR": tmp_path,
                       "ALL_COMMENTS_TXT": tmp_path / "comments.txt"}.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(stage.time, "sleep", lambda _: None)
    (raw / "123.json").write_text("[]", encoding="utf-8")
    os.utime(raw / "123.json", (1, 1))
    (raw / stage.RESUME_FILENAME).write_text(json.dumps({"123": {"complete": True, "cursor": 20}}))
    cursors = []

    def fetch(post, cursor, count):
        cursors.append((post, cursor))
        return {"status_code": 0, "comments": [{"cid": "11", "text": "Example"}], "has_more": 0}

    monkeypatch.setattr(stage, "fetch_comment_page", fetch)
    first = run_refresh_comments(catalog_counts={"123": 2})
    assert first["comments"]["fetched"] == first["analysis"]["videos"] == first["digest"]["videos"] == 1
    assert first["digest"]["comments"] == 1 and cursors == [("123", 0)]
    assert run_refresh_comments(catalog_counts={"123": 2})["comments"]["skipped"] == 1
    assert run_refresh_comments(catalog_counts={"123": 3})["comments"]["fetched"] == 1


def test_empty_and_rejected_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COMMENTS_RAW_DIR", tmp_path)
    monkeypatch.setattr(stage.time, "sleep", lambda _: None)
    pages = iter([{"status_code": 0, "comments": None, "has_more": 0}, {"status_code": 10000}])
    monkeypatch.setattr(stage, "fetch_comment_page", lambda *args, **kwargs: next(pages))
    assert stage.collect_comments(catalog_counts={"456": 0}, video_ids=["456"])["fetched"] == 1
    assert stage.collect_comments(force=True, catalog_counts={"456": 0}, video_ids=["456"])["errors"] == 1
    assert json.loads((tmp_path / "456.json").read_text()) == []


def test_partial_refetch_preserves_prior_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COMMENTS_RAW_DIR", tmp_path)
    monkeypatch.setattr(stage.time, "sleep", lambda _: None)
    (tmp_path / "123.json").write_text('[{"cid": "old"}]')
    monkeypatch.setattr(stage, "fetch_comment_page", lambda *a, **k: {
        "comments": [{"cid": "new", "text": "example"}], "has_more": 1, "cursor": 10})
    result = stage.collect_comments(force=True, catalog_counts={"123": 2, "456": 2},
                                    video_ids=["123", "456"], request_budget=1)
    assert result["budget_exhausted"] and result["partial"] == 1
    assert [c["cid"] for c in json.loads((tmp_path / "123.json").read_text())] == ["old", "new"]
    assert not (tmp_path / "456.json").exists()
