"""Publish public drafting evidence from Justin's historical release and daily watch."""
import csv
import gzip
import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


OBJECT_KEY = "portfolio/v1/claude/research-v1.json.gz"
HERE = Path(__file__).resolve().parent
COUNTS = ("views", "likes", "comments", "shares", "saves")


def csv_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def number(value):
    if value is None or value == "":
        return None
    return float(value) if "." in str(value) else int(value)


def read_db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def build_snapshot(folder, watch, release, base_path, live_path=None, config=HERE):
    accounts = json.loads((config / "watch_accounts.json").read_text(encoding="utf-8"))
    channels = {(platform, a.get("handles", {}).get(platform, a["owner"])): a
                for a in accounts for platform in a["platforms"]}
    starters = json.loads((config / "sources.json").read_text(encoding="utf-8"))
    posts = {}
    history = defaultdict(dict)

    def post(platform, owner, code, url, account):
        return posts.setdefault((platform, owner, code), dict(
            platform=platform, owner=owner, post_id=code, url=url, creator=account["name"],
            topic=account["topic"], collection="catalog"))

    def observe(p, stamp, source, **counts):
        available = {key: value for key, value in counts.items() if key in COUNTS and value is not None}
        if not stamp or not available:
            return
        observation = dict(observed_at=stamp, source=source, **available)
        key = (p["platform"], p["owner"], p["post_id"])
        day_key = (stamp[:10], source)
        if stamp >= history[key].get(day_key, {}).get("observed_at", ""):
            history[key][day_key] = observation

    for row in csv_rows(folder / "catalog-index.csv.gz"):
        platform, owner = row["platform"], row["handle"]
        p = post(platform, owner, row["post_id"], row["source_url"], channels[platform, owner])
        p.update(published=row["published"] or None, caption=row["caption"],
                 media_type="photo" if "/photo/" in p["url"] else "video")
        observe(p, row["observed"], row["source"], views=number(row["views"]))

    study = {(r["platform"], r["owner"], r["code"]): r for r in csv_rows(folder / "archive-index.csv")}
    if len(study) != release["study_count"] or not study:
        raise ValueError("Study and release counts disagree")

    query = """SELECT p.*, m.status AS media_status, m.seconds AS duration, e.source, e.cues, e.visual
               FROM posts p LEFT JOIN media m USING(platform,owner,code)
               LEFT JOIN evidence e USING(platform,owner,code)
               WHERE p.status IN ('public_video','listed','listed_photo') OR m.status='verified'"""
    for path in (base_path, live_path):
        if path is None:
            continue
        with closing(read_db(path)) as library:
            for r in library.execute(query):
                key = r["platform"], r["owner"], r["code"]
                account = channels.get(key[:2])
                if account is None:
                    continue
                # The native catalog defines the release population. The live library adds new captures.
                if path == base_path and key not in posts and key not in study:
                    continue
                p = post(*key, r["url"], account)
                for field in ("published", "caption", "seconds"):
                    if r[field] is not None and r[field] != "":
                        p[field] = r[field]
                if r["status"] == "listed_photo":
                    p["media_type"] = "photo"
                if r["status"] in ("listed", "listed_photo", "public_video"):
                    observe(p, r["observed"], r["status"], **{f: r[f] for f in COUNTS})
                if r["media_status"] == "verified":
                    p.update(collection="archive", seconds=r["duration"] or p.get("seconds"))
                    if r["source"]:
                        p.update(transcript_source=r["source"], cues=json.loads(r["cues"] or "[]"),
                                 opening_ocr=json.loads(r["visual"] or "{}").get("frames", []))
                elif r["cues"] and not p.get("cues"):
                    cues = json.loads(r["cues"])
                    if cues:
                        p.update(transcript_source=r["source"], cues=cues)
                if path == base_path and key in study:
                    s = study[key]
                    p["study"] = dict(views=number(s["public_views"]), measured_at=r["observed"],
                        neighbor_median=number(s["neighbor_median"]), relative_views=number(s["relative_views"]),
                        eligible=s["eligible"] == "True", sample=s["sample"], format=s["format"] or None,
                        hook=s["opener"] or None, payoff=s["ending"] or None, note=s["evidence_note"] or None,
                        note_source=s["note_source"] or None)
    if not all(k in posts and posts[k].get("study") for k in study):
        raise ValueError("A study post is missing its source evidence")

    # Keep the newest view measurement for each day and collection method.
    for platform, owner, code, url, published, seconds, caption, views, stamp, frame in watch.execute(
            """SELECT platform,owner,code,url,published,seconds,caption,views,observed_at,frame
               FROM format_observations ORDER BY observed_at"""):
        if (platform, owner) not in channels:
            continue
        p = post(platform, owner, code, url, channels[platform, owner])
        if not p.get("caption"):
            p["caption"] = caption
        if not p.get("published"):
            p["published"] = published
        if not p.get("seconds"):
            p["seconds"] = seconds
        observe(p, stamp, "watch_" + frame, views=views)
    for owner, code, cues in watch.execute("SELECT owner,code,cues_json FROM creator_captions WHERE status='captured'"):
        p = posts.get(("tiktok", owner, code))
        if p is not None and not p.get("cues") and json.loads(cues):
            p.update(transcript_source="native_captions", cues=json.loads(cues))

    for src in starters:
        platform, owner = src["platform"], src["owner"]
        codes = dict.fromkeys(row[0] for row in watch.execute(
            "SELECT id FROM posts WHERE platform=? AND owner=?", (platform, owner)))
        codes.update(src["examples"])
        for code, angle in codes.items():
            key = platform, owner, code
            url = (f"https://www.youtube.com/watch?v={code}" if platform == "youtube"
                   else f"https://www.tiktok.com/@{owner}/video/{code}")
            if key not in posts:
                p = post(*key, url, {"name": src["creator"], "topic": src["lane"]})
                p["collection"] = "starter"
            p = posts[key]
            if angle:
                p["starter_angle"] = angle
            for title, published, seconds, stamp, method, metrics in watch.execute(
                    """SELECT p.title,p.published,p.seconds,o.observed_at,o.method,o.metrics FROM posts p
                       JOIN observations o ON o.platform=p.platform AND o.id=p.id
                       WHERE p.platform=? AND p.owner=? AND p.id=? ORDER BY o.observed_at""", (platform, owner, code)):
                p.setdefault("caption", title)
                if not p.get("published"):
                    p["published"] = published
                if not p.get("seconds"):
                    p["seconds"] = seconds
                observe(p, stamp, "starter_" + method, **json.loads(metrics))

    for key, p in posts.items():
        observations = sorted(history[key].values(), key=lambda r: r["observed_at"])
        p["observations"] = observations
        p["latest_views"] = next((r["views"] for r in reversed(observations) if "views" in r), None)
        p["views_observed_at"] = next((r["observed_at"] for r in reversed(observations) if "views" in r), None)
    coverage = list(csv_rows(folder / "creator-coverage.csv"))
    tests = list(csv_rows(folder / "formula-tests.csv"))
    for r in coverage:
        for field in ("archived", "archived_tiktok", "archived_instagram", "timed_transcripts",
                      "tiktok_native_entries", "instagram_verified_video_posts", "component_cards"):
            r[field] = number(r[field])
    for r in tests:
        for field in ("coded", "eligible_ratios", "median_relative", "at_or_above", "at_least_2x", "below"):
            r[field] = number(r[field])
    briefs = {"portfolio_guide": (folder / "PORTFOLIO_GUIDE.md").read_text(encoding="utf-8")}
    for name, filename in (("first_three", "FIRST_THREE.md"), ("andrew_polo", "ANDREW_POLO.md")):
        briefs[name] = (config / "justin" / filename).read_text(encoding="utf-8")
    return dict(schema=1, exported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                release=release["release"], study_published_at=release["published"], accounts=accounts,
                coverage=coverage, format_tests=tests, starters=starters, briefs=briefs, posts=list(posts.values()))


def publish(folder, watch, release, base_path, live_path=None):
    import boto3
    from botocore.config import Config
    s3 = boto3.client("s3", endpoint_url=os.environ["JUSTIN_RESEARCH_S3_ENDPOINT"],
                      region_name=os.environ["JUSTIN_RESEARCH_S3_REGION"],
                      aws_access_key_id=os.environ["JUSTIN_RESEARCH_S3_KEY"],
                      aws_secret_access_key=os.environ["JUSTIN_RESEARCH_S3_SECRET"],
                      config=Config(s3={"addressing_style": "virtual"}, retries={"mode": "standard", "max_attempts": 4}))
    bucket = os.environ["JUSTIN_RESEARCH_S3_BUCKET"]
    data = build_snapshot(folder, watch, release, base_path, live_path)
    packed = gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), compresslevel=5, mtime=0)
    digest = hashlib.sha256(packed).hexdigest()
    s3.put_object(Bucket=bucket, Key=OBJECT_KEY, Body=packed, ContentType="application/gzip",
                  Metadata={"sha256": digest, "schema": "1"})
    return {"exported_at": data["exported_at"], "study": sum("study" in p for p in data["posts"]),
            "searchable_posts": len(data["posts"]), "bytes": len(packed)}
