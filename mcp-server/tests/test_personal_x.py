"""Personal X reads stay separate, bounded and honest about collection evidence."""

from copy import deepcopy
from datetime import datetime, timezone
import re
from types import SimpleNamespace

import pytest

from tools import personal_x as px

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def account(handle, **changes):
    return {"handle": handle, "user_id": "42", "backfill_status": "cutoff_reached",
            "last_status": "polled", "checked_at": "2026-12-03T10:00:00Z", **changes}


def post(pid, handle="TrungTPhan", **changes):
    return {
        "id": str(pid), "handle": handle, "published_at": "2026-12-02T12:00:00Z",
        "url": f"https://x.com/{handle}/status/{pid}", "text": f"Public example {pid}",
        "kind": "original", "metric_day": "2026-12-03",
        "metrics_captured_at": "2026-12-03T10:00:00Z", "metrics_source": "twitterapi.io",
        "public_counts": {"viewCount": 100, "likeCount": 0}, **changes,
    }


def like_matches(value, pattern):
    tokens, escaped = [], False
    for char in pattern:
        if escaped:
            tokens.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            tokens.append(".*" if char == "%" else "." if char == "_" else re.escape(char))
    return re.fullmatch("".join(tokens), value, flags=re.IGNORECASE | re.DOTALL) is not None


class Query:
    def __init__(self, client, name):
        self.client, self.name = client, name
        self.rows = deepcopy(client.tables[name])
        self.orders, self.window = [], None
        self.counted = False

    def select(self, fields, count=None):
        self.client.calls.append((self.name, "select", fields, count))
        self.counted = count == "exact"
        return self

    def in_(self, field, values):
        self.client.calls.append((self.name, "in", field, values))
        self.rows = [row for row in self.rows if row.get(field) in values]
        return self

    def eq(self, field, value):
        self.rows = [row for row in self.rows if row.get(field) == value]
        return self

    def ilike(self, field, value):
        self.client.calls.append((self.name, "ilike", field, value))
        self.rows = [row for row in self.rows if like_matches(row.get(field, ""), value)]
        return self

    def gte(self, field, value):
        ts = datetime.fromisoformat(value)
        self.rows = [row for row in self.rows
                     if datetime.fromisoformat(row[field].replace("Z", "+00:00")) >= ts]
        return self

    def order(self, field, desc=False):
        self.orders.append((field, desc))
        return self

    def range(self, start, end):
        self.window = start, end + 1
        return self

    def limit(self, count):
        self.window = 0, count
        return self

    def execute(self):
        total = len(self.rows)
        for field, desc in reversed(self.orders):
            self.rows.sort(key=lambda row: row.get(field) or "", reverse=desc)
        start, end = self.window or (0, total)
        return SimpleNamespace(data=self.rows[start:end], count=total if self.counted else None)


class Client:
    def __init__(self):
        self.tables = {
            "personal_x_accounts": [account(h) for h in px.HANDLES],
            "personal_x_posts": [post(123), post(124)],
            "personal_x_posts_latest": [post(123), post(124)],
            "personal_x_metrics": [],
        }
        self.calls = []

    def table(self, name):
        assert name.startswith("personal_x_"), "crossed into another data scope"
        return Query(self, name)


@pytest.fixture
def archive(monkeypatch):
    client, audits = Client(), []
    monkeypatch.setattr(px, "get_client", lambda: client)
    monkeypatch.setattr(px, "_now", lambda: NOW)
    monkeypatch.setattr(px, "log_tool_call", lambda **kwargs: audits.append(kwargs))
    return client, audits


