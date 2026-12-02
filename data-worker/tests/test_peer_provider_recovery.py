"""Verified public source statuses and bounded full-resolution media recovery."""
import json
from pathlib import Path
from datetime import datetime, timezone

import pytest

import peer_enrichment_collect as c

HANDLE='drleewarren'
VIDEO='7676885893369777439'
URL=f'https://www.tiktok.com/@{HANDLE}/video/{VIDEO}'


def item(**changes):
    return {'id':VIDEO,'author':{'uniqueId':HANDLE},'desc':'An explanation',
            'video':{'duration':561},**changes}


def html(detail):
    return ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">'+json.dumps(
        {'__DEFAULT_SCOPE__':{'webapp.video-detail':detail}})+'</script>').encode()


def fail_provider(*_,**__):
    raise c.EnrichmentError('provider_command_failed')


@pytest.mark.parametrize('message,reason',[('status_deleted','source_reported_deleted'),
                                          ('status_self_see','source_reported_restricted')])
def test_only_explicit_public_source_can_verify_unavailability(monkeypatch,message,reason):
    monkeypatch.setattr(c,'_run',fail_provider)
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:html({'statusCode':10204,'statusMsg':message}))
    with pytest.raises(c.SourceUnavailable) as failure:
        c._metadata(HANDLE,VIDEO,URL)
    assert failure.value.proof['reason']==reason
    assert failure.value.proof['source_status_code']==10204
    assert failure.value.proof['source_url']==URL
    assert failure.value.proof['source']=='tiktok_public_page'
    assert datetime.fromisoformat(failure.value.proof['captured_at']).tzinfo is not None


@pytest.mark.parametrize('detail',[{'statusCode':10204,'statusMsg':'unknown'},
    {'statusCode':403,'statusMsg':'status_deleted'},
    {'statusCode':0,'itemInfo':{'itemStruct':item(id='99999')}},
    {'statusCode':0,'itemInfo':{'itemStruct':item(author={'uniqueId':'other'})}}])
def test_generic_failure_or_wrong_identity_never_becomes_unavailable(monkeypatch,detail):
    monkeypatch.setattr(c,'_run',fail_provider)
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:html(detail))
    with pytest.raises(c.EnrichmentError) as error:
        c._metadata(HANDLE,VIDEO,URL)
    assert not isinstance(error.value,c.SourceUnavailable)


def test_source_zero_metadata_fallback_preserves_caption_and_identity(monkeypatch):
    monkeypatch.setattr(c,'_run',fail_provider)
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:html({'statusCode':0,'itemInfo':{'itemStruct':item()}}))
    payload=c._metadata(HANDLE,VIDEO,URL)
    assert payload['id']==VIDEO and payload['uploader_id']==HANDLE
    assert payload['description']=='An explanation' and payload['webpage_url']==URL
    assert payload['_public_item']['id']==VIDEO


def test_healthy_provider_does_not_depend_on_public_html(monkeypatch):
    payload={'id':VIDEO,'webpage_url':URL,'uploader_id':HANDLE,'description':'Speech',
             'confirmed_audio_absent':True,'_public_photo':True,'_verified_no_audio':True}
    monkeypatch.setattr(c,'_run',lambda *_,**__:json.dumps(payload).encode())
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:pytest.fail('healthy provider must not need HTML'))
    result=c._metadata(HANDLE,VIDEO,URL)
    assert 'confirmed_audio_absent' not in result and '_public_photo' not in result
    assert '_verified_no_audio' not in result


def proof():
    return {'source':'tiktok_public_page','reason':'source_reported_deleted','source_status_code':10204,
            'source_status_message':'status_deleted','source_url':URL,
            'captured_at':'2026-12-02T07:00:00+00:00'}


def post():
    return {'platform':'tiktok','account_handle':HANDLE,'owner_scope':f'peer:{HANDLE}',
            'platform_post_id':VIDEO,'post_url':URL,'metadata':{}}


def test_verified_unavailability_returns_typed_packet_without_content(monkeypatch):
    def metadata(*_):
        raise c.SourceUnavailable(proof())
    monkeypatch.setattr(c,'_metadata',metadata)
    result=c.collect_layer(post(),'caption')
    assert result['status']=='unavailable' and result['fields']==result['metadata']=={}
    assert result['provenance']['captured_at']==proof()['captured_at']
    assert result['provenance']['reason']=='source_reported_deleted'


