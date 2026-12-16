import datetime
import os
import json
import queue
import types

import pytest

import mylar
from mylar.downloaders import jdownloader2
from mylar.downloaders.jdownloader2 import JDownloader2, package_folder
from mylar.queues import jd2 as jd2_queue


class FakeJD2Session:
    """Minimal JD2 local API: responses keyed by endpoint."""
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, params=None, timeout=None):
        endpoint = url.split('/', 3)[3]
        self.calls.append((endpoint, {k: json.loads(v) for k, v in dict(params or {}).items()}))
        resp = self.responses[endpoint]
        if isinstance(resp, Exception):
            raise resp
        if callable(resp):
            resp = resp(self.calls[-1][1])
        return types.SimpleNamespace(json=lambda: resp, raise_for_status=lambda: None)


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    c = types.SimpleNamespace(JD2_URL='http://jd2:3128', JD2_DEST_DIR='/jd/downloads', JD2_LOCAL_DIR=str(tmp_path),
                              JD2_STALL_MINUTES=30, POST_PROCESSING=True, DDL_MAIN_COOLDOWN=30, PIXELDRAIN_COOLDOWN=60)
    monkeypatch.setattr(mylar, 'CONFIG', c)
    upserts = []
    fake_db = types.SimpleNamespace(upsert=lambda *a: upserts.append(a), select=lambda *a: [])
    monkeypatch.setattr(jdownloader2.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(jd2_queue.db, 'DBConnection', lambda: fake_db)
    c.upserts = upserts
    c.dir = tmp_path
    return c


def item(**kw):
    base = {'id': 'rec1', 'series': 'Saga', 'year': '2012', 'link': 'https://pixeldrain.com/u/abc', 'link_type': 'GC-Pixel',
            'issueid': '999', 'comicid': '1', 'mainlink': 'https://getcomics.org/x', 'comicinfo': None, 'packinfo': None}
    base.update(kw)
    return base


# -- client -------------------------------------------------------------------------------------

@pytest.mark.unit
def test_submit_unreachable_returns_error(cfg):
    jd = JDownloader2(session=FakeJD2Session({'linkgrabberv2/addLinks': ConnectionError('refused')}))
    result = jd.submit('https://pixeldrain.com/u/abc', 'Saga (2012) - rec1', 'rec1', item())
    assert result['status'] is False and 'refused' in result['error']


@pytest.mark.unit
def test_submit_without_job_id(cfg):
    jd = JDownloader2(session=FakeJD2Session({'linkgrabberv2/addLinks': {'data': {}}}))
    assert jd.submit('https://pixeldrain.com/u/abc', 'pkg', 'rec1', item())['status'] is False


@pytest.mark.unit
def test_submit_sends_single_link_to_package_folder(cfg):
    session = FakeJD2Session({'linkgrabberv2/addLinks': {'data': {'id': 1712345}}})
    jd = JDownloader2(session=session)
    result = jd.submit('https://pixeldrain.com/u/abc', 'Saga (2012) - rec1', 'rec1', item())
    assert result == {'status': True, 'jobid': '1712345', 'payload': {'id': 1712345}}
    query = session.calls[0][1]['query']
    assert query['links'] == 'https://pixeldrain.com/u/abc'
    assert query['destinationFolder'] == '/jd/downloads/Saga (2012) - rec1'
    assert query['overwritePackagizerRules'] is True
    assert cfg.upserts[-1][1]['jd2_job_id'] == '1712345'


@pytest.mark.unit
def test_missing_url_raises(cfg):
    cfg.JD2_URL = None
    with pytest.raises(ValueError):
        JDownloader2()


def states_for(download_links, grabber_links=()):
    jd = JDownloader2(session=FakeJD2Session({'downloadsV2/queryLinks': list(download_links),
                                              'linkgrabberv2/queryLinks': list(grabber_links)}))
    return jd


@pytest.mark.unit
@pytest.mark.parametrize('links,expected', [
    ([{'jobUUID': 1, 'finished': True, 'bytesLoaded': 10, 'bytesTotal': 10, 'status': 'Fertig'}], 'finished'),
    ([{'jobUUID': 1, 'finished': True, 'extractionStatus': 'RUNNING'}], 'waiting'),
    ([{'jobUUID': 1, 'finished': True, 'extractionStatus': 'ERROR_CRC'}], 'failed'),
    ([{'jobUUID': 1, 'running': True, 'bytesLoaded': 5, 'bytesTotal': 10}], 'downloading'),
    ([{'jobUUID': 1, 'skipped': True}], 'failed'),
    ([{'jobUUID': 1, 'status': 'Temporarily unavailable'}], 'waiting'),
    # extraction still queued in JD2 - the archive is not unpacked yet
    ([{'jobUUID': 1, 'finished': True, 'advancedStatus': {'ExtractionStatus': {'id': 'QUEUED'}}}], 'waiting'),
    # auto-extract off: a finished archive stays IDLE and must still be picked up
    ([{'jobUUID': 1, 'finished': True, 'extractionStatus': 'IDLE'}], 'finished'),
    ([{'jobUUID': 1, 'finished': True, 'extractionStatus': 'ERRROR_FILE_NOT_FOUND'}], 'failed'),
    ([{'jobUUID': 1, 'finished': True, 'advancedStatus': {'ExtractionStatus': {'id': 'NOT_ENOUGH_SPACE'}}}], 'failed'),
    # every link dead - fail immediately instead of waiting for the stall timeout
    ([{'jobUUID': 1, 'advancedStatus': {'FinalLinkState': {'id': 'OFFLINE'}}}], 'failed'),
    ([{'jobUUID': 1, 'advancedStatus': {'FinalLinkState': {'id': 'PLUGIN_DEFECT'}}}], 'failed'),
    ([{'jobUUID': 1, 'advancedStatus': {'FinalLinkState': {'id': 'FAILED_FATAL'}}}], 'failed'),
    # one dead mirror while another is still going is not a failure
    ([{'jobUUID': 1, 'advancedStatus': {'FinalLinkState': {'id': 'OFFLINE'}}},
      {'jobUUID': 1, 'running': True, 'bytesLoaded': 1, 'bytesTotal': 2}], 'downloading'),
])
def test_job_states_from_download_list(cfg, links, expected):
    assert states_for(links).job_states(['1'])['1']['state'] == expected


@pytest.mark.unit
def test_job_states_linkgrabber_and_missing(cfg):
    jd = states_for([], [{'jobUUID': 2, 'availability': 'ONLINE'}, {'jobUUID': 3, 'availability': 'OFFLINE'}])
    states = jd.job_states(['2', '3', '4'])
    assert states['2']['state'] == 'linkgrabber'
    assert states['3']['state'] == 'failed'
    assert states['4']['state'] == 'missing'


@pytest.mark.unit
def test_job_states_without_job_uuid_falls_back_per_job(cfg):
    def downloads(params):
        job = params['queryParams']['jobUUIDs']
        return [{'finished': True}] if job == [1] else []
    session = FakeJD2Session({'downloadsV2/queryLinks': downloads, 'linkgrabberv2/queryLinks': []})
    downloads_all = session.responses['downloadsV2/queryLinks']
    session.responses['downloadsV2/queryLinks'] = lambda p: [{'finished': True}] if len(p['queryParams']['jobUUIDs']) > 1 else downloads_all(p)
    states = JDownloader2(session=session).job_states(['1', '2'])
    assert states['1']['state'] == 'finished'
    assert states['2']['state'] == 'missing'


@pytest.mark.unit
@pytest.mark.parametrize('raw,expected', [
    (1712345, '1712345'),
    ([1788210717978, 1788210717982], '1788210717978,1788210717982'),
    ('[1788210717978, 1788210717982, 1788210717984]', '1788210717978,1788210717982,1788210717984'),
    ('1788210717978,1788210717982', '1788210717978,1788210717982'),
])
def test_format_job_id(raw, expected):
    assert jdownloader2.format_job_id(raw) == expected


@pytest.mark.unit
def test_submit_with_multiple_job_ids_stores_them_comma_separated(cfg):
    session = FakeJD2Session({'linkgrabberv2/addLinks': {'data': {'id': [11, 12]}}})
    result = JDownloader2(session=session).submit('https://pixeldrain.com/u/abc', 'pkg', 'rec1', item())
    assert result['jobid'] == '11,12'
    assert cfg.upserts[-1][1]['jd2_job_id'] == '11,12'


@pytest.mark.unit
def test_job_states_multi_uuid_jobs_query_flat_ints_and_aggregate(cfg):
    session = FakeJD2Session({'downloadsV2/queryLinks': [
        {'jobUUID': 11, 'finished': True, 'bytesLoaded': 5, 'bytesTotal': 5},
        {'jobUUID': 12, 'running': True, 'bytesLoaded': 1, 'bytesTotal': 5},
        {'jobUUID': 3, 'finished': True},
    ], 'linkgrabberv2/queryLinks': []})
    states = JDownloader2(session=session).job_states(['[11, 12]', '3'])
    assert session.calls[0][1]['queryParams']['jobUUIDs'] == [11, 12, 3]
    assert states['11,12']['state'] == 'downloading' and states['11,12']['bytesLoaded'] == 6
    assert states['3']['state'] == 'finished'


@pytest.mark.unit
def test_job_states_chunks_large_queries(cfg):
    session = FakeJD2Session({'downloadsV2/queryLinks': [], 'linkgrabberv2/queryLinks': []})
    JDownloader2(session=session).job_states([str(i) for i in range(1, 251)])
    sizes = [len(c[1]['queryParams']['jobUUIDs']) for c in session.calls if c[0] == 'downloadsV2/queryLinks']
    assert sizes == [100, 100, 50]


@pytest.mark.unit
@pytest.mark.parametrize('status,limited', [
    ('Error 429 rate limit reached', True),
    ('Fehler 429', True),
    ('Wait 10m', False),
    (None, False),
])
def test_job_states_flags_rate_limited_hosts(cfg, status, limited):
    states = states_for([{'jobUUID': 1, 'status': status}]).job_states(['1'])
    assert states['1']['state'] == 'waiting' and states['1']['rate_limited'] is limited


@pytest.mark.unit
def test_remove_job_clears_download_list_and_linkgrabber(cfg):
    session = FakeJD2Session({
        'downloadsV2/queryLinks': [{'jobUUID': 11, 'uuid': 501}, {'jobUUID': 99, 'uuid': 502}],
        'linkgrabberv2/queryLinks': [{'jobUUID': 12, 'uuid': 601}],
        'downloadsV2/removeLinks': {'data': ''},
        'linkgrabberv2/removeLinks': {'data': ''},
    })
    assert JDownloader2(session=session).remove_job('11,12') == 2
    removes = {endpoint: params for endpoint, params in session.calls if endpoint.endswith('removeLinks')}
    # another job's link (jobUUID 99) is never removed
    assert removes == {'downloadsV2/removeLinks': {'linkIds': [501], 'packageIds': []},
                       'linkgrabberv2/removeLinks': {'linkIds': [601], 'packageIds': []}}


@pytest.mark.unit
def test_remove_job_skips_links_without_job_uuid(cfg):
    session = FakeJD2Session({'downloadsV2/queryLinks': [{'uuid': 501}], 'linkgrabberv2/queryLinks': []})
    assert JDownloader2(session=session).remove_job('11') == 0
    assert not any(endpoint.endswith('removeLinks') for endpoint, _ in session.calls)


# -- monitor ------------------------------------------------------------------------------------

class FakeClient:
    def __init__(self, submit_result=None, states=None):
        self.submit_result = submit_result or {'status': True, 'jobid': '77'}
        self.states = states or {}
        self.submitted = []
        self.removed = []

    def submit(self, link, package_name, record_id, item):
        self.submitted.append(link)
        return self.submit_result

    def job_states(self, job_ids):
        return {j: self.states.get(j, {'state': 'downloading', 'bytesLoaded': 0}) for j in job_ids}

    def remove_job(self, job_id):
        self.removed.append(job_id)
        return 1


@pytest.fixture
def monitor(cfg, monkeypatch):
    monkeypatch.setattr(mylar, 'DDL_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue(), raising=False)
    retries = []
    jd2_queue.LINK_TYPE_FAILURES.clear()   # shared with the DDL queue - start each test clean
    m = jd2_queue.JD2Monitor(queue.Queue())
    m.next_host_available = True

    def retry(it, failed, mark_failed=True):
        retries.append((it['id'], list(failed)) if mark_failed else (it['id'], list(failed), 'no-fail'))
        return m.next_host_available
    monkeypatch.setattr(jd2_queue, 'retry_next_link', retry)
    monkeypatch.setattr(jd2_queue.getcomics, '_main_cooldown_until', 0)
    monkeypatch.setattr(jd2_queue.pixeldrain, '_cooldown_until', 0)
    # GetComics links resolve to an external host unless a test says otherwise
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: FakeResolver('https://fs1.comicfiles.ru/a.cbz'))
    m.retries = retries
    return m


@pytest.mark.unit
def test_monitor_falls_back_when_jd2_unavailable(monitor, cfg):
    cfg.JD2_URL = None
    monitor.handle(item(jd2_job_id=0))
    fallback = mylar.DDL_QUEUE.get_nowait()
    assert fallback['id'] == 'rec1' and 'jd2_job_id' not in fallback


@pytest.mark.unit
def test_monitor_falls_back_when_submit_fails(monitor):
    monitor.client = FakeClient(submit_result={'status': False, 'jobid': None, 'error': 'boom'})
    monitor.handle(item(jd2_job_id=0))
    assert mylar.DDL_QUEUE.get_nowait()['id'] == 'rec1'
    assert monitor.active == {}


@pytest.mark.unit
def test_monitor_completes_and_post_processes(monitor, cfg):
    monitor.client = FakeClient(states={'77': {'state': 'finished', 'name': 'Saga 001.cbz'}})
    monitor.handle(item(jd2_job_id=0))
    (cfg.dir / 'Saga (2012) - rec1').mkdir()
    monitor.poll()
    pp = mylar.PP_QUEUE.get_nowait()
    assert pp['nzb_folder'] == str(cfg.dir / 'Saga (2012) - rec1')
    assert pp['download_info'] == {'provider': 'JD2', 'id': 'rec1', 'job_id': '77'}
    assert monitor.active == {}


@pytest.mark.unit
def test_monitor_failure_tries_next_host_and_accumulates(monitor):
    monitor.client = FakeClient(states={'77': {'state': 'failed', 'detail': 'link offline'}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    # the retry is re-submitted with the next host, which also fails
    monitor.client.states = {'77': {'state': 'failed', 'detail': 'offline'}}
    monitor.handle(item(jd2_job_id=0, link='https://mega.nz/x', link_type='GC-Mega'))
    monitor.poll()
    assert monitor.retries == [('rec1', ['GC-Pixel']), ('rec1', ['GC-Pixel', 'GC-Mega'])]


@pytest.mark.unit
def test_monitor_missing_job_with_files_on_disk_is_completed(monitor, cfg):
    monitor.client = FakeClient(states={'77': {'state': 'missing'}})
    monitor.handle(item(jd2_job_id=0))
    folder = cfg.dir / 'Saga (2012) - rec1'
    folder.mkdir()
    (folder / 'Saga 001.cbz').write_bytes(b'PK')
    monitor.poll()
    assert mylar.PP_QUEUE.get_nowait()['nzb_folder'] == str(folder)
    assert monitor.retries == []


@pytest.mark.unit
def test_monitor_missing_job_fails_after_grace(monitor, monkeypatch):
    monitor.client = FakeClient(states={'77': {'state': 'missing'}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    assert monitor.retries == [] and '77' in monitor.active
    monitor.missing_since['77'] -= datetime.timedelta(minutes=11)
    monitor.poll()
    assert monitor.retries == [('rec1', ['GC-Pixel'])]


@pytest.mark.unit
def test_monitor_partial_files_not_treated_as_complete(monitor, cfg):
    folder = cfg.dir / 'Saga (2012) - rec1'
    folder.mkdir()
    (folder / 'Saga 001.cbz').write_bytes(b'PK')
    (folder / 'Saga 002.cbz.part').write_bytes(b'PK')
    assert jdownloader2.downloaded_files(str(folder)) == []


@pytest.mark.unit
def test_monitor_stalled_download_fails(monitor):
    monitor.client = FakeClient(states={'77': {'state': 'waiting', 'bytesLoaded': 0, 'detail': 'Wait 10m'}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    assert monitor.retries == []
    loaded, since = monitor.progress['77']
    monitor.progress['77'] = (loaded, since - datetime.timedelta(minutes=31))
    monitor.poll()
    assert monitor.retries == [('rec1', ['GC-Pixel'])]


@pytest.mark.unit
def test_monitor_survives_bad_items(monitor):
    monitor.queue.put({'not': 'an item'})
    monitor.queue.put('exit')
    monitor.run()   # must return on 'exit' rather than die on the bad item


@pytest.mark.unit
def test_monitor_failed_job_is_removed_from_jd2(monitor):
    monitor.client = FakeClient(states={'77': {'state': 'failed', 'detail': 'link offline'}})
    monitor.handle(item(jd2_job_id=0, link='https://mega.nz/x', link_type='GC-Mega'))
    monitor.poll()
    assert monitor.client.removed == ['77']
    assert monitor.retries == [('rec1', ['GC-Mega'])]


@pytest.mark.unit
def test_monitor_rate_limited_job_moves_to_next_host(monitor):
    monitor.client = FakeClient(states={'77': {'state': 'waiting', 'bytesLoaded': 0, 'detail': 'Error 429 rate limit reached',
                                               'rate_limited': True}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    assert monitor.retries == [('rec1', ['GC-Pixel'], 'no-fail')]
    assert monitor.client.removed == ['77'] and monitor.active == {}
    assert jd2_queue.pixeldrain.in_cooldown()
    # if the next host fails too, pixeldrain stays excluded
    monitor.client.states = {'77': {'state': 'failed', 'detail': 'offline'}}
    monitor.handle(item(jd2_job_id=0, link='https://mega.nz/x', link_type='GC-Mega'))
    monitor.poll()
    assert monitor.retries[-1] == ('rec1', ['GC-Pixel', 'GC-Mega'])


@pytest.mark.unit
def test_monitor_rate_limited_without_other_host_is_left_in_jd2(monitor):
    monitor.next_host_available = False
    monitor.client = FakeClient(states={'77': {'state': 'waiting', 'bytesLoaded': 0, 'detail': 'Error 429', 'rate_limited': True}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    monitor.poll()
    # looked for another host once, didn't fail the issue, and kept tracking the job
    assert monitor.retries == [('rec1', ['GC-Pixel'], 'no-fail')]
    assert '77' in monitor.active and monitor.client.removed == []
    # JD2 backs off between attempts, so the usual stall limit is stretched...
    loaded, since = monitor.progress['77']
    monitor.progress['77'] = (loaded, since - datetime.timedelta(minutes=31))
    monitor.poll()
    assert '77' in monitor.active
    # ...but not forever
    monitor.progress['77'] = (loaded, since - datetime.timedelta(minutes=121))
    monitor.poll()
    assert monitor.retries[-1] == ('rec1', ['GC-Pixel']) and monitor.client.removed == ['77']


@pytest.mark.unit
def test_monitor_rate_limited_pixeldrain_starts_its_cooldown(monitor):
    monitor.client = FakeClient(states={'77': {'state': 'waiting', 'bytesLoaded': 0, 'detail': '429', 'rate_limited': True}})
    monitor.handle(item(jd2_job_id=0))
    monitor.poll()
    assert jd2_queue.pixeldrain.in_cooldown() and not jd2_queue.getcomics.main_in_cooldown()


# -- GetComics links are resolved before JD2 sees them (it has no Cloudflare cookies) -----------

class FakeResolver:
    def __init__(self, result):
        self.result = result

    def resolve_link(self, link):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.mark.unit
def test_monitor_resolves_getcomics_link_before_submitting(monitor, monkeypatch):
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: FakeResolver('https://mega.nz/file/abc'))
    monitor.client = FakeClient()
    monitor.handle(item(link='https://getcomics.org/dls/xyz', link_type='GC-Mega', jd2_job_id=0))
    assert monitor.client.submitted == ['https://mega.nz/file/abc']
    assert '77' in monitor.active


@pytest.mark.unit
def test_monitor_downloads_directly_when_file_stays_on_getcomics(monitor, monkeypatch):
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: FakeResolver('https://getcomics.org/files/a.cbz'))
    monitor.client = FakeClient()
    monitor.handle(item(link='https://getcomics.org/dls/xyz', link_type='GC-Main', jd2_job_id=0))
    assert monitor.client.submitted == []
    assert mylar.DDL_QUEUE.get_nowait()['id'] == 'rec1'


@pytest.mark.unit
@pytest.mark.parametrize('link_type', ['GC-Main', 'GC-Mirror'])
def test_monitor_sends_getcomics_server_links_to_builtin_downloader(monitor, monkeypatch, link_type):
    # fsN.comicfiles.ru is Cloudflare protected - JD2 can't get through, so don't even resolve it for JD2
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: pytest.fail('should not resolve'))
    monitor.client = FakeClient()
    monitor.handle(item(link='https://getcomics.org/dls/xyz', link_type=link_type, jd2_job_id=0))
    assert monitor.client.submitted == []
    queued = mylar.DDL_QUEUE.get_nowait()
    assert queued['id'] == 'rec1' and 'jd2_job_id' not in queued


@pytest.mark.unit
def test_monitor_link_resolving_to_comicfiles_goes_to_builtin_downloader(monitor, monkeypatch):
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: FakeResolver('https://fs2.comicfiles.ru/a.cbz'))
    monitor.client = FakeClient()
    monitor.handle(item(link='https://getcomics.org/dls/xyz', link_type='GC-Mega', jd2_job_id=0))
    assert monitor.client.submitted == []
    assert mylar.DDL_QUEUE.get_nowait()['id'] == 'rec1'


@pytest.mark.unit
def test_monitor_unresolvable_getcomics_link_tries_next_host(monitor, monkeypatch):
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    monkeypatch.setattr(jd2_queue.getcomics, 'GC', lambda: FakeResolver(jd2_queue.getcomics.DDLError('Cloudflare challenge')))
    monitor.client = FakeClient()
    monitor.handle(item(link='https://getcomics.org/dls/xyz', link_type='GC-Mega', jd2_job_id=0))
    assert monitor.client.submitted == [] and monitor.client.removed == []
    assert monitor.retries == [('rec1', ['GC-Mega'])]


class FakeResp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self.is_redirect = status in (301, 302, 303, 307, 308) and 'Location' in self.headers

    def close(self):
        pass


@pytest.fixture
def gc(cfg, monkeypatch, tmp_path):
    from mylar import getcomics
    cfg.ENABLE_FLARESOLVERR = True
    cfg.FLARESOLVERR_URL = 'http://flare:8191/v1'
    cfg.ENABLE_PROXY = False
    cfg.JD2_ENABLE = False
    cfg.SECURE_DIR = str(tmp_path)
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.org', raising=False)
    g = getcomics.GC(session_path=str(tmp_path / 'cookies.dat'))
    g.flare_posts = []

    def post(url, json=None, **kw):
        g.flare_posts.append(json['url'])
        body = {'solution': {'cookies': [{'name': 'cf_clearance', 'value': 'v%d' % len(g.flare_posts)}],
                             'userAgent': 'FlareUA', 'url': 'https://pixeldrain.com/u/zz'}}
        return types.SimpleNamespace(status_code=200, json=lambda: body)
    g.session.post = post
    return g


@pytest.mark.unit
def test_resolve_link_follows_redirect_off_getcomics_with_flaresolverr_user_agent(gc):
    seen = []

    def get(url, headers=None, **kw):
        seen.append(headers['User-Agent'])
        return FakeResp(302, {'Location': 'https://mega.nz/file/abc'})
    gc.session.get = get
    assert gc.resolve_link('https://getcomics.org/dls/xyz') == 'https://mega.nz/file/abc'
    assert seen == ['FlareUA']
    saved = json.load(open(gc.session_path))
    assert saved['userAgent'] == 'FlareUA'


@pytest.mark.unit
def test_resolve_link_refreshes_cookies_then_falls_back_to_flaresolverr(gc):
    challenge = FakeResp(403, {'cf-mitigated': 'challenge', 'Server': 'cloudflare'})
    gc.session.get = lambda url, **kw: challenge
    assert gc.resolve_link('https://getcomics.org/dls/xyz') == 'https://pixeldrain.com/u/zz'
    # initial cookies, one refresh, then FlareSolverr follows the link itself
    assert gc.flare_posts == ['https://getcomics.org', 'https://getcomics.org', 'https://getcomics.org/dls/xyz']


@pytest.mark.unit
def test_resolve_link_loads_old_cookie_file_format(gc):
    with open(gc.session_path, 'w') as f:
        json.dump([{'name': 'cf_clearance', 'value': 'old'}], f)
    gc.session.get = lambda url, **kw: FakeResp(302, {'Location': 'https://www.mediafire.com/file/x'})
    assert gc.resolve_link('https://getcomics.org/dls/xyz') == 'https://www.mediafire.com/file/x'
    assert gc.session.cookies.get('cf_clearance') == 'old' and gc.flare_posts == []


@pytest.mark.unit
def test_failed_job_leaves_no_empty_package_folder(monitor, cfg):
    folder = os.path.join(cfg.JD2_LOCAL_DIR, package_folder(item()))
    os.makedirs(folder)
    monitor.client = FakeClient(states={'77': {'state': 'failed', 'detail': 'link offline'}})
    monitor.handle(item(jd2_job_id=0, link='https://mega.nz/x', link_type='GC-Mega'))
    monitor.poll()
    assert not os.path.exists(folder)
    assert os.path.isdir(cfg.JD2_LOCAL_DIR)


@pytest.mark.unit
def test_failed_job_keeps_a_package_folder_with_files(monitor, cfg):
    folder = os.path.join(cfg.JD2_LOCAL_DIR, package_folder(item()))
    os.makedirs(folder)
    open(os.path.join(folder, 'Saga 001 (2012).cbz.part'), 'w').close()
    monitor.client = FakeClient(states={'77': {'state': 'failed', 'detail': 'link offline'}})
    monitor.handle(item(jd2_job_id=0, link='https://mega.nz/x', link_type='GC-Mega'))
    monitor.poll()
    assert os.path.isdir(folder)
