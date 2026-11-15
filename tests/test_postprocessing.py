import os
import queue
import shutil
import threading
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
