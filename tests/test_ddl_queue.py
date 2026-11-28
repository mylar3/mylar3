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


# -- rate limiting: wait and retry instead of failing -------------------------------------------

class FakeTimer:
    started = []

    def __init__(self, delay, fn, args=()):
        self.delay, self.fn, self.args = delay, fn, args
        self.daemon = False

    def start(self):
        FakeTimer.started.append(self)

    def is_alive(self):
        return True

    def fire(self):
        self.fn(*self.args)


@pytest.fixture
def rate_env(env, monkeypatch, tmp_path):
    FakeTimer.started = []
    monkeypatch.setattr(ddl.threading, 'Timer', FakeTimer)
    monkeypatch.setattr(ddl, '_timers', [])
    monkeypatch.setattr(mylar, 'DDL_QUEUE', queue.Queue(), raising=False)
    mylar.CONFIG.DDL_MAIN_COOLDOWN = 30
    mylar.CONFIG.DDL_LOCATION = str(tmp_path)
    env.next_host = False

    def parse(*a):
        env.parse.append(list(a[4]))
        return {'success': env.next_host}
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(parse_downloadresults=parse))
    env.result = {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Main', 'rate_limited': True, 'retry_after': None}
    monkeypatch.setattr(ddl, 'run_downloader', lambda it: dict(env.result))
    return env


@pytest.mark.unit
def test_rate_limited_without_other_host_is_deferred_not_failed(rate_env):
    mylar.DDL_QUEUED.append('rec1')
    failures = {}
    ddl.process_ddl_item(item(link_type='GC-Main'), rate_env.db, failures)
    assert rate_env.failed_marks == []                       # issue not marked failed
    assert rate_env.db.upserts[-1][1]['status'] == 'Queued'  # survives a restart
    (timer,) = FakeTimer.started
    assert timer.delay == 30 * 60 and timer.daemon
    assert failures == {} and mylar.DDL_QUEUED == []
    timer.fire()
    retry = mylar.DDL_QUEUE.get_nowait()
    assert retry['id'] == 'rec1' and retry['link_type'] == 'GC-Main' and retry['rate_limit_deferrals'] == 1


@pytest.mark.unit
def test_rate_limited_moves_to_another_host_when_there_is_one(rate_env):
    rate_env.next_host = True
    ddl.process_ddl_item(item(link_type='GC-Main'), rate_env.db, {})
    assert rate_env.parse == [['GC-Main']] and FakeTimer.started == [] and rate_env.failed_marks == []


@pytest.mark.unit
def test_long_retry_after_sets_the_wait(rate_env):
    rate_env.result['retry_after'] = 3601
    ddl.process_ddl_item(item(link_type='GC-Main'), rate_env.db, {})
    assert FakeTimer.started[0].delay == 61 * 60


@pytest.mark.unit
def test_rate_limited_gives_up_after_max_deferrals(rate_env):
    ddl.process_ddl_item(item(link_type='GC-Main', rate_limit_deferrals=ddl.RATE_LIMIT_MAX_DEFERRALS), rate_env.db, {})
    assert FakeTimer.started == []
    assert len(rate_env.failed_marks) == 1 and rate_env.db.upserts[-1][1]['status'] == 'Failed'


@pytest.mark.unit
def test_deferred_retry_resumes_partial_file(rate_env, tmp_path):
    (tmp_path / 'Saga 001[__999__].cbz').write_bytes(b'x' * 500)
    rate_env.result['filename'] = 'Saga 001[__999__].cbz'
    ddl.process_ddl_item(item(link_type='GC-Main'), rate_env.db, {})
    FakeTimer.started[0].fire()
    assert mylar.DDL_QUEUE.get_nowait()['resume'] == 500


@pytest.mark.unit
def test_ordinary_failure_is_not_deferred(rate_env):
    rate_env.result['rate_limited'] = False
    ddl.process_ddl_item(item(link_type='GC-Main'), rate_env.db, {})
    assert FakeTimer.started == [] and len(rate_env.failed_marks) == 1


@pytest.mark.unit
@pytest.mark.parametrize('retry_after,cooldown,minutes', [(None, 30, 30), (None, 0, ddl.DEFAULT_DEFER_MINUTES), (90, 0, 15), (7200, 30, 120)])
def test_defer_minutes(env, retry_after, cooldown, minutes):
    mylar.CONFIG.DDL_MAIN_COOLDOWN = cooldown
    assert ddl.defer_minutes({'retry_after': retry_after}) == minutes


# -- hand-offs from JD2 to the built-in downloader ------------------------------------------------

@pytest.fixture
def handoff_db(monkeypatch, tmp_path):
    from mylar import db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(mylar, 'DDL_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'JD2_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(DDL_AUTORESUME=True, JD2_ENABLE=True, DDL_LOCATION=str(tmp_path)))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE ddl_info (ID TEXT UNIQUE, series TEXT, year TEXT, size TEXT, comicid TEXT, issueid TEXT, link TEXT,'
                ' mainlink TEXT, link_type TEXT, filename TEXT, tmp_filename TEXT, status TEXT, jd2_job_id TEXT, site TEXT,'
                ' remote_filesize TEXT, pack INTEGER, updated_date TEXT)')
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT)')
    myDB.action('CREATE TABLE storyarcs (IssueID TEXT)')
    yield myDB
    realdb.close_thread_connections()


