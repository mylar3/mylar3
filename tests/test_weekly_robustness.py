import sqlite3
import types

import pytest
import requests

import mylar
from mylar import db, helpers, locg, weeklypull, weeklypullit


class Resp:
    def __init__(self, status=200, data=None, text=None):
        self.status_code = status
        self._data = data
        self.text = text
        self.headers = {}

    def json(self):
        if self._data is None:
            raise ValueError('No JSON object could be decoded')
        return self._data


def row(series='Saga', issue='1', **kw):
    base = {'series': series, 'alias': None, 'issue': issue, 'publisher': 'Image', 'shipdate': '2026-10-14',
            'coverdate': '2026-12-01', 'comicid': '1', 'issueid': '11', 'weeknumber': '41', 'link': None,
            'year': '2026', 'volume': None, 'seriesyear': '2012', 'type': 'Print'}
    base.update(kw)
    return base


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = mylar.config.Config('./nothing')
    for k, v in {'RELEASE_PROVIDER_URL': 'https://pull.example', 'IGNORED_PUBLISHERS': [], 'IGNORE_SEARCH_WORDS': [],
                 'CUSTOM_ISSUE_EXCEPTIONS': [], 'PULL_REFRESH': None, 'CACHE_DIR': str(tmp_path), 'ALT_PULL': 2}.items():
        setattr(cfg, k, v)
    cfg.writeconfig = lambda values=None: None
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'USER_AGENT', 'Mylar3/0.8 (Linux)', raising=False)
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    calls = []
    monkeypatch.setattr(requests, 'get', lambda url, **kw: calls.append(kw) or env.response)
    env.response = Resp(200, [])
    env.calls = calls
    yield env
    db.close_thread_connections()


def weekly_rows(year='2026', week=41):
    return db.DBConnection().select('SELECT COMIC, ISSUE FROM weekly WHERE weeknumber=? AND year=? ORDER BY COMIC', [week, year])


# -- pull-list download -------------------------------------------------------------------------

@pytest.mark.unit
def test_pull_loaded_with_timeout(env):
    env.response = Resp(200, [row(), row('Monstress', 55)])
    assert locg.locg(weeknumber='41', year='2026')['status'] == 'success'
    assert env.calls[0]['timeout']
    assert [tuple(r) for r in weekly_rows()] == [('Monstress', '55'), ('Saga', '1')]


@pytest.mark.unit
def test_week_53_accepted(env):
    env.response = Resp(200, [row(weeknumber='53', year='2028')])
    assert locg.locg(weeknumber='53', year='2028')['status'] == 'success'


@pytest.mark.unit
def test_non_json_reply_keeps_existing_week(env):
    env.response = Resp(200, [row()])
    locg.locg(weeknumber='41', year='2026')
    env.response = Resp(200, None, text='<html>Down for maintenance</html>')
    assert locg.locg(weeknumber='41', year='2026')['status'] == 'failure'
    assert len(weekly_rows()) == 1


@pytest.mark.unit
def test_malformed_rows_skipped(env):
    env.response = Resp(200, [row(), {'series': None}, 'garbage', row('Monstress', issue=None), row('Paper Girls', 3, alias=None)])
    assert locg.locg(weeknumber='41', year='2026')['status'] == 'success'
    assert [r['COMIC'] for r in weekly_rows()] == ['Paper Girls', 'Saga']


# -- pullit -------------------------------------------------------------------------------------

@pytest.mark.unit
def test_previous_week_failure_still_loads_current_week(env, monkeypatch):
    monkeypatch.setattr(helpers, 'weekly_info', lambda *a, **k: {'weeknumber': 41, 'year': 2026, 'prev_weeknumber': 40, 'prev_year': 2026})
    monkeypatch.setattr(weeklypull.time, 'sleep', lambda s: None)
    asked, checked = [], []

    def fake_locg(weeknumber=None, year=None):
        asked.append(weeknumber)
        if weeknumber == 40:
            return {'status': 'failure'}
        return {'status': 'success', 'count': 5, 'weeknumber': weeknumber, 'year': year}
    monkeypatch.setattr(weeklypull.locg, 'locg', fake_locg)
    monkeypatch.setattr(weeklypull, 'new_pullcheck', lambda w, y: checked.append(w))
    assert weeklypull.pullit()['status'] == 'success'
    assert asked == [40, 41] and checked == [41]


