import datetime
import types

import pytest

import mylar
from mylar import db, ddl_misscache, getcomics, rsscheck

DAY = 86400
NOW = datetime.datetime(2026, 11, 29, 12, 0).timestamp()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(mylar, 'GC_URL', 'https://getcomics.example')
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(DDL_MISS_CACHE_DAYS=7, RSS_CHECKINTERVAL=20), raising=False)
    myDB = db.DBConnection()
    for sql in ('CREATE TABLE ddl_misscache (IssueID TEXT UNIQUE, ComicID TEXT, LastSearched REAL, Misses INTEGER)',
                'CREATE TABLE rssdb (Title TEXT UNIQUE, Link TEXT, Pubdate TEXT, Site TEXT, Size TEXT, Issue_Number TEXT, ComicName TEXT)',
                'CREATE TABLE comics (ComicID TEXT UNIQUE, ComicName TEXT)'):
        myDB.action(sql)
    yield myDB
    db.close_thread_connections()


# -- miss cache -----------------------------------------------------------

@pytest.mark.unit
def test_backoff_grows_with_each_miss_and_is_capped(env):
    ddl_misscache.record_miss('100', '7', now=NOW)
    assert ddl_misscache.should_skip('100', now=NOW + DAY - 60)
    assert not ddl_misscache.should_skip('100', now=NOW + DAY + 60)

    ddl_misscache.record_miss('100', '7', now=NOW)
    assert ddl_misscache.should_skip('100', now=NOW + 3 * DAY - 60)
    assert not ddl_misscache.should_skip('100', now=NOW + 3 * DAY + 60)

    for _ in range(5):
        ddl_misscache.record_miss('100', '7', now=NOW)
    assert ddl_misscache.should_skip('100', now=NOW + 7 * DAY - 60)
    assert not ddl_misscache.should_skip('100', now=NOW + 7 * DAY + 60)


@pytest.mark.unit
def test_cap_and_off_switch(env):
    ddl_misscache.record_miss('100', now=NOW)
    ddl_misscache.record_miss('100', now=NOW)
    mylar.CONFIG.DDL_MISS_CACHE_DAYS = 2
    assert not ddl_misscache.should_skip('100', now=NOW + 2 * DAY + 60)
    mylar.CONFIG.DDL_MISS_CACHE_DAYS = 0
    assert not ddl_misscache.should_skip('100', now=NOW + 60)


@pytest.mark.unit
def test_manual_and_new_releases_are_never_skipped(env):
    ddl_misscache.record_miss('100', now=NOW)
    assert not ddl_misscache.should_skip('100', manual=True, now=NOW + 60)
    assert not ddl_misscache.should_skip('100', release_dates=('2026-11-25', None), now=NOW + 60)
    assert ddl_misscache.should_skip('100', release_dates=('2026-10-01', '0000-00-00', None), now=NOW + 60)


@pytest.mark.unit
def test_clear_by_issue_and_by_series(env):
    ddl_misscache.record_miss('100', '7', now=NOW)
    ddl_misscache.record_miss('101', '7', now=NOW)
    ddl_misscache.record_miss('200', '8', now=NOW)
    ddl_misscache.clear(issueid='100')
    assert not ddl_misscache.should_skip('100', now=NOW + 60)
    ddl_misscache.clear(comicid='7')
    assert not ddl_misscache.should_skip('101', now=NOW + 60)
    assert ddl_misscache.should_skip('200', now=NOW + 60)


# -- feed paging ----------------------------------------------------------

def _feed(posts):
    items = ''.join(
        '<item><title>%s</title><link>https://getcomics.example/x-%s/</link>'
        '<guid>https://getcomics.example/?p=%s</guid><pubDate>Sun, 29 Nov 2026 14:00:00 +0000</pubDate>'
        '<description><![CDATA[<p style="text-align: center;"><strong>Year :</strong> 2026 | '
        '<strong>Size :</strong> %s</p>]]></description></item>' % (title, pid, pid, size)
        for pid, title, size in posts)
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % items).encode()


class _Resp:
    def __init__(self, content=b'', status_code=200):
        self.content, self.status_code = content, status_code


@pytest.fixture
def feed(env, monkeypatch):
    pages = {}
    fetched = []

    def get(url, params=None, **kwargs):
        page = (params or {}).get('paged', 1)
        fetched.append((url, page))
        return pages.get(page, _Resp(status_code=404))

    stored = []

    def rssdbupdate(results, count, kind):
        for r in results:
            stored.append(r)
            env.upsert('rssdb', {'Link': r['Link'], 'Site': r['Site'], 'Size': r['Size'], 'Pubdate': r['Pubdate'],
                                 'ComicName': r['Title'].split(' #')[0]}, {'Title': r['Title']})

    monkeypatch.setattr(rsscheck.requests, 'get', get)
    monkeypatch.setattr(rsscheck, 'rssdbupdate', rssdbupdate)
    monkeypatch.setattr(rsscheck.time, 'sleep', lambda s: None)
    return types.SimpleNamespace(pages=pages, fetched=fetched, stored=stored)


