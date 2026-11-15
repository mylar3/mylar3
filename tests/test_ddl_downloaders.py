import datetime
import io
import queue
import threading
import time
import types
import zipfile

import pytest
import requests

import mylar
from mylar import getcomics
from mylar.downloaders import mediafire, mega
from mylar.queues import ddl

COMIC = b'PK\x03\x04' + b'x' * 5000


class Resp:
    def __init__(self, status=200, body=b'', headers=None, url='https://dl.example/file.cbz'):
        self.status_code = status
        self.content = body
        self.text = body.decode('latin-1')
        self.headers = headers or {}
        self.url = url
        self.closed = False

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}
        self.proxies = {}

    def get(self, url, headers=None, **kw):
        self.calls.append((url, dict(headers or {})))
        r = self.responses.pop(0)
        return r(url, headers or {}) if callable(r) else r


class FakeDB:
    def __init__(self, rows=None):
        self.upserts = []
        self.rows = rows or []

    def upsert(self, *a):
        self.upserts.append(a)

    def action(self, *a):
        pass

    def select(self, *a):
        return self.rows

    def selectone(self, *a):
        return types.SimpleNamespace(fetchone=lambda: {'x': 1})


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = types.SimpleNamespace(DDL_LOCATION=str(tmp_path), ENABLE_PROXY=False, DDL_AUTORESUME=True, JD2_ENABLE=False,
                                ENABLE_FLARESOLVERR=False, FLARESOLVERR_URL=None, KEEP_HTML_CACHE=True, CACHE_DIR=str(tmp_path),
                                DDL_MAIN_COOLDOWN=30, DDL_CONCURRENCY=2)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    cfg.sleeps = []
    monkeypatch.setattr(getcomics, '_sleep', cfg.sleeps.append)
    monkeypatch.setattr(getcomics, '_host_cookies', {})
    monkeypatch.setattr(getcomics, '_main_cooldown_until', 0)
    monkeypatch.setattr(mylar, 'DDL_LOCK', False, raising=False)
    monkeypatch.setattr(mylar, 'DDL_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'JD2_QUEUE', queue.Queue(), raising=False)
    fake_db = FakeDB()
    for mod in (getcomics, mediafire, mega, ddl):
        monkeypatch.setattr(mod.db, 'DBConnection', lambda: fake_db)
    cfg.db = fake_db
    cfg.dir = tmp_path
    return cfg


def gc(session):
    obj = getcomics.GC.__new__(getcomics.GC)
    obj.headers = {'User-Agent': 'test'}
    obj.session = session
    obj.cookie_receipt = lambda: None
    return obj


# -- filenames ----------------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize('headers,url,expected', [
    ({}, 'https://dl.example/Saga%20001%20(2012).cbz?token=1', 'Saga 001 (2012)[__9__].cbz'),
    ({'Content-Disposition': 'attachment; filename="Saga 001.cbz"'}, 'https://x/run.php', 'Saga 001[__9__].cbz'),
    ({'Content-Disposition': "attachment; filename*=UTF-8''Ara%C3%B1a%20004.cbz"}, 'https://x/y', 'Araña 004[__9__].cbz'),
    ({'Content-Disposition': 'attachment; filename="Ara\xc3\xb1a 004.cbz"'}, 'https://x/y', 'Araña 004[__9__].cbz'),
    ({'Content-Disposition': 'attachment; filename="../../etc/Saga.cbz"'}, 'https://x/y', 'Saga[__9__].cbz'),
    ({}, 'https://dl.example/Saga%20001%20GetComics.INFO.cbz', 'Saga 001[__9__].cbz'),
    ({}, 'https://dl.example/', 'download[__9__]'),
])
def test_download_filename(headers, url, expected):
    assert getcomics.download_filename(Resp(headers=headers, url=url), '9') == expected


# -- GetComics main server ----------------------------------------------------------------------

