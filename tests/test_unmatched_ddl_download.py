"""A DDL download that matches none of its issues is reported and failed, and packs of another volume aren't grabbed."""
import queue
import types

import pytest

import mylar
from mylar import db, PostProcessor
from mylar.search_filer import pack_years_fit

PACK = 'Black Widow 01-03 (1999)[__528502__]'
GRABBED = '2026-12-05 02:08:53'


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(FAILED_DOWNLOAD_HANDLING=True, FAILED_AUTO=True), raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', queue.Queue(), raising=False)
    myDB = db.DBConnection()
    for sql in ('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT, Status TEXT)',
                'CREATE TABLE annuals (IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT, Status TEXT, Deleted INTEGER)',
                'CREATE TABLE snatched (IssueID TEXT, ComicName TEXT, Issue_Number TEXT, Size INTEGER, DateAdded TEXT, Status TEXT,'
                ' FolderName TEXT, ComicID TEXT, Provider TEXT, Hash TEXT, crc TEXT)',
                'CREATE TABLE nzblog (IssueID TEXT, NZBName TEXT, SARC TEXT, PROVIDER TEXT, ID TEXT, AltNZBName TEXT, OneOff TEXT)',
                'CREATE TABLE failed (ID TEXT, Status TEXT, ComicID TEXT, IssueID TEXT, Provider TEXT, ComicName TEXT,'
                ' Issue_Number TEXT, NZBName TEXT, DateFailed TEXT)'):
        myDB.action(sql)
    # a pack grabbed for #3 marks #1-#3 as Snatched at the same moment; #4 was snatched separately
    for issueid, num, added in (('517825', '1', GRABBED), ('523250', '2', GRABBED), ('528502', '3', GRABBED),
                                ('530000', '4', '2026-12-05 03:00:00')):
        myDB.action("INSERT INTO issues VALUES (?, '88554', 'Black Widow', ?, 'Snatched')", [issueid, num])
        myDB.action("INSERT INTO snatched (IssueID, ComicName, Issue_Number, DateAdded, Status, ComicID, Provider)"
                    " VALUES (?, 'Black Widow', ?, ?, 'Snatched', '88554', 'DDL(GetComics)')", [issueid, num, added])
    myDB.action("INSERT INTO nzblog VALUES ('528502', 'Black.Widow.3.(2016)', NULL, 'DDL(GetComics)', '104078', NULL, NULL)")

    pp = object.__new__(PostProcessor.PostProcessor)
    pp.module = '[POST-PROCESSING]'
    pp.nzb_name = PACK
    pp.nzb_folder = str(tmp_path / PACK)
    pp.issueid = None
    pp.log = ''
    yield types.SimpleNamespace(db=myDB, pp=pp)
    db.close_thread_connections()


def _statuses(env):
    return {r['IssueID']: r['Status'] for r in env.db.select('SELECT IssueID, Status FROM issues')}


def _searched():
    out = []
    while not mylar.SEARCH_QUEUE.empty():
        out.append(mylar.SEARCH_QUEUE.get_nowait()['issueid'])
    return sorted(out)


@pytest.mark.unit
def test_unmatched_pack_is_failed_and_its_issues_searched_again(env):
    assert env.pp.fail_unmatched_download() is True
    assert [tuple(r) for r in env.db.select('SELECT ID, Provider, Status, IssueID FROM failed')] == \
        [('104078', 'DDL(GetComics)', 'Failed', '528502')]
    assert _statuses(env) == {'517825': 'Wanted', '523250': 'Wanted', '528502': 'Wanted', '530000': 'Snatched'}
    assert _searched() == ['517825', '523250', '528502']


@pytest.mark.unit
def test_unmatched_single_issue_uses_the_issueid_it_was_sent_with(env):
    env.pp.nzb_name = 'Black Widow 003 (2016).cbr'
    env.pp.issueid = '528502'
    assert env.pp.fail_unmatched_download() is True
    assert _statuses(env)['528502'] == 'Wanted'


@pytest.mark.unit
def test_without_automatic_handling_the_issues_are_left_for_a_normal_search(env):
    mylar.CONFIG.FAILED_AUTO = False
    assert env.pp.fail_unmatched_download() is True
    assert _statuses(env) == {'517825': 'Wanted', '523250': 'Wanted', '528502': 'Failed', '530000': 'Snatched'}
    assert _searched() == []


@pytest.mark.unit
def test_failed_handling_off_only_reports_it(env):
    mylar.CONFIG.FAILED_DOWNLOAD_HANDLING = False
    assert env.pp.fail_unmatched_download() is False
    assert set(_statuses(env).values()) == {'Snatched'}
    assert 'No issues matched' in env.pp.log


@pytest.mark.unit
def test_download_already_failed_is_not_failed_again(env):
    env.pp.fail_unmatched_download()
    _searched()
    assert env.pp.fail_unmatched_download() is False
    assert _searched() == []


@pytest.mark.unit
def test_name_without_an_issueid_is_only_reported(env):
    env.pp.nzb_name = 'Some Download'
    assert env.pp.fail_unmatched_download() is False
    assert set(_statuses(env).values()) == {'Snatched'}


@pytest.mark.unit
@pytest.mark.parametrize('pack_years, issue_year, series_year, fits', [
    ('1999', '2016', '2016', False),          # Black Widow #1-3 (1999) for Black Widow (2016) #3
    ('2007-2008', '2015', '2015', False),     # Howard the Duck 001-004 (2007-2008) for the 2015 series
    ('1999-2001', '2010', '2008', False),
    ('1999-2001', '2000', '1999', True),
    ('1999-2001', '2002', '1999', True),      # a year either side is allowed
    ('1998', '2004', '1998', True),           # a pack named by its series' start year
    ('2016', '2017', '2016', True),
    (None, '2016', '2016', True),             # no year on the pack - nothing to compare
    ('1999', None, None, True),
])
def test_pack_years_fit(pack_years, issue_year, series_year, fits):
    assert pack_years_fit(pack_years, issue_year, series_year) is fits
