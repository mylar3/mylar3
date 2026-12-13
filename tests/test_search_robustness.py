import queue
import threading
import types

import pytest

import mylar
from mylar import nzbget, search
from mylar.queues import search as search_queue


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(mylar, 'SEARCHLOCK', False, raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(search, '_searchlock_owner', None)


# -- lock handling ------------------------------------------------------------------------------

@pytest.mark.unit
def test_crash_after_taking_lock_releases_it(env, monkeypatch):
    def boom(**kw):
        search._take_searchlock()
        raise RuntimeError('provider exploded')
    monkeypatch.setattr(search, '_searchforissue', boom)
    assert search.searchforissue(rsschecker='yes') == {'status': False}
    assert mylar.SEARCHLOCK is False


@pytest.mark.unit
def test_normal_return_passes_through(env, monkeypatch):
    monkeypatch.setattr(search, '_searchforissue', lambda **kw: {'status': True, 'info': 'x'})
    assert search.searchforissue('123') == {'status': True, 'info': 'x'}


@pytest.mark.unit
def test_lock_held_by_other_thread_untouched(env, monkeypatch):
    holder_ready, finish = threading.Event(), threading.Event()

    def holder():
        search._take_searchlock()
        holder_ready.set()
        finish.wait(5)
    t = threading.Thread(target=holder)
    t.start()
    holder_ready.wait(5)
    monkeypatch.setattr(search, '_searchforissue', lambda **kw: (_ for _ in ()).throw(RuntimeError('x')))
    search.searchforissue(manual=True, issueid='1')
    assert mylar.SEARCHLOCK is True       # still belongs to the other search
    finish.set()
    t.join()


@pytest.mark.unit
def test_busy_lock_queues_specific_issue(env, monkeypatch):
    mylar.SEARCHLOCK = True
    fake_db = types.SimpleNamespace(selectone=lambda q, a: types.SimpleNamespace(fetchone=lambda: {'ComicID': '55'} if 'issues' in q else None))
    monkeypatch.setattr(search.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(search, '_searchforissue', lambda **kw: pytest.fail('must not search while locked'))
    assert search.searchforissue('123') == {'status': 'QUEUED'}
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '123', 'comicid': '55'}


@pytest.mark.unit
def test_row_value_handles_story_arc_rows():
    assert search._row_value({'IssueNumber': '5'}, 'Issue_Number', 'IssueNumber') == '5'
    assert search._row_value(None, 'ComicName') is None


# -- provider responses -------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize('status,blocked', [
    (200, False), (400, False), (401, True), (403, True), (404, True), (429, True), (500, True), (503, True),
])
def test_provider_http_problem(status, blocked):
    assert bool(search.provider_http_problem(status)) is blocked


@pytest.mark.unit
@pytest.mark.parametrize('status,body,ok', [
    (200, b'<?xml version="1.0"?>\n<!DOCTYPE nzb><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"></nzb>', True),
    (200, b'<?xml version="1.0"?><error code="429" description="Request limit reached"/>', False),
    (200, b'<html><body>Login</body></html>', False),
    (503, b'<nzb></nzb>', False),
])
def test_nzb_download_problem(status, body, ok):
    problem = search.nzb_download_problem(types.SimpleNamespace(status_code=status, content=body))
    assert (problem is None) is ok
    if b'Request limit' in body:
        assert 'Request limit reached' in problem


# -- clients ------------------------------------------------------------------------------------

@pytest.mark.unit
def test_nzbget_transport_has_timeout():
    conn = nzbget._TimeoutTransport().make_connection('localhost:6789')
    assert conn.timeout == nzbget.NZBGET_TIMEOUT


# -- search queue -------------------------------------------------------------------------------

