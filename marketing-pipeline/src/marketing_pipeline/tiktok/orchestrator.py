"""TikTok pipeline orchestration."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from marketing_pipeline import config
from marketing_pipeline.tiktok.models import (
    TikTokMarketingDataset,
    TikTokMetrics,
    TikTokPost,
    TikTokTranscript,
    TikTokVideoRecord,
)
from marketing_pipeline.tiktok.stages.analyze_comments import (
    build_comment_analysis,
    load_labeled_comments,
)
from marketing_pipeline.tiktok.stages.collect_catalog import load_catalog
from marketing_pipeline.tiktok.stages.collect_comments import collect_comments
from marketing_pipeline.tiktok.stages.detect_ab_pairs import attach_pairs_to_videos, detect_ab_pairs
from marketing_pipeline.tiktok.stages.draft_evidence_playbook import draft_evidence_playbook
from marketing_pipeline.tiktok.stages.extract_hooks import extract_hook
from marketing_pipeline.tiktok.stages.extract_onscreen_hook import (
    extract_onscreen_hook,
    run_ocr_for_video,
)
from marketing_pipeline.tiktok.stages.fetch_catalog import fetch_catalog
from marketing_pipeline.tiktok.stages.import_playbooks import import_playbooks
from marketing_pipeline.tiktok.stages.parse_master_transcripts import parse_master_transcripts
from marketing_pipeline.tiktok.stages.posted_at import resolve_posted_at
from marketing_pipeline.tiktok.stages.rebuild_comment_analysis import rebuild_comment_analysis
from marketing_pipeline.tiktok.stages.refresh_videos import refresh_videos
from marketing_pipeline.tiktok.stages.write_master_transcripts import write_master_transcripts
from marketing_pipeline.tiktok.stages.write_comments_digest import write_comments_digest
from marketing_pipeline.tiktok.stages.write_outputs import ensure_master_transcripts, write_dataset
from marketing_pipeline.tiktok.stages.download_media import download_media, resolve_media_path
from marketing_pipeline.tiktok.sync.playbooks import sync_playbooks
from marketing_pipeline.tiktok.stages.extract_components import run_extract_components
from marketing_pipeline.tiktok.sync.supabase import run_sync
from marketing_pipeline.tiktok.stages.build_strategy_brief import write_strategy_brief


def build_dataset() -> TikTokMarketingDataset:
    master_path = config.MASTER_TRANSCRIPTS
    if not master_path.exists():
        raise FileNotFoundError(f"Master transcripts not found: {master_path}")

    parsed = parse_master_transcripts(master_path)
    catalog = load_catalog(config.CATALOG_DIR)
    summary_path = config.ANALYSIS_DIR / "comment_summary_by_video.json"

    dataset = TikTokMarketingDataset(
        dataset_version=config.DATASET_VERSION,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )

    for row in parsed:
        video_id = row["video_id"]
        cat = catalog.get(video_id, {})
        transcript_text = row.get("transcript")
        caption = row.get("caption")

        onscreen = extract_onscreen_hook(
            video_id,
            transcript=transcript_text,
            caption=caption,
        )
        ocr_cache_path = config.OCR_CACHE_DIR / f"{video_id}.json"
        format_guess = cat.get("format") or "video"
        if ocr_cache_path.exists():
            try:
                ocr_data = json.loads(ocr_cache_path.read_text(encoding="utf-8"))
                format_guess = ocr_data.get("format_guess") or format_guess
            except json.JSONDecodeError:
                pass

        hook = extract_hook(
            video_id,
            spoken_hook=row.get("spoken_hook"),
            transcript=transcript_text,
            caption=caption,
            onscreen_hook=onscreen,
        )
        comments = load_labeled_comments(config.ANALYSIS_DIR, video_id)
        comment_analysis = (
            build_comment_analysis(video_id, comments, summary_path)
            if comments
            else None
        )

        metrics_raw = row.get("metrics") or {}
        posted_at = resolve_posted_at(
            video_id,
            catalog_entry=cat,
            parsed_posted_at=row.get("posted_at"),
        )
        post = TikTokPost(
            video_id=video_id,
            url=row["url"],
            posted_at=posted_at,
            caption=caption,
            duration_sec=row.get("duration_sec"),
            format_guess=format_guess,
            metrics=TikTokMetrics(**metrics_raw),
            raw_metadata={"catalog_title": cat.get("title")},
        )
        transcript_json = config.TRANSCRIPTS_DIR / f"{video_id}.json"
        segments: list = []
        whisper_model = None
        status = "transcribed" if transcript_text else "missing"
        if transcript_json.exists():
            tdata = json.loads(transcript_json.read_text(encoding="utf-8"))
            if isinstance(tdata, dict):
                segments = tdata.get("segments") or []
                whisper_model = tdata.get("model") or tdata.get("whisper_model")

        transcript = TikTokTranscript(
            video_id=video_id,
            full_text=transcript_text,
            segments=segments,
            model=whisper_model,
            status=status,
        )

        dataset.videos[video_id] = TikTokVideoRecord(
            post=post,
            transcript=transcript,
            hook=hook,
            comments=comments[:40],
            comment_analysis=comment_analysis,
        )

    pairs = detect_ab_pairs(dataset)
    dataset.ab_pairs = pairs
    attach_pairs_to_videos(dataset, pairs)
    return dataset


def run_export(*, draft_evidence: bool = True) -> dict[str, str | int]:
    dataset = build_dataset()
    write_dataset(dataset, config.DATASET_JSON)
    export_master = config.EXPORTS_DIR / "ALL_COMPLETE_TRANSCRIPTS.txt"
    ensure_master_transcripts(config.MASTER_TRANSCRIPTS, export_master)
    result: dict[str, str | int] = {
        "videos": len(dataset.videos),
        "ab_pairs": len(dataset.ab_pairs),
        "dataset": str(config.DATASET_JSON),
        "onscreen_hooks": sum(1 for v in dataset.videos.values() if v.hook.onscreen_hook),
    }
    if draft_evidence and not config.is_peer_account():
        draft_path = draft_evidence_playbook(dataset)
        result["evidence_draft"] = str(draft_path)
    if not config.is_peer_account():
        brief_path = write_strategy_brief(dataset)
        result["strategy_brief"] = str(brief_path)
    return result


def run_analyze() -> dict[str, str | int]:
    return run_export()


def run_refresh_comments(*, force: bool = False, catalog_counts: dict[str, int | None] | None = None) -> dict:
    comment_counts = collect_comments(force=force, catalog_counts=catalog_counts)
    analysis_counts = rebuild_comment_analysis()
    digest_counts = write_comments_digest()
    return {
        "comments": comment_counts,
        "analysis": analysis_counts,
        "digest": digest_counts,
    }


def run_ocr_batch(
    video_ids: list[str] | None = None,
    *,
    download_if_missing: bool = True,
    force: bool = False,
) -> dict[str, int]:
    if video_ids is None:
        if not config.MASTER_TRANSCRIPTS.exists():
            return {"processed": 0, "with_hook": 0, "errors": 0}
        video_ids = [row["video_id"] for row in parse_master_transcripts(config.MASTER_TRANSCRIPTS)]

    counts = {"processed": 0, "with_hook": 0, "errors": 0, "skipped": 0}
    parsed = {row["video_id"]: row for row in parse_master_transcripts(config.MASTER_TRANSCRIPTS)}

    for video_id in video_ids:
        row = parsed.get(video_id, {})
        if download_if_missing and resolve_media_path(video_id) is None:
            try:
                download_media(video_id)
            except Exception:  # noqa: BLE001
                counts["errors"] += 1
                continue
        try:
            result = run_ocr_for_video(
                video_id,
                transcript=row.get("transcript"),
                caption=row.get("caption"),
                download_if_missing=False,
                force_refresh=force,
            )
            counts["processed"] += 1
            if result.get("onscreen_hook"):
                counts["with_hook"] += 1
        except Exception:  # noqa: BLE001
            counts["errors"] += 1
    return counts


def run_refresh(
    *,
    since: str = "2026-04-20",
    skip_transcribe: bool = False,
    skip_ocr: bool = False,
    skip_comments: bool = False,
    download_for_ocr: bool = True,
    download_for_transcribe: bool = True,
    skip_catalog: bool = False,
) -> dict:
    # Re-listing the profile on every resume is both wasteful and the fastest way
    # to get throttled: the listing endpoint is far more rate-limited than the
    # per-video downloads. On a resume the catalog on disk is already good.
    if skip_catalog:
        catalog_result = {"skipped": True, "reason": "--skip-catalog"}
    else:
        catalog_result = fetch_catalog(since=since)
    video_result = refresh_videos(
        since=since,
        skip_transcribe=skip_transcribe,
        download_if_missing=download_for_transcribe,
    )
    master_result = write_master_transcripts(refresh_metrics=True)

    ocr_counts = {"skipped": True}
    if not skip_ocr:
        ocr_counts = run_ocr_batch(download_if_missing=download_for_ocr)

    comment_result = {}
    if not skip_comments:
        comment_result = run_refresh_comments()

    result = run_export()
    result["catalog"] = catalog_result
    result["videos"] = video_result
    result["master"] = master_result
    result["ocr"] = ocr_counts
    result["comments_pipeline"] = comment_result
    return result


def run_sync_supabase(*, dry_run: bool = False, skip_embed: bool = False) -> dict[str, int]:
    if not config.DATASET_JSON.exists():
        run_export()
    return run_sync(dry_run=dry_run, skip_embed=skip_embed)


def run_extract_components_cmd(
    *,
    video_id: str | None = None,
    force: bool = False,
    limit: int | None = None,
    model: str | None = None,
    schema: str | None = None,
    sample_only: bool = False,
) -> dict:
    from marketing_pipeline.tiktok.stages.extract_components import run_extract_components

    return run_extract_components(
        video_id=video_id,
        force=force,
        limit=limit,
        model=model,
        schema=schema,
        sample_only=sample_only,
    )


def run_sync_playbooks_cmd(*, dry_run: bool = False, skip_embed: bool = False) -> dict[str, int]:
    return sync_playbooks(dry_run=dry_run, skip_embed=skip_embed)


def run_import_playbooks() -> dict[str, str]:
    return import_playbooks()


def run_display_snapshots(
    *,
    video_ids: list[str] | None = None,
    update_latest: bool = True,
    dry_run: bool = False,
) -> dict:
    from marketing_pipeline.tiktok.sync.display_snapshots import run_display_snapshots as _run

    return _run(video_ids=video_ids, update_latest=update_latest, dry_run=dry_run)


def run_ingest_studio_insight(
    path: str,
    *,
    video_id: str | None = None,
    dry_run: bool = False,
) -> dict:
    from pathlib import Path

    from marketing_pipeline.tiktok.stages.studio_insight import (
        ingest_insight_dir,
        ingest_insight_json,
    )

    target = Path(path)
    if target.is_dir():
        return ingest_insight_dir(target, dry_run=dry_run)
    return ingest_insight_json(target, platform_post_id=video_id, dry_run=dry_run)


def run_fetch_catalog_cmd(
    *,
    since: str = "2019-01-01",
    cookies_from_browser: str | None = None,
) -> dict:
    """Catalog-only fetch: cheap, complete, and the input to sample-plan."""
    from marketing_pipeline.tiktok.stages.fetch_catalog import fetch_catalog

    return fetch_catalog(since=since, cookies_from_browser=cookies_from_browser)


def run_sample_plan_cmd(
    *,
    deep: int = 200,
    seed: int = 20260910,
    since: str | None = None,
) -> dict:
    from marketing_pipeline.tiktok.stages.sample_plan import run_sample_plan

    return run_sample_plan(deep=deep, seed=seed, since=since)


def run_fetch_comments_cmd(
    *,
    video_ids: list[str] | None = None,
    max_comments: int = 500,
    request_budget: int | None = 400,
    force: bool = False,
) -> dict:
    """Targeted comment fetch. Budgeted and resumable by design."""
    from marketing_pipeline.tiktok.stages.collect_comments import collect_comments

    return collect_comments(
        max_comments=max_comments,
        force=force,
        video_ids=video_ids,
        request_budget=request_budget,
    )


def run_ingest_bc_csv(
    directory: str | None = None,
    *,
    account_handle: str = "docmap",
    dry_run: bool = False,
) -> dict:
    from pathlib import Path

    from marketing_pipeline import config
    from marketing_pipeline.tiktok.stages.ingest_bc_csv import ingest_business_center_export

    target = Path(directory) if directory else config.BC_IMPORTS_DIR
    return ingest_business_center_export(
        target,
        account_handle=account_handle,
        dry_run=dry_run,
    )


def run_studio_listen(
    *,
    login: bool = False,
    video_ids: list[str] | None = None,
    recent: int | None = None,
    all_videos: bool = False,
    headless: bool = True,
    ingest: bool = False,
    dry_run: bool = False,
) -> dict:
    from marketing_pipeline.tiktok.stages.studio_listen import run_login, run_studio_listen as _run

    if login:
        return run_login()
    return _run(
        video_ids=video_ids,
        recent=recent,
        all_videos=all_videos,
        headless=headless,
        ingest=ingest,
        dry_run=dry_run,
    )


def run_studio_listen_production() -> dict:
    """Incremental production capture: newest 15 + ingest + headless.

    Failures (no login, Playwright crash) are returned as skipped/failed dicts
    so the scheduler keeps running — they do not take down the worker.
    """
    from marketing_pipeline import config
    from marketing_pipeline.tiktok.stages.studio_listen import profile_dir, run_studio_listen as _run

    profile = profile_dir()
    has_session = any(profile.rglob("Cookies")) or any(profile.rglob("cookies.sqlite"))
    if not has_session:
        return {
            "skipped": True,
            "reason": (
                "No Studio login profile on volume. "
                "Run locally: marketing_pipeline tiktok studio-listen --login "
                "then copy .tiktok_studio_profile onto MARKETING_DATA_DIR"
            ),
        }

    try:
        return _run(
            recent=config.STUDIO_LISTEN_RECENT,
            all_videos=False,
            headless=True,
            ingest=True,
            dry_run=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger = __import__("logging").getLogger("marketing_pipeline")
        logger.exception("studio-listen production run failed")
        return {"failed": True, "error": str(exc)}