def test_status_surfaces_partial_backfills_poll_gaps_stale_checks_and_unsynced_accounts(archive):
    client, audits = archive
    client.tables["personal_x_accounts"] = [
        account("TrungTPhan", backfill_status="page_cap"),
        account("tszzl", last_status="possible_gap"),
        account("ThePrimeagen", checked_at="2026-11-27T10:00:00Z"),
    ]
    result = px.get_personal_x_archive_status()
    by_handle = {row["handle"]: row for row in result["accounts"]}
    assert result["scope"] == "personal_x_research"
    assert result["post_count"] == 2
    assert result["possible_poll_gaps"] == ["tszzl"]
    assert by_handle["TrungTPhan"]["coverage_status"] == "partial_history_page_cap"
    assert by_handle["tszzl"]["coverage_status"] == "possible_poll_gap"
    assert by_handle["ThePrimeagen"]["collection_freshness"]["status"] == "stale"
    assert by_handle["levelsio"]["coverage_status"] == "not_synced"
    assert by_handle["levelsio"]["possible_gap"] is None
    assert audits[-1]["success"] is True


def test_list_paginates_deterministically_and_isolates_approved_handles(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"].append(post(999, handle="docmap"))
    first = px.list_personal_x_posts(limit=1)
    assert [row["id"] for row in first["posts"]] == ["124"]
    assert first["total_rows"] == 2
    assert first["next_offset"] == 1
    second = px.list_personal_x_posts(limit=1, offset=first["next_offset"])
    assert [row["id"] for row in second["posts"]] == ["123"]
    assert second["next_offset"] is None
    assert len(first["accounts"]) == 10


def test_handle_date_and_literal_text_filters_are_applied_before_pagination(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [
        post(1, text="A literal 20%_value"),
        post(2, text="A literal 200Xvalue"),
        post(3, handle="swyx", text="A literal 20%_value"),
        post(4, text="A literal 20%_value", published_at="2026-11-20T10:00:00Z"),
    ]
    result = px.list_personal_x_posts(handle="@trungtphan", query="20%_value", published_after="2026-12-01")
    assert [row["id"] for row in result["posts"]] == ["1"]
    assert result["total_rows"] == 1
    assert [row["handle"] for row in result["accounts"]] == ["TrungTPhan"]
    assert ("personal_x_posts_latest", "ilike", "text", "%20\\%\\_value%") in client.calls
    assert result["filters"]["published_after"] == "2026-12-01T00:00:00+00:00"


def test_preview_and_full_post_keep_real_zero_and_missing_metrics_distinct(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [post(123, text="x" * 2000)]
    preview = px.list_personal_x_posts()["posts"][0]
    assert preview["text"] == "x" * 1500
    assert preview["text_truncated"] is True
    full = px.get_personal_x_post("123")
    assert full["post"]["text"] == "x" * 2000
    assert full["post"]["text_truncated"] is False
    latest = full["post"]["latest_metrics"]
    assert latest["public_counts"]["likeCount"] == 0
    assert "bookmarkCount" not in latest["public_counts"]
    assert "bookmarkCount" in latest["missing_counts"]
    assert latest["source"] == "twitterapi.io"
    assert latest["freshness"]["captured_at"] == "2026-12-03T10:00:00Z"
    assert latest["recent_observation"] is True


def test_stale_observations_are_historical_even_when_account_collection_is_fresh(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [post(123, metrics_captured_at="2026-11-27T10:00:00Z")]
    result = px.get_personal_x_post("123")
    assert result["account"]["collection_freshness"]["status"] == "fresh"
    assert result["post"]["latest_metrics"]["freshness"]["status"] == "stale"
    assert result["post"]["latest_metrics"]["recent_observation"] is False


def test_history_is_filtered_to_post_and_bounded_to_thirty_observations(archive):
    client, _ = archive
    client.tables["personal_x_metrics"] = [
        {"post_id": "123", "day": f"2026-11-{n:02}", "captured_at": f"2026-11-{n:02}T12:00:00Z",
         "source": "twitterapi.io", "public_counts": {"viewCount": n}}
        for n in range(1, 31)
    ] + [{"post_id": "123", "day": "2026-12-01", "captured_at": "2026-12-01T12:00:00Z",
          "source": "twitterapi.io", "public_counts": {}},
         {"post_id": "999", "day": "2026-12-02", "captured_at": "2026-12-02T12:00:00Z",
          "source": "twitterapi.io", "public_counts": {"viewCount": 999}}]
    result = px.get_personal_x_post("123")
    assert result["metrics_history_truncated"] is True
    assert len(result["metrics_history"]) == 30
    assert result["metrics_history"][0]["day"] == "2026-12-01"
    assert result["metrics_history"][0]["status"] == "unavailable"
    assert result["metrics_history"][0]["public_counts"] == {}
    assert all(row["public_counts"].get("viewCount") != 999 for row in result["metrics_history"])


def test_empty_and_not_found_do_not_claim_provider_absence(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = []
    result = px.list_personal_x_posts()
    assert result["status"] == "empty"
    assert result["next_offset"] is None
    assert len(result["accounts"]) == 10
    missing = px.get_personal_x_post("123")
    assert missing["found"] is False
    assert missing["status"] == "not_found"
    assert "bounded" in missing["message"]


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 101}, {"limit": True}, {"offset": -1}, {"offset": 100001},
    {"offset": 1.5}, {"handle": "docmap"}, {"published_after": "yesterday"},
    {"published_after": "2026-12-01T12:00:00"}, {"query": "x" * 201},
    {"query": ""}, {"query": "*"}, {"query": "hello\nworld"},
])
def test_invalid_inputs_are_rejected_before_any_database_access(archive, params):
    client, _ = archive
    with pytest.raises(ValueError):
        px.list_personal_x_posts(**params)
    assert client.calls == []


def test_future_timestamp_and_invalid_metric_values_are_not_current(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [post(
        123, metrics_captured_at="2026-12-04T10:00:00Z",
        public_counts={"viewCount": -1, "likeCount": True, "replyCount": "5"},
    )]
    metrics = px.get_personal_x_post("123")["post"]["latest_metrics"]
    assert metrics["freshness"]["status"] == "invalid_future_timestamp"
    assert metrics["recent_observation"] is False
    assert metrics["public_counts"] == {}


def test_unknown_metric_source_is_not_a_verified_recent_observation(archive):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [post(123, metrics_source=None)]
    metrics = px.get_personal_x_post("123")["post"]["latest_metrics"]
    assert metrics["freshness"]["status"] == "fresh"
    assert metrics["recent_observation"] is False


def test_backend_scope_regression_fails_closed(archive, monkeypatch):
    client, _ = archive
    client.tables["personal_x_posts_latest"] = [post(999, handle="docmap", text="OUT_OF_SCOPE")]
    monkeypatch.setattr(Query, "in_", lambda self, *_args: self)
    result = px.list_personal_x_posts()
    assert result["status"] == "unavailable"
    assert "OUT_OF_SCOPE" not in str(result)


def test_backend_failure_is_unavailable_without_leaking_errors_or_falling_back(archive, monkeypatch):
    _, audits = archive
    def unavailable():
        raise RuntimeError("credential=DO_NOT_EXPOSE")
    monkeypatch.setattr(px, "get_client", unavailable)
    for operation in (px.get_personal_x_archive_status, px.list_personal_x_posts,
                      lambda: px.get_personal_x_post("123")):
        result = operation()
        assert result["status"] == "unavailable"
        assert result["provider_fallback"] is False
        assert "DO_NOT_EXPOSE" not in str(result)
    assert all(not audit["success"] for audit in audits)
    assert all(audit["error"] == "RuntimeError" for audit in audits)


def test_registered_wrappers_use_separate_surface(archive):
    import main

    assert main.get_personal_x_archive_status_tool()["scope"] == "personal_x_research"
    assert main.list_personal_x_posts_tool(handle="swyx")["status"] == "empty"
    assert main.get_personal_x_post_tool("123")["found"] is True
    registered = {tool.name for tool in main.mcp._tool_manager.list_tools()}
    assert {"get_personal_x_archive_status_tool", "list_personal_x_posts_tool",
            "get_personal_x_post_tool"} <= registered
