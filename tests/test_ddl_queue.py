import queue
import types

import pytest

import mylar
from mylar.queues import ddl


class FakeDB:
    def __init__(self):
        self.upserts = []
        self.actions = []

    def upsert(self, *a):
        self.upserts.append(a)

    def action(self, *a):
        self.actions.append(a)


def item(**kw):
    base = {'id': 'rec1', 'series': 'Saga', 'year': '2012', 'link': 'https://x', 'link_type': 'GC-Pixel', 'mainlink': 'https://gc',
            'issueid': '999', 'comicid': '1', 'oneoff': False, 'comicinfo': [{'pack': False}], 'packinfo': None,
            'site': 'DDL(GetComics)', 'remote_filesize': 0, 'resume': None, 'size': '10 MB', 'filename': 'Saga (2012)'}
    base.update(kw)
    return base


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = types.SimpleNamespace(POST_PROCESSING=True, KEEP_HTML_CACHE=True, CACHE_DIR=str(tmp_path))
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'DDL_QUEUED', [], raising=False)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue(), raising=False)
    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    calls = types.SimpleNamespace(retries=[], parse=[], failed_marks=[], reversed=[])
    monkeypatch.setattr(ddl.helpers, 'reverse_the_pack_snatch', lambda *a: calls.reversed.append(a))
    monkeypatch.setattr(ddl.helpers, 'check_file_condition', lambda p: {'status': True})
    monkeypatch.setattr(mylar, 'search', types.SimpleNamespace(FailedMark=lambda *a, **k: calls.failed_marks.append((a, k))), raising=False)
    calls.db = fake_db
    return calls


@pytest.mark.unit
@pytest.mark.parametrize('link_type', ['GC-Mirror', 'Unknown'])
def test_unhandled_link_types_do_not_crash(env, monkeypatch, link_type):
    called = {}
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(
        downloadit=lambda *a, **k: called.setdefault('downloadit', a) and {'success': False, 'filename': None, 'path': None},
        parse_downloadresults=lambda *a: env.parse.append(a) or {'success': True}))
    failures = {}
    ddl.process_ddl_item(item(link_type=link_type), env.db, failures)
    if link_type == 'GC-Mirror':
        assert 'downloadit' in called
    assert failures == {'rec1': [link_type]}
    assert env.parse[-1][4] == [link_type]


