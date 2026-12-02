"""Review every fetched comment within shared privacy and concurrency budgets."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier, BoundedSemaphore, Event, Lock
from types import SimpleNamespace

import pytest

from tools import peer_comment_evidence as pc


ACCOUNT = 'drleewarren'
VIDEO = '7714027087039909142'
URL = f'https://www.tiktok.com/@{ACCOUNT}/video/{VIDEO}'


@pytest.fixture(autouse=True)
def finish_review_workers_before_restoring_fixtures(monkeypatch):
    """Fail-fast responses may leave bounded fake judges finishing in threads."""
    original_executor = pc.ThreadPoolExecutor
    executors = []
    lock = Lock()

    def recording_executor(*args, **kwargs):
        executor = original_executor(*args, **kwargs)
        with lock:
            executors.append(executor)
        return executor

    monkeypatch.setattr(pc, 'ThreadPoolExecutor', recording_executor)
    yield
    # This finalizer runs before its monkeypatch dependency restores clocks/judges.
    for executor in executors:
        executor.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def scoped(monkeypatch):
    monkeypatch.setattr(pc, 'fetch_tiktok_post', lambda *_args, **_kwargs: {
        'account_handle': ACCOUNT, 'owner_scope': f'peer:{ACCOUNT}',
        'platform_post_id': VIDEO, 'post_url': URL,
    })


def rows(count):
    return [{'text': f'General response {index}', 'likes': index, 'created_at': None}
            for index in range(count)]


def collected(comments):
    return comments, {'pages_fetched': (len(comments) + 49) // 50,
                      'partial': False, 'exhausted': True, 'sample_limit': 150}


def allow(comments):
    return {'decisions': [{'id': index, 'action': 'allow', 'spans': []}
                          for index in range(len(comments))]}


@pytest.mark.parametrize('count', [52, 150])
def test_full_sample_review_preserves_wording_and_ranks_late_comments_globally(monkeypatch, scoped, count):
    comments = rows(count)
    comments[-1].update(text='Excellent explanation, thank you!', likes=900)
    comments[-2].update(text='PRIVATE HEALTH DISCLOSURE', likes=10000)
    comments[-3].update(text='Thanks @alice; this is really clear.', likes=800)
    original = deepcopy(comments)
    seen = []
    chunk_sizes = []
    lock = Lock()
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))

    def judge(chunk, timeout):
        assert 0 < timeout <= 30
        with lock:
            seen.extend(item['text'] for item in chunk)
            chunk_sizes.append(len(chunk))
        review = allow(chunk)
        for index, item in enumerate(chunk):
            if item['text'] == 'PRIVATE HEALTH DISCLOSURE':
                review['decisions'][index]['action'] = 'reject'
            elif '@alice' in item['text']:
                review['decisions'][index].update(
                    action='redact', spans=[{'start': 7, 'end': 13}])
        return review

    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'ok'
    assert Counter(seen) == Counter(item['text'] for item in original)
    assert all(1 <= size <= 25 for size in chunk_sizes)
    assert len(chunk_sizes) == (count + 24) // 25
    assert result['fetched_count'] == count
    assert result['eligible_count'] == count - 1
    assert result['returned_count'] == 15
    assert result['comments'][0]['text'] == original[-1]['text']
    assert result['comments'][0]['redacted'] is False
    assert result['comments'][1]['text'] == 'Thanks [redacted]; this is really clear.'
    assert result['comments'][1]['likes'] == 800
    assert result['comments'][1]['redacted'] is True
    assert all(item['source_video_url'] == URL for item in result['comments'])
    assert 'PRIVATE HEALTH DISCLOSURE' not in str(result)
    assert comments == original
    assert result['review_attempts'] == 1


def test_six_chunks_run_with_three_judges_and_wait_for_all_valid_results(monkeypatch, scoped):
    comments = rows(150)
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))
    three_entered, release = Event(), Event()
    lock = Lock()
    active = peak = calls = 0

    def judge(chunk, timeout):
        nonlocal active, peak, calls
        with lock:
            active += 1
            peak = max(peak, active)
            calls += 1
            if active == 3:
                three_entered.set()
        try:
            assert release.wait(5), 'test did not release blocked judges'
            return allow(chunk)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(pc, '_judge', judge)
    with ThreadPoolExecutor(max_workers=1) as caller:
        pending = caller.submit(pc.get_peer_top_comments, ACCOUNT, VIDEO)
        try:
            assert three_entered.wait(3), 'three chunks should review concurrently'
            assert not pending.done(), 'partial review must never release a response'
            with lock:
                assert calls == active == peak == 3
        finally:
            release.set()
        result = pending.result(timeout=5)
    assert result['status'] == 'ok' and result['eligible_count'] == 150
    assert calls == 6 and peak == 3


def test_three_judge_limit_is_shared_across_simultaneous_comment_requests(monkeypatch, scoped):
    comments = rows(75)
    both_fetched = Barrier(2)
    attempted_six, three_entered, release = Event(), Event(), Event()
    lock = Lock()
    active = peak = calls = acquire_attempts = 0

    class ObservedSemaphore:
        def __init__(self):
            self.semaphore = BoundedSemaphore(3)

        def acquire(self, *args, **kwargs):
            nonlocal acquire_attempts
            with lock:
                acquire_attempts += 1
                if acquire_attempts == 6:
                    attempted_six.set()
            return self.semaphore.acquire(*args, **kwargs)

        def release(self):
            self.semaphore.release()

    def collect(*_):
        both_fetched.wait(timeout=5)
        return collected(comments)

    def judge(chunk, timeout):
        nonlocal active, peak, calls
        with lock:
            active += 1
            peak = max(peak, active)
            calls += 1
            if active == 3:
                three_entered.set()
        try:
            assert release.wait(5), 'test did not release blocked judges'
            return allow(chunk)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(pc, '_collect', collect)
    monkeypatch.setattr(pc, '_judge', judge)
    monkeypatch.setattr(pc, '_REVIEW_SEMAPHORE', ObservedSemaphore())
    with ThreadPoolExecutor(max_workers=2) as callers:
        pending = [callers.submit(pc.get_peer_top_comments, ACCOUNT, VIDEO) for _ in range(2)]
        try:
            assert attempted_six.wait(3), 'both requests must attempt their three chunks'
            assert three_entered.wait(3)
            with lock:
                assert active == peak == calls == 3
        finally:
            release.set()
        results = [item.result(timeout=5) for item in pending]
    assert all(item['status'] == 'ok' and item['eligible_count'] == 75 for item in results)
    assert calls == 6 and peak == 3


def test_one_invalid_chunk_rejects_the_entire_sample_without_partial_text(monkeypatch, scoped):
    comments = rows(52)
    started = Barrier(3)
    calls = Counter()
    lock = Lock()
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))

    def judge(chunk, timeout, correction_reason=None):
        key = chunk[0]['text']
        with lock:
            calls[key] += 1
        if correction_reason is None:
            started.wait(timeout=5)
        if key == 'General response 25':
            return {'decisions': []}
        return allow(chunk)

    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'processing_failed'
    assert result['failure_reason'] == 'review_decisions_incomplete'
    assert result['fetched_count'] == 52 and result['eligible_count'] is None
    assert result['returned_count'] == 0 and result['comments'] == []
    assert result['review_attempts'] == 2
    assert calls == {'General response 0': 1, 'General response 25': 2, 'General response 50': 1}
    assert 'General response' not in str(result)


def test_queued_chunks_share_the_original_review_deadline(monkeypatch, scoped):
    comments = rows(150)
    tick = [0.0]
    first_wave = Barrier(3, action=lambda: tick.__setitem__(0, 20.0))
    timeouts = {}
    lock = Lock()
    monkeypatch.setattr(pc, 'time', SimpleNamespace(monotonic=lambda: tick[0]))
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))

    def judge(chunk, timeout):
        index = int(chunk[0]['text'].rsplit(' ', 1)[1])
        with lock:
            timeouts[index] = timeout
        if index < 75:
            first_wave.wait(timeout=5)
        return allow(chunk)

    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'ok'
    assert timeouts == {0: 30, 25: 30, 50: 30, 75: 10, 100: 10, 125: 10}


def test_waiting_for_process_judge_slot_consumes_the_review_budget(monkeypatch, scoped):
    tick = [0.0]
    observed_timeouts = []
    releases = []

    class ExpiringSemaphore:
        def acquire(self, *, timeout):
            observed_timeouts.append(timeout)
            tick[0] = 31.0
            return True

        def release(self):
            releases.append(True)

    monkeypatch.setattr(pc, 'time', SimpleNamespace(monotonic=lambda: tick[0]))
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(rows(1)))
    monkeypatch.setattr(pc, '_REVIEW_SEMAPHORE', ExpiringSemaphore())
    monkeypatch.setattr(pc, '_judge', lambda *_: pytest.fail('no HTTP request after slot wait exhausted budget'))
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'processing_failed'
    assert result['failure_reason'] == 'review_deadline_exhausted'
    assert result['comments'] == [] and result['review_attempts'] == 0
    assert observed_timeouts == [30] and releases == [True]


def test_global_character_budget_is_checked_before_any_chunk_request(monkeypatch, scoped):
    comments = [{'text': 'x' * 5000, 'likes': index, 'created_at': None} for index in range(13)]
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))
    monkeypatch.setattr(pc, '_judge', lambda *_: pytest.fail('global budget exceeded before chunk review'))
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'processing_failed'
    assert result['failure_reason'] == 'review_sample_budget_exceeded'
    assert result['fetched_count'] == 13
    assert result['comments'] == [] and result['review_attempts'] == 0


@pytest.mark.parametrize('fetch_elapsed,expected_timeout', [(75.0, 15.0), (91.0, None)])
def test_review_cannot_extend_the_original_ninety_second_request_budget(
        monkeypatch, scoped, fetch_elapsed, expected_timeout):
    tick = [0.0]
    timeouts = []
    monkeypatch.setattr(pc, 'time', SimpleNamespace(monotonic=lambda: tick[0]))

    def collect(*_):
        tick[0] = fetch_elapsed
        return collected(rows(1))

    def judge(chunk, timeout):
        timeouts.append(timeout)
        return allow(chunk)

    monkeypatch.setattr(pc, '_collect', collect)
    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    if expected_timeout is None:
        assert result['status'] == 'processing_failed'
        assert result['failure_reason'] == 'review_deadline_exhausted'
        assert timeouts == [] and result['comments'] == []
    else:
        assert result['status'] == 'ok'
        assert timeouts == [expected_timeout]


@pytest.mark.parametrize('kind', ['network', 'auth'])
def test_chunk_provider_failures_do_not_retry_or_release_other_chunks(monkeypatch, scoped, kind):
    import httpx
    from openai import AuthenticationError

    comments = rows(52)
    started = Barrier(3)
    calls = Counter()
    lock = Lock()
    monkeypatch.setattr(pc, '_collect', lambda *_: collected(comments))

    def judge(chunk, timeout, correction_reason=None):
        key = chunk[0]['text']
        with lock:
            calls[key] += 1
        started.wait(timeout=5)
        if key == 'General response 25':
            if kind == 'network':
                raise TimeoutError('UNRELEASED PRIVATE PROVIDER BODY')
            response = httpx.Response(401, request=httpx.Request('POST', 'https://provider.fixture'))
            raise AuthenticationError('UNRELEASED PRIVATE PROVIDER BODY', response=response, body={})
        return allow(chunk)

    monkeypatch.setattr(pc, '_judge', judge)
    result = pc.get_peer_top_comments(ACCOUNT, VIDEO)
    assert result['status'] == 'processing_failed'
    assert result['comments'] == [] and result['returned_count'] == 0
    assert result['review_attempts'] == 1
    assert calls['General response 25'] == 1
    assert 'UNRELEASED PRIVATE PROVIDER BODY' not in str(result)
