import hashlib
import json
import types

import pytest

import mylar
from mylar.downloaders import pixeldrain

CONTENT = b'PK\x03\x04' + b'comic-data' * 1000


class FakeResponse:
    def __init__(self, status=200, body=b'', headers=None, url='', history=()):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}
        self.url = url
        self.history = list(history)

    def json(self):
        return json.loads(self.content)

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    """Routes GETs to handlers keyed by URL substring; records every request."""
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.headers = {}
        self.auth = None
        self.proxies = {}

    def get(self, url, headers=None, **kwargs):
        self.calls.append((url, headers or {}))
        for key, handler in self.routes.items():
            if key in url:
                return handler(url, headers or {}) if callable(handler) else handler
        raise AssertionError('unexpected request %s' % url)


def info(size=len(CONTENT), sha=None, availability='', can_download=True, name='Saga 001 (2012).cbz'):
    body = {'id': 'abc123', 'name': name, 'size': size, 'availability': availability, 'can_download': can_download}
    if sha is not None:
        body['hash_sha256'] = sha
    return FakeResponse(200, body)


@pytest.fixture
def pd(monkeypatch, tmp_path):
    cfg = types.SimpleNamespace(DDL_LOCATION=str(tmp_path), PIXELDRAIN_API_KEY=None, PIXELDRAIN_COOLDOWN=60, ENABLE_PROXY=False)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(pixeldrain, '_cooldown_until', 0)
    monkeypatch.setattr(pixeldrain.time, 'sleep', lambda s: None)
    upserts = []
    monkeypatch.setattr(pixeldrain.db, 'DBConnection', lambda: types.SimpleNamespace(upsert=lambda *a: upserts.append(a)))

    def make(routes):
        obj = pixeldrain.PixelDrain()
        obj.session = FakeSession(routes)
        return obj
    make.cfg = cfg
    make.dir = tmp_path
    return make


@pytest.mark.unit
@pytest.mark.parametrize('url,expected', [
    ('https://pixeldrain.com/u/abc123', ('file', 'abc123')),
    ('https://pixeldrain.com/u/abc123?download', ('file', 'abc123')),
    ('https://pixeldrain.com/l/List_9', ('list', 'List_9')),
    ('https://pixeldrain.com/api/file/abc123', ('file', 'abc123')),
    ('https://pixeldrain.net/u/abc123', ('file', 'abc123')),
    ('https://getcomics.org/dlds/xyz', None),
    (None, None),
])
def test_parse_link(url, expected):
    assert pixeldrain.parse_link(url) == expected


@pytest.mark.unit
def test_api_key_uses_basic_auth(pd):
    pd.cfg.PIXELDRAIN_API_KEY = 'key123'
    obj = pixeldrain.PixelDrain()
    assert obj.session.auth == ('', 'key123')


@pytest.mark.unit
def test_download_verified(pd):
    sha = hashlib.sha256(CONTENT).hexdigest()
    obj = pd({'/info': info(sha=sha), '/api/file/abc123': FakeResponse(200, CONTENT, {'Content-Type': 'application/octet-stream'})})
    result = obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')
    assert result['success'] is True
    assert result['filename'] == 'Saga 001 (2012)[__999__].cbz'
    assert (pd.dir / result['filename']).read_bytes() == CONTENT


@pytest.mark.unit
def test_resolves_getcomics_redirect(pd):
    redirect = FakeResponse(200, b'', url='https://pixeldrain.com/u/abc123',
                            history=[FakeResponse(302, headers={'Location': 'https://pixeldrain.com/u/abc123'})])
    obj = pd({'getcomics': redirect, '/info': info(), '/api/file/abc123': FakeResponse(200, CONTENT)})
    assert obj.ddl_download('https://getcomics.org/dlds/xyz', 'rec1', '999')['success'] is True


@pytest.mark.unit
def test_hash_mismatch_removes_file(pd):
    obj = pd({'/info': info(sha='0' * 64), '/api/file/abc123': FakeResponse(200, CONTENT)})
    result = obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')
    assert result == {'success': False, 'filename': None, 'path': None, 'link_type_failure': 'GC-Pixel'}
    assert list(pd.dir.iterdir()) == []


@pytest.mark.unit
def test_error_body_not_saved_as_comic(pd):
    obj = pd({'/info': info(), '/api/file/abc123': FakeResponse(403, {'success': False, 'value': 'file_rate_limited_captcha_required'},
                                                                 {'Content-Type': 'application/json'})})
    assert obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')['success'] is False
    assert list(pd.dir.iterdir()) == []
    assert pixeldrain.in_cooldown()


@pytest.mark.unit
@pytest.mark.parametrize('availability,cooldown', [
    ('file_rate_limited_captcha_required', True),
    ('ip_download_limited_captcha_required', True),
    ('virus_detected_captcha_required', True),
    ('file_takedown', False),
])
def test_unavailable_file_not_downloaded(pd, availability, cooldown):
    obj = pd({'/info': info(availability=availability)})
    assert obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')['success'] is False
    assert all('/info' in url for url, _ in obj.session.calls)
    assert pixeldrain.in_cooldown() is cooldown


