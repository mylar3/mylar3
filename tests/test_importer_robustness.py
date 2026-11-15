import queue
import sqlite3
import threading
import time
import types

import pytest

import mylar
from mylar import db, importer, librarysync
from mylar.queues.utils import OnDemandWorker


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


# -- on-demand worker ---------------------------------------------------------------------------

@pytest.mark.unit
def test_worker_priority_and_error_isolation():
    first, second = queue.Queue(), queue.Queue()
    seen = []

    def handler(item, q):
        seen.append(item)
        if item == 'bad':
            raise RuntimeError('boom')

    w = OnDemandWorker('test', [first, second], handler)
    second.put('issue-1')
    w.submit(['series-1', 'bad', 'series-2'])
    assert wait_for(lambda: not w.running)
    assert seen == ['series-1', 'bad', 'series-2', 'issue-1']


@pytest.mark.unit
def test_worker_never_strands_items_submitted_while_finishing():
    q = queue.Queue()
    seen = []
    gate = threading.Event()
    w = OnDemandWorker('test', [q], lambda item, _q: (seen.append(item), gate.wait(5)))
    w.submit(['a'])
    # 'a' is being handled; submit more right as the worker is about to find the queue empty
    gate.set()
    for i in range(50):
        w.submit(['b%s' % i])
    assert wait_for(lambda: not w.running and q.empty())
    assert len(seen) == 51


@pytest.mark.unit
def test_worker_restarts_after_going_idle():
    q = queue.Queue()
    seen = []
    w = OnDemandWorker('test', [q], lambda item, _q: seen.append(item))
    assert w.submit(['x']) is True
    assert wait_for(lambda: not w.running)
    assert w.submit(['y']) is True
    assert wait_for(lambda: seen == ['x', 'y'])


@pytest.mark.unit
def test_worker_exit_marker():
    q = queue.Queue()
    seen = []
    w = OnDemandWorker('test', [q], lambda item, _q: seen.append(item))
    w.submit(['exit', 'after'])
    assert wait_for(lambda: not w.running)
    assert seen == [] and q.get_nowait() == 'after'


@pytest.mark.unit
def test_mass_add_handles_missing_keys(monkeypatch):
    added = []
    monkeypatch.setattr(mylar, 'ADD_LIST', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'ISSUE_WATCH_LIST', queue.Queue(), raising=False)
    monkeypatch.setattr(importer, '_mass_add_worker', None)
    monkeypatch.setattr(importer.time, 'sleep', lambda s: None)
    monkeypatch.setattr(importer, 'addComictoDB', lambda cid, **kw: added.append(cid))
    monkeypatch.setattr(importer, 'markIssueWantedById', lambda iid: added.append('issue:%s' % iid))
    importer.importer_thread([{'comicid': '1'}, {'comicid': '2', 'comicname': 'Saga', 'seriesyear': '2012'}])
    importer.issue_watcher_thread(['77'])
    assert wait_for(lambda: len(added) == 3)
    assert added == ['1', '2', 'issue:77']


# -- series status restoration ------------------------------------------------------------------

@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE comics (ComicID TEXT UNIQUE, ComicName TEXT, Status TEXT)')
    yield myDB
    db.close_thread_connections()


def status(myDB, cid):
    return dict(myDB.selectone('SELECT ComicName, Status FROM comics WHERE ComicID=?', [cid]).fetchone())


@pytest.mark.unit
def test_failed_refresh_keeps_series_paused(tmp_db, monkeypatch):
    tmp_db.upsert('comics', {'ComicName': 'Saga', 'Status': 'Paused'}, {'ComicID': '1'})

    def fails_midway(comicid, *a, **kw):
        tmp_db.upsert('comics', {'Status': 'Loading'}, {'ComicID': comicid})
        raise RuntimeError('ComicVine returned garbage')
    monkeypatch.setattr(importer, '_addComictoDB', fails_midway)
    assert importer.addComictoDB('1') == {'status': 'incomplete'}
    assert status(tmp_db, '1') == {'ComicName': 'Saga', 'Status': 'Paused'}


@pytest.mark.unit
def test_early_return_restores_active(tmp_db, monkeypatch):
    tmp_db.upsert('comics', {'ComicName': 'Saga', 'Status': 'Active'}, {'ComicID': '1'})
    monkeypatch.setattr(importer, '_addComictoDB', lambda cid, *a, **kw: tmp_db.upsert('comics', {'Status': 'Loading'}, {'ComicID': cid}) or {'status': 'incomplete'})
    importer.addComictoDB('1')
    assert status(tmp_db, '1')['Status'] == 'Active'


