"""Unavailable public sources remain distinct from retained evidence and processing failure."""
from copy import deepcopy

import pytest

import main
from tools import peer_comment_evidence as comments
from tools import peer_library as peers


ACCOUNT = 'drleewarren'
VIDEO = '7714027087039909142'
URL = f'https://www.tiktok.com/@{ACCOUNT}/video/{VIDEO}'


def post(video=VIDEO):
    row = {
        'platform': 'tiktok', 'account_handle': ACCOUNT, 'owner_scope': f'peer:{ACCOUNT}',
        'platform_post_id': video, 'post_url': f'https://www.tiktok.com/@{ACCOUNT}/video/{video}',
        'posted_at': '2026-11-01T12:00:00Z', 'caption': 'Original creator caption',
        'transcript': 'Original spoken words', 'metrics': {'views': 123, 'comments': 7},
        'metrics_provenance': {'source': 'yt_dlp', 'captured_at': '2026-11-01T12:00:00Z',
                               'freshness': 'stale'},
        'metadata': {
            'transcript_segments': [{'start': 0, 'end': 2, 'text': 'Original spoken words'}],
            'ocr_evidence': {'frames': [0], 'results': [{'second': 0, 'text': 'Original screen text'}]},
            'components': {'hook': 'Original annotation'},
            'enrichment': {'version': 1, 'layers': {}},
        },
    }
    row['metadata']['enrichment']['layers'] = {
        name: {'status': 'present', 'processed_at': '2026-11-01T12:00:00Z',
               'source': 'public_media', 'model': 'original-model', 'evidence_version': 1}
        for name in ('caption', 'transcript', 'ocr', 'components')
    }
    return row


def mark_unavailable(row, message='status_deleted'):
    for layer in row['metadata']['enrichment']['layers'].values():
        previous = deepcopy(layer)
        layer.update(status='unavailable', source='tiktok_public_page', source_status_code=10204,
                     source_status_message=message,
                     reason='source_reported_deleted' if message == 'status_deleted' else 'source_reported_restricted',
                     captured_at='2026-12-02T12:00:00Z', processed_at='2026-12-02T12:01:00Z',
                     source_url=row['post_url'], previous_success=previous)
    return row


def serve(monkeypatch, rows):
    monkeypatch.setattr(peers, '_all_rows', lambda account: [row for row in rows if row['account_handle'] == account])
    monkeypatch.setattr(peers, 'log_tool_call', lambda **_: None)


@pytest.mark.parametrize('message', ['status_deleted', 'status_self_see'])
def test_unavailable_packet_retains_original_content_and_separate_provenance(monkeypatch, message):
    row = mark_unavailable(post(), message)
    row['metadata']['enrichment']['layers']['transcript']['raw_error'] = 'PRIVATE_PROVIDER_PAYLOAD'
    row['metadata']['enrichment']['layers']['transcript']['previous_success']['raw_error'] = 'PRIVATE_PROVIDER_PAYLOAD'
    original = deepcopy(row)
    serve(monkeypatch, [row])
    packet = main.get_peer_content_batch_tool(ACCOUNT, [VIDEO])['posts'][0]
    assert packet['caption'] == row['caption']
    assert packet['transcript'] == row['transcript']
    assert packet['transcript_segments'] == row['metadata']['transcript_segments']
    assert packet['ocr_results'] == row['metadata']['ocr_evidence']['results']
    assert packet['metrics'] == {'views': 123, 'comments': 7}
    assert packet['metrics_provenance']['freshness'] == 'stale'
    layer = packet['enrichment']['layers']['transcript']
    assert layer['status'] == 'unavailable' and layer['source_status_code'] == 10204
    assert layer['source_status_message'] == message
    assert layer['source_url'] == URL and layer['captured_at'] == '2026-12-02T12:00:00Z'
    assert layer['retained_evidence_available'] is True and layer['evidence_current'] is False
    assert layer['previous_success']['source'] == 'public_media'
    assert layer['previous_success']['processed_at'] == '2026-11-01T12:00:00Z'
    assert 'not the retained content' in layer['retained_evidence_note']
    assert 'PRIVATE_PROVIDER_PAYLOAD' not in str(packet)
    assert row == original


def test_coverage_preserves_full_denominator_and_separates_unavailable_failed_pending(monkeypatch):
    complete = post()
    unavailable = mark_unavailable(post('7714027087039909143'))
    failed = post('7714027087039909144')
    failed['metadata']['enrichment']['layers']['components'].update(status='processing_failed', error_type='TimeoutError')
    pending = post('7714027087039909145')
    pending.update(caption=None, transcript=None, metrics={'likes': 2})
    pending['metadata'] = {}
    absence = post('7714027087039909146')
    absence.update(caption=None, transcript=None)
    for layer in absence['metadata']['enrichment']['layers'].values():
        layer['status'] = 'not_present'
    absence['metadata'].update(transcript_segments=[], ocr_evidence={}, components=None)
    serve(monkeypatch, [complete, unavailable, failed, pending, absence])
    manifest = main.get_peer_corpus_manifest_tool(ACCOUNT, limit=2)
    coverage = manifest['coverage']
    assert coverage['catalog_posts'] == 5
    assert coverage['fully_processed_posts'] == 2
    assert coverage['all_layers_terminal_posts'] == 3
    assert coverage['source_unavailable_posts'] == 1
    assert coverage['processing_failed_posts'] == coverage['pending_or_unknown_posts'] == 1
    assert coverage['retained_evidence_unavailable_posts'] == 1
    assert coverage['captions'] == coverage['timed_transcripts'] == 3
    assert coverage['enrichment_layers']['components'] == {
        'present': 1, 'not_present': 1, 'processing_failed': 1,
        'unavailable': 1, 'pending': 1, 'unknown': 0,
    }
    assert 'historical evidence retained' in coverage['stored_evidence_note']
    assert main.get_peer_library_brief_tool(ACCOUNT)['coverage']['source_unavailable_posts'] == 1
    all_posts = main.get_peer_corpus_manifest_tool(ACCOUNT)['posts']
    held = next(item for item in all_posts if item['video_id'] == unavailable['platform_post_id'])
    assert set(held['evidence_status'].values()) == {'unavailable'}
    missing = next(item for item in all_posts if item['video_id'] == pending['platform_post_id'])
    assert missing['views'] is None and missing['comments'] is None