def _add(myDB, rid, link_type, jd2_job_id, status='Downloading'):
    import datetime
    myDB.action('INSERT INTO ddl_info (ID, series, link_type, status, jd2_job_id, site, updated_date, comicid, issueid)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                [rid, 'Saga', link_type, status, jd2_job_id, 'DDL(GetComics)',
                 datetime.datetime.now().strftime('%Y-%m-%d %H:%M'), '1', '9'])


@pytest.mark.unit
def test_queue_builtin_marks_queued_and_clears_jd2_id(handoff_db):
    _add(handoff_db, 'a', 'GC-Main', '177722', status='Failed')
    ddl.queue_builtin(item(id='a', link_type='GC-Main', jd2_job_id='177722'))
    row = handoff_db.selectone('SELECT status, jd2_job_id FROM ddl_info WHERE ID=?', ['a']).fetchone()
    assert (row['status'], row['jd2_job_id']) == ('Queued', None)
    queued = mylar.DDL_QUEUE.get_nowait()
    assert queued['id'] == 'a' and 'jd2_job_id' not in queued


@pytest.mark.unit
def test_recovery_takes_gc_main_rows_with_a_stale_jd2_id(handoff_db):
    _add(handoff_db, 'main', 'GC-Main', '177722')     # handed to the built-in downloader by JD2's reroute
    _add(handoff_db, 'pixel', 'GC-Pixel', '5555')     # a genuine JD2 job - JD2's monitor owns it
    assert ddl.recover_interrupted_downloads() == 1
    assert mylar.DDL_QUEUE.get_nowait()['id'] == 'main' and mylar.DDL_QUEUE.empty() and mylar.JD2_QUEUE.empty()
    row = handoff_db.selectone('SELECT status, jd2_job_id FROM ddl_info WHERE ID=?', ['main']).fetchone()
    assert (row['status'], row['jd2_job_id']) == ('Queued', None)


@pytest.mark.unit
def test_jd2_repopulate_skips_rows_owned_by_the_builtin_downloader(handoff_db, monkeypatch):
    from mylar.queues import jd2
    _add(handoff_db, 'main', 'GC-Main', '177722')
    _add(handoff_db, 'pixel', 'GC-Pixel', '5555')
    _add(handoff_db, 'blank', 'GC-Mega', '')
    tracked = []
    monitor = object.__new__(jd2.JD2Monitor)
    monitor.myDB = handoff_db
    monkeypatch.setattr(monitor, 'track', lambda job, **kw: tracked.append(job['id']), raising=False)
    monitor.repopulate()
    assert tracked == ['pixel']


@pytest.mark.unit
def test_failures_are_shared_with_the_jd2_monitor(env, monkeypatch):
    # GC-Main fails in the DDL queue -> GC-Mega is handed to JD2 and fails there. JD2's retry must
    # know GC-Main already failed too, or the item bounces between the two dead hosts forever.
    from mylar.queues import jd2
    monkeypatch.setattr(ddl, 'LINK_TYPE_FAILURES', {})
    monkeypatch.setattr(jd2, 'LINK_TYPE_FAILURES', ddl.LINK_TYPE_FAILURES)
    monkeypatch.setattr(ddl, 'run_downloader', lambda it: {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Main'})
    monkeypatch.setattr(ddl.getcomics, 'GC', lambda **kw: types.SimpleNamespace(
        parse_downloadresults=lambda *a: env.parse.append(list(a[4])) or {'success': True}))
    ddl.process_ddl_item(item(link_type='GC-Main'), env.db, ddl.LINK_TYPE_FAILURES)

    monitor = jd2.JD2Monitor(queue.Queue())
    assert monitor.link_type_failure is ddl.LINK_TYPE_FAILURES
    jd2_retries = []
    monkeypatch.setattr(jd2, 'retry_next_link', lambda it, failed, mark_failed=True: jd2_retries.append(list(failed)) or True)
    monitor.failed(None, item(link_type='GC-Mega'), 'link offline')
    assert env.parse == [['GC-Main']]
    assert jd2_retries == [['GC-Main', 'GC-Mega']]

