"""Parallel lanes own independent network clients and release their pools."""
from types import SimpleNamespace

from common import supabase_client as clients


def test_lane_factories_do_not_share_or_replace_the_scheduler_client(monkeypatch):
    created = []
    def make(*_):
        client = object()
        created.append(client)
        return client
    monkeypatch.setattr(clients, "_client", None)
    monkeypatch.setattr(clients.config, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(clients.config, "SUPABASE_SERVICE_ROLE_KEY", "test-only")
    monkeypatch.setattr(clients, "create_client", make)
    parent = clients.get_client()
    first, second = clients.create_worker_client(), clients.create_worker_client()
    assert parent is not first and first is not second and second is not parent
    assert clients.get_client() is parent
    assert len(created) == 3


def test_partial_client_cleanup_failure_does_not_skip_remaining_pools():
    closed = []
    def postgrest_close():
        closed.append("postgrest")
        raise RuntimeError("private provider text must not be emitted")
    client = SimpleNamespace(postgrest=SimpleNamespace(aclose=postgrest_close),
                             auth=SimpleNamespace(close=lambda: closed.append("auth")))
    clients.close_worker_client(client)
    assert closed == ["postgrest", "auth"]
