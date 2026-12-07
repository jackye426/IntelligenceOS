"""Refresh and persist DocMap comment evidence for owned TikTok posts."""

from datetime import datetime, timezone

from marketing_pipeline import config
from marketing_pipeline.tiktok.orchestrator import run_refresh_comments
from marketing_pipeline.tiktok.stages.analyze_comments import build_comment_analysis, load_labeled_comments
from marketing_pipeline.tiktok.stages.collect_comments import load_resume_state
from peer_enrichment_collect import _public_source, EnrichmentError, SourceUnavailable


def scoped(query):
    return query.eq("platform", "tiktok").eq("owner_scope", "docmap").eq("account_handle", "docmap")


def unavailable_receipt(post_id):
    try:
        _public_source("docmap", post_id, f"https://www.tiktok.com/@docmap/video/{post_id}")
    except SourceUnavailable as exc:
        return {**exc.proof, "status": "source_unavailable", "complete": False}
    except EnrichmentError:
        pass
    return None


def refresh_owned_comments(client, observed=None, *, force=False):
    if config.ACCOUNT != "docmap":
        raise ValueError("Owned comment refresh requires DocMap context")
    fields = "id,platform_post_id,metrics,updated_at,metadata"
    # Page through lightweight IDs/counts. Read evidence only for posts needing a write.
    catalog = {}
    published = {}
    while True:
        page = scoped(client.table("content_posts").select(
            "platform_post_id,metrics,last_checked:metadata->comment_refresh->>captured_at")).order(
            "platform_post_id").range(len(catalog), len(catalog) + 499).execute().data
        catalog.update((r["platform_post_id"], (r["metrics"] or {}).get("comments")) for r in page)
        published.update((r["platform_post_id"], r.get("last_checked") or "") for r in page)
        if len(page) < 500:
            break
    catalog.update(observed or {})
    result = run_refresh_comments(force=force, catalog_counts=catalog)
    receipts = load_resume_state()
    saved = failures = 0
    unavailable = 0
    for post_id in catalog:
        receipt = receipts.get(post_id) or {}
        missing = unavailable_receipt(post_id) if receipt.get("error") else None
        if missing:
            unavailable += 1
        elif not receipt.get("complete"):
            continue
        checked = (missing or receipt).get("captured_at")
        if not checked or published.get(post_id, "") >= checked:
            continue
        try:
            for _ in range(2):
                rows = scoped(client.table("content_posts").select(fields)).eq(
                    "platform_post_id", post_id).limit(2).execute().data
                if len(rows) != 1:
                    raise RuntimeError("Owned post identity unavailable")
                row = rows[0]
                metadata = dict(row["metadata"] or {})
                if (metadata.get("comment_refresh") or {}).get("captured_at", "") >= checked:
                    break
                if missing:
                    prior = metadata.get("comment_refresh") or {}
                    last_success = prior if prior.get("complete") else prior.get("last_success")
                    metadata["comment_refresh"] = dict(missing)
                    if last_success:
                        metadata["comment_refresh"]["last_success"] = last_success
                else:
                    comments = load_labeled_comments(config.ANALYSIS_DIR, post_id)
                    analysis = build_comment_analysis(post_id, comments)
                    metadata.update(comment_analysis=analysis.model_dump(),
                                    comment_refresh={"source": "tiktok_public_comments", "captured_at": checked,
                                                     "comments_stored": receipt["stored"], "complete": True})
                update = {"metadata": metadata, "updated_at": datetime.now(timezone.utc).isoformat()}
                written = scoped(client.table("content_posts").update(update)).eq("id", row["id"]).eq(
                    "updated_at", row["updated_at"]).execute().data
                if len(written) == 1 and (written[0]["metadata"].get("comment_refresh") or {}).get("captured_at") == checked:
                    saved += 1
                    break
            else:
                raise RuntimeError("Concurrent comment evidence write")
        except Exception:
            failures += 1
    result["server"] = {"saved": saved, "errors": failures}
    result["comments"]["sources_unavailable"] = unavailable
    result["comments"]["errors"] -= unavailable
    return result