@pytest.mark.parametrize('patch', [
    {'source_status_code': 500}, {'source_status_code': '10204'},
    {'source_status_message': 'network_timeout'}, {'source_status_message': ['status_deleted']},
    {'reason': 'generic_provider_failure'}, {'source': 'third_party_scraper'},
    {'source_url': 'https://example.invalid/video'}, {'captured_at': None},
    {'captured_at': '2026-12-02T12:00:00'},
])
def test_generic_or_unverified_failures_do_not_become_unavailable(monkeypatch, patch):
    row = mark_unavailable(post())
    row['metadata']['enrichment']['layers']['transcript'].update(patch)
    serve(monkeypatch, [row])
    layer = main.get_peer_content_batch_tool(ACCOUNT, [VIDEO])['posts'][0]['enrichment']['layers']['transcript']
    assert layer['status'] == 'processing_failed'
    assert layer['error_type'] == 'InvalidSourceUnavailableEvidence'
    assert 'source_status_message' not in layer


def test_unavailable_legacy_evidence_does_not_invent_original_capture_time(monkeypatch):
    row = mark_unavailable(post())
    for layer in row['metadata']['enrichment']['layers'].values():
        del layer['previous_success']
    serve(monkeypatch, [row])
    layer = main.get_peer_content_batch_tool(ACCOUNT, [VIDEO])['posts'][0]['enrichment']['layers']['caption']
    assert layer['status'] == 'unavailable' and layer['evidence_current'] is False
    assert 'previous_success' not in layer
    assert 'original capture time and source are unknown' in layer['retained_evidence_note']


def test_individual_comments_tool_still_reads_when_content_source_is_unavailable(monkeypatch):
    row = mark_unavailable(post())
    monkeypatch.setattr(comments, 'fetch_tiktok_post', lambda *_args, **_kwargs: row)
    monkeypatch.setattr(comments, '_collect', lambda *_: ([
        {'text': 'Useful general explanation!', 'likes': 4, 'created_at': None}
    ], {'pages_fetched': 1, 'partial': False, 'exhausted': True, 'sample_limit': 150}))
    monkeypatch.setattr(comments, '_judge', lambda *_: {
        'decisions': [{'id': 0, 'action': 'allow', 'spans': []}]
    })
    result = main.get_peer_top_comments_tool(ACCOUNT, VIDEO)
    assert result['status'] == 'ok' and result['returned_count'] == 1
    assert result['comments'][0]['text'] == 'Useful general explanation!'
    assert result['comments'][0]['source_video_url'] == URL


@pytest.mark.parametrize('status,vad_seconds', [('present', 3.5), ('not_present', 0.0)])
def test_normal_transcript_layers_expose_verified_audio_and_vad_decode_proof(monkeypatch, status, vad_seconds):
    row = post()
    proof = {'reason': 'no_detected_speech' if status == 'not_present' else 'transcribed',
             'processor_version': 2,
             'asr_method': 'vad_word_timestamps_v1', 'vad_model': 'silero_vad_v6',
             'vad_speech_seconds': vad_seconds, 'source_duration_sec': 9.5, 'duration_sec': 9.5,
             'audio_source_verified': True, 'audio_source_basis': 'muxed_post_video',
             'sample_scope': 'complete_source_audio', 'audio_status': 'muxed_post_video'}
    row['metadata']['enrichment']['layers']['transcript'].update(status=status, **proof)
    serve(monkeypatch, [row])
    layer = main.get_peer_content_batch_tool(ACCOUNT, [VIDEO])['posts'][0]['enrichment']['layers']['transcript']
    assert layer['status'] == status
    assert {key: layer[key] for key in proof} == proof


def test_non_scalar_or_invalid_numeric_audio_proof_is_not_released(monkeypatch):
    row = post()
    row['metadata']['enrichment']['layers']['transcript'].update(
        vad_speech_seconds=float('nan'), source_duration_sec=-1, audio_source_verified='yes',
        asr_method={'raw_provider_body': 'PRIVATE'}, vad_model=['PRIVATE'])
    serve(monkeypatch, [row])
    layer = main.get_peer_content_batch_tool(ACCOUNT, [VIDEO])['posts'][0]['enrichment']['layers']['transcript']
    assert not {'vad_speech_seconds', 'source_duration_sec', 'audio_source_verified', 'asr_method', 'vad_model'} & set(layer)
    assert 'PRIVATE' not in str(layer)
