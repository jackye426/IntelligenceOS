import json
import os

import pytest

import personal_x_mcp_runner as runner


def fixture(tmp_path, *, collector="raise SystemExit(0)"):
    archive = tmp_path / "personal-x.sqlite"
    archive.touch()
    env = {
        "PERSONAL_X_RUNNER": collector,
        "PERSONAL_X_SUPABASE_URL": "https://example.supabase.co",
        "PERSONAL_X_SUPABASE_SERVICE_ROLE_KEY": "SECRET",
    }
    calls, events = [], []

    def sync(path, url, key):
        assert path == archive
        assert url == env["PERSONAL_X_SUPABASE_URL"]
        assert key == "SECRET"
        calls.append(path)
        return {"accounts": 10, "posts": 100, "metrics": 150}

    def emit(event, **kwargs):
        events.append(event)

    return archive, env, sync, calls, events, emit


def test_bootstrap_mirrors_without_collection_then_next_run_collects(tmp_path):
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector="raise AssertionError('must not collect during bootstrap')")
    marker = tmp_path / runner.BOOTSTRAP_MARKER
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: True, emit=emit) == 0
    assert marker.is_file()
    assert marker.stat().st_mode & 0o777 == 0o600
    assert len(calls) == 1
    assert json.loads(events[-1].split(" ", 1)[1])["mode"] == "bootstrap"
    env["PERSONAL_X_RUNNER"] = "raise SystemExit(0)"
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: True, emit=emit) == 0
    assert len(calls) == 2
    assert json.loads(events[-1].split(" ", 1)[1])["mode"] == "scheduled"


@pytest.mark.parametrize("exit_code", [0, 1, 2, None, "collection stopped"])
def test_collection_system_exit_still_syncs_and_retains_exit(tmp_path, exit_code):
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector=f"raise SystemExit({exit_code!r})")
    (tmp_path / runner.BOOTSTRAP_MARKER).touch()
    expected = exit_code if isinstance(exit_code, int) else 0 if exit_code is None else 1
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: True, emit=emit) == expected
    assert len(calls) == 1


def test_collection_globals_remain_visible_to_functions(tmp_path):
    source = """
last = 0
requests = 0
def paced():
    global last, requests
    last += 1
    requests += 1
paced()
assert requests == 1 and last == 1
raise SystemExit(0)
"""
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector=source)
    (tmp_path / runner.BOOTSTRAP_MARKER).touch()
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: True, emit=emit) == 0
    assert len(calls) == 1


def test_collection_exception_still_syncs_and_never_logs_exception_message(tmp_path):
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector="raise ValueError('sensitive SECRET value')")
    (tmp_path / runner.BOOTSTRAP_MARKER).touch()
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: True, emit=emit) == 1
    assert len(calls) == 1
    assert "PERSONAL_X_MCP_COLLECTION_ERROR ValueError" in events
    assert all("SECRET" not in event for event in events)


def test_failed_bootstrap_retries_without_creating_marker_or_collecting(tmp_path):
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector="raise AssertionError('should not collect')")
    failed_calls = []

    def fail(*args):
        failed_calls.append(args)
        raise RuntimeError("SECRET is not printed")

    for _ in range(2):
        assert runner.run(archive=archive, environ=env, sync=fail, mount_check=lambda _: True, emit=emit) == 1
        assert not (tmp_path / runner.BOOTSTRAP_MARKER).exists()
    assert len(failed_calls) == 2
    assert events == ["PERSONAL_X_MCP_SYNC_ERROR RuntimeError"] * 2


def test_mount_failure_prevents_both_collection_and_sync(tmp_path):
    archive, env, sync, calls, events, emit = fixture(tmp_path)
    assert runner.run(archive=archive, environ=env, sync=sync, mount_check=lambda _: False, emit=emit) == 1
    assert calls == []
    assert events == ["PERSONAL_X_MCP_ERROR persistent mount missing"]


def test_embedded_sync_source_is_loaded_without_running_its_cli(tmp_path):
    archive, env, sync, calls, events, emit = fixture(tmp_path)
    env["PERSONAL_X_SYNC_SOURCE"] = """
def sync_archive(path,url,key):
    assert url == 'https://example.supabase.co'
    assert key == 'SECRET'
    return {'accounts': 10, 'posts': 100, 'metrics': 150}
if __name__ == '__main__':
    raise AssertionError('CLI must not run')
"""
    assert runner.run(archive=archive, environ=env, mount_check=lambda _: True, emit=emit) == 0
    assert (tmp_path / runner.BOOTSTRAP_MARKER).exists()


@pytest.mark.parametrize("collector_exit", [0, 2])
def test_sync_failure_is_nonzero_and_preserves_prior_collection_failure(tmp_path, collector_exit):
    archive, env, sync, calls, events, emit = fixture(tmp_path, collector=f"raise SystemExit({collector_exit})")
    (tmp_path / runner.BOOTSTRAP_MARKER).touch()

    def fail(*args):
        raise OSError("SECRET")

    assert runner.run(archive=archive, environ=env, sync=fail, mount_check=lambda _: True, emit=emit) == (collector_exit or 1)
    assert events == ["PERSONAL_X_MCP_SYNC_ERROR OSError"]