def test_component_propagation_preserves_original_source_check_timestamp(monkeypatch):
    value=post()
    value['metadata']={'enrichment':{'layers':{'caption':{'status':'unavailable',**proof()}}}}
    monkeypatch.setattr(c,'_component_completion',lambda *_:pytest.fail('unavailable source must not call LLM'))
    result=c.collect_layer(value,'components')
    assert result['status']=='unavailable' and result['fields']==result['metadata']=={}
    assert result['provenance']['captured_at']==proof()['captured_at']


def test_unverified_stored_absence_cannot_propagate_unavailable():
    value=post();value['metadata']={'enrichment':{'layers':{'caption':{
        'status':'unavailable','source':'yt_dlp','reason':'provider_command_failed'}}}}
    with pytest.raises(c.EnrichmentError,match='invalid_stored_unavailability_proof'):
        c._components(value,VIDEO)


def source_audio_item():
    return item(video={'duration':561,'bitrateAudioInfo':[{'AudioDataSize':'3478266','Bitrate':49681,
        'UrlList':{'MainUrl':'https://v16-webapp-prime.us.tiktok.com/main-audio',
                   'FallbackUrl':f'https://www.tiktok.com/aweme/v1/play/?item_id={VIDEO}'}}]})


def formats():
    return [{'format_id':'large','url':'https://v16-webapp-prime.us.tiktok.com/large',
             'vcodec':'h264','acodec':'aac','width':720,'height':1440,'filesize':91260856,'ext':'mp4'},
            {'format_id':'same-resolution','url':'https://v16-webapp-prime.us.tiktok.com/small',
             'vcodec':'hevc','acodec':'none','width':720,'height':1440,'filesize':40057598,'ext':'mp4'},
            {'format_id':'music','url':'https://v16m.tiktokcdn-us.com/unrelated-music','vcodec':'none',
             'acodec':'mp3','ext':'mp3'}]


def media_run(tmp_path,*,audio,video,duration='561.68',captured=None):
    def run(command,**_):
        if command[0]=='ffprobe':
            return json.dumps({'streams':([{'codec_type':'video'}] if video else [])+
                              ([{'codec_type':'audio'}] if audio else []),
                               'format':{'duration':duration}}).encode()
        if captured is not None:captured.append(command)
        (tmp_path/'media.mp4').write_bytes(b'full-rendition')
        return b''
    return run


def test_oversize_ocr_uses_same_resolution_native_video_under_byte_cap(monkeypatch,tmp_path):
    calls=[]
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=False,video=True,captured=calls))
    payload={'formats':formats(),'duration':561}
    path,details=c._media(tmp_path,payload,URL,require_video=True,allow_video_without_audio=True)
    command=calls[0]
    assert command[command.index('-f')+1]=='same-resolution'
    assert command[command.index('--max-filesize')+1]=='80M'
    assert details['duration_sec']==561.68 and details['audio_present'] is False
    assert '_source_audio_verified' not in details


def test_oversize_transcript_uses_exact_video_audio_info_not_generic_music(monkeypatch,tmp_path):
    monkeypatch.setattr(c,'_public_source',lambda *_:source_audio_item())
    requests=[]
    def public_bytes(url,**kwargs):
        requests.append(url)
        assert kwargs['max_bytes']==c.MAX_MEDIA_BYTES
        return b'verified-full-post-audio'
    monkeypatch.setattr(c,'_public_bytes',public_bytes)
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=False))
    _,details=c._media(tmp_path,{'formats':formats(),'duration':561},URL,require_video=False)
    assert requests==[f'https://www.tiktok.com/aweme/v1/play/?item_id={VIDEO}']
    assert details['_source_audio_verified'] is True
    assert details['_source_audio_basis']=='verified_original_audio'


def test_full_muxed_video_remains_default_when_within_bound(monkeypatch,tmp_path):
    calls=[]
    monkeypatch.setattr(c,'_public_source',lambda *_:source_audio_item())
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:pytest.fail('prefer complete muxed post audio'))
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=True,captured=calls))
    rows=formats();rows[0]['filesize']=1234
    _,details=c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=False)
    assert calls[0][calls[0].index('-f')+1]=='large'
    assert details['_source_audio_basis']=='muxed_post_video'
    assert details['_source_audio_verified'] is True