@pytest.mark.unit
def test_failed_new_series_is_marked_for_refresh(tmp_db, monkeypatch):
    monkeypatch.setattr(importer, '_addComictoDB', lambda cid, *a, **kw: tmp_db.upsert('comics', {'ComicName': 'Comic ID: %s' % cid, 'Status': 'Loading'}, {'ComicID': cid}))
    importer.addComictoDB('42')
    assert status(tmp_db, '42') == {'ComicName': 'Fetch failed, try refreshing. (42)', 'Status': 'Active'}


@pytest.mark.unit
def test_successful_add_untouched(tmp_db, monkeypatch):
    monkeypatch.setattr(importer, '_addComictoDB', lambda cid, *a, **kw: tmp_db.upsert('comics', {'ComicName': 'Saga', 'Status': 'Active'}, {'ComicID': cid}) or {'status': 'complete'})
    assert importer.addComictoDB('1', calledfrom='dbupdate') == {'status': 'complete'}
    assert status(tmp_db, '1') == {'ComicName': 'Saga', 'Status': 'Active'}


# -- library scan -------------------------------------------------------------------------------

@pytest.mark.unit
def test_scan_library_always_reports(monkeypatch):
    monkeypatch.setattr(librarysync, '_scanLibrary', lambda scan, queue: (_ for _ in ()).throw(IndexError('list index out of range')))
    q = queue.Queue()
    librarysync.scanLibrary(scan=True, queue=q)
    assert q.get_nowait() == [{'somevalue': 'self.ie', 'result': 'error'}]


@pytest.mark.unit
def test_known_issue_query_is_a_real_join(tmp_path):
    conn = sqlite3.connect(str(tmp_path / 'x.db'))
    conn.execute('CREATE TABLE comics (ComicID TEXT, ComicLocation TEXT)')
    conn.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Status TEXT, Location TEXT)')
    conn.executemany('INSERT INTO comics VALUES (?,?)', [('1', '/lib/Saga'), ('2', '/lib/Other')])
    conn.executemany('INSERT INTO issues VALUES (?,?,?,?)', [('a', '1', 'Downloaded', 'Saga 001.cbz'), ('b', '2', 'Downloaded', 'Other 001.cbz')])
    src = open(librarysync.__file__).read()
    query = src[src.index('"SELECT issues.IssueID FROM comics JOIN issues'):].split('"')[1]
    assert conn.execute(query, ['/lib/Saga', 'Saga 001.cbz']).fetchall() == [('a',)]
    # the old cross join matched a file to the wrong series' folder
    assert conn.execute(query, ['/lib/Other', 'Saga 001.cbz']).fetchall() == []


@pytest.mark.unit
def test_scan_records_errors_against_the_right_file(monkeypatch, tmp_path):
    lib = tmp_path / 'lib'
    lib.mkdir()
    (lib / 'Good 001 (2020).cbz').write_bytes(b'PK')
    (lib / 'Bad 001 (2020).cbz').write_bytes(b'PK')

    class Checker:
        def __init__(self, dir=None, file=None):
            self.file = file

        def listFiles(self):
            if self.file.startswith('Bad'):
                raise ValueError('unparseable')
            return None
    monkeypatch.setattr(librarysync.filechecker, 'FileChecker', Checker)
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMIC_DIR=str(lib), IMP_PATHS=False))
    for attr in ('IMPORT_FILES', 'IMPORT_PARSED_COUNT', 'IMPORT_FAILURE_COUNT'):
        monkeypatch.setattr(mylar, attr, 0, raising=False)
    captured = {}

    class StopAfterParsing(Exception):
        pass

    class FakeDB:
        def select(self, *a):
            raise StopAfterParsing()
    monkeypatch.setattr(librarysync.db, 'DBConnection', FakeDB)
    real_fdebug = librarysync.logger.fdebug

    def fdebug(msg, *a):
        if msg.startswith('Failure list'):
            captured['failures'] = msg
        return real_fdebug(msg, *a)
    monkeypatch.setattr(librarysync.logger, 'fdebug', fdebug)
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 2)
    with pytest.raises(StopAfterParsing):
        librarysync.libraryScan()
    assert "Bad 001 (2020).cbz'" in captured['failures']
    assert 'Good 001' not in captured['failures']


@pytest.mark.unit
def test_import_lock_released_when_import_fails(monkeypatch):
    from mylar import webserve
    monkeypatch.setattr(mylar, 'IMPORTLOCK', False, raising=False)

    def import_that_fails(self, *a, **kw):
        mylar.IMPORTLOCK = True
        raise RuntimeError('ComicVine timed out mid-import')
    monkeypatch.setattr(webserve.WebInterface, '_preSearchit', import_that_fails)
    with pytest.raises(RuntimeError):
        webserve.WebInterface.preSearchit(object.__new__(webserve.WebInterface), 'Saga')
    assert mylar.IMPORTLOCK is False
