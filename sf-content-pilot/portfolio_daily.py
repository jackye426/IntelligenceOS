"""Keep Justin's historical release and new public media available on his isolated Railway service."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date,timedelta
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from creator_study import WATCH_ACCOUNTS, error_name
from pilot import utc_now,write_atomic
from portfolio_catalog import ACCOUNTS,open_library
from portfolio_capture import capture_worker,import_receipts,record,request
from portfolio_listing import collect,load_listing
from portfolio_store import PREFIX,RELEASE_FILES,client,object_table,read_verified


def release(s3,bucket,folder):
    data=json.loads(s3.get_object(Bucket=bucket,Key=PREFIX+"latest.json")["Body"].read())
    stamp=folder/"release.json"
    prior=json.loads(stamp.read_text(encoding="utf-8")) if stamp.exists() else {}
    targets={"library.sqlite3.gz":folder/"base.sqlite3", **{name:folder/name for name in RELEASE_FILES}}
    if data.get("release")!=prior.get("release") or any(not p.is_file() for p in targets.values()):
        for name,dest in targets.items():
            info=data["files"][name]
            if not info["key"].startswith(PREFIX+"releases/"+data["release"]+"/"): raise ValueError("Invalid release")
            raw=read_verified(s3,bucket,info)
            write_atomic(dest,gzip.decompress(raw) if name=="library.sqlite3.gz" else raw)
        write_atomic(stamp,json.dumps(data))
    return data


def daily(folder,watch):
    folder.mkdir(parents=True,exist_ok=True)
    s3,bucket=client()
    marker=release(s3,bucket,folder)
    stamp=utc_now()
    day=stamp[:10]
    errors=[]
    with closing(open_library(folder)) as db, TemporaryDirectory() as work:
        temp=Path(work)
        object_table(db)
        db.executescript("""CREATE TABLE IF NOT EXISTS rotation(owner TEXT PRIMARY KEY,attempted TEXT,listed INTEGER,status TEXT);
          CREATE TABLE IF NOT EXISTS pending(platform TEXT,owner TEXT,code TEXT,priority INTEGER,seen TEXT,
          PRIMARY KEY(platform,owner,code))""")
        db.execute("ATTACH DATABASE ? AS base",(str(folder/"base.sqlite3"),))
        imported=import_receipts(s3,bucket,db)
        # Check one full TikTok timeline each UTC day. A failed listing rotates on, and gets another turn.
        if not db.execute("SELECT 1 FROM rotation WHERE attempted=?",(day,)).fetchone():
            previous={r["owner"]:r["attempted"] for r in db.execute("SELECT owner,attempted FROM rotation")}
            owner=min((a["owner"] for a in WATCH_ACCOUNTS),key=lambda o:(previous.get(o,""),o))
            try:
                listing=collect(owner,temp)
                ids={r["code"] for r in db.execute("SELECT code FROM base.sources WHERE platform='tiktok' AND owner=?",(owner,))}
                old={r["code"] for r in db.execute("SELECT code FROM posts WHERE platform='tiktok' AND owner=?",(owner,))}
                known=ids|old
                fresh=[r for r in listing["posts"] if r["video_id"] not in known]
                load_listing(db,{**listing,"posts":fresh})
                db.executemany("INSERT OR IGNORE INTO pending VALUES ('tiktok',?,?,1,?)",[(owner,r["video_id"],stamp) for r in fresh])
                snap=(temp/"discovery"/(owner+"-native.json.gz")).read_bytes()
                s3.put_object(Bucket=bucket,Key=PREFIX+f"monitor/catalog/{day}/{owner}.json.gz",Body=snap,ContentType="application/gzip")
                db.execute("INSERT OR REPLACE INTO rotation VALUES (?,?,?,?)",(owner,day,listing["count"],"ok"))
            except Exception as e:
                errors.append([owner,"listing",error_name(e)])
                db.execute("INSERT OR REPLACE INTO rotation VALUES (?,?,?,?)",(owner,day,0,error_name(e)))
            db.commit()
        for pl,owner,code in watch.execute("SELECT DISTINCT platform,owner,code FROM format_observations WHERE observed_day=? AND frame='profile'",(day,)):
            if (pl,owner) not in ACCOUNTS: continue
            # Videos already in the historical sample remain on the public-metrics watch.
            if db.execute("SELECT 1 FROM base.stored_objects WHERE platform=? AND owner=? AND code=?",(pl,owner,code)).fetchone(): continue
            db.execute("INSERT OR IGNORE INTO pending VALUES (?,?,?,2,?)",(pl,owner,code,stamp))
        db.commit()
        tiktok_request=request(s3,bucket,db,day)
        slots=[]
        for pl,owner in ACCOUNTS:
            if pl=="tiktok": continue
            done=db.execute("SELECT count(*) FROM media WHERE platform=? AND owner=? AND substr(checked,1,10)=?",(pl,owner,day)).fetchone()[0]
            slots.extend(dict(r) for r in db.execute("""SELECT p.platform,p.owner,p.code FROM pending p LEFT JOIN media m USING(platform,owner,code)
                WHERE p.platform=? AND p.owner=? AND (m.code IS NULL OR (m.status LIKE 'retry_%' AND substr(m.checked,1,10)<?))
                ORDER BY p.priority DESC,p.seen,p.code DESC LIMIT ?""",(pl,owner,(date.fromisoformat(day)-timedelta(days=1)).isoformat(),max(0,1-done))))
        from concurrent.futures import as_completed
        save=capture_worker(s3,bucket,temp)
        with ThreadPoolExecutor(3) as workers:
            futures={workers.submit(save,s):s for s in slots}
            for f in as_completed(futures):
                slot=futures[f]
                try:
                    media,ev,obj=f.result()
                    with db:
                        record(db,media,ev,obj)
                except Exception as e: errors.append([slot["owner"],slot["code"],error_name(e)])
        statuses=dict(db.execute("SELECT status,count(*) FROM media WHERE substr(checked,1,10)=? GROUP BY status",(day,)))
        result={"release":marker["release"],"baseline_objects":db.execute("SELECT count(*) FROM base.stored_objects").fetchone()[0],
            "baseline_bytes":db.execute("SELECT sum(bytes) FROM base.stored_objects").fetchone()[0],
            "baseline_components":db.execute("SELECT count(*) FROM base.components").fetchone()[0],
            "release_files":list(marker["files"]),"live_objects":db.execute("SELECT count(*) FROM stored_objects").fetchone()[0],
            "today_attempts":len(slots),"tiktok_queued_for_us_capture":len(tiktok_request),"capture_records_imported":imported,
            "media_statuses_today":statuses,
            "latest_full_listing":[dict(r) for r in db.execute("SELECT * FROM rotation WHERE attempted=?",(day,))],"errors":errors}
        if os.getenv("JUSTIN_RESEARCH_S3_BUCKET"):
            from portfolio_research_export import publish
            result["claude_research"] = publish(folder, watch, marker, folder/"base.sqlite3", folder/"library.sqlite3")
        write_atomic(folder/"last-archive-run.json",json.dumps(result,indent=2))
        return result