@pytest.mark.unit
def test_can_download_false(pd):
    obj = pd({'/info': info(can_download=False)})
    assert obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')['success'] is False


@pytest.mark.unit
def test_cooldown_disabled(pd):
    pd.cfg.PIXELDRAIN_COOLDOWN = 0
    obj = pd({'/info': FakeResponse(429, {})})
    obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')
    assert not pixeldrain.in_cooldown()


@pytest.mark.unit
def test_resume_after_interruption(pd):
    attempts = []

    def file_route(url, headers):
        attempts.append(headers.get('Range'))
        if len(attempts) == 1:
            return FakeResponse(200, CONTENT[:4000])         # connection drops part way
        start = int(headers['Range'].split('=')[1].rstrip('-'))
        return FakeResponse(206, CONTENT[start:])

    obj = pd({'/info': info(), '/api/file/abc123': file_route})
    result = obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')
    assert result['success'] is True
    assert attempts == [None, 'bytes=4000-']
    assert (pd.dir / result['filename']).read_bytes() == CONTENT


@pytest.mark.unit
def test_server_ignoring_range_restarts(pd):
    attempts = []

    def file_route(url, headers):
        attempts.append(headers.get('Range'))
        return FakeResponse(200, CONTENT[:10] if len(attempts) == 1 else CONTENT)

    obj = pd({'/info': info(), '/api/file/abc123': file_route})
    result = obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')
    assert result['success'] is True
    assert (pd.dir / result['filename']).read_bytes() == CONTENT


@pytest.mark.unit
def test_gives_up_after_attempts(pd):
    obj = pd({'/info': info(), '/api/file/abc123': FakeResponse(200, CONTENT[:10])})
    assert obj.ddl_download('https://pixeldrain.com/u/abc123', 'rec1', '999')['success'] is False
    assert list(pd.dir.iterdir()) == []


@pytest.mark.unit
def test_list_download(pd):
    listing = FakeResponse(200, {'title': 'Saga Pack', 'files': [{'id': 'f1', 'size': 3}, {'id': 'f2', 'size': 4}]})
    files = {'f1': b'one', 'f2': b'four'}

    def info_route(url, headers):
        fid = url.split('/file/')[1].split('/')[0]
        return FakeResponse(200, {'id': fid, 'name': 'Saga %s.cbz' % fid, 'size': len(files[fid]), 'availability': '', 'can_download': True})

    def file_route(url, headers):
        return FakeResponse(200, files[url.rsplit('/', 1)[1]])

    obj = pd({'/api/list/': listing, '/info': info_route, '/api/file/': file_route})
    result = obj.ddl_download('https://pixeldrain.com/l/LST', 'rec1', '999')
    assert result['success'] is True and result['filename'] is None
    folder = pd.dir / 'Saga Pack[__999__]'
    assert result['path'] == str(folder)
    assert sorted(p.name for p in folder.iterdir()) == ['Saga f1.cbz', 'Saga f2.cbz']


@pytest.mark.unit
def test_cooldown_prefers_other_hosts(pd):
    from mylar import getcomics
    links = [{'site': 'pixeldrain'}, {'site': 'mega'}]
    sites = ['normal:pixeldrain', 'normal:mega']
    new_links, new_sites, positions = getcomics.drop_pixeldrain_if_alternatives(links, sites, {'normal:pixeldrain': 0, 'normal:mega': 1})
    assert new_sites == ['normal:mega'] and positions == {'normal:mega': 0} and new_links == [{'site': 'mega'}]
    # pixeldrain is the only host - keep it
    only = getcomics.drop_pixeldrain_if_alternatives([links[0]], ['normal:pixeldrain'], {'normal:pixeldrain': 0})
    assert only[1] == ['normal:pixeldrain']


@pytest.mark.unit
def test_main_cooldown_prefers_other_hosts(pd, monkeypatch):
    from mylar import getcomics
    pd_cfg = mylar.CONFIG
    pd_cfg.DDL_MAIN_COOLDOWN = 30
    monkeypatch.setattr(getcomics, '_main_cooldown_until', 0)
    assert not getcomics.main_in_cooldown()
    getcomics.start_main_cooldown('HTTP 429')
    assert getcomics.main_in_cooldown()
    links = [{'site': 'download now'}, {'site': 'mirror download'}, {'site': 'mega'}]
    sites = ['HD-Digital:download now', 'HD-Digital:mirror download', 'HD-Digital:mega']
    new_links, new_sites, positions = getcomics.drop_main_if_alternatives(links, sites, {s: n for n, s in enumerate(sites)})
    assert new_sites == ['HD-Digital:mega'] and positions == {'HD-Digital:mega': 0}
    # main is the only host - keep it
    only = getcomics.drop_main_if_alternatives(links[:2], sites[:2], {})
    assert only[1] == sites[:2]


@pytest.mark.unit
def test_main_cooldown_disabled(pd, monkeypatch):
    from mylar import getcomics
    mylar.CONFIG.DDL_MAIN_COOLDOWN = 0
    monkeypatch.setattr(getcomics, '_main_cooldown_until', 0)
    getcomics.start_main_cooldown('HTTP 429')
    assert not getcomics.main_in_cooldown()