def test_audio_duration_mismatch_is_failure_not_silence(monkeypatch,tmp_path):
    monkeypatch.setattr(c,'_public_source',lambda *_:source_audio_item())
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:b'audio')
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=False,duration='20'))
    with pytest.raises(c.EnrichmentError,match='source_media_duration_mismatch'):
        c._media(tmp_path,{'formats':formats(),'duration':561},URL,require_video=False)


def silent_photo():
    return item(video={'duration':0,'playAddr':'','downloadAddr':''},
                imagePost={'images':[{}]*7},music={'id':'0','playUrl':''})


def test_photo_absence_requires_explicit_verified_source_declarations():
    payload=c._public_metadata(silent_photo(),HANDLE,VIDEO,URL)
    assert payload['confirmed_audio_absent'] is True and payload['_public_photo'] is True
    del payload['_public_item']['music']['id']
    uncertain=c._public_metadata(payload['_public_item'],HANDLE,VIDEO,URL)
    assert uncertain['confirmed_audio_absent'] is False


def test_verified_silent_photo_does_not_invoke_media_decoder(monkeypatch):
    payload=c._public_metadata(silent_photo(),HANDLE,VIDEO,URL)
    monkeypatch.setattr(c,'_metadata',lambda *_:payload)
    monkeypatch.setattr(c,'_media',lambda *_,**__:pytest.fail('no advertised audio media'))
    result=c.collect_layer(post(),'transcript')
    assert result['status']=='not_present' and result['fields']['transcript']==''
    assert result['metadata']['transcript_segments']==[]
    assert result['provenance']['source']=='tiktok_public_page'
    assert result['provenance']['reason']=='verified_no_audio_source'
    assert result['provenance']['duration_sec'] is None


def test_photo_zero_formats_routes_to_all_slide_ocr(monkeypatch):
    payload=c._public_metadata(silent_photo(),HANDLE,VIDEO,URL)
    monkeypatch.setattr(c,'_metadata',lambda *_:payload)
    monkeypatch.setattr(c,'_photo_ocr',lambda *args:{'status':'present','fields':{},
        'metadata':{'ocr_evidence':{'slide_count':7}},'provenance':{'source':'public_tiktok_photo'}})
    monkeypatch.setattr(c,'_media',lambda *_,**__:pytest.fail('photo is not a missing video'))
    result=c.collect_layer(post(),'ocr')
    assert result['metadata']['ocr_evidence']['slide_count']==7


def test_ocr_does_not_reduce_spatial_resolution_to_fit_byte_cap(monkeypatch,tmp_path):
    rows=formats();rows[0].update(width=1080,height=1920)
    monkeypatch.setattr(c,'_run',lambda *_,**__:pytest.fail('do not silently choose lower resolution'))
    with pytest.raises(c.EnrichmentError,match='visual_quality_bound_exceeded'):
        c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=True,
                 allow_video_without_audio=True)


def test_audio_fallback_link_must_match_verified_video_identity():
    value=source_audio_item()
    value['video']['bitrateAudioInfo'][0]['UrlList']['FallbackUrl']='https://www.tiktok.com/aweme/v1/play/?item_id=99999'
    rows=c._source_formats(value)
    assert len(rows)==1 and rows[0]['url'].endswith('/main-audio')


@pytest.mark.parametrize('layer',['caption','transcript','ocr','components'])
def test_verified_source_unavailable_packet_passes_queue_contract(monkeypatch,layer):
    from enrichment_queue import validate_result
    value=post()
    if layer=='components':
        value['metadata']={'enrichment':{'layers':{'caption':{'status':'unavailable',**proof()}}}}
    else:
        def metadata(*_):raise c.SourceUnavailable(proof())
        monkeypatch.setattr(c,'_metadata',metadata)
    packet=c.collect_layer(value,layer)
    assert validate_result(layer,packet)==packet