@pytest.mark.unit
def test_locked_database_does_not_drop_weekly_table(env, monkeypatch):
    actions = []

    class LockedDB:
        def select(self, *a):
            return [(1,)]

        def selectone(self, *a):
            raise sqlite3.OperationalError('database is locked')

        def action(self, q, *a):
            actions.append(q)
    monkeypatch.setattr(weeklypull.db, 'DBConnection', LockedDB)
    assert weeklypull.pullit() == {'status': 'failure'}
    assert not [q for q in actions if 'DROP' in q]


@pytest.mark.unit
def test_weekly_job_finishes_even_if_pull_fails(env, monkeypatch):
    statuses, future = [], []
    monkeypatch.setattr(weeklypullit.helpers, 'job_management', lambda **kw: statuses.append(kw.get('status')))
    monkeypatch.setattr(weeklypullit.weeklypull, 'pullit', lambda: 1 / 0)
    monkeypatch.setattr(weeklypullit.weeklypull, 'future_check', lambda: future.append(True))
    weeklypullit.Weekly().run()
    assert statuses == ['Running', 'Waiting'] and future == [True]


# -- watchlist matching -------------------------------------------------------------------------

@pytest.mark.unit
def test_series_with_missing_dates_does_not_stop_pull_check(env, monkeypatch):
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicName_Filesafe TEXT, ComicYear TEXT, ComicPublisher TEXT,'
                ' ComicPublished TEXT, LatestDate TEXT, LatestIssue TEXT, Type TEXT, LastUpdated TEXT, ForceContinuing INT,'
                ' AlternateSearch TEXT, DynamicComicName TEXT, Status TEXT)')
    # what a failed add leaves behind: no publish range, no latest date, no dynamic name
    myDB.action("INSERT INTO comics (ComicID, ComicName, Status, ForceContinuing) VALUES ('9', 'Fetch failed, try refreshing. (9)', 'Active', 1)")
    myDB.action("INSERT INTO comics (ComicID, ComicName, ComicPublished, LatestDate, Status, ForceContinuing) VALUES ('8', 'Old', '2001 - 2003', '2003-01-01', 'Active', 0)")
    monkeypatch.setattr(helpers, 'listPull', lambda w, y: [])
    mylar.CONFIG.AUTO_MASS_ADD = False
    weeklypull.new_pullcheck(41, '2026')


# -- week arithmetic ----------------------------------------------------------------------------

@pytest.fixture
def week_cfg(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(WEEKFOLDER_LOC=None, DESTINATION_DIR='/comics', WEEKFOLDER_FORMAT=0))
    monkeypatch.setattr(mylar, 'SCHED_WEEKLY_LAST', None, raising=False)


@pytest.mark.unit
def test_week_53_years(week_cfg):
    info = helpers.weekly_info(week=52, year=2028)
    assert (int(info['next_weeknumber']), int(info['next_year'])) == (53, 2028)
    info = helpers.weekly_info(week=53, year=2028)
    assert int(info['next_year']) == 2029
    info = helpers.weekly_info(week=0, year=2029)
    assert (info['prev_weeknumber'], info['prev_year']) == (53, 2028)


@pytest.mark.unit
def test_normal_years_unchanged(week_cfg):
    info = helpers.weekly_info(week=52, year=2026)
    assert (int(info['next_weeknumber']), int(info['next_year'])) == (0, 2027)
    info = helpers.weekly_info(week=0, year=2027)
    assert (info['prev_weeknumber'], info['prev_year']) == (52, 2026)
    info = helpers.weekly_info(week=41, year=2026)
    assert (info['prev_weeknumber'], int(info['next_weeknumber'])) == (40, 42)
