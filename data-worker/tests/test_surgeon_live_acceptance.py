"""Live MCP acceptance verifier exercised through a protocol-shaped fake HTTP peer."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import surgeon_live_acceptance as live
from test_surgeon_pipeline import DB, post


def candidates():
    rows=[]
    for i,account in enumerate(live.ACCOUNTS):
        row=post(account,str(12345+i))
        row['metadata']={
            'enrichment':{'layers':{layer:{'status':'present','evidence_version':1}
                for layer in ('caption','transcript','ocr','components')}},
            'transcript_segments':[{'start':0,'end':1,'text':row['transcript']}],
            'ocr_evidence':{'frames':[0,0.5,1,2],
                            'results':[{'second':second,'text':'General medical explanation'}
                                       for second in (0,0.5,1,2)]},
            'components':{'topic':'general medical education','extraction':{'model':'fixture'}}}
        rows.append(row)
    return rows


class Connection:
    def __init__(self,rows,*,http_status=200,alter=None):
        self.rows=rows
        self.http_status=http_status
        self.alter=alter or (lambda name,account,packet:packet)
        self.calls=[]
    def post(self,path,*,json):
        self.calls.append(deepcopy(json))
        assert path=='/mcp'
        method=json['method']
        if method=='initialize':
            result={'protocolVersion':'2025-03-26','capabilities':{}}
        elif method=='tools/list':
            result={'tools':[{'name':name} for name in ('get_peer_content_batch_tool','get_peer_top_comments_tool')]}
        else:
            name=json['params']['name']
            args=json['params']['arguments']
            account=args['account']
            row=next(r for r in self.rows if r['account_handle']==account)
            if name=='get_peer_content_batch_tool':
                assert args['video_ids']==[row['platform_post_id']]
                packet={'account':account,'posts':[{
                    'video_id':row['platform_post_id'],'post_url':row['post_url'],
                    'caption':row['caption'],'transcript':row['transcript'],
                    'transcript_segments':row['metadata']['transcript_segments'],
                    'ocr_scope':'opening_frames','ocr_frames':row['metadata']['ocr_evidence']['frames'],
                    'ocr_results':row['metadata']['ocr_evidence']['results'],
                    'derived_annotation':{'components':row['metadata']['components']},
                    'metrics':{'views':100,'likes':10,'comments':1},
                    'metrics_provenance':{'source':'yt_dlp','freshness':'fresh',
                                          'captured_at':datetime.now(timezone.utc).isoformat()}}]}
            else:
                assert args['video_id']==row['platform_post_id']
                packet={'status':'ok','account':account,'owner_scope':f'peer:{account}',
                    'video_id':row['platform_post_id'],
                    'source':'tiktok_public_comment_api','source_video_url':row['post_url'],
                    'observed_at':datetime.now(timezone.utc).isoformat(),
                    'fetched_count':1,'eligible_count':1,'returned_count':1,
                    'comments':[{'text':'Clear general explanation','likes':2,'created_at':None,
                                 'source_video_url':row['post_url'],'redacted':False}]}
            result={'structuredContent':self.alter(name,account,deepcopy(packet))}
        return httpx.Response(self.http_status,json={'jsonrpc':'2.0','id':json['id'],'result':result},
                              request=httpx.Request('POST','https://mcp.fixture/mcp'))


def test_all_three_accounts_pass_only_after_live_evidence_and_comments_readback():
    rows=candidates()
    db=DB(rows)
    connection=Connection(rows)
    result=live.verify_live_acceptance(db,connection=connection)
    assert result['status']=='passed'
    assert set(result['accounts'])==set(live.ACCOUNTS)
    assert all(r['status']=='passed' and r['comments_returned']==1 for r in result['accounts'].values())
    assert [c['method'] for c in connection.calls[:2]]==['initialize','tools/list']
    assert len(connection.calls)==8
    run=db.rows['data_ingestion_runs'][-1]
    assert run['job_name']=='surgeon_live_mcp_acceptance' and run['status']=='success'
    assert run['rows_updated']==3
    assert 'preserved transcript' not in str(run) and 'Clear general explanation' not in str(run)


def test_configured_acceptance_ids_are_read_back_without_substituting_another_clip(monkeypatch):
    rows=candidates()
    monkeypatch.setenv('SURGEON_ACCEPTANCE_VIDEO_IDS','12345,12346,99999')
    connection=Connection(rows)
    result=live.verify_live_acceptance(DB(rows),connection=connection)
    assert result['status']=='incomplete'
    assert result['accounts']['endobowelsurgeon']['status']=='passed'
    assert result['accounts']['drleewarren']['status']=='passed'
    assert result['accounts']['robotic.endosurgeon']=={
        'status':'pending','reason':'configured_evidence_clip_required'}
    assert all(call.get('params',{}).get('arguments',{}).get('account')!='robotic.endosurgeon'
               for call in connection.calls)


def test_comment_failure_audit_keeps_status_codes_without_private_content():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_top_comments_tool':
            packet.update(status='fetch_failed',failure_code='public_comment_fetch_failed',
                          failure_stage='fetch',failure_type='HTTPStatusError',failure_http_status=403,
                          provider_body='PRIVATE_PROVIDER_BODY',comments=[{'text':'PRIVATE_COMMENT'}])
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    for account in live.ACCOUNTS:
        failure=result['accounts'][account]
        assert failure['comment_status']=='fetch_failed'
        assert failure['comment_failure_http_status']==403
        assert failure['comment_failure_stage']=='fetch'
    assert 'PRIVATE_PROVIDER_BODY' not in str(result) and 'PRIVATE_COMMENT' not in str(result)


def test_review_validation_audit_retains_safe_reason_attempt_count_and_video_id():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_top_comments_tool':
            packet.update(status='processing_failed',failure_code='privacy_review_failed',
                          failure_stage='review',failure_type='ReviewValidationError',
                          failure_reason='review_redaction_offset_invalid',review_attempts=2,
                          comments=[],returned_count=0)
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    for index,account in enumerate(live.ACCOUNTS):
        failure=result['accounts'][account]
        assert failure['video_id']==str(12345+index)
        assert failure['comment_failure_reason']=='review_redaction_offset_invalid'
        assert failure['comment_review_attempts']==2
        assert failure['comment_status']=='processing_failed'


def test_live_401_is_incomplete_and_records_no_passed_account():
    db=DB(candidates())
    result=live.verify_live_acceptance(db,connection=Connection(candidates(),http_status=401))
    assert result['status']=='incomplete'
    assert db.rows['data_ingestion_runs'][-1]['status']=='failed'
    assert db.rows['data_ingestion_runs'][-1]['rows_updated']==0
    assert result['accounts']['error_type']=='HTTPStatusError'


def test_missing_live_credentials_is_blocked_without_request(monkeypatch):
    monkeypatch.delenv('MCP_AUTH_TOKEN',raising=False)
    monkeypatch.setattr(live.httpx,'Client',lambda **_:pytest.fail('no request without binding'))
    assert live.verify_live_acceptance(DB())=={'status':'blocked','reason':'authenticated_mcp_binding_required'}


@pytest.mark.parametrize('field,bad_value',[
    ('caption','wrong caption'),('transcript','wrong transcript'),
    ('transcript_segments',[]),('ocr_results',[]),('derived_annotation',None)])
def test_live_packet_must_match_persisted_evidence(field,bad_value):
    rows=candidates()
    def alter(name,account,packet):
        if account=='endobowelsurgeon' and name=='get_peer_content_batch_tool':
            packet['posts'][0][field]=bad_value
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='incomplete'
    assert result['accounts']['endobowelsurgeon']['status']=='failed'
    assert result['accounts']['endobowelsurgeon']['video_id']=='12345'
    assert all(result['accounts'][account]['status']=='passed' for account in live.ACCOUNTS[1:])


def test_live_metrics_require_fresh_timestamp():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_content_batch_tool':
            packet['posts'][0]['metrics_provenance']['captured_at']=(datetime.now(timezone.utc)-timedelta(days=3)).isoformat()
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='incomplete'
    assert all(r['status']=='failed' for r in result['accounts'].values())


def test_successful_zero_comments_is_valid_evidence():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_top_comments_tool':
            packet.update(fetched_count=0,eligible_count=0,returned_count=0,comments=[])
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='passed'
    assert all(r['comments_returned']==0 for r in result['accounts'].values())


def test_unavailable_comments_is_not_empty_success():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_top_comments_tool':
            packet.update(status='processing_failed',returned_count=0,comments=[])
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='incomplete'
    assert all(r['status']=='failed' for r in result['accounts'].values())


@pytest.mark.parametrize('change',[
    {'fetched_count':None},{'eligible_count':None},{'returned_count':-1},
    {'returned_count':16},{'returned_count':1,'comments':[]},
    {'fetched_count':0,'eligible_count':1}, {'owner_scope':'docmap'},
    {'source_video_url':'https://wrong.example'},{'source':None},{'observed_at':None},
    {'comments':[{'text':'','likes':2}]},
    {'comments':[{'text':'general comment','likes':-1}]},
])
def test_incomplete_or_wrong_scope_comments_cannot_pass_live_acceptance(change):
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_top_comments_tool':
            packet.update(change)
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='incomplete'
    assert all(r['status']=='failed' for r in result['accounts'].values())


def test_live_components_must_equal_stored_annotation():
    rows=candidates()
    def alter(name,account,packet):
        if name=='get_peer_content_batch_tool':
            packet['posts'][0]['derived_annotation']={'components':{'topic':'invented'}}
        return packet
    result=live.verify_live_acceptance(DB(rows),connection=Connection(rows,alter=alter))
    assert result['status']=='incomplete'
    assert all(r['status']=='failed' for r in result['accounts'].values())