def test_successful_audio_only_extractor_is_verified_against_same_photo_soundtrack(monkeypatch):
    native={'format_id':'audio','url':'https://v16m.tiktokcdn-us.com/opaque-audio-content-123456789abc','vcodec':'none','acodec':'aac','ext':'m4a'}
    native_payload={'id':VIDEO,'webpage_url':URL,'uploader_id':HANDLE,'description':'caption',
                    'formats':[native]}
    photo=item(video={'duration':0,'playAddr':'','downloadAddr':''},imagePost={'images':[{}]*2},
               music={'id':'12345','original':False,'playUrl':native['url'],'duration':60})
    monkeypatch.setattr(c,'_run',lambda *_,**__:json.dumps(native_payload).encode())
    monkeypatch.setattr(c,'_public_source',lambda *_:photo)
    result=c._metadata(HANDLE,VIDEO,URL)
    assert result['_public_photo'] is True and result['_public_photo_audio_verified'] is True
    assert result['formats']==[native]
    assert result['confirmed_audio_absent'] is False


def test_audio_only_provider_without_verified_photo_is_not_trusted_music(monkeypatch):
    native_payload={'id':VIDEO,'webpage_url':URL,'uploader_id':HANDLE,'formats':[
        {'format_id':'audio','url':'https://v16m.tiktokcdn-us.com/music','vcodec':'none','acodec':'aac'}]}
    monkeypatch.setattr(c,'_run',lambda *_,**__:json.dumps(native_payload).encode())
    monkeypatch.setattr(c,'_public_source',lambda *_:item())
    result=c._metadata(HANDLE,VIDEO,URL)
    assert '_public_photo' not in result and '_public_photo_audio_verified' not in result


def test_photo_audio_uses_verified_native_track_with_safe_provenance(monkeypatch,tmp_path):
    native={'format_id':'audio','url':'https://v16m.tiktokcdn-us.com/opaque-audio-content-123456789abc','vcodec':'none','acodec':'aac','ext':'m4a'}
    photo=item(video={'duration':0},imagePost={'images':[{}]},music={
        'id':'12345','playUrl':native['url'],'duration':60})
    payload=c._public_metadata(photo,HANDLE,VIDEO,URL)
    payload['formats']=[native]
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=False,duration='60'))
    _,details=c._media(tmp_path,payload,URL,require_video=False)
    assert details['_source_audio_verified'] is True
    assert details['_source_audio_basis']=='photo_source_audio'


def test_generic_media_endpoint_requires_matching_content_identifiers():
    base='https://www.tiktok.com/aweme/v1/play/'
    assert not c._same_media_identity(base+'?video_id=first',base+'?video_id=second')
    assert not c._same_media_identity(base,base)
    assert c._same_media_identity(base+'?video_id=same&signature=a',base+'?video_id=same&signature=b')
    assert not c._same_media_identity(base+'?video_id=same&file_id=first',base+'?video_id=same&file_id=second')


def test_same_generic_path_different_video_cannot_verify_photo_audio(monkeypatch):
    native={'format_id':'audio','url':'https://www.tiktok.com/aweme/v1/play/?video_id=wrong',
            'vcodec':'none','acodec':'aac','ext':'m4a'}
    native_payload={'id':VIDEO,'webpage_url':URL,'uploader_id':HANDLE,'formats':[native]}
    photo=item(video={'duration':0},imagePost={'images':[{}]},music={
        'id':'12345','playUrl':'https://www.tiktok.com/aweme/v1/play/?video_id=right','duration':60})
    monkeypatch.setattr(c,'_run',lambda *_,**__:json.dumps(native_payload).encode())
    monkeypatch.setattr(c,'_public_source',lambda *_:photo)
    result=c._metadata(HANDLE,VIDEO,URL)
    assert result['formats']!=[native]
    assert result['formats'][0]['url'].endswith('video_id=right')


@pytest.mark.parametrize('detail,reason',[
    ({'statusCode':10204,'statusMsg':'UNKNOWN PRIVATE TEXT'},'public_source_status_10204'),
    ({'statusCode':'10204','statusMsg':'status_deleted'},'public_source_status_unverified'),
    ({'statusCode':0},'public_source_missing_item'),
    ({'statusCode':0,'itemInfo':{'itemStruct':item(id='99999')}},'public_source_video_mismatch'),
    ({'statusCode':0,'itemInfo':{'itemStruct':item(author={'uniqueId':'wrong'})}},'public_source_owner_mismatch'),
    ({'statusCode':0,'itemInfo':{'itemStruct':item(privateItem=True)}},'public_source_access_flags'),
])
def test_safe_source_diagnostics_distinguish_unverified_responses(monkeypatch,detail,reason):
    monkeypatch.setattr(c,'_public_bytes',lambda *_,**__:html(detail))
    with pytest.raises(c.EnrichmentError) as failure:c._public_source(HANDLE,VIDEO,URL)
    assert failure.value.reason==reason and not isinstance(failure.value,c.SourceUnavailable)
    assert 'PRIVATE TEXT' not in json.dumps(failure.value.diagnostics)