@pytest.mark.unit
def test_search_queue_survives_bad_items(env, monkeypatch):
    seen = []

    def bad(item, q):
        seen.append(item['issueid'])
        raise KeyError('comicid')
    monkeypatch.setattr(search_queue, 'process_search_item', bad)
    monkeypatch.setattr(search_queue.time, 'sleep', lambda s: None)
    q = queue.Queue()
    for i in ('1', '2'):
        q.put({'issueid': i})
    q.put('exit')
    search_queue.search_queue(q)
    assert seen == ['1', '2']


@pytest.mark.unit
def test_search_queue_requeues_if_lock_taken_meanwhile(env, monkeypatch):
    monkeypatch.setattr(mylar, 'PACK_ISSUEIDS_DONT_QUEUE', {}, raising=False)
    mylar.SEARCHLOCK = True
    q = queue.Queue()
    search_queue.process_search_item({'issueid': '1', 'comicid': '2'}, q)
    assert q.get_nowait() == {'issueid': '1', 'comicid': '2'}


# -- provider blocking --------------------------------------------------------------------------

@pytest.fixture
def blocklist(monkeypatch):
    from mylar import helpers
    monkeypatch.setattr(mylar, 'PROVIDER_BLOCKLIST', [], raising=False)
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(BLOCKLIST_TIMER=3600))
    return helpers


@pytest.mark.unit
@pytest.mark.parametrize('blocked_as,checked_as', [
    ('FakeIdx (newznab)', 'FakeIdx'),
    ('FakeIdx (newznab) [RSS]', 'FakeIdx (newznab)'),
    ('Tracker (torznab)', 'Tracker [RSS]'),
    ('DDL(GetComics)', 'DDL(GetComics)'),
])
def test_block_names_match_across_forms(blocklist, blocked_as, checked_as):
    blocklist.disable_provider(blocked_as, 'test')
    assert blocklist.block_provider_check(checked_as) is True
    assert len(mylar.PROVIDER_BLOCKLIST) == 1


@pytest.mark.unit
def test_block_does_not_leak_to_similar_names(blocklist):
    blocklist.disable_provider('DDL(GetComics)', 'test')
    assert blocklist.block_provider_check('DDL(External)') is False


@pytest.mark.unit
def test_expired_blocks_all_cleared(blocklist):
    mylar.PROVIDER_BLOCKLIST.extend([{'site': 'A', 'resume': 0, 'reason': ''}, {'site': 'A', 'resume': 0, 'reason': ''}])
    assert blocklist.block_provider_check('A') is False
    assert mylar.PROVIDER_BLOCKLIST == []


def _response(status, url, history=(), content=b''):
    return types.SimpleNamespace(status_code=status, url=url, content=content,
                                 history=[types.SimpleNamespace(headers={'location': h}) for h in history])


@pytest.mark.unit
def test_login_redirect_names_the_key_and_uid():
    # althub sends an unrecognised download link to /login, which Cloudflare then answers with a 403
    r = _response(403, 'https://api.althub.co.za/login?redirect=%2Fgetnzb%2Fabc.nzb',
                  history=['/login?redirect=%2Fgetnzb%2Fabc.nzb'])
    assert search.sent_to_login(r)
    for reason in (search.nzb_download_problem(r), search.provider_http_problem(r.status_code, r)):
        assert 'login page' in reason and 'user ID (UID)' in reason


@pytest.mark.unit
def test_login_page_blocks_even_with_http_200():
    r = _response(200, 'https://indexer.example/login', history=['https://indexer.example/login'],
                  content=b'<html>sign in</html>')
    assert search.provider_http_problem(200, r)
    assert 'login page' in search.nzb_download_problem(r)


@pytest.mark.unit
def test_plain_403_mentions_uid_and_real_nzb_passes():
    assert 'user ID (UID)' in search.provider_http_problem(403, _response(403, 'https://x/getnzb/a.nzb'))
    ok = _response(200, 'https://x/getnzb/a.nzb', content=b'<?xml version="1.0"?><nzb></nzb>')
    assert not search.sent_to_login(ok)
    assert search.nzb_download_problem(ok) is None