@pytest.mark.unit
def test_failures_accumulate_across_hosts(env, monkeypatch):
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(
        parse_downloadresults=lambda *a: env.parse.append(list(a[4])) or {'success': True}))
    monkeypatch.setattr(ddl.pixeldrain, 'PixelDrain', lambda: types.SimpleNamespace(
        ddl_download=lambda *a: {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Pixel'}))
    monkeypatch.setattr(ddl.mega, 'MegaNZ', lambda: types.SimpleNamespace(
        ddl_download=lambda *a: {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Mega'}))
    failures = {}
    ddl.process_ddl_item(item(), env.db, failures)
    ddl.process_ddl_item(item(link_type='GC-Mega'), env.db, failures)
    assert env.parse == [['GC-Pixel'], ['GC-Pixel', 'GC-Mega']]


@pytest.mark.unit
def test_exhausted_links_mark_issue_failed(env, monkeypatch):
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(
        parse_downloadresults=lambda *a: {'success': False, 'links_exhausted': a[4]}))
    mylar.DDL_QUEUED.append('rec1')
    assert ddl.retry_next_link(item(), ['GC-Pixel', 'GC-Mega']) is False
    assert env.db.upserts[-1][1]['status'] == 'Failed'
    assert env.reversed == [('rec1', '1')]
    (args, kwargs), = env.failed_marks
    assert args[:3] == ('999', '1', 'rec1') and kwargs == {'oneoffinfo': None}
    assert mylar.DDL_QUEUED == []


@pytest.mark.unit
def test_retry_error_is_treated_as_exhausted(env, monkeypatch):
    def boom(**kw):
        raise RuntimeError('page gone')
    monkeypatch.setattr(ddl.getcomics, 'GC', boom)
    assert ddl.retry_next_link(item(), ['GC-Pixel']) is False
    assert len(env.failed_marks) == 1


@pytest.mark.unit
def test_oneoff_failure_passes_oneoff_info(env):
    ddl.mark_ddl_failed(item(oneoff=True, comicinfo=[{'IssueNumber': '5'}]), ['GC-Pixel'])
    (args, kwargs), = env.failed_marks
    assert kwargs == {'oneoffinfo': {'ComicName': 'Saga', 'IssueNumber': '5'}}


@pytest.mark.unit
def test_worker_survives_bad_item(env, monkeypatch):
    monkeypatch.setattr(mylar, 'DDL_LOCK', False, raising=False)
    q = queue.Queue()
    q.put({'id': 'broken'})       # missing keys -> raises inside process_ddl_item
    q.put('exit')
    ddl.ddl_downloader(q)         # returns on 'exit' instead of dying on the bad item


@pytest.mark.unit
def test_retry_with_getcomics_unreachable_leaves_item_queued(env, monkeypatch):
    import requests

    def unreachable(**kw):
        raise requests.exceptions.ConnectionError('connection refused')
    monkeypatch.setattr(ddl.getcomics, 'GC', unreachable)
    assert ddl.retry_next_link(item(), ['GC-Main']) is False
    assert env.failed_marks == [] and env.reversed == []
    assert env.db.upserts[-1][1]['status'] == 'Queued'


@pytest.mark.unit
def test_retry_without_marking_failed_leaves_item_alone(env, monkeypatch):
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(
        parse_downloadresults=lambda *a: {'success': False}))
    assert ddl.retry_next_link(item(), ['GC-Main'], mark_failed=False) is False
    assert env.failed_marks == [] and env.reversed == [] and env.db.upserts == []


# -- clearing completed entries from the Manage DDL queue page ----------------------------------

@pytest.fixture
def ddl_db(monkeypatch, tmp_path):
    from mylar import db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE ddl_info (ID TEXT UNIQUE, series TEXT, filename TEXT, status TEXT)')
    yield myDB
    realdb.close_thread_connections()


@pytest.mark.unit
def test_clear_completed_only_removes_completed_rows(ddl_db, tmp_path):
    import json
    from mylar import webserve
    downloaded = tmp_path / 'Saga 001.cbz'
    downloaded.write_bytes(b'data')
    for rid, status in [('a', 'Completed'), ('b', 'Queued'), ('c', 'Downloading'), ('d', 'Failed'),
                        ('e', 'Paused'), ('f', 'Completed')]:
        ddl_db.action('INSERT INTO ddl_info (ID, series, filename, status) VALUES (?, ?, ?, ?)',
                      [rid, 'Saga', downloaded.name, status])
    web = object.__new__(webserve.WebInterface)
    result = json.loads(web.ddl_requeue(mode='clear_completed'))
    assert result['status'] is True and '2 completed' in result['message']
    remaining = sorted((r['ID'], r['status']) for r in ddl_db.select('SELECT ID, status FROM ddl_info'))
    assert remaining == [('b', 'Queued'), ('c', 'Downloading'), ('d', 'Failed'), ('e', 'Paused')]
    assert downloaded.exists()                     # files on disk are never touched
    again = json.loads(web.ddl_requeue(mode='clear_completed'))
    assert again['message'] == 'There were no completed items to clear'


@pytest.mark.unit
def test_clear_completed_blocked_cross_site():
    from mylar import csrf
    same = {'Host': 'localhost:8090', 'Sec-Fetch-Site': 'same-origin'}
    other = {'Host': 'localhost:8090', 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'no-cors'}
    assert csrf.is_allowed('GET', '/ddl_requeue', same)
    assert not csrf.is_allowed('GET', '/ddl_requeue', other)
