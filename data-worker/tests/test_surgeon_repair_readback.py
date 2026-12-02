"""Optional repair readback compares live evidence without logging content or credentials."""
from copy import deepcopy

import httpx
import pytest

import surgeon_live_acceptance as live
from test_surgeon_live_acceptance import Connection, candidates
from test_surgeon_pipeline import DB


def repair_rows():
    rows = candidates()
    for row in rows:
        row['metadata']['enrichment']['version'] = 1
        for layer in row['metadata']['enrichment']['layers'].values():
            layer.update(source='public_media', processed_at='2026-12-02T10:00:00Z')
        row['metadata']['enrichment']['layers']['transcript'].update(
            processor_version=2,
            vad_model='silero_vad_v6', vad_speech_seconds=4.0, source_duration_sec=10.0,
            asr_method='vad_word_timestamps_v1', audio_source_verified=True, audio_source_basis='muxed_post_video')
    held = rows[1]
    for layer in held['metadata']['enrichment']['layers'].values():
        previous = deepcopy(layer)
        layer.update(status='unavailable', previous_success=previous, source='tiktok_public_page',
                     source_status_code=10204, source_status_message='status_deleted',
                     reason='source_reported_deleted', captured_at='2026-12-02T11:00:00Z', source_url=held['post_url'])
    return rows


class RepairConnection:
    def __init__(self, rows, alter=None):
        self.rows, self.calls, self.alter = rows, [], alter or (lambda packet: packet)

    def post(self, path, *, json):
        self.calls.append(deepcopy(json))
        assert path == '/mcp' and json['params']['name'] == 'get_peer_content_batch_tool'
        args = json['params']['arguments']
        row = next(row for row in self.rows if row['account_handle'] == args['account']
                   and row['platform_post_id'] == args['video_ids'][0])
        meta = row['metadata']
        layers = deepcopy(meta['enrichment']['layers'])
        for layer in layers.values():
            if layer['status'] == 'unavailable':
                layer['evidence_current'] = False
                previous = layer.get('previous_success') or {}
                layer['previous_success'] = {key: previous[key] for key in (
                    'status', 'processed_at', 'source', 'model', 'captured_at', 'evidence_version', 'processor_version'
                ) if key in previous}
        packet = {'account': row['account_handle'], 'posts': [{
            'video_id': row['platform_post_id'], 'post_url': row['post_url'],
            'caption': row['caption'], 'transcript': row['transcript'],
            'transcript_segments': meta['transcript_segments'],
            'ocr_frames': meta['ocr_evidence']['frames'], 'ocr_results': meta['ocr_evidence']['results'],
            'derived_annotation': {'components': meta['components']}, 'enrichment': {'layers': layers},
        }]}
        result = {'structuredContent': self.alter(deepcopy(packet))}
        return httpx.Response(200, json={'jsonrpc': '2.0', 'result': result},
                              request=httpx.Request('POST', 'https://mcp.fixture/mcp'))


def test_exact_repair_and_unavailable_proof_readback_is_independent_and_audits_no_raw_text(monkeypatch):
    rows = repair_rows()
    monkeypatch.setenv('SURGEON_REPAIR_READBACK_IDS', ','.join(row['platform_post_id'] for row in rows))
    db = DB(rows)
    connection = RepairConnection(rows)
    result = live._verify_repair_readback(db, connection, {'get_peer_content_batch_tool'})
    assert result['status'] == 'passed' and len(connection.calls) == 3
    assert result['videos']['12346']['layers']['transcript'] == 'unavailable'
    run = db.rows['data_ingestion_runs'][-1]
    assert run['job_name'] == 'surgeon_repair_mcp_readback' and run['rows_updated'] == 3
    assert 'preserved transcript' not in str(run) and 'preserved caption' not in str(run)
    assert 'General medical explanation' not in str(run) and 'Bearer' not in str(run)
    assert 'source_status_message' not in str(run)


@pytest.mark.parametrize('corruption', ['caption', 'transcript', 'transcript_segments', 'ocr_results',
                                        'derived_annotation', 'status', 'audio_proof', 'processor_version', 'unavailable_current',
                                        'unavailable_proof', 'unavailable_previous'])
