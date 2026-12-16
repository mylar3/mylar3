import os
import queue
import shutil
import threading
import time
import types

import pytest

import mylar
from mylar import helpers, process
from mylar import PostProcessor as pp_module
from mylar.queues import postprocess as pp_queue


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    c = types.SimpleNamespace(FILE_OPTS='move', IGNORE_SEARCH_WORDS=[], CACHE_DIR=str(tmp_path / 'cache'), ENABLE_META=True,
                              DUPLICATE_DUMP=str(tmp_path / 'dump'), DUPLICATE_DATED_FOLDERS=False, FAILED_DOWNLOAD_HANDLING=True)
    os.makedirs(c.CACHE_DIR)
    monkeypatch.setattr(mylar, 'CONFIG', c)
    monkeypatch.setattr(mylar, 'APILOCK', False, raising=False)
    c.dir = tmp_path
    return c


# -- verified copy / move -----------------------------------------------------------------------

@pytest.fixture
def src(tmp_path):
    f = tmp_path / 'downloads' / 'Saga 001.cbz'
    f.parent.mkdir()
    f.write_bytes(b'PK' + b'x' * 10000)
    (tmp_path / 'library').mkdir()
    return f


@pytest.mark.unit
def test_verified_copy(src, tmp_path):
    dst = tmp_path / 'library' / 'Saga 001.cbz'
    helpers.verified_transfer(str(src), str(dst), move=False)
    assert dst.read_bytes() == src.read_bytes()
    assert not (tmp_path / 'library' / 'Saga 001.cbz.mylar-part').exists()


@pytest.mark.unit
def test_verified_move_same_filesystem(src, tmp_path):
    data = src.read_bytes()
    dst = tmp_path / 'library' / 'Saga 001.cbz'
    helpers.verified_transfer(str(src), str(dst), move=True)
    assert dst.read_bytes() == data and not src.exists()


@pytest.mark.unit
def test_verified_move_across_filesystems(src, tmp_path, monkeypatch):
    data = src.read_bytes()
    real_replace = os.replace
    calls = []

    def replace(a, b):
        calls.append((a, b))
        if len(calls) == 1:
            raise OSError(18, 'Invalid cross-device link')
        return real_replace(a, b)
    monkeypatch.setattr(helpers.os, 'replace', replace)
    dst = tmp_path / 'library' / 'Saga 001.cbz'
    helpers.verified_transfer(str(src), str(dst), move=True)
    assert dst.read_bytes() == data and not src.exists()
    assert calls[1][0].endswith('.mylar-part')


@pytest.mark.unit
def test_truncated_copy_keeps_source_and_leaves_nothing(src, tmp_path, monkeypatch):
    def short_copy(a, b):
        with open(b, 'wb') as f:
            f.write(b'PK')         # disk full / share dropped part way through
    monkeypatch.setattr(helpers.shutil, 'copy2', short_copy)
    monkeypatch.setattr(helpers.os, 'replace', lambda a, b: (_ for _ in ()).throw(OSError(18, 'cross-device')))
    dst = tmp_path / 'library' / 'Saga 001.cbz'
    with pytest.raises(OSError):
        helpers.verified_transfer(str(src), str(dst), move=True)
    assert src.exists()
    assert list((tmp_path / 'library').iterdir()) == []


@pytest.mark.unit
def test_file_ops_reports_failure(src, tmp_path, monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(FILE_OPTS='copy', ARC_FILEOPS='copy', ARC_FILEOPS_SOFTLINK_RELATIVE=False))
    monkeypatch.setattr(helpers.shutil, 'copy', lambda a, b: open(b, 'wb').close())
    assert helpers.file_ops(str(src), str(tmp_path / 'library' / 'x.cbz')) is False
    assert src.exists()


# -- cache cleanup safety -----------------------------------------------------------------------

