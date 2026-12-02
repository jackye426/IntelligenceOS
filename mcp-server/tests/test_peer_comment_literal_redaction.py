"""Models quote identifiers; deterministic matching preserves every other character."""
from copy import deepcopy

import pytest

from tools import peer_comment_evidence as pc


def decision(spans):
    return {'decisions': [{'id': 0, 'action': 'redact', 'spans': spans}]}


@pytest.mark.parametrize('text,literal,expected', [
    ('🩺 Thanks @álïce — very useful! 👏', '@álïce', '🩺 Thanks [redacted] — very useful! 👏'),
    ('Thanks e\u0301lodie; very clear.', 'e\u0301lodie', 'Thanks [redacted]; very clear.'),
    ('@alice asked; thanks @alice!', '@alice', '[redacted] asked; thanks [redacted]!'),
    ('Useful. Contact a+b@example.com? Thanks!', 'a+b@example.com', 'Useful. Contact [redacted]? Thanks!'),
])
def test_literal_redactions_handle_unicode_repeated_identifiers_and_regex_characters(text, literal, expected):
    comments = [{'text': text, 'likes': 8, 'created_at': None}]
    original = deepcopy(comments)
    released = pc._release(comments, decision([{'text': literal}]))
    assert released[0]['text'] == expected and released[0]['redacted'] is True
    assert comments == original


def test_identical_literal_quotes_are_deduplicated_without_changing_other_words():
    result = pc._release([{'text': 'Thanks @alice, great explanation.', 'likes': 1}],
                         decision([{'text': '@alice'}, {'text': '@alice'}]))
    assert result[0]['text'] == 'Thanks [redacted], great explanation.'


@pytest.mark.parametrize('text,spans,reason', [
    ('Thanks @álïce!', [{'text': '@alice'}], 'review_redaction_quote_invalid'),
    ('Thanks e\u0301lodie!', [{'text': 'élodie'}], 'review_redaction_quote_invalid'),
    ('Useful comment', [{'text': ''}], 'review_redaction_quote_invalid'),
    ('Useful comment', [{'text': 42}], 'review_redaction_quote_invalid'),
    ('Thanks @alice!', [{'text': '@alice'}, {'text': 'alice'}], 'review_redaction_overlap'),
    ('@alice ' * 6 + 'clear video', [{'text': '@alice'}], 'review_redaction_spans_invalid'),
    ('a' * 121 + ' useful video', [{'text': 'a' * 121}], 'review_redaction_not_narrow'),
])
def test_unsafe_or_inexact_quotes_fail_closed(text, spans, reason):
    with pytest.raises(pc.ReviewValidationError, match=reason):
        pc._release([{'text': text, 'likes': 1}], decision(spans))


def test_full_sample_quoted_redaction_and_health_rejection_before_global_ranking(monkeypatch):
    account, video = 'drleewarren', '7714027087039909142'
    url = f'https://www.tiktok.com/@{account}/video/{video}'
    rows = [{'text': f'General explanation {i}', 'likes': i, 'created_at': None} for i in range(52)]
    rows[-1].update(text='🩺 Thanks @álïce — useful! 👏', likes=900)
    rows[-2].update(text='PRIVATE HEALTH DISCLOSURE', likes=1000)
    monkeypatch.setattr(pc, 'fetch_tiktok_post', lambda *_args, **_kwargs: {
        'account_handle': account, 'owner_scope': f'peer:{account}', 'platform_post_id': video, 'post_url': url})
    monkeypatch.setattr(pc, '_collect', lambda *_: (rows, {'pages_fetched': 2, 'exhausted': True,
                                                        'partial': False, 'sample_limit': 150}))
    reviewed = []
    def judge(chunk, timeout):
        reviewed.extend(row['text'] for row in chunk)
        choices = []
        for i, row in enumerate(chunk):
            action, spans = 'allow', []
            if row['text'] == 'PRIVATE HEALTH DISCLOSURE':
                action = 'reject'
            elif '@álïce' in row['text']:
                action, spans = 'redact', [{'text': '@álïce'}]
            choices.append({'id': i, 'action': action, 'spans': spans})
        return {'decisions': choices}
    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(account, video)
    assert result['status'] == 'ok' and result['fetched_count'] == 52 and result['eligible_count'] == 51
    assert result['returned_count'] == 15 and len(reviewed) == 52
    assert result['comments'][0]['text'] == '🩺 Thanks [redacted] — useful! 👏'
    assert 'PRIVATE HEALTH DISCLOSURE' not in str(result)


