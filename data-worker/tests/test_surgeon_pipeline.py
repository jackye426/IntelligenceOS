"""Orchestration acceptance: inventory survives outages; one failed job does not stop others."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

import enrichment_queue as queue
import surgeon_pipeline as sp


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.values, self.bounds, self.maximum = [], None, None, None
        self.order_field = None
    def select(self, _):
        return self
    def eq(self, key, value):
        self.filters.append(lambda row: row.get(key) == value)
        return self
    def in_(self, key, values):
        self.filters.append(lambda row: row.get(key) in values)
        return self
    def order(self, field, **_):
        self.order_field = field
        return self
    def range(self, first, last):
        self.bounds = first, last
        return self
    def limit(self, count):
        self.maximum = count
        return self
    def insert(self, values):
        self.values = values
        return self
    def execute(self):
        rows = self.db.rows.setdefault(self.table, [])
        if self.values is not None:
            value = deepcopy(self.values)
            value.setdefault('id', f'row-{sum(len(v) for v in self.db.rows.values())}')
            rows.append(value)
            return SimpleNamespace(data=[deepcopy(value)])
        result = [deepcopy(row) for row in rows if all(f(row) for f in self.filters)]
        if self.order_field:
            result.sort(key=lambda row: str(row.get(self.order_field,'')))
        if self.bounds:
            result = result[self.bounds[0]:self.bounds[1]+1]
        if self.maximum is not None:
            result = result[:self.maximum]
        return SimpleNamespace(data=result)


class DB:
    def __init__(self, posts=(), snapshots=()):
        self.rows = {'content_posts': deepcopy(list(posts)), 'content_metric_snapshots':[],
                     'latest_social_metric_snapshots':[], 'latest_public_tiktok_peer_metrics':[],
                     'data_ingestion_runs':[]}
        for row in snapshots:
            view = ('latest_social_metric_snapshots' if row['account_handle']=='endobowelsurgeon'
                    else 'latest_public_tiktok_peer_metrics')
            self.rows[view].append(deepcopy(row))
    def table(self, name):
        return Query(self, name)


def post(handle, video='12345'):
    return {'id':f'{handle}-{video}', **sp._identity(handle,video),
            'post_url':sp._canonical(handle,video), 'caption':'preserved caption',
            'transcript':'preserved transcript', 'metadata':{'existing_evidence':True}}


def seed_file(tmp_path, accounts):
    path = tmp_path / 'seed.json'
    path.write_text(json.dumps({'source_sha256':'fixture-hash','accounts':accounts}))
    return path


@pytest.fixture
def enqueued(monkeypatch):
    calls=[]
    def enqueue(db, handle):
        calls.append((handle, len([r for r in db.rows['content_posts'] if r['account_handle']==handle])))
    monkeypatch.setattr(queue, 'enqueue_inventory', enqueue)
    monkeypatch.setattr(queue, 'enqueue_post', lambda *_, **__: [])
    return calls


def test_historical_lee_seed_bootstraps_all_262_even_if_provider_unavailable(enqueued):
    db=DB()
    def unavailable(_):
        raise TimeoutError('no listing')
    result=sp.reconcile_inventory(db, accounts=('drleewarren',), fetcher=unavailable)
    posts=db.rows['content_posts']
    assert len(posts)==262 and len({r['platform_post_id'] for r in posts})==262
    assert all(r['account_handle']=='drleewarren' and r['owner_scope']=='peer:drleewarren' for r in posts)
    assert result['drleewarren']['status']=='incomplete'
    assert enqueued==[('drleewarren',262),('drleewarren',262)]
    assert db.rows['data_ingestion_runs'][0]['metadata']['listing_complete'] is False


def test_provider_outage_does_not_delete_or_replace_existing_evidence(tmp_path,enqueued):
    original=post('endobowelsurgeon')
    db=DB([original])
    seed=seed_file(tmp_path,{})
    def unavailable(_):
        raise ValueError('empty listing')
    result=sp.reconcile_inventory(db,accounts=('endobowelsurgeon',),fetcher=unavailable,seed_path=seed)
    assert db.rows['content_posts']==[original]
    assert result['endobowelsurgeon']['known']==1
    assert enqueued==[('endobowelsurgeon',1)]*2
    run=db.rows['data_ingestion_runs'][0]
    assert run['metadata']['known_not_in_listing']==['12345']
    assert run['status']=='failed' and run['metadata']['error_type']=='ValueError'


def test_one_listing_failure_does_not_stop_other_accounts(tmp_path,enqueued):
    db=DB()
    def fetch(handle):
        if handle=='endobowelsurgeon':
            raise TimeoutError()
        video = '12345' if handle == 'drleewarren' else '12346'
        return [{'id':video,'url':sp._canonical(handle,video),'view_count':0}],True
    result=sp.reconcile_inventory(db,fetcher=fetch,seed_path=seed_file(tmp_path,{}))
    assert result['endobowelsurgeon']['status']=='incomplete'
    assert all(result[h]['status']=='ok' for h in sp.ACCOUNTS[1:])
    assert len(db.rows['content_posts'])==2
    assert len(db.rows['content_metric_snapshots'])==2
    assert all(r['metrics']['views']==0 for r in db.rows['content_metric_snapshots'])


@pytest.mark.parametrize('payload',[
    {'entries':[]},
    {'uploader_id':'other','entries':[{'id':'12345','url':sp._canonical('endobowelsurgeon','12345')}]},
    {'uploader_id':'endobowelsurgeon','entries':[None]},
    {'uploader_id':'endobowelsurgeon','entries':[{'id':'12345','url':'https://www.tiktok.com/@other/video/12345'}]},
    {'entries':[{'id':'12345','url':'12345'}]},
])
def test_malformed_or_wrong_owner_catalogue_is_rejected(monkeypatch,payload):
    monkeypatch.setattr(sp,'_yt_json',lambda *_,**__:payload)
    with pytest.raises(ValueError):
        sp.fetch_catalogue('endobowelsurgeon')


def test_incomplete_listing_is_marked_without_losing_valid_rows(monkeypatch):
    payload={'uploader_id':'drleewarren','playlist_count':200,
             'entries':[{'id':'12345','url':sp._canonical('drleewarren','12345')}]}
    monkeypatch.setattr(sp,'_yt_json',lambda *_,**__:payload)
    entries,complete=sp.fetch_catalogue('drleewarren')
    assert len(entries)==1 and complete is False


def test_existing_global_video_ownership_conflict_never_relabelled():
    original=post('drleewarren')
    db=DB([original])
    with pytest.raises(ValueError,match='ownership conflict'):
        sp._ensure_post(db,'endobowelsurgeon','12345')
    assert db.rows['content_posts']==[original]


def test_refresh_repairs_missing_and_stale_inventory_beyond_listing(monkeypatch):
    posts=[post('drleewarren','12345'),post('drleewarren','12346'),post('drleewarren','12347')]
    old=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()
    fresh=datetime.now(timezone.utc).isoformat()
    db=DB(posts,[{**posts[1],'captured_at':old,'source':'yt_dlp'},
                 {**posts[2],'captured_at':fresh,'source':'yt_dlp'}])
    requested=[]
    def fetch(handle,video):
        requested.append(video)
        return {'id':video,'webpage_url':sp._canonical(handle,video),'uploader_id':handle,'view_count':10}
    result=sp.refresh_catalogue_metrics(db,fetcher=fetch)
    assert requested==['12345','12346']
    assert result['attempted']==result['saved']==2 and result['remaining']==0
    assert len(db.rows['content_metric_snapshots'])==2


def test_one_metric_fetch_failure_does_not_stop_other_videos():
    db=DB([post('drleewarren','12345'),post('drleewarren','12346')])
    def fetch(handle,video):
        if video=='12345':
            raise TimeoutError()
        return {'id':video,'webpage_url':sp._canonical(handle,video),'view_count':10}
    result=sp.refresh_catalogue_metrics(db,fetcher=fetch)
    assert result['attempted']==2 and result['failed']==1 and result['saved']==1
    assert result['status']=='failed' and result['remaining']==1


def test_metrics_wrong_source_owner_never_saved():
    db=DB([post('drleewarren')])
    result=sp.refresh_catalogue_metrics(db,fetcher=lambda *_:{'id':'12345','webpage_url':sp._canonical('endobowelsurgeon','12345'),'view_count':10})
    assert result['failed']==1 and result['saved']==0
    assert db.rows['content_metric_snapshots']==[]


def test_failed_collection_does_not_stop_next_claim(monkeypatch):
    first,second=post('drleewarren','12345'),post('drleewarren','12346')
    db=DB([first,second])
    jobs=[{'content_post_id':row['id'],**sp._identity('drleewarren',row['platform_post_id']),
           'layer':'caption'} for row in (first,second)]
    failed,completed=[],[]
    monkeypatch.setattr(queue,'claim_jobs',lambda *_,**__: [jobs.pop(0)] if jobs else [])
    monkeypatch.setattr(queue,'fail_job',lambda _,job,error:failed.append((job['platform_post_id'],error)))
    monkeypatch.setattr(queue,'complete_job',lambda _,job,evidence:completed.append(job['platform_post_id']))
    def collect(post,layer,timeout):
        assert 1<=timeout<=480
        if post['platform_post_id']=='12345':
            raise TimeoutError()
        return {'fixture':'evidence'}
    result=sp.drain_content(db,max_jobs=3,collect=collect)
    assert result['attempted']==2 and result['completed']==result['failed']==1
    assert failed==[('12345','TimeoutError')] and completed==['12346']


def test_child_cli_passes_json_stdin_and_validates_exit(monkeypatch):
    captured={}
    response={'stdout':b'{"status":"present"}','returncode':0}
    class Process:
        def __init__(self,command,**kwargs):
            self.args=command
            self.returncode=response['returncode']
            captured.update(command=command,**kwargs)
        def __enter__(self):
            return self
        def __exit__(self,*_):
            pass
        def communicate(self,value=None,timeout=None):
            captured.update(input=value,timeout=timeout)
            return response['stdout'],None
    monkeypatch.setattr(sp.subprocess,'Popen',Process)
    result=sp.collect_in_child(post('drleewarren'),'caption',timeout=123)
    assert result=={'status':'present'}
    assert captured['command'][-2:]==['--collect','caption']
    assert json.loads(captured['input'])['post']['account_handle']=='drleewarren'
    assert captured['stderr']==sp.subprocess.DEVNULL and captured['timeout']==123
    assert captured['stdin']==captured['stdout']==sp.subprocess.PIPE
    assert captured['start_new_session'] is True
    response.update(stdout=b'{"error":{}}',returncode=1)
    with pytest.raises(sp.CollectorFailedError):
        sp.collect_in_child(post('drleewarren'),'caption')


def test_new_discovery_has_priority_over_historical_and_existing(tmp_path,enqueued,monkeypatch):
    db=DB([post('drleewarren','12345')])
    def enqueue(_,post_id,priority):
        priority_calls.append((post_id,priority))
    priority_calls=[]
    monkeypatch.setattr(queue,'enqueue_post',enqueue)
    seed=seed_file(tmp_path,{'drleewarren':[{'video_id':'12346'}]})
    def fetch(handle):
        return [{'id':video,'url':sp._canonical(handle,video)} for video in ('12345','12346','12347')],True
    result=sp.reconcile_inventory(db,accounts=('drleewarren',),seed_path=seed,fetcher=fetch)
    assert result['drleewarren']['status']=='ok'
    assert len(priority_calls)==1 and priority_calls[0][1]==100
    new=next(row for row in db.rows['content_posts'] if row['platform_post_id']=='12347')
    assert priority_calls[0][0]==new['id']


@pytest.mark.parametrize('captured',['invalid','2026-11-30T00:00:00',None,42])
def test_invalid_snapshot_time_becomes_refresh_candidate(captured):
    row=post('drleewarren')
    db=DB([row],[{**row,'source':'yt_dlp','captured_at':captured}])
    def fetch(handle,video):
        return {'id':video,'webpage_url':sp._canonical(handle,video),'view_count':1}
    result=sp.refresh_catalogue_metrics(db,fetcher=fetch)
    assert result['attempted']==result['saved']==1


def test_seed_ownership_conflict_does_not_stop_later_accounts(tmp_path,enqueued):
    original=post('robotic.endosurgeon','12345')
    db=DB([original])
    seed=seed_file(tmp_path,{'endobowelsurgeon':[{'video_id':'12345'}],
                            'drleewarren':[{'video_id':'12346'}]})
    result=sp.reconcile_inventory(db,seed_path=seed,fetcher=lambda _: ([],False))
    assert result['endobowelsurgeon']=={'status':'failed','error_type':'ValueError'}
    assert result['drleewarren']['known']==1
    assert result['robotic.endosurgeon']['known']==1
    assert db.rows['content_posts'][0]==original


def test_failed_metric_attempt_cooldown_allows_other_old_ids():
    db=DB([post('drleewarren','12345'),post('drleewarren','12346')])
    db.rows['data_ingestion_runs'].append({'job_name':'surgeon_inventory_metrics',
        'finished_at':datetime.now(timezone.utc).isoformat(),
        'metadata':{'attempted_ids':['drleewarren:12345']}})
    requested=[]
    def fetch(handle,video):
        requested.append(video)
        return {'id':video,'webpage_url':sp._canonical(handle,video),'view_count':1}
    result=sp.refresh_catalogue_metrics(db,max_posts=1,fetcher=fetch)
    assert requested==['12346'] and result['saved']==1
    assert db.rows['data_ingestion_runs'][-1]['metadata']['attempted_ids']==['drleewarren:12346']


def test_metric_attempt_cooldown_expires_after_four_hours():
    db=DB([post('drleewarren')])
    db.rows['data_ingestion_runs'].append({'job_name':'surgeon_inventory_metrics',
        'finished_at':(datetime.now(timezone.utc)-timedelta(hours=5)).isoformat(),
        'metadata':{'attempted_ids':['drleewarren:12345']}})
    result=sp.refresh_catalogue_metrics(db,fetcher=lambda handle,video:{
        'id':video,'webpage_url':sp._canonical(handle,video),'view_count':1})
    assert result['saved']==1


def test_parent_removes_collector_temp_files_after_timeout(monkeypatch):
    from pathlib import Path
    paths=[]
    events=[]
    class Process:
        pid=43210
        returncode=-9
        def __init__(self,command,**kwargs):
            self.args=command
            assert kwargs['start_new_session'] is True
            directory=Path(kwargs['env']['TMPDIR'])
            assert directory.is_dir()
            (directory/'media.mp4').write_bytes(b'fixture')
            paths.append(directory)
        def __enter__(self):
            return self
        def __exit__(self,*_):
            pass
        def communicate(self,value=None,timeout=None):
            if timeout is not None:
                events.append(('wait',timeout))
                raise sp.subprocess.TimeoutExpired(self.args,timeout)
            events.append(('reaped',))
            return b'',None
    monkeypatch.setattr(sp.subprocess,'Popen',Process)
    monkeypatch.setattr(sp.os,'killpg',lambda pid,sig:events.append(('killpg',pid,sig)))
    with pytest.raises(sp.subprocess.TimeoutExpired):
        sp.collect_in_child(post('drleewarren'),'transcript',timeout=1)
    assert events==[('wait',1),('killpg',43210,sp.signal.SIGKILL),('reaped',)]
    assert len(paths)==1 and not paths[0].exists()


def test_health_keeps_backfill_age_separate_from_new_video_deadline():
    from datetime import timedelta
    import enrichment_queue
    db=DB()
    old=(datetime.now(timezone.utc)-timedelta(hours=25)).isoformat()
    db.rows[enrichment_queue.TABLE]=[
        {'id':'a','account_handle':'drleewarren','owner_scope':'peer:drleewarren',
         'status':'pending','priority':50,'created_at':old,'last_error_type':None}]
    result=sp.queue_health(db)
    assert result['status']=='ok'
    assert result['accounts']['drleewarren']['oldest_pending_seconds']>=25*3600
    db.rows[enrichment_queue.TABLE][0]['priority']=100
    result=sp.queue_health(db)
    assert result['status']=='failed'
    assert result['accounts']['drleewarren']['oldest_new_pending_seconds']>=25*3600
    assert db.rows['data_ingestion_runs'][-1]['status']=='failed'


def test_health_reports_exhausted_jobs_per_account():
    import enrichment_queue
    db=DB()
    db.rows[enrichment_queue.TABLE]=[
        {'id':'a','account_handle':'endobowelsurgeon','owner_scope':'peer:endobowelsurgeon',
         'status':'failed','priority':50,'created_at':datetime.now(timezone.utc).isoformat(),
         'last_error_type':'provider_timeout'}]
    result=sp.queue_health(db)
    assert result['status']=='failed'
    assert result['accounts']['endobowelsurgeon']['failed_jobs']==1
    assert result['accounts']['drleewarren']['failed_jobs']==0