def test_repair_mismatched_raw_fields_and_layer_proof_cannot_pass(monkeypatch, corruption):
    rows = repair_rows()
    target = rows[1] if corruption.startswith('unavailable') else rows[0]
    monkeypatch.setenv('SURGEON_REPAIR_READBACK_IDS', target['platform_post_id'])
    def alter(packet):
        observed = packet['posts'][0]
        if corruption in {'caption', 'transcript'}:
            observed[corruption] = 'SECRET_MISMATCH'
        elif corruption in {'transcript_segments', 'ocr_results'}:
            observed[corruption] = []
        elif corruption == 'derived_annotation':
            observed[corruption] = None
        elif corruption == 'status':
            observed['enrichment']['layers']['transcript']['status'] = 'not_present'
        elif corruption == 'audio_proof':
            del observed['enrichment']['layers']['transcript']['audio_source_verified']
        elif corruption == 'processor_version':
            del observed['enrichment']['layers']['transcript']['processor_version']
        elif corruption == 'unavailable_current':
            observed['enrichment']['layers']['transcript']['evidence_current'] = True
        elif corruption == 'unavailable_previous':
            observed['enrichment']['layers']['transcript']['previous_success']['source'] = 'wrong_source'
        else:
            observed['enrichment']['layers']['transcript']['source_status_code'] = 500
        return packet
    db = DB(rows)
    result = live._verify_repair_readback(db, RepairConnection(rows, alter), {'get_peer_content_batch_tool'})
    assert result['status'] == 'incomplete' and result['videos'][target['platform_post_id']]['status'] == 'failed'
    expected_stage = ('unavailable_provenance' if corruption in {'unavailable_current', 'unavailable_previous'} else
                      'layer_proof' if corruption in {'status', 'audio_proof', 'processor_version', 'unavailable_proof'} else
                      'raw_evidence')
    assert result['videos'][target['platform_post_id']]['stage'] == expected_stage
    assert db.rows['data_ingestion_runs'][-1]['rows_updated'] == 0
    assert 'SECRET_MISMATCH' not in str(result)


def test_incomplete_backfill_is_pending_without_substituting_another_clip(monkeypatch):
    rows = repair_rows()
    rows[0]['metadata']['enrichment']['layers']['components']['status'] = 'processing_failed'
    monkeypatch.setenv('SURGEON_REPAIR_READBACK_IDS', '12345')
    connection = RepairConnection(rows)
    result = live._verify_repair_readback(DB(rows), connection, {'get_peer_content_batch_tool'})
    assert result['videos']['12345'] == {'status': 'pending', 'account': 'endobowelsurgeon', 'terminal_layers': 3}
    assert connection.calls == []


@pytest.mark.parametrize('configured', ['12345,12345', 'SECRET_TOKEN', ','.join(str(12345+i) for i in range(11))])
def test_invalid_or_unbounded_repair_request_never_calls_mcp_or_logs_input(monkeypatch, configured):
    monkeypatch.setenv('SURGEON_REPAIR_READBACK_IDS', configured)
    connection = RepairConnection([])
    result = live._verify_repair_readback(DB(), connection, {'get_peer_content_batch_tool'})
    assert result['status'] == 'incomplete' and connection.calls == []
    assert 'SECRET_TOKEN' not in str(result)


def test_repair_readback_rejects_docmap_or_unknown_ids(monkeypatch):
    monkeypatch.setenv('SURGEON_REPAIR_READBACK_IDS', '99999')
    connection = RepairConnection([])
    owned = {'platform': 'tiktok', 'account_handle': 'docmap', 'owner_scope': 'docmap',
             'platform_post_id': '99999', 'post_url': 'https://www.tiktok.com/@docmap/video/99999'}
    result = live._verify_repair_readback(DB([owned]), connection, {'get_peer_content_batch_tool'})
    assert result['status'] == 'incomplete' and connection.calls == []


def test_optional_repair_runs_after_positive_checks_without_affecting_their_gate(monkeypatch):
    calls = []
    def optional(client, connection, tools):
        assert len(connection.calls) == 8
        calls.append(tools)
        return {'status': 'incomplete'}
    monkeypatch.setattr(live, '_verify_repair_readback', optional)
    rows = candidates()
    result = live.verify_live_acceptance(DB(rows), connection=Connection(rows))
    assert result['status'] == 'passed' and len(calls) == 1


def test_unconfigured_readback_does_not_request_or_create_audit(monkeypatch):
    monkeypatch.delenv('SURGEON_REPAIR_READBACK_IDS', raising=False)
    db = DB()
    connection = RepairConnection([])
    assert live._verify_repair_readback(db, connection, set()) is None
    assert not connection.calls and not db.rows['data_ingestion_runs']