def test_inexact_quote_correction_never_releases_partial_or_model_text(monkeypatch):
    account, video = 'drleewarren', '7714027087039909142'
    url = f'https://www.tiktok.com/@{account}/video/{video}'
    monkeypatch.setattr(pc, 'fetch_tiktok_post', lambda *_args, **_kwargs: {
        'account_handle': account, 'owner_scope': f'peer:{account}', 'platform_post_id': video, 'post_url': url})
    monkeypatch.setattr(pc, '_collect', lambda *_: ([{'text': 'Thanks @álïce!', 'likes': 9}], {}))
    corrections = []
    def judge(chunk, timeout, correction_reason=None):
        corrections.append(correction_reason)
        return decision([{'text': 'PRIVATE_MODEL_OUTPUT'}])
    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(account, video)
    assert result['status'] == 'processing_failed' and result['comments'] == []
    assert result['review_attempts'] == 2 and corrections == [None, 'review_redaction_quote_invalid']
    assert 'PRIVATE_MODEL_OUTPUT' not in str(result) and '@álïce' not in str(result)


@pytest.mark.parametrize('text,spans', [
    ('@alice', [{'text': '@alice'}]),
    ('@alice!!! 🙏', [{'text': '@alice'}]),
    ('Alice Smith', [{'text': 'Alice Smith'}]),
    ('secret', [{'start': 0, 'end': 6}]),
    (' @alice ! ', [{'start': 1, 'end': 7}]),
])
def test_valid_redactions_with_no_remaining_meaningful_text_omit_the_comment(text, spans):
    result = pc._release([{'text': text, 'likes': 99}, {'text': 'Clear general explanation.', 'likes': 1}], {
        'decisions': [{'id': 0, 'action': 'redact', 'spans': spans},
                      {'id': 1, 'action': 'allow', 'spans': []}],
    })
    assert len(result) == 1 and result[0]['text'] == 'Clear general explanation.'
    assert result[0]['_index'] == 1


@pytest.mark.parametrize('identifier_only', ['@alice', '@alice!!! 🙏'])
def test_identifier_only_comment_does_not_block_other_reviewed_comments_in_full_52_sample(monkeypatch, identifier_only):
    account, video = 'drleewarren', '7714027087039909142'
    url = f'https://www.tiktok.com/@{account}/video/{video}'
    rows = [{'text': f'General explanation {i}', 'likes': i, 'created_at': None} for i in range(52)]
    rows[0].update(text=identifier_only, likes=2000)
    rows[25].update(text='PRIVATE HEALTH DISCLOSURE', likes=3000)
    rows[-1].update(text='Excellent, clear explanation!', likes=900)
    rows[-2].update(text='Thanks @alice, very useful.', likes=800)
    monkeypatch.setattr(pc, 'fetch_tiktok_post', lambda *_args, **_kwargs: {
        'account_handle': account, 'owner_scope': f'peer:{account}', 'platform_post_id': video, 'post_url': url})
    monkeypatch.setattr(pc, '_collect', lambda *_: (rows, {'pages_fetched': 2, 'exhausted': True,
                                                        'partial': False, 'sample_limit': 150}))
    def judge(chunk, timeout):
        choices = []
        for i, row in enumerate(chunk):
            action, spans = 'allow', []
            if row['text'] == 'PRIVATE HEALTH DISCLOSURE':
                action = 'reject'
            elif '@alice' in row['text']:
                action, spans = 'redact', [{'text': '@alice'}]
            choices.append({'id': i, 'action': action, 'spans': spans})
        return {'decisions': choices}
    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(account, video)
    assert result['status'] == 'ok' and result['fetched_count'] == 52
    assert result['eligible_count'] == 50 and result['returned_count'] == 15
    assert result['review_attempts'] == 1 and result['review_requests'] == 3
    assert result['comments'][0]['text'] == 'Excellent, clear explanation!'
    assert result['comments'][1]['text'] == 'Thanks [redacted], very useful.'
    assert 'PRIVATE HEALTH DISCLOSURE' not in str(result) and '@alice' not in str(result)