@pytest.mark.unit
def test_parse_reads_title_id_and_size():
    rows = rsscheck.parse_ddl_feed(_feed([('412366', 'Capes #13 (2026)', '1.5 GB'), ('9', 'Ghost Pepper #17 (2026)', '- MB')]))
    assert [(r['Link'], r['Title']) for r in rows] == [('412366', 'Capes #13 (2026)'), ('9', 'Ghost Pepper #17 (2026)')]
    assert rows[0]['Size'] == int(1.5 * 1024 ** 3)
    assert rows[1]['Size'] == 0


@pytest.mark.unit
def test_feed_reads_older_pages_until_it_reaches_a_known_post(env, feed):
    env.action("INSERT INTO rssdb (Title, Link, Site) VALUES ('Old #1 (2026)', '50', 'DDL(GetComics)')")
    feed.pages[1] = _Resp(_feed([('60', 'Capes #13 (2026)', '100 MB'), ('59', 'Terminal #5 (2026)', '100 MB')]))
    feed.pages[2] = _Resp(_feed([('51', 'Ghost Pepper #17 (2026)', '100 MB'), ('50', 'Old #1 (2026)', '100 MB')]))
    feed.pages[3] = _Resp(_feed([('40', 'Never Read #1 (2026)', '100 MB')]))
    rsscheck.ddl()
    assert [p for _, p in feed.fetched] == [1, 2]
    assert feed.fetched[0][0] == 'https://getcomics.example/feed/'
    assert {r['Link'] for r in feed.stored} == {'60', '59', '51', '50'}


@pytest.mark.unit
def test_feed_stops_at_page_limit_and_end_of_feed(env, feed):
    for page in range(1, 10):
        feed.pages[page] = _Resp(_feed([(str(1000 - page), 'Series %s #1 (2026)' % page, '10 MB')]))
    rsscheck.ddl()
    assert [p for _, p in feed.fetched] == list(range(1, rsscheck.DDL_FEED_MAX_PAGES + 1))

    feed.fetched.clear()
    feed.pages.clear()
    env.action('DELETE FROM rssdb')
    feed.pages[1] = _Resp(_feed([('1', 'Only #1 (2026)', '10 MB')]))
    rsscheck.ddl()
    assert [p for _, p in feed.fetched] == [1, 2]   # page 2 is a 404: end of feed


@pytest.mark.unit
def test_new_feed_post_clears_the_series_misses(env, feed):
    env.action("INSERT INTO comics VALUES ('7', 'Capes')")
    env.action("INSERT INTO rssdb (Title, Link, Site) VALUES ('Old #1 (2026)', '50', 'DDL(GetComics)')")
    ddl_misscache.record_miss('100', '7', now=NOW)
    ddl_misscache.record_miss('200', '8', now=NOW)
    feed.pages[1] = _Resp(_feed([('60', 'Capes #13 (2026)', '100 MB'), ('50', 'Old #1 (2026)', '100 MB')]))
    rsscheck.ddl()
    assert not ddl_misscache.should_skip('100', now=NOW + 60)
    assert ddl_misscache.should_skip('200', now=NOW + 60)


# -- GetComics search completeness -----------------------------------------

class _Session:
    def __init__(self, status):
        self.status = status

    def get(self, url, **kwargs):
        return types.SimpleNamespace(status_code=self.status, text='<html></html>')


def _gc(monkeypatch, status):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0), raising=False)
    monkeypatch.setattr(getcomics.mylar.search, 'check_time', lambda lastrun: 999, raising=False)
    monkeypatch.setattr(getcomics.mylar.search, 'last_run_check', lambda write=None: None, raising=False)
    monkeypatch.setattr(getcomics.time, 'sleep', lambda s: None)

    class Filer:
        def check_for_first_result(self, results, is_info, prefer_pack=False):
            for _ in results:
                pass
            return None

    monkeypatch.setattr(getcomics.search_filer, 'search_check', Filer)
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.session = _Session(status)
    gc.url = mylar.GC_URL
    gc.headers = {}
    gc.query = {'comicname': 'Capes', 'issue': '13', 'year': '2026'}
    gc.search_format = ['%s #%s']
    gc.provider_stat = {'lastrun': 0, 'hits': 0}
    gc.issueid = gc.comicid = None
    gc.cookie_receipt = lambda *a, **k: None
    gc.parse_search_result = lambda html, status: ([], None)
    return gc


@pytest.mark.unit
def test_clean_empty_search_counts_as_complete(monkeypatch):
    gc = _gc(monkeypatch, 200)
    assert gc.search(is_info={'chktpb': 0}) == []
    assert gc.search_complete is True


@pytest.mark.unit
def test_refused_search_page_is_not_complete(monkeypatch):
    gc = _gc(monkeypatch, 403)
    assert gc.search(is_info={'chktpb': 0}) == []
    assert gc.search_complete is False
