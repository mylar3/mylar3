"""Ended series are refreshed from ComicVine less often (REFRESH_CACHE_ENDED) than running ones."""
import datetime
from types import SimpleNamespace

import pytest

import mylar
from mylar import updater

TODAY = datetime.date(2026, 12, 20)


def _row(latest='2026-12-01', published='January 2024 - Present', force=0, new=0, updated_days_ago=10, cid='1'):
    updated = (datetime.datetime.now() - datetime.timedelta(days=updated_days_ago)).strftime('%Y-%m-%d %H:%M:%S')
    return {'LatestDate': latest, 'ComicPublished': published, 'ForceContinuing': force, 'NewPublish': new,
            'LastUpdated': updated, 'ComicID': cid, 'ComicName': 'Series %s' % cid, 'ComicYear': '2024',
            'Corrected_SeriesYear': None, 'Corrected_Type': None, 'Status': 'Active'}


@pytest.fixture
def config(monkeypatch):
    cfg = SimpleNamespace(REFRESH_CACHE=7, REFRESH_CACHE_ENDED=60, UPDATE_ENDED=False, CV_ONLY=False)
    monkeypatch.setattr(mylar, 'CONFIG', cfg, raising=False)
    monkeypatch.setattr(mylar, 'IMPORTLOCK', False, raising=False)
    return cfg


@pytest.mark.unit
@pytest.mark.parametrize('row, status', [
    (dict(latest='2026-12-01'), 'Continuing'),                                   # running, recent issue
    (dict(latest='2026-08-01'), 'Ended'),                                        # "Present" but quiet for months
    (dict(latest='2026-08-01', new=1), 'Continuing'),                            # newly announced issue
    (dict(latest='2019-05-01', published='March 2016 - May 2019'), 'Ended'),
    (dict(latest='2019-05-01', published='March 2016 - May 2019', force=1), 'Continuing'),
    (dict(latest=None), 'Loading'),
    (dict(published=''), 'Unknown'),
    (dict(latest='0000-00-00'), 'Unknown'),                                      # not a date: refresh as normal
])
def test_series_recent_status(row, status):
    assert updater.series_recent_status(_row(**row), TODAY) == status


@pytest.mark.unit
def test_refresh_interval(config):
    assert updater.refresh_interval_hours(_row(latest='2026-12-01'), TODAY) == 7 * 24
    assert updater.refresh_interval_hours(_row(published='2016 - 2019', latest='2019-05-01'), TODAY) == 60 * 24
    assert updater.refresh_interval_hours(_row(latest=None), TODAY) == 7 * 24


@pytest.mark.unit
@pytest.mark.parametrize('ended_days', [0, 7, 3])
def test_ended_setting_off_or_shorter_keeps_refresh_cache(config, ended_days):
    config.REFRESH_CACHE_ENDED = ended_days
    assert updater.refresh_interval_hours(_row(published='2016 - 2019', latest='2019-05-01'), TODAY) == 7 * 24


class _Refreshed(Exception):
    pass


def _run_scheduled(monkeypatch, rows):
    """Run dbUpdate's scheduled pass over rows; returns the ComicID it went on to refresh (or None)."""
    class FakeDB:
        def select(self, sql, args=None):
            return [dict(r) for r in rows]

        def selectone(self, sql, args=None):
            raise _Refreshed(args[0])
    monkeypatch.setattr(updater.db, 'DBConnection', FakeDB)
    try:
        updater.dbUpdate(sched=True)
    except _Refreshed as e:
        return e.args[0]
    return None


@pytest.mark.unit
def test_scheduled_refresh_skips_ended_series_refreshed_within_the_ended_interval(config, monkeypatch):
    ended = _row(published='2016 - 2019', latest='2019-05-01', updated_days_ago=10, cid='ended')
    running = _row(updated_days_ago=10, cid='running')
    assert _run_scheduled(monkeypatch, [ended, running]) == 'running'


@pytest.mark.unit
def test_scheduled_refresh_refreshes_ended_series_after_the_ended_interval(config, monkeypatch):
    ended = _row(published='2016 - 2019', latest='2019-05-01', updated_days_ago=61, cid='ended')
    assert _run_scheduled(monkeypatch, [ended]) == 'ended'


@pytest.mark.unit
def test_scheduled_refresh_with_the_setting_off_refreshes_weekly(config, monkeypatch):
    config.REFRESH_CACHE_ENDED = 0
    ended = _row(published='2016 - 2019', latest='2019-05-01', updated_days_ago=10, cid='ended')
    assert _run_scheduled(monkeypatch, [ended]) == 'ended'
