import itertools
import types

import pytest

import mylar
from mylar import db, helpers, webserve

STORYARC_COLUMNS = ('StoryArcID TEXT, ComicName TEXT, IssueNumber TEXT, SeriesYear TEXT, IssueYEAR TEXT, StoryArc TEXT, TotalIssues TEXT,'
                    ' Status TEXT, inCacheDir TEXT, Location TEXT, IssueArcID TEXT, ReadingOrder INT, IssueID TEXT, ComicID TEXT,'
                    ' ReleaseDate TEXT, IssueDate TEXT, Publisher TEXT, IssuePublisher TEXT, IssueName TEXT, CV_ArcID TEXT,'
                    ' Int_IssueNumber INT, DynamicComicName TEXT, Volume TEXT, Manual TEXT, DateAdded TEXT, DigitalDate TEXT,'
                    ' Type TEXT, Aliases TEXT, ArcImage TEXT, StoreDate TEXT')


@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE storyarcs (%s)' % STORYARC_COLUMNS)
    myDB.action('CREATE TABLE nzblog (IssueID TEXT, NZBName TEXT, SARC TEXT, PROVIDER TEXT, ID TEXT, AltNZBName TEXT, OneOff TEXT)')
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicLocation TEXT, DynamicComicName TEXT, Type TEXT)')
    myDB.action('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT, Status TEXT, IssueDate TEXT, Location TEXT)')
    myDB.action('CREATE TABLE annuals (IssueID TEXT, ComicID TEXT, ReleaseComicID TEXT, Issue_Number TEXT, Status TEXT)')
    myDB.action('CREATE TABLE readlist (IssueID TEXT, ComicName TEXT, Issue_Number TEXT, Status TEXT, IssueDate TEXT, SeriesYear TEXT, ComicID TEXT)')
    yield myDB
    db.close_thread_connections()


def web():
    return object.__new__(webserve.WebInterface)


# -- ids ----------------------------------------------------------------------------------------

@pytest.mark.unit
def test_unique_id_avoids_used_values():
    values = itertools.cycle(['a', 'b', 'c'])
    used = {'a', 'b'}
    assert helpers.unique_id(lambda: next(values), used) == 'c'
    with pytest.raises(RuntimeError):
        helpers.unique_id(lambda: 'a', used, attempts=5)


# -- removing an arc ----------------------------------------------------------------------------

@pytest.mark.unit
def test_removing_arc_only_clears_its_own_history(tmp_db):
    for issueid in ('S123_1111', 'S1234_2222', 'S1235_3333'):
        tmp_db.action('INSERT INTO nzblog (IssueID) VALUES (?)', [issueid])
    tmp_db.action("INSERT INTO storyarcs (StoryArcID, StoryArc, IssueArcID) VALUES ('123', 'Civil War', '123_1111')")
    web().removefromreadlist(StoryArcID='123', ArcName=None)      # no name supplied - used to raise TypeError
    assert sorted(r[0] for r in tmp_db.select('SELECT IssueID FROM nzblog')) == ['S1234_2222', 'S1235_3333']
    assert tmp_db.select('SELECT * FROM storyarcs') == []


# -- ArcWatchlist status handling ---------------------------------------------------------------

@pytest.fixture
def arc_env(tmp_db, monkeypatch, tmp_path):
    cfg = mylar.config.Config('./nothing')
    for k, v in {'STORYARCDIR': False, 'CVINFO': False, 'ANNUALS_ON': False, 'COPY2ARCDIR': False, 'READ2FILENAME': False,
                 'MULTIPLE_DEST_DIRS': None, 'IGNORE_SEARCH_WORDS': [], 'CUSTOM_ISSUE_EXCEPTIONS': []}.items():
        setattr(cfg, k, v)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(helpers, 'arcformat', lambda *a: str(tmp_path / 'arcs'))
    monkeypatch.setattr(helpers, 'spantheyears', lambda *a: '2006')
    monkeypatch.setattr(webserve.WebInterface, 'storyarc_main', lambda self, arcid: {'Have': 0, 'TotalIssues': 0})
    (tmp_path / 'arcs').mkdir()
    return tmp_db