def test_fitting_muxed_video_does_not_trigger_extra_public_source_request(monkeypatch,tmp_path):
    rows=formats();rows[0]['filesize']=100
    monkeypatch.setattr(c,'_public_source',lambda *_:pytest.fail('already verified full muxed rendition'))
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=True))
    _,details=c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=False)
    assert details['_source_audio_verified'] is True and details['_source_audio_basis']=='muxed_post_video'


def test_ambiguous_canonical_page_gets_one_strict_locale_retry(monkeypatch):
    calls=[]
    def fetch(url,**kwargs):
        calls.append(url)
        assert kwargs['allowed'](url)
        assert not kwargs['allowed'](URL+'?lang=fr')
        return html({'statusCode':0,'itemInfo':{'itemStruct':item()}}) if url.endswith('?lang=en') else html({'statusCode':0})
    monkeypatch.setattr(c,'_public_bytes',fetch)
    assert c._public_source(HANDLE,VIDEO,URL)['id']==VIDEO
    assert calls==[URL,URL+'?lang=en']


def test_locale_retry_never_accepts_wrong_video_or_owner(monkeypatch):
    calls=[]
    def fetch(url,**kwargs):
        calls.append(url)
        return html({'statusCode':0,'itemInfo':{'itemStruct':item(author={'uniqueId':'other'})}})
    monkeypatch.setattr(c,'_public_bytes',fetch)
    with pytest.raises(c.EnrichmentError,match='public_source_owner_mismatch'):
        c._public_source(HANDLE,VIDEO,URL)
    assert len(calls)==2


def test_verified_unavailability_does_not_probe_locale_again(monkeypatch):
    calls=[]
    def fetch(url,**kwargs):
        calls.append(url)
        return html({'statusCode':10204,'statusMsg':'status_deleted'})
    monkeypatch.setattr(c,'_public_bytes',fetch)
    with pytest.raises(c.SourceUnavailable):c._public_source(HANDLE,VIDEO,URL)
    assert calls==[URL]


@pytest.mark.parametrize('flag',['privateItem','secret','forFriend','isProhibited','takeDown'])
def test_explicit_access_flags_do_not_probe_locale_again(monkeypatch,flag):
    calls=[]
    def fetch(url,**kwargs):
        calls.append(url)
        return html({'statusCode':0,'itemInfo':{'itemStruct':item(**{flag:True})}})
    monkeypatch.setattr(c,'_public_bytes',fetch)
    with pytest.raises(c.EnrichmentError,match='public_source_access_flags'):
        c._public_source(HANDLE,VIDEO,URL)
    assert calls==[URL]


def test_native_transcript_download_failure_uses_verified_original_audio(monkeypatch,tmp_path):
    requests=[]
    rows=formats();rows[0]['filesize']=1234
    def run(command,**kwargs):
        if command[0]=='ffprobe':
            return json.dumps({'streams':[{'codec_type':'audio'}],
                               'format':{'duration':'561.699524'}}).encode()
        (tmp_path/'media.mp4').write_bytes(b'failed-partial-download')
        raise c.EnrichmentError('provider_command_failed')
    def public_bytes(url,**kwargs):
        requests.append(url)
        assert kwargs['max_bytes']==c.MAX_MEDIA_BYTES
        return b'verified-original-audio'
    monkeypatch.setattr(c,'_run',run)
    monkeypatch.setattr(c,'_public_source',lambda *_:source_audio_item())
    monkeypatch.setattr(c,'_public_bytes',public_bytes)
    media,details=c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=False)
    assert media.name=='media.m4a' and not (tmp_path/'media.mp4').exists()
    assert requests==[f'https://www.tiktok.com/aweme/v1/play/?item_id={VIDEO}']
    assert details['_source_audio_verified'] is True
    assert details['_source_audio_basis']=='verified_original_audio'
    assert details['duration_sec']==561.699524