@pytest.mark.unit
def test_is_meta_cache_dir(cfg, tmp_path):
    real = tmp_path / 'cache' / 'mylar_abc123'
    real.mkdir()
    assert pp_module.is_meta_cache_dir(str(real))
    assert pp_module.is_meta_cache_dir(str(real) + '/')
    lookalike = tmp_path / 'downloads' / 'mylar_comics'
    lookalike.mkdir(parents=True)
    assert not pp_module.is_meta_cache_dir(str(lookalike))
    nested = real / 'mylar_inner'
    nested.mkdir()
    assert not pp_module.is_meta_cache_dir(str(nested))
    assert not pp_module.is_meta_cache_dir(str(tmp_path / 'cache'))
    assert not pp_module.is_meta_cache_dir(None)


@pytest.mark.unit
def test_tidyup_never_empties_download_folder_named_mylar(cfg, tmp_path):
    downloads = tmp_path / 'mylar_downloads'
    downloads.mkdir()
    (downloads / 'Other Comic 002.cbz').write_bytes(b'PK')
    proc = pp_module.PostProcessor('Manual Run', str(downloads), queue=queue.Queue())
    proc.tidyup(str(downloads), True, cacheonly=True)
    assert (downloads / 'Other Comic 002.cbz').exists()


def _pack(cfg, tmp_path, monkeypatch):
    """A DDL pack as GetComics unpacks it: cache/<pack>/<pack> GetComics.INFO/<issues>."""
    for name in ('CHECK_FOLDER', 'DESTINATION_DIR'):
        monkeypatch.setattr(cfg, name, None, raising=False)
    monkeypatch.setattr(cfg, 'DDL_LOCATION', cfg.CACHE_DIR, raising=False)   # what Mylar sets when it's unset
    top = tmp_path / 'cache' / 'Alias (001 - 028) (2001)[__77721__]'
    inner = top / 'Alias (001 - 028) (2001) GetComics.INFO'
    inner.mkdir(parents=True)
    for n in (1, 2, 3):
        (inner / ('Alias %03d.cbr' % n)).write_bytes(b'Rar!')
    proc = pp_module.PostProcessor('Alias (001 - 028) (2001)[__77721__]', str(top), queue=queue.Queue())
    return proc, top, inner


@pytest.mark.unit
def test_pack_tidyup_logs_no_error_per_issue_and_removes_the_pack_folder(cfg, tmp_path, monkeypatch):
    proc, top, inner = _pack(cfg, tmp_path, monkeypatch)
    errors = []
    monkeypatch.setattr(pp_module.logger, 'error', lambda msg, *a, **k: errors.append(msg))
    for n in (1, 2, 3):
        proc.tidyup(None, True, sub_path=str(inner), filename='Alias %03d.cbr' % n)
        if n < 3:
            assert inner.is_dir()          # the other issues are still to be filed
    assert errors == []
    assert not top.exists()                # the inner folder and the now-empty pack folder are gone
    assert (tmp_path / 'cache').is_dir()   # never the cache folder itself


@pytest.mark.unit
def test_empty_parent_removal_stops_at_folders_mylar_works_in(cfg, tmp_path, monkeypatch):
    proc, top, inner = _pack(cfg, tmp_path, monkeypatch)
    monkeypatch.setattr(cfg, 'CHECK_FOLDER', str(top), raising=False)   # eg. the folder monitor's own folder
    for n in (1, 2, 3):
        proc.tidyup(None, True, sub_path=str(inner), filename='Alias %03d.cbr' % n)
    assert not inner.exists()
    assert top.is_dir()


# -- duplicate dump ------------------------------------------------------------------------------

