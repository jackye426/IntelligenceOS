"""Supabase client factory."""

from __future__ import annotations

from supabase import Client, create_client

from . import config

_client: Client | None = None


def get_client() -> Client:
    global _client
    if _client is not None:
        return _client

    _client = create_worker_client()
    return _client


def create_worker_client() -> Client:
    """Return a fresh client owned by one enrichment lane, without global caching."""
    if not config.SUPABASE_URL or not config.SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in .env.local"
        )

    return create_client(config.SUPABASE_URL, config.SUPABASE_SERVICE_ROLE_KEY)


def close_worker_client(client) -> None:
    """Release lane-owned HTTP pools; cleanup cannot hide completed queue work."""
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
        return
    # SyncPostgrestClient calls its synchronous close method ``aclose``.
    for name, method in (("postgrest", "aclose"), ("auth", "close")):
        try:
            close = getattr(getattr(client, name, None), method, None)
            if callable(close):
                close()
        except Exception:
            pass