@pytest.mark.unit
def test_gc_download_success(env):
    s = Session(Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')
    assert result == {'success': True, 'filename': 'file[__9__].cbz', 'path': str(env.dir / 'file[__9__].cbz')}
    assert mylar.DDL_LOCK is False


@pytest.mark.unit
def test_gc_html_page_rejected(env):
    s = Session(Resp(200, b'<html>ad</html>', {'Content-Type': 'text/html; charset=utf-8'}),
                Resp(200, b'<html>ad</html>', {'Content-Type': 'text/html'}))
    result = gc(s).downloadit('rec1', 'https://getcomics.org/run.php-url=abc', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and result['link_type_failure'] == 'GC-Main'
    assert [c[0] for c in s.calls] == ['https://getcomics.org/run.php-url=abc', 'https://getcomics.org/run.php-urlsabc']
    assert list(env.dir.iterdir()) == []


@pytest.mark.unit
def test_gc_http_error(env):
    result = gc(Session(Resp(404))).downloadit('rec1', 'https://dl.example/run.php-urlsx', 'main', issueid='9')
    assert result['success'] is False and mylar.DDL_LOCK is False


@pytest.mark.unit
def test_gc_truncated_download_resumes_on_same_host(env):
    s = Session(Resp(200, COMIC[:100], {'Content-Length': str(len(COMIC))}),
                Resp(206, COMIC[100:], {'Content-Length': str(len(COMIC) - 100)}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')
    assert result['success'] is True
    assert s.calls[1][1]['Range'] == 'bytes=100-'
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC


class DropResp(Resp):
    """Sends `upto` bytes, then the connection drops."""
    def __init__(self, *a, upto=0, **kw):
        super().__init__(*a, **kw)
        self.upto = upto

    def iter_content(self, chunk_size=1):
        yield self.content[:self.upto]
        raise requests.exceptions.ChunkedEncodingError('connection broken')


@pytest.mark.unit
def test_gc_dropped_connection_resumes(env):
    s = Session(DropResp(200, COMIC, {'Content-Length': str(len(COMIC))}, upto=2000),
                Resp(206, COMIC[2000:], {'Content-Length': str(len(COMIC) - 2000)}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')
    assert result['success'] is True
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC
    assert len(env.sleeps) == 1


@pytest.mark.unit
def test_gc_resume_after_drop_restarts_when_range_ignored(env):
    s = Session(DropResp(200, COMIC, {'Content-Length': str(len(COMIC))}, upto=2000),
                Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')
    assert result['success'] is True
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC


@pytest.mark.unit
def test_gc_gives_up_after_attempts_without_progress_and_keeps_partial(env):
    empty = lambda url, headers: Resp(206, b'', {'Content-Length': '0'})
    s = Session(Resp(200, COMIC[:100], {'Content-Length': str(len(COMIC))}), *[empty] * 10)
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')
    assert result['success'] is False
    assert len(s.calls) == 1 + getcomics.DOWNLOAD_ATTEMPTS
    assert (env.dir / 'file[__9__].cbz').stat().st_size == 100   # left for a later resume


@pytest.mark.unit
def test_gc_server_error_is_retried(env):
    s = Session(Resp(503), Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    assert gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')['success'] is True
    assert env.sleeps == [getcomics.RETRY_BACKOFF[0]]


@pytest.mark.unit
def test_gc_connection_error_is_retried(env):
    def refuse(url, headers):
        raise requests.exceptions.ConnectionError('refused')
    s = Session(refuse, Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    assert gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')['success'] is True


@pytest.mark.unit
def test_gc_persistent_server_error_fails(env):
    s = Session(*[Resp(502)] * getcomics.DOWNLOAD_ATTEMPTS)
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and len(s.calls) == getcomics.DOWNLOAD_ATTEMPTS


@pytest.mark.unit
def test_gc_short_retry_after_is_waited_out(env):
    s = Session(Resp(429, headers={'Retry-After': '30'}), Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    assert gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9', link_type='GC-Main')['success'] is True
    assert env.sleeps == [30]
    assert not getcomics.main_in_cooldown()


@pytest.mark.unit
def test_gc_long_rate_limit_moves_on_and_starts_cooldown(env):
    s = Session(Resp(429, headers={'Retry-After': '3600'}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and env.sleeps == []
    assert getcomics.main_in_cooldown()


CHALLENGE = {'cf-mitigated': 'challenge', 'Server': 'cloudflare', 'Content-Type': 'text/html'}


@pytest.mark.unit
def test_gc_cloudflare_challenge_without_flaresolverr_fails(env):
    s = Session(Resp(403, b'<html>', CHALLENGE))
    result = gc(s).downloadit('rec1', 'https://fs2.comicfiles.ru/x/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and len(s.calls) == 1


@pytest.mark.unit
def test_gc_cloudflare_challenge_on_file_server_solved_via_flaresolverr(env):
    env.ENABLE_FLARESOLVERR = True
    env.FLARESOLVERR_URL = 'http://flare:8191/v1'
    s = Session(Resp(403, b'<html>', CHALLENGE, url='https://fs2.comicfiles.ru/x/file.cbz'),
                Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    s.cookies = requests.cookies.RequestsCookieJar()
    posts = []

    def post(url, json=None, **kw):
        posts.append(json['url'])
        body = {'solution': {'cookies': [{'name': 'cf_clearance', 'value': 'fs', 'domain': '.comicfiles.ru'}], 'userAgent': 'FlareUA'}}
        return types.SimpleNamespace(status_code=200, json=lambda: body)
    s.post = post
    obj = gc(s)
    obj.flare_headers = {}
    result = obj.downloadit('rec1', 'https://fs2.comicfiles.ru/x/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is True
    assert posts == ['https://fs2.comicfiles.ru/']          # the host's front page, not the file
    assert obj.headers['User-Agent'] == 'FlareUA'
    # kept on its own domain, and remembered for the next download from that host
    assert [(c.name, c.domain) for c in s.cookies] == [('cf_clearance', '.comicfiles.ru')]
    assert 'fs2.comicfiles.ru' in getcomics._host_cookies


@pytest.mark.unit
def test_gc_cloudflare_challenge_still_failing_after_flaresolverr_gives_up(env):
    env.ENABLE_FLARESOLVERR = True
    env.FLARESOLVERR_URL = 'http://flare:8191/v1'
    s = Session(*[Resp(403, b'<html>', CHALLENGE)] * 5)
    s.cookies = requests.cookies.RequestsCookieJar()
    body = {'solution': {'cookies': [{'name': 'cf_clearance', 'value': 'fs', 'domain': '.comicfiles.ru'}]}}
    s.post = lambda url, **kw: types.SimpleNamespace(status_code=200, json=lambda: body)
    obj = gc(s)
    obj.flare_headers = {}
    result = obj.downloadit('rec1', 'https://fs2.comicfiles.ru/x/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and len(s.calls) == 2


@pytest.mark.unit
def test_gc_challenge_after_redirect_is_solved_for_the_file_server(env, monkeypatch):
    # a getcomics.org/dls/ link redirects to fsN.comicfiles.ru, which is what challenges us
    env.ENABLE_FLARESOLVERR = True
    env.FLARESOLVERR_URL = 'http://flare:8191'
    s = Session(Resp(403, b'<html>', CHALLENGE, url='https://fs2.comicfiles.ru/x/file.cbz'),
                Resp(200, COMIC, {'Content-Length': str(len(COMIC))}, url='https://fs2.comicfiles.ru/x/file.cbz'))
    s.cookies = requests.cookies.RequestsCookieJar()
    posts = []

    def post(url, json=None, **kw):
        posts.append((url, json['url']))
        body = {'solution': {'cookies': [{'name': 'cf_clearance', 'value': 'fs', 'domain': '.comicfiles.ru'}]}}
        return types.SimpleNamespace(status_code=200, json=lambda: body)
    s.post = post
    obj = gc(s)
    obj.flare_headers = {}
    obj.refresh_cookies = lambda: pytest.fail('getcomics cookies were fine - the file server challenged')
    result = obj.downloadit('rec1', 'https://getcomics.org/dls/abc', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is True
    assert posts == [('http://flare:8191/v1', 'https://fs2.comicfiles.ru/')]


@pytest.mark.unit
@pytest.mark.parametrize('configured,expected', [
    ('http://localhost:8193', 'http://localhost:8193/v1'),
    ('http://localhost:8193/', 'http://localhost:8193/v1'),
    ('http://localhost:8191/v1', 'http://localhost:8191/v1'),
    (' http://flare:8191/v1 ', 'http://flare:8191/v1'),
    ('', ''),
])
def test_flaresolverr_endpoint_adds_missing_v1(configured, expected):
    assert getcomics.flaresolverr_endpoint(configured) == expected


@pytest.mark.unit
@pytest.mark.parametrize('sites,priority,expected', [
    # the case that crashed: main is preferred but the page (after main failed) only has mega/mediafire
    (['HD-Digital:mega', 'HD-Digital:mediafire', 'SD-Digital:mega', 'SD-Digital:mediafire'], 'main', None),
    (['HD-Digital:mega', 'HD-Digital:mediafire', 'SD-Digital:mega', 'SD-Digital:mediafire'], 'mega', 'SD-Digital:mega'),
    (['HD-Digital:mega'], 'mega', 'HD-Digital:mega'),
    (['normal:mirror download', 'normal:mega'], 'main', 'normal:mirror download'),
    (['SD-Digital:download now', 'normal:download now'], 'main', 'SD-Digital:download now'),
    (['normal:pixeldrain'], 'mediafire', None),
])
def test_first_site_never_picks_a_missing_link(sites, priority, expected):
    positions = {s: n for n, s in enumerate(sites)}
    assert getcomics.first_site(positions, getcomics.FALLBACK_SITES[priority], getcomics.HOST_MATCH[priority]) == expected


@pytest.mark.unit
@pytest.mark.parametrize('url,expected', [
    ('https://fs2.comicfiles.ru/x.cbz', True),
    ('https://comicfiles.ru/x.cbz', True),
    ('https://notcomicfiles.ru/x.cbz', False),
    ('https://getcomics.org/dls/x', False),
    (None, False),
])
def test_is_gc_file_host(url, expected):
    assert getcomics.is_gc_file_host(url) is expected


@pytest.mark.unit
def test_gc_resume(env):
    (env.dir / 'file[__9__].cbz').write_bytes(COMIC[:1000])
    s = Session(Resp(206, COMIC[1000:], {'Content-Length': str(len(COMIC) - 1000)}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', resume=1000, issueid='9')
    assert result['success'] is True
    assert s.calls[0][1]['Range'] == 'bytes=1000-'
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC


@pytest.mark.unit
def test_gc_resume_ignored_by_server_restarts(env):
    (env.dir / 'file[__9__].cbz').write_bytes(b'garbage')
    s = Session(Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', resume=7, issueid='9')
    assert result['success'] is True
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC


@pytest.mark.unit
def test_gc_resume_with_missing_partial_restarts(env):
    s = Session(Resp(206, COMIC[1000:], {'Content-Length': str(len(COMIC) - 1000)}),
                Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', resume=1000, issueid='9')
    assert result['success'] is True
    assert 'Range' not in s.calls[1][1]
    assert (env.dir / 'file[__9__].cbz').read_bytes() == COMIC


@pytest.mark.unit
def test_gc_headers_not_polluted_by_resume(env):
    obj = gc(Session(Resp(206, COMIC[10:], {'Content-Length': str(len(COMIC) - 10)})))
    (env.dir / 'file[__9__].cbz').write_bytes(COMIC[:10])
    obj.downloadit('rec1', 'https://dl.example/file.cbz', 'main', resume=10, issueid='9')
    assert 'Range' not in obj.headers


@pytest.mark.unit
def test_gc_lock_released_when_directory_unavailable(env, monkeypatch):
    env.DDL_LOCATION = str(env.dir / 'missing')
    monkeypatch.setattr(mylar, 'filechecker', types.SimpleNamespace(validateAndCreateDirectory=lambda *a: False), raising=False)
    s = Session(Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    assert gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')['success'] is False
    assert mylar.DDL_LOCK is False


@pytest.mark.unit
def test_gc_download_ignores_old_global_lock(env):
    # downloads run in parallel now (one per host, enforced by the queue) - the old global lock is gone
    mylar.DDL_LOCK = True
    s = Session(Resp(200, COMIC, {'Content-Length': str(len(COMIC))}))
    assert gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9')['success'] is True


# -- worker pool --------------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize('item,group', [
    ({'link_type': 'GC-Main'}, 'getcomics'),
    ({'link_type': 'GC-Mirror'}, 'getcomics'),
    ({'link_type': None}, 'getcomics'),
    ({'link_type': 'GC-Mega'}, 'mega'),
    ({'link_type': 'DDL-Ext', 'site': 'DDL(External)'}, 'mega'),
    ({'link_type': 'GC-Media'}, 'mediafire'),
    ({'link_type': 'GC-Pixel'}, 'pixeldrain'),
])
def test_host_group(item, group):
    assert ddl.host_group(item) == group


@pytest.mark.unit
@pytest.mark.parametrize('value,count', [(2, 2), (0, 1), (None, 1), ('x', 1), (99, ddl.MAX_WORKERS)])
def test_worker_count_is_clamped(env, value, count):
    env.DDL_CONCURRENCY = value
    assert ddl.worker_count() == count


def run_pool(env, monkeypatch, items, hold=0.3):
    """Run the real worker pool over items with a fake download that takes `hold` seconds;
    returns the most downloads seen at once, overall and per host group."""
    lock = threading.Lock()
    running = {}
    peak = {'all': 0}

    def fake_process(item, myDB, link_type_failure):
        group = ddl.host_group(item)
        with lock:
            running[group] = running.get(group, 0) + 1
            peak[group] = max(peak.get(group, 0), running[group])
            peak['all'] = max(peak['all'], sum(running.values()))
        time.sleep(hold)
        with lock:
            running[group] -= 1
            done.append(item['id'])

    done = []
    monkeypatch.setattr(ddl, 'process_ddl_item', fake_process)
    monkeypatch.setattr(ddl, 'HOST_BUSY_WAIT', 0.05)
    q = queue.Queue()
    for it in items:
        q.put(it)
    pool = threading.Thread(target=ddl.ddl_downloader, args=(q,), daemon=True)
    pool.start()
    deadline = time.time() + 10
    while len(done) < len(items) and time.time() < deadline:
        time.sleep(0.02)
    q.put('exit')
    pool.join(5)
    assert not pool.is_alive()
    assert sorted(done) == sorted(it['id'] for it in items)
    return peak


@pytest.mark.unit
def test_pool_downloads_from_different_hosts_at_once(env, monkeypatch):
    peak = run_pool(env, monkeypatch, [{'id': 'a', 'link_type': 'GC-Main'}, {'id': 'b', 'link_type': 'GC-Mega'}])
    assert peak['all'] == 2


@pytest.mark.unit
def test_pool_runs_one_download_per_host(env, monkeypatch):
    env.DDL_CONCURRENCY = 3
    peak = run_pool(env, monkeypatch, [{'id': 'a', 'link_type': 'GC-Main'}, {'id': 'b', 'link_type': 'GC-Mirror'},
                                       {'id': 'c', 'link_type': 'GC-Pixel'}], hold=0.2)
    assert peak['getcomics'] == 1 and peak['all'] == 2


@pytest.mark.unit
def test_pool_with_one_worker_is_sequential(env, monkeypatch):
    env.DDL_CONCURRENCY = 1
    peak = run_pool(env, monkeypatch, [{'id': 'a', 'link_type': 'GC-Main'}, {'id': 'b', 'link_type': 'GC-Mega'}], hold=0.1)
    assert peak['all'] == 1


# -- zip handling -------------------------------------------------------------------------------

def make_zip(path, files):
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in files.items():
            z.writestr(name, data)


@pytest.mark.unit
def test_zip_zip_extracts_and_names_folder_safely(env):
    zpath = env.dir / 'Amazing zip Pack[__9__].zip'
    make_zip(zpath, {'a.cbz': COMIC})
    result = getcomics.GC.zip_zip(None, 'rec1', str(zpath), zpath.name)
    assert result == {'success': True, 'filename': None, 'path': str(env.dir / 'Amazing zip Pack[__9__]')}
    assert not zpath.exists()


@pytest.mark.unit
def test_zip_zip_corrupt_cleans_up(env):
    zpath = env.dir / 'Pack[__9__].zip'
    zpath.write_bytes(b'PK\x03\x04 not really a zip')
    assert getcomics.GC.zip_zip(None, 'rec1', str(zpath), zpath.name)['success'] is False
    assert not (env.dir / 'Pack[__9__]').exists()


# -- MediaFire ----------------------------------------------------------------------------------

def mf(session):
    obj = mediafire.MediaFire()
    obj.session = session
    return obj


@pytest.mark.unit
def test_mediafire_follows_confirmation_page(env):
    page = Resp(200, b'<a href="https://download1.mediafire.com/abc/Saga.cbz">Download</a>')
    file = Resp(200, COMIC, {'Content-Disposition': 'attachment; filename="Saga 001.cbz"', 'Content-Length': str(len(COMIC))})
    s = Session(page, file)
    result = mf(s).ddl_download('https://www.mediafire.com/file/abc', 'rec1', '9')
    assert result == {'success': True, 'filename': 'Saga 001[__9__].cbz', 'path': str(env.dir / 'Saga 001[__9__].cbz')}
    assert len(s.calls) == 2   # the file is fetched once, not twice


@pytest.mark.unit
def test_mediafire_redirect_loop_bounded(env):
    loop = lambda url, h: Resp(200, b'<a href="https://download1.mediafire.com/again">x</a>')
    s = Session(*[loop] * 10)
    assert mf(s).ddl_download('https://www.mediafire.com/file/abc', 'rec1', '9')['success'] is False
    assert len(s.calls) == mediafire.MAX_HOPS


@pytest.mark.unit
def test_mediafire_truncated_removed(env):
    file = Resp(200, COMIC[:10], {'Content-Disposition': 'attachment; filename="Saga.cbz"', 'Content-Length': str(len(COMIC))})
    assert mf(Session(file)).ddl_download('https://www.mediafire.com/file/abc', 'rec1', '9')['link_type_failure'] == 'GC-Media'
    assert list(env.dir.iterdir()) == []


@pytest.mark.unit
def test_mediafire_dead_link(env):
    assert mf(Session(Resp(200, b'<html>gone</html>'))).ddl_download('https://www.mediafire.com/file/x', 'rec1', '9')['success'] is False


# -- Mega ---------------------------------------------------------------------------------------

class FakeMega:
    def __init__(self, info, write=None):
        self.info, self.write = info, write

    def login(self):
        return self

    def get_public_url_info(self, link):
        return self.info

    def download_url(self, link, dest, filename=None, hook=None):
        path = '%s/%s' % (dest, filename)
        with open(path, 'wb') as f:
            f.write(self.write)
        return path       # a str, not a Path


@pytest.mark.unit
def test_mega_success_with_str_path(env, monkeypatch):
    (env.dir / 'mega').mkdir()
    monkeypatch.setattr(mega, 'Mega', lambda: FakeMega({'size': len(COMIC), 'name': 'Saga.cbz'}, COMIC))
    result = mega.MegaNZ().ddl_download('https://mega.nz/file/x', None, 'rec1', '9', 'GC-Mega')
    assert result['success'] is True and result['filename'] == 'Saga[__9__].cbz'


@pytest.mark.unit
def test_mega_size_mismatch(env, monkeypatch):
    (env.dir / 'mega').mkdir()
    monkeypatch.setattr(mega, 'Mega', lambda: FakeMega({'size': 999, 'name': 'Saga.cbz'}, COMIC))
    result = mega.MegaNZ().ddl_download('https://mega.nz/file/x', None, 'rec1', '9', 'GC-Mega')
    assert result['success'] is False and result['link_type_failure'] == 'GC-Mega'
    assert list((env.dir / 'mega').iterdir()) == []


@pytest.mark.unit
def test_mega_progress_hook_zero_size(env):
    m = mega.MegaNZ()
    m.id = 'rec1'
    m.testing({'current': 0, 'total': 0, 'tmp_filename': None, 'name': 'x', 'status': 'finished'})


# -- queue plumbing -----------------------------------------------------------------------------

@pytest.mark.unit
def test_run_downloader_turns_exceptions_into_failures(env, monkeypatch):
    def boom():
        raise RuntimeError('kaboom')
    monkeypatch.setattr(ddl.pixeldrain, 'PixelDrain', boom)
    result = ddl.run_downloader({'site': 'DDL(GetComics)', 'link_type': 'GC-Pixel', 'id': 'rec1', 'link': 'x', 'issueid': '9', 'remote_filesize': 0})
    assert result == {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Pixel'}


@pytest.mark.unit
def test_run_downloader_rejects_odd_results(env, monkeypatch):
    monkeypatch.setattr(ddl.pixeldrain, 'PixelDrain', lambda: types.SimpleNamespace(ddl_download=lambda *a: {'success': True}))
    result = ddl.run_downloader({'site': 'DDL(GetComics)', 'link_type': 'GC-Pixel', 'id': 'rec1', 'link': 'x', 'issueid': '9', 'remote_filesize': 0})
    assert result['success'] is False


@pytest.mark.unit
def test_folder_condition_checks_each_comic(env):
    folder = env.dir / 'pack'
    folder.mkdir()
    good = io.BytesIO()
    make_zip(good, {'p1.jpg': b'img'})
    (folder / 'a.cbz').write_bytes(good.getvalue())
    assert ddl.check_download_condition({'path': str(folder)})['status'] is True
    (folder / 'b.cbz').write_bytes(b'PK\x03\x04 broken')
    assert ddl.check_download_condition({'path': str(folder)})['status'] is False
    empty = env.dir / 'empty'
    empty.mkdir()
    assert ddl.check_download_condition({'path': str(empty)})['status'] is False


@pytest.mark.unit
def test_recover_interrupted_downloads(env):
    recent = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    old = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime('%Y-%m-%d %H:%M')
    (env.dir / 'part[__9__].cbz').write_bytes(b'x' * 500)
    env.db.rows = [
        {'id': 'a', 'status': 'Downloading', 'updated_date': recent, 'link_type': 'GC-Main', 'filename': 'part[__9__].cbz', 'site': 'DDL(GetComics)'},
        {'id': 'b', 'status': 'Queued', 'updated_date': recent, 'link_type': 'GC-Pixel', 'filename': None, 'site': 'DDL(GetComics)'},
        {'id': 'c', 'status': 'Downloading', 'updated_date': old, 'link_type': 'GC-Main', 'filename': None, 'site': 'DDL(GetComics)'},
    ]
    assert ddl.recover_interrupted_downloads() == 2
    first, second = mylar.DDL_QUEUE.get_nowait(), mylar.DDL_QUEUE.get_nowait()
    assert (first['id'], first['resume']) == ('a', 500)
    assert (second['id'], second['resume']) == ('b', None)
    assert ({'status': 'Queued'}, {'id': 'c'}) in [u[1:] for u in env.db.upserts]


@pytest.mark.unit
def test_recover_disabled_only_resets_status(env):
    env.DDL_AUTORESUME = False
    env.db.rows = [{'id': 'a', 'status': 'Downloading', 'updated_date': '2026-01-01 00:00', 'site': 'DDL(GetComics)'}]
    assert ddl.recover_interrupted_downloads() == 0
    assert mylar.DDL_QUEUE.empty()
    assert env.db.upserts == [('ddl_info', {'status': 'Queued'}, {'id': 'a'})]


@pytest.mark.unit
def test_gc_rate_limit_is_reported_to_the_queue(env):
    s = Session(Resp(429, headers={'Retry-After': '3600'}))
    result = gc(s).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and result['rate_limited'] is True and result['retry_after'] == 3600


@pytest.mark.unit
def test_gc_other_failures_are_not_reported_as_rate_limited(env):
    result = gc(Session(Resp(404))).downloadit('rec1', 'https://dl.example/file.cbz', 'main', issueid='9', link_type='GC-Main')
    assert result['success'] is False and not result.get('rate_limited')
