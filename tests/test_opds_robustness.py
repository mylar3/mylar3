import os
import types
import zipfile

import pytest

import mylar
from mylar import db, opds


@pytest.fixture
def env(monkeypatch, tmp_path):
    grabbag = tmp_path / 'Grabbag'
    grabbag.mkdir()
    cfg = types.SimpleNamespace(OPDS_ENABLE=True, OPDS_PAGESIZE=2, HTTP_ROOT='/', OPDS_ENDPOINT='opds', GRABBAG_DIR=str(grabbag),
                                OPDS_METAINFO=False, ANNUALS_ON=False)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicPublisher TEXT, ComicLocation TEXT, DateAdded TEXT)')
    myDB.action('CREATE TABLE readlist (IssueID TEXT)')
    myDB.action('CREATE TABLE snatched (IssueID TEXT, ComicID TEXT, Status TEXT, DateAdded TEXT)')
    myDB.action('CREATE TABLE issues (IssueID TEXT, ComicID TEXT)')
    myDB.action('CREATE TABLE annuals (IssueID TEXT, ComicID TEXT)')
    myDB.action('CREATE TABLE storyarcs (IssueID TEXT, Location TEXT)')
    cfg.dir = tmp_path
    cfg.grabbag = grabbag
    yield cfg
    db.close_thread_connections()


def make_cbz(path, pages=3):
    with zipfile.ZipFile(path, 'w') as z:
        for n in range(pages):
            z.writestr('p%02d.jpg' % n, b'\xff\xd8\xff')


def run(cmd, **kwargs):
    o = opds.OPDS()
    o.checkParams(cmd=cmd, **kwargs)
    return o


# -- file access --------------------------------------------------------------------------------

@pytest.mark.unit
def test_deliver_file_from_grabbag(env):
    make_cbz(env.grabbag / 'One-Off 001.cbz')
    o = run('deliverFile', file=str(env.grabbag / 'One-Off 001.cbz'), filename='x')
    getattr(o, '_deliverFile')(**o.kwargs)
    assert o.file == os.path.realpath(env.grabbag / 'One-Off 001.cbz')
    assert o.filename == 'One-Off 001.cbz'


@pytest.mark.unit
@pytest.mark.parametrize('target', ['secret', '../secret', 'Grabbag/../secret', 'link', ''])
def test_deliver_file_refuses_anything_else(env, target):
    (env.dir / 'secret').write_text('api_key = hunter2')
    os.symlink(env.dir / 'secret', env.grabbag / 'link')
    path = {'secret': str(env.dir / 'secret'), '../secret': str(env.grabbag) + '/../secret',
            'Grabbag/../secret': str(env.dir / 'Grabbag' / '..' / 'secret'), 'link': str(env.grabbag / 'link'), '': ''}[target]
    o = run('deliverFile', file=path, filename='x')
    o._deliverFile(**o.kwargs)
    assert o.file is None
    assert 'File not available' in o.data


@pytest.mark.unit
def test_deliver_file_with_no_grabbag(env):
    env.GRABBAG_DIR = None
    o = run('deliverFile', file='/etc/passwd', filename='x')
    o._deliverFile(**o.kwargs)
    assert o.file is None


# -- request handling ---------------------------------------------------------------------------

@pytest.mark.unit
def test_unknown_command_is_escaped(env):
    o = run('<x/>&')
    assert o.data == '<feed><error>Unknown command: &lt;x/&gt;&amp;</error></feed>'


@pytest.mark.unit
def test_handler_failure_returns_feed_error(env, monkeypatch):
    o = run('Recent')
    monkeypatch.setattr(o, '_Recent', lambda **kw: 1 / 0)
    assert o.fetchData() == '<feed><error>Unable to complete the request</error></feed>'


@pytest.mark.unit
@pytest.mark.parametrize('value,expected', [('4', 4), ('-3', 0), ('abc', 0), (None, 0)])
def test_index_parsing(value, expected):
    assert opds._index({} if value is None else {'index': value}) == expected


# -- archives -----------------------------------------------------------------------------------

class TrackingArchive:
    closed = 0

    def __init__(self, pages):
        self.pages = pages

    def namelist(self):
        return self.pages

    def open(self, name):
        import io
        return io.BytesIO(b'img')

    def close(self):
        TrackingArchive.closed += 1


@pytest.mark.unit
def test_page_count_handles_corrupt_and_closes(env, monkeypatch):
    bad = env.dir / 'bad.cbz'
    bad.write_bytes(b'not a zip')
    assert opds._page_count(str(bad)) == 0
    monkeypatch.setattr(opds, 'open_archive', lambda p: None)      # what a bad .cbr returns
    assert opds._page_count('x.cbr') == 0
    TrackingArchive.closed = 0
    monkeypatch.setattr(opds, 'open_archive', lambda p: (TrackingArchive(['a.jpg', 'b.jpg', 'notes.txt']), 'is_dir'))
    assert opds._page_count('x.cbz') == 2
    assert TrackingArchive.closed == 1


@pytest.mark.unit
def test_stream_closes_archive_every_page(env, monkeypatch):
    TrackingArchive.closed = 0
    monkeypatch.setattr(opds, 'open_archive', lambda p: (TrackingArchive(['a.jpg', 'b.jpg']), 'is_dir'))
    for page in ('0', '1', '5'):
        o = run('Stream', issueid='1', page=page)
        monkeypatch.setattr(o, '_Issue', lambda **kw: setattr(o, 'file', '/comics/x.cbz'))
        o._Stream(**o.kwargs)
    assert TrackingArchive.closed == 3


@pytest.mark.unit
def test_stream_missing_issue(env, monkeypatch):
    o = run('Stream', issueid='nope', page='0')
    o._Stream(**o.kwargs)
    assert 'Issue Not Found' in o.data


# -- feeds --------------------------------------------------------------------------------------

@pytest.mark.unit
def test_root_without_grabbag(env, monkeypatch):
    env.GRABBAG_DIR = None
    monkeypatch.setattr(mylar.helpers, 'havetotals', lambda: [])
    monkeypatch.setattr(mylar.helpers, 'listStoryArcs', lambda: [])
    o = run('root')
    o._root()
    assert o.data['title'] == 'Mylar OPDS'


@pytest.mark.unit
def test_publishers_paginate_to_publishers(env, monkeypatch):
    myDB = db.DBConnection()
    comics = []
    for n, pub in enumerate(['Image', 'Marvel', 'DC', None]):
        myDB.action('INSERT INTO comics (ComicID, ComicPublisher) VALUES (?, ?)', [str(n), pub])
        comics.append({'ComicPublisher': pub, 'haveissues': 1, 'DateAdded': None if n == 1 else '2026-01-0%s' % (n + 1)})
    monkeypatch.setattr(mylar.helpers, 'havetotals', lambda: comics)
    o = run('Publishers')
    o._Publishers()
    hrefs = [l['href'] for l in o.data['links'] if 'index=' in l['href']]
    assert hrefs and all('cmd=Publishers' in l for l in hrefs)
    assert len(o.data['entries']) == 2


@pytest.mark.unit
def test_recent_skips_deleted_series(env):
    myDB = db.DBConnection()
    myDB.action("INSERT INTO snatched VALUES ('5', 'gone', 'Downloaded', '2026-10-01')")
    o = run('Recent')
    o._Recent()
    assert o.data['entries'] == []