def test_native_download_failure_does_not_substitute_generic_music(monkeypatch,tmp_path):
    rows=formats();rows[0]['filesize']=1234
    monkeypatch.setattr(c,'_run',fail_provider)
    monkeypatch.setattr(c,'_public_source',lambda *_:item())
    monkeypatch.setattr(c,'_public_bytes',lambda *_a,**_k:pytest.fail('no original AudioInfo'))
    with pytest.raises(c.EnrichmentError,match='provider_command_failed'):
        c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=False)


def test_native_visual_failure_never_uses_an_audio_rendition(monkeypatch,tmp_path):
    monkeypatch.setattr(c,'_run',fail_provider)
    monkeypatch.setattr(c,'_public_source',lambda *_:pytest.fail('OCR cannot use audio fallback'))
    with pytest.raises(c.EnrichmentError,match='provider_command_failed'):
        c._media(tmp_path,{'formats':formats(),'duration':561},URL,require_video=True,
                 allow_video_without_audio=True)


@pytest.mark.parametrize('extra,query',[
    ({},''),({'FileId':'original-file'},'&file_id=original-file'),
    ({'Uri':'original-uri'},'&video_id=original-uri')])
def test_verified_video_fallback_is_preferred_to_unavailable_cdn(extra,query):
    fallback=f'https://www.tiktok.com/aweme/v1/play/?item_id={VIDEO}'+query
    value=item(video={'bitrateInfo':[{'PlayAddr':{'UrlList':[
        'https://v16-webapp-prime.us.tiktok.com/expired-cdn',fallback],**extra}}]})
    assert c._source_formats(value)[0]['url']==fallback


@pytest.mark.parametrize('extra,query',[
    ({},'item_id=99999'),({'FileId':'original-file'},f'item_id={VIDEO}&file_id=other'),
    ({'Uri':'original-uri'},f'item_id={VIDEO}&video_id=other')])
def test_video_fallback_identity_mismatch_is_never_used(extra,query):
    direct='https://v16-webapp-prime.us.tiktok.com/correct-source-object'
    value=item(video={'bitrateInfo':[{'PlayAddr':{'UrlList':[direct,
        'https://www.tiktok.com/aweme/v1/play/?'+query],**extra}}]})
    assert c._source_formats(value)[0]['url']==direct


def test_missing_native_audio_is_recovered_with_verified_original_audio(monkeypatch,tmp_path):
    rows=formats();rows[0]['filesize']=1234
    def run(command,**kwargs):
        if command[0]=='ffprobe':
            audio=command[-1].endswith('.m4a')
            return json.dumps({'streams':[{'codec_type':'audio' if audio else 'video'}],
                               'format':{'duration':'561.68'}}).encode()
        (tmp_path/'media.mp4').write_bytes(b'video-only-rendition')
        return b''
    monkeypatch.setattr(c,'_run',run)
    monkeypatch.setattr(c,'_public_source',lambda *_:source_audio_item())
    monkeypatch.setattr(c,'_public_bytes',lambda *_a,**_kw:b'original-source-audio')
    media,details=c._media(tmp_path,{'formats':rows,'duration':561},URL,require_video=False)
    assert media.name=='media.m4a' and details['audio_present'] is True
    assert details['_source_audio_basis']=='verified_original_audio'


def test_unknown_public_video_audio_does_not_override_source_audio_info(monkeypatch,tmp_path):
    value=source_audio_item()
    value['video']['bitrateInfo']=[{'PlayAddr':{'UrlList':[
        'https://v16-webapp-prime.us.tiktok.com/video-only'],'Width':720,'Height':1440,'DataSize':40057598}}]
    payload=c._public_metadata(value,HANDLE,VIDEO,URL)
    requests=[]
    monkeypatch.setattr(c,'_run',media_run(tmp_path,audio=True,video=False))
    def download(url,**kwargs):requests.append(url);return b'original-source-audio'
    monkeypatch.setattr(c,'_public_bytes',download)
    _,details=c._media(tmp_path,payload,URL,require_video=False)
    assert requests==[f'https://www.tiktok.com/aweme/v1/play/?item_id={VIDEO}']
    assert details['_source_audio_basis']=='verified_original_audio'