def add_arc_issue(myDB, issuearcid, status, comicname='Frontline', issuenumber='1', dyn='frontline', issueid=None):
    myDB.action('INSERT INTO storyarcs (StoryArcID, StoryArc, ComicName, IssueNumber, IssueArcID, Status, DynamicComicName, ComicID, IssueID, ReadingOrder, Publisher)'
                " VALUES ('77', 'Civil War', ?, ?, ?, ?, ?, '999', ?, 1, 'Marvel')", [comicname, issuenumber, issuearcid, status, dyn, issueid or issuearcid])


def arc_status(myDB, issuearcid):
    return myDB.selectone('SELECT Status FROM storyarcs WHERE IssueArcID=?', [issuearcid]).fetchone()[0]


@pytest.mark.unit
def test_recheck_keeps_wanted_one_offs(arc_env):
    add_arc_issue(arc_env, '77_1', 'Wanted')
    add_arc_issue(arc_env, '77_2', 'Snatched', issuenumber='2')
    add_arc_issue(arc_env, '77_3', None, issuenumber='3')
    web().ArcWatchlist('77')
    assert arc_status(arc_env, '77_1') == 'Wanted'
    assert arc_status(arc_env, '77_2') == 'Snatched'
    assert arc_status(arc_env, '77_3') == 'Skipped'


@pytest.mark.unit
def test_bad_rows_do_not_stop_the_arc(arc_env):
    add_arc_issue(arc_env, '77_1', None, dyn=None, comicname=None)     # missing names used to crash the whole check
    add_arc_issue(arc_env, '77_2', None, issuenumber='2')
    web().ArcWatchlist('77')
    assert arc_status(arc_env, '77_2') == 'Skipped'


@pytest.mark.unit
def test_empty_arc_does_not_crash(arc_env):
    assert web().ArcWatchlist('does-not-exist') is None


@pytest.mark.unit
def test_downloaded_without_location_does_not_crash(arc_env):
    arc_env.action("INSERT INTO comics VALUES ('999', 'Frontline', '2006', '/comics/Frontline', 'frontline', 'Print')")
    arc_env.action("INSERT INTO issues VALUES ('5001', '999', 'Frontline', '1', 'Downloaded', '2006-07-01', NULL)")
    add_arc_issue(arc_env, '77_1', None, issueid='5001')
    web().ArcWatchlist('77')
    assert arc_status(arc_env, '77_1') == 'Downloaded'


# -- reading list import ------------------------------------------------------------------------

@pytest.mark.unit
def test_reading_list_import_keeps_every_book(tmp_db, tmp_path, monkeypatch):
    books = ''.join('<Book Series="Series %s" Number="%s" Volume="2006" Year="2006"/>' % (n, n) for n in range(40))
    cbl = tmp_path / 'list.cbl'
    cbl.write_text('<?xml version="1.0"?><ReadingList><Name>Big Event</Name><Books>%s</Books></ReadingList>' % books)
    # force heavy id collisions - previously each one overwrote an earlier book
    values = (1000 + n // 2 for n in itertools.count())    # every value comes up twice
    monkeypatch.setattr(webserve.random, 'randint', lambda a, b: next(values) if b == 9999 else a)

    class Stop(Exception):
        pass
    real_select = tmp_db.select

    def select(query, args=None):
        if 'GROUP BY ComicName' in query:
            raise Stop()       # stop before the ComicVine lookups that follow
        return real_select(query, args)
    monkeypatch.setattr(db.DBConnection, 'select', lambda self, q, a=None: select(q, a))
    with pytest.raises(Stop):
        web().importReadlist(str(cbl))
    rows = real_select('SELECT IssueArcID, ReadingOrder FROM storyarcs')
    assert len(rows) == 40
    assert len(set(r[0] for r in rows)) == 40


@pytest.mark.unit
def test_reading_list_without_name_is_rejected(tmp_db, tmp_path):
    cbl = tmp_path / 'bad.cbl'
    cbl.write_text('<?xml version="1.0"?><ReadingList><Books><Book Series="X" Number="1"/></Books></ReadingList>')
    assert web().importReadlist(str(cbl)) is None
    assert tmp_db.select('SELECT * FROM storyarcs') == []
