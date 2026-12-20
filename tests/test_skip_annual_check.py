"""With annual integration off, a refresh skips the annual check and its ComicVine calls."""
from types import SimpleNamespace

import pytest

import mylar
from mylar import importer


class _PastAnnuals(Exception):
    pass


def _refresh(monkeypatch, annuals_on):
    """Run updateissuedata up to the annual check; returns the arguments annual_check got (None if not called)."""
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ANNUALS_ON=annuals_on), raising=False)
    calls = []
    monkeypatch.setattr(importer, 'annual_check', lambda *a: calls.append(a) or [])

    def no_cv(*a, **k):
        raise AssertionError('ComicVine called')
    monkeypatch.setattr(importer.cv, 'getComic', no_cv)
    monkeypatch.setattr(importer.mb, 'findComic', no_cv)
    # comicIssues that int() rejects stops updateissuedata right after the annual check
    with pytest.raises(ValueError):
        importer.updateissuedata('123', 'Batman', issued={'issuechoice': []}, comicIssues='stop', SeriesYear='2016',
                                 series_status='Active')
    return calls[0] if calls else None


@pytest.mark.unit
def test_annual_check_skipped_when_integration_is_off(monkeypatch):
    assert _refresh(monkeypatch, annuals_on=False) is None


@pytest.mark.unit
def test_annual_check_runs_when_integration_is_on(monkeypatch):
    args = _refresh(monkeypatch, annuals_on=True)
    assert args is not None and args[0] == 'Batman' and args[2] == '123'