@pytest.mark.unit
def test_duplicate_dump_does_not_overwrite(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(pp_module.filechecker, 'validateAndCreateDirectory', lambda d, *a, **k: os.makedirs(d, exist_ok=True) or True)
    os.makedirs(cfg.DUPLICATE_DUMP)
    (tmp_path / 'dump' / 'Saga 001.cbz').write_bytes(b'earlier duplicate')
    library = tmp_path / 'lib'
    library.mkdir()
    (library / 'Saga 001.cbz').write_bytes(b'newer duplicate')
    proc = pp_module.PostProcessor('Manual Run', str(library), queue=queue.Queue())
    assert proc.duplicate_process({'action': 'dupe_src', 'to_dupe': str(library / 'Saga 001.cbz')}) is True
    contents = sorted(p.read_bytes() for p in (tmp_path / 'dump').iterdir())
    assert contents == [b'earlier duplicate', b'newer duplicate']


# -- lock and result guarantees -----------------------------------------------------------------

@pytest.mark.unit
def test_init_does_not_crash_when_lock_held(cfg):
    mylar.APILOCK = True
    proc = pp_module.PostProcessor('x', '/tmp', queue=queue.Queue(), apicall=True)
    assert proc._owns_lock is False


@pytest.mark.unit
def test_crash_releases_lock_and_reports(cfg, monkeypatch):
    q = queue.Queue()
    proc = pp_module.PostProcessor('x', '/tmp', queue=q, apicall=True)
    assert mylar.APILOCK is True
    monkeypatch.setattr(proc, '_process', lambda: 1 / 0)
    proc.Process()
    assert mylar.APILOCK is False
    assert q.get_nowait()[0]['mode'] == 'stop'


@pytest.mark.unit
def test_silent_return_still_reports(cfg, monkeypatch):
    q = queue.Queue()
    proc = pp_module.PostProcessor('x', '/tmp', queue=q, apicall=True)
    monkeypatch.setattr(proc, '_process', lambda: None)     # eg. the bare `return`s in story-arc handling
    proc.Process()
    assert mylar.APILOCK is False and q.qsize() == 1


@pytest.mark.unit
def test_normal_result_not_duplicated(cfg, monkeypatch):
    q = queue.Queue()
    proc = pp_module.PostProcessor('x', '/tmp', queue=q, apicall=True)
    monkeypatch.setattr(proc, '_process', lambda: proc.queue.put([{'mode': 'stop', 'issueid': '9'}]))
    proc.Process()
    assert q.get_nowait() == [{'mode': 'stop', 'issueid': '9'}] and q.empty()


@pytest.mark.unit
def test_second_run_waits_for_first(cfg, monkeypatch):
    order = []
    first = pp_module.PostProcessor('first', '/tmp', queue=queue.Queue(), apicall=True)
    release = threading.Event()
    monkeypatch.setattr(first, '_process', lambda: (order.append('first-start'), release.wait(5), order.append('first-end')))
    second = pp_module.PostProcessor('second', '/tmp', queue=queue.Queue(), apicall=True)
    assert second._owns_lock is False
    monkeypatch.setattr(second, '_process', lambda: order.append('second'))
    monkeypatch.setattr(pp_module.time, 'sleep', lambda s: release.set())
    t = threading.Thread(target=first.Process)
    t.start()
    second.Process()
    t.join()
    assert order == ['first-start', 'first-end', 'second']
    assert mylar.APILOCK is False


@pytest.mark.unit
def test_gives_up_waiting_for_stuck_lock(cfg, monkeypatch):
    mylar.APILOCK = True
    monkeypatch.setattr(pp_module, 'PP_LOCK_WAIT', 0)
    q = queue.Queue()
    proc = pp_module.PostProcessor('x', '/tmp', queue=q, apicall=True)
    monkeypatch.setattr(proc, '_process', lambda: pytest.fail('must not run while another run holds the lock'))
    proc.Process()
    assert q.get_nowait()[0]['mode'] == 'stop'
    assert mylar.APILOCK is True       # still owned by the other run


@pytest.mark.unit
def test_inner_release_only_releases_own_lock(cfg):
    other = pp_module.PostProcessor('x', '/tmp', queue=queue.Queue(), apicall=False)
    mylar.APILOCK = True
    other._release_apilock()
    assert mylar.APILOCK is True


# -- queue worker / process ---------------------------------------------------------------------

@pytest.mark.unit
def test_queue_worker_survives_errors(cfg, monkeypatch):
    ran = []

    class Boom:
        def __init__(self, *a):
            ran.append(a[0])

        def post_process(self):
            raise RuntimeError('kaboom')
    monkeypatch.setattr(pp_queue.process, 'Process', Boom)
    monkeypatch.setattr(pp_queue.time, 'sleep', lambda s: None)
    q = queue.Queue()
    q.put({'nzb_name': 'one', 'nzb_folder': '/x'})
    q.put({'nzb_name': 'two', 'nzb_folder': '/y'})
    q.put('exit')
    pp_queue.postprocess_main(q)
    assert ran == ['one', 'two']


@pytest.mark.unit
def test_process_result_never_blocks(cfg):
    assert process._result(queue.Queue(), 'test') == [{'mode': 'stop'}]


@pytest.mark.unit
def test_failed_without_download_info(cfg):
    # previously a TypeError on self.download_info['id']
    process.Process('name', '/x', failed=True, download_info=None).post_process()


@pytest.mark.unit
def test_first_release_year(monkeypatch, tmp_path):
    from mylar import PostProcessor, db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE issues (ComicID TEXT, ReleaseDate TEXT)')
    for rd in ['2027-01-06', '2026-11-04', '0000-00-00', None]:
        myDB.action('INSERT INTO issues VALUES (?, ?)', ['177877', rd])
    try:
        # Gangs of Gotham: CV series year 2027 (cover date), first issue on sale Nov 2026 - '(2026-)' in filenames
        assert PostProcessor.first_release_year('177877') == 2026
        assert PostProcessor.first_release_year('nope') is None
    finally:
        realdb.close_thread_connections()


@pytest.mark.unit
def test_issueid_from_download_folder(monkeypatch, tmp_path):
    from mylar import PostProcessor, db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE ddl_info (ID TEXT, issueid TEXT, pack INTEGER)')
    myDB.action("INSERT INTO ddl_info VALUES ('397063', '1167156', 0)")
    myDB.action("INSERT INTO ddl_info VALUES ('41571', '446953', 1)")
    myDB.action('CREATE TABLE nzblog (IssueID TEXT, ID TEXT, PROVIDER TEXT)')
    myDB.action("INSERT INTO nzblog VALUES ('1198782', '410698', 'DDL(GetComics)')")     # queue row since cleared
    myDB.action("INSERT INTO nzblog VALUES ('291165', '41572', 'DDL(GetComics)')")
    myDB.action("INSERT INTO nzblog VALUES ('294200', '41572', 'DDL(GetComics)')")     # a pack logs several issues
    try:
        f = PostProcessor.issueid_from_download_folder
        assert f('Gunslinger Spawn #54 (2026) - 397063') == '1167156'
        assert f('Black Widow Vol. 4 #1  8 (2010) - 397063/Black Widow Vol. 4 (001 - 008) (2010) GetComics.INFO') == '1167156'
        assert f('Gunslinger Spawn #54 (2026) - 999') is None      # no such download
        assert f('2026.10.28 Image Week') is None                   # not a download folder
        assert f(None) is None and f('') is None
        assert f('Swamp Thing Vol. 4 #1  29 (2004-2006) - 41571/Swamp Thing v4 001-029') is None   # packs aren't trusted
        assert f('Emperor Aquaman #23 (HD-Digital) (2026) - 410698') == '1198782'
        assert f('Some Pack - 41572') is None
    finally:
        realdb.close_thread_connections()


@pytest.mark.unit
def test_pull_entry_by_name(monkeypatch, tmp_path):
    from mylar import PostProcessor, db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE weekly (COMIC TEXT, DynamicName TEXT, ISSUE TEXT, weeknumber TEXT, year TEXT, ComicID TEXT)')
    myDB.action("INSERT INTO weekly VALUES ('Gambit Gone', 'gambitgone', '1', '38', '2026', NULL)")    # added before the series was watched
    myDB.action("INSERT INTO weekly VALUES ('Gambit Gone', 'gambitgone', '2', '9', '2026', NULL)")
    try:
        row = PostProcessor.pull_entry_by_name(myDB, 'GambitGone')
        assert (row[2], row[3]) == ('1', '38')                  # most recent week, compared numerically
        assert PostProcessor.pull_entry_by_name(myDB, 'gambitgoneagain') is None
        assert PostProcessor.pull_entry_by_name(myDB, None) is None
        # an entry linked to another volume of the same name is not this series' pull entry
        myDB.action("INSERT INTO weekly VALUES ('Uncanny X-Men', 'uncannyxmen', '39', '47', '2026', '159189')")
        assert PostProcessor.pull_entry_by_name(myDB, 'uncannyxmen', '3092') is None
        assert PostProcessor.pull_entry_by_name(myDB, 'uncannyxmen', '159189')[2] == '39'
        assert PostProcessor.pull_entry_by_name(myDB, 'gambitgone', '42')[2] == '1'     # unlinked entries still count
    finally:
        realdb.close_thread_connections()


@pytest.mark.unit
def test_cover_year_matches():
    from mylar import PostProcessor
    f = PostProcessor.cover_year_matches
    issue = {'IssueDate': '1982-01-01', 'ReleaseDate': '1981-10-13'}     # Uncanny X-Men #153
    assert f(issue, '1982')
    assert not f(issue, '1981')                                          # the on-sale year is checked elsewhere
    assert not f({'IssueDate': None}, '1982')
    assert not f({'IssueDate': '0000-00-00'}, '1982')
    assert not f(issue, None)


@pytest.mark.unit
def test_queue_runs_the_next_item_without_pausing(cfg, monkeypatch):
    slept = []

    class Ok:
        def __init__(self, *a):
            pass

        def post_process(self):
            pass
    monkeypatch.setattr(pp_queue.process, 'Process', Ok)
    monkeypatch.setattr(pp_queue.time, 'sleep', slept.append)
    q = queue.Queue()
    for name in ('one', 'two', 'three'):
        q.put({'nzb_name': name, 'nzb_folder': '/x'})
    q.put('exit')
    pp_queue.postprocess_main(q)
    assert slept == []


# -- waiting for a file that may still be written --------------------------------------------------

@pytest.mark.unit
def test_renamed_old_file_is_not_waited_for(tmp_path, monkeypatch):
    # a rename sets a new ctime but keeps the mtime - DDL files are renamed to drop their [__issueid__]
    f = tmp_path / 'X-Men 003 (2016)[__528526__].cbr'
    f.write_bytes(b'x')
    os.utime(f, (time.time() - 3600,) * 2)
    renamed = tmp_path / 'X-Men 003 (2016).cbr'
    os.replace(f, renamed)
    monkeypatch.setattr(pp_module.time, 'sleep', lambda s: pytest.fail('waited for a finished file'))
    pp_module.wait_while_being_written(str(renamed))


@pytest.mark.unit
def test_recently_written_file_is_waited_for_once(tmp_path, monkeypatch):
    f = tmp_path / 'new.cbz'
    f.write_bytes(b'x')
    now = time.time()
    os.utime(f, (now - 4, now - 4))
    clock = {'t': now}
    slept = []

    def sleep(s):
        slept.append(s)
        clock['t'] += s
    monkeypatch.setattr(pp_module.time, 'time', lambda: clock['t'])
    monkeypatch.setattr(pp_module.time, 'sleep', sleep)
    pp_module.wait_while_being_written(str(f))
    assert len(slept) == 1 and slept[0] == pytest.approx(6, abs=0.01)


@pytest.mark.unit
def test_missing_file_is_not_waited_for(tmp_path, monkeypatch):
    monkeypatch.setattr(pp_module.time, 'sleep', lambda s: pytest.fail('waited for a missing file'))
    pp_module.wait_while_being_written(str(tmp_path / 'gone.cbz'))


# -- folder monitor holds the lock -------------------------------------------------------------

@pytest.fixture
def monitor(cfg, monkeypatch):
    cfg.CHECK_FOLDER = str(cfg.dir / 'process')
    monkeypatch.setattr(mylar, 'IMPORTLOCK', False, raising=False)
    monkeypatch.setattr(helpers, 'job_management', lambda **kw: None)
    runs = []

    def fake_process(self):
        runs.append(mylar.APILOCK)      # lock state while the check is running
    monkeypatch.setattr(pp_module.PostProcessor, 'Process', fake_process)
    return runs


@pytest.mark.unit
def test_folder_check_holds_the_lock_while_it_runs(monitor):
    pp_module.FolderCheck().run()
    assert monitor == [True]
    assert mylar.APILOCK is False


@pytest.mark.unit
def test_folder_check_skips_when_another_run_holds_the_lock(monitor):
    mylar.APILOCK = True
    assert pp_module.FolderCheck().run() == {'status': 'IN PROGRESS'}
    assert monitor == [] and mylar.APILOCK is True


@pytest.mark.unit
def test_folder_check_releases_the_lock_after_a_crash(monitor, monkeypatch):
    def boom(self):
        raise RuntimeError('boom')
    monkeypatch.setattr(pp_module.PostProcessor, 'Process', boom)
    with pytest.raises(RuntimeError):
        pp_module.FolderCheck().run()
    assert mylar.APILOCK is False


@pytest.mark.unit
def test_overlapping_folder_checks_never_run_together(monitor, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow(self):
        started.set()
        release.wait(5)
    monkeypatch.setattr(pp_module.PostProcessor, 'Process', slow)
    first = threading.Thread(target=pp_module.FolderCheck().run)
    first.start()
    assert started.wait(5)
    assert pp_module.FolderCheck().run() == {'status': 'IN PROGRESS'}   # the next scheduled check
    release.set()
    first.join(5)
    assert mylar.APILOCK is False


# -- a failed move drops the metatagging copy ----------------------------------------------------

@pytest.mark.unit
def test_failed_move_drops_the_metatagging_copy(cfg):
    work = os.path.join(cfg.CACHE_DIR, 'mylar_abc123')
    os.makedirs(work)
    open(os.path.join(work, 'Captain America 418 (1993).cbz'), 'wb').write(b'PK' + b'x' * 100)
    p = object.__new__(pp_module.PostProcessor)
    p.module, p.log, p.nzb_folder = '[PP]', '', str(cfg.dir / 'process')
    p.drop_meta_copy(work)
    assert not os.path.exists(work)


@pytest.mark.unit
def test_drop_meta_copy_leaves_other_folders_alone(cfg):
    download = cfg.dir / 'process' / 'mylar_lookalike'
    download.mkdir(parents=True)
    (download / 'Saga 001.cbz').write_bytes(b'PK')
    p = object.__new__(pp_module.PostProcessor)
    p.module, p.log, p.nzb_folder = '[PP]', '', str(cfg.dir / 'process')
    p.drop_meta_copy(str(download))
    assert (download / 'Saga 001.cbz').exists()


# -- refreshing a series only when it could find the issue ---------------------------------------

@pytest.fixture
def issuedb(monkeypatch, tmp_path):
    from mylar import db
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Int_IssueNumber INTEGER, IssueDate TEXT)')
    myDB.action('CREATE TABLE annuals (IssueID TEXT, ComicID TEXT, Int_IssueNumber INTEGER, IssueDate TEXT, Deleted INTEGER)')
    for n in range(1, 18):      # Adventures of Superman (2013) #1-17
        myDB.action("INSERT INTO issues VALUES (?, '62344', ?, ?)", [str(n), n * 1000, '2014-%02d-01' % min(n, 12)])
    yield myDB
    db.close_thread_connections()


@pytest.mark.unit
@pytest.mark.parametrize('int_issue, year, expected', [
    (436000, '1988', False),    # an old issue of another volume - the refresh can never find it
    (436000, None, True),       # no year to rule it out
    (18000, '2014', True),      # the next issue - a refresh may well find it
    (17000, '2014', False),     # within the known run: a refresh won't add it
    (5000, None, False),
    (None, '2014', False),
])
def test_refresh_could_find_issue(issuedb, int_issue, year, expected):
    assert pp_module.refresh_could_find_issue(issuedb, '62344', int_issue, year) is expected


@pytest.mark.unit
def test_refresh_for_a_series_with_no_issues_loaded(issuedb):
    assert pp_module.refresh_could_find_issue(issuedb, '99999', 1000, '2026') is True


def _wm(digits, volume=None):
    return {'justthedigits': digits, 'series_volume': volume}


@pytest.mark.parametrize('values, match, expected', [
    # a one-shot released without a number (Free Comic Book Day 2023: Spider-Man/Venom) used to crash the match
    ({'Type': 'One-Shot', 'Total': 1}, _wm(None), None),
    ({'Type': 'One-Shot', 'Total': 1}, _wm('001'), '001'),
    ({'Type': 'One-Shot', 'Total': 1}, _wm(None, 'v2'), '2'),
    ({'Type': 'TPB', 'Total': 5}, _wm('03', 'v3'), '3'),
    ({'Type': 'TPB', 'Total': 5}, _wm('03'), '03'),
    ({'Type': 'Print', 'Total': 40}, _wm('012'), '012'),
    ({'Type': 'Print', 'Total': 40}, _wm(None), None),
])
def test_watch_digits(values, match, expected):
    from mylar.PostProcessor import watch_digits
    assert watch_digits(values, match) == expected


@pytest.mark.unit
def test_untracked_series_go_to_import_results(monkeypatch, tmp_path):
    from mylar import PostProcessor, db as realdb
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    from mylar import cv, mb
    monkeypatch.setattr(cv, 'getComic', lambda *a, **k: pytest.fail('no ComicVine calls'))
    monkeypatch.setattr(mb, 'findComic', lambda *a, **k: pytest.fail('no ComicVine calls'))
    myDB = realdb.DBConnection()
    myDB.action('CREATE TABLE importresults (impID TEXT, ComicName TEXT, ComicYear TEXT, Status TEXT, ImportDate TEXT, ComicFilename TEXT, '
                'ComicLocation TEXT, WatchMatch TEXT, DisplayName TEXT, SRID TEXT, ComicID TEXT, IssueID TEXT, Volume TEXT, IssueNumber TEXT, DynamicName TEXT)')
    folder = tmp_path / 'pp'
    folder.mkdir()
    a = folder / 'Rare Flavours 003 (2023).cbz'
    b = folder / 'Rare Flavours v2 001 (2024).cbz'
    for f in (a, b):
        f.write_bytes(b'PK')
    files = [(str(a), {'series_name': 'Rare Flavours', 'issue_number': '003', 'issue_year': '2023', 'series_volume': None}),
             (str(b), {'series_name': 'Rare Flavours', 'issue_number': '001', 'issue_year': '2024', 'series_volume': '2'}),
             (str(folder / 'gone.cbz'), {'series_name': 'Gone', 'issue_number': '1', 'issue_year': None, 'series_volume': None})]
    try:
        assert PostProcessor.queue_untracked_for_import(files) == 2
        rows = myDB.select('SELECT * FROM importresults ORDER BY ComicFilename')
        assert [(r['ComicFilename'], r['Volume'], r['IssueNumber'], r['Status'], r['DynamicName'], r['ComicLocation']) for r in rows] == [
            (a.name, None, '003', 'Not Imported', 'rareflavours', str(a)),
            (b.name, 'v2', '001', 'Not Imported', 'rareflavours', str(b))]
        assert PostProcessor.queue_untracked_for_import(files) == 0       # a second run doesn't list them twice
        assert len(myDB.select('SELECT * FROM importresults')) == 2
    finally:
        realdb.close_thread_connections()
