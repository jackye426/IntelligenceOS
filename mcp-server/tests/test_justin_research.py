from hashlib import sha256
from io import BytesIO
import gzip
import json

import pytest

from tools import justin_research as research


def test_source_integrity_and_pinned_version():
    data = {"schema": 1, "coverage": [{}], "posts": [{"url": "https://example.com/post/1"}],
            "briefs": {"first_three": "[Jared on Haight](https://example.com/post/1)"}}
    body = gzip.compress(json.dumps(data).encode())

    class Bucket:
        def get_object(self, **args):
            assert args == {"Bucket": "research", "Key": research.KEY, "Range": f"bytes=0-{len(body)-1}", "IfMatch": "version"}
            return {"Body": BytesIO(body)}

    head = {"ETag": "version", "ContentLength": len(body), "Metadata": {"sha256": sha256(body).hexdigest()}}
    snapshot = research.download(Bucket(), "research", head)
    assert snapshot["posts"][0]["labels_from_project_briefs"] == ["Jared on Haight"]
    head["Metadata"]["sha256"] = "changed"
    with pytest.raises(ValueError, match="checksum"):
        research.download(Bucket(), "research", head)


def test_study_views_and_timed_evidence_survive_refresh_and_paging(monkeypatch):
    study = dict(views=400, measured_at="2026-12-01", relative_views=4, neighbor_median=100, eligible=True,
                 format="shop_hunt", hook="budget", payoff="try_on")
    post = dict(platform="tiktok", owner="sample", creator="Example", topic="SF fashion and thrift",
                post_id="first", collection="archive", study=study, cues=[[0, 2, "jacket"], [2, 4, "fits"]],
                observations=[{"views": 480, "observed_at": "2026-12-07"}], latest_views=480)
    newer = dict(post, post_id="new", study=dict(study, eligible=False, relative_views=10))
    starter = dict(post, platform="youtube", post_id="lesson", topic="Adult-led tutoring", collection="starter", cues=[])
    monkeypatch.setattr(research, "snapshot", lambda: ({"posts": [newer, post, starter]}, {}))
    hits = research.search(topic="thrift", creator="@sample", query="jacket shop hunt", with_transcript=True, limit=1)
    assert hits["total_matches"] == 2 and hits["next_offset"] == 1
    assert hits["posts"][0]["post_id"] == "first"
    assert hits["posts"][0]["latest_views"] == 480 and hits["posts"][0]["study"]["views"] == 400
    assert not research.search(topic="learning center")["posts"]
    assert research.search(topic="learning center", scope="starter")["total_matches"] == 1
    page = research.video("tiktok", "first", cue_limit=1)
    assert page["next_cue_offset"] == 1 and page["transcript"][0]["text"] == "jacket"
    assert research.video("tiktok", "first", cue_offset=1)["transcript"][0]["text"] == "fits"
    assert research.video("youtube", "lesson")["total_cues"] == 0
    assert not research.video("instagram", "first")["found"]
