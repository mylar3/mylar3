import types

import pytest
import requests

import mylar
from mylar import cv

VOLUME_XML = b'<?xml version="1.0"?><response><number_of_total_results>1</number_of_total_results><results><name>Saga</name></results></response>'


@pytest.fixture
def cv_env(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return types.SimpleNamespace(status_code=200, content=VOLUME_XML)

    cfg = types.SimpleNamespace(COMICVINE_API='secretkey', CVAPI_RATE=2, CV_VERIFY=True, CV_ONLY=True, CV_CACHE_TTL=10)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'CVURL', 'https://comicvine.example/api/', raising=False)
    monkeypatch.setattr(mylar, 'CV_HEADERS', {}, raising=False)
    monkeypatch.setattr(requests, 'get', fake_get)
    monkeypatch.setattr(cv.time, 'sleep', lambda s: None)
    cv.invalidate_cache()
    yield cfg, calls
    cv.invalidate_cache()


def _name(dom):
    return dom.getElementsByTagName('name')[0].firstChild.wholeText


@pytest.mark.unit
def test_repeat_request_served_from_cache(cv_env):
    cfg, calls = cv_env
    assert _name(cv.pulldetails('1234', 'comic')) == 'Saga'
    assert _name(cv.pulldetails('1234', 'comic')) == 'Saga'
    assert len(calls) == 1


@pytest.mark.unit
def test_cache_key_excludes_api_key(cv_env):
    cfg, calls = cv_env
    cv.pulldetails('1234', 'comic')
    assert all('secretkey' not in k for k in cv._cache)


@pytest.mark.unit
def test_cache_disabled(cv_env):
    cfg, calls = cv_env
    cfg.CV_CACHE_TTL = 0
    cv.pulldetails('1234', 'comic')
    cv.pulldetails('1234', 'comic')
    assert len(calls) == 2


@pytest.mark.unit
def test_cache_expires(cv_env, monkeypatch):
    cfg, calls = cv_env
    now = [1000.0]
    monkeypatch.setattr(cv.time, 'time', lambda: now[0])
    cv.pulldetails('1234', 'comic')
    now[0] += 11 * 60
    cv.pulldetails('1234', 'comic')
    assert len(calls) == 2


@pytest.mark.unit
def test_invalidate_series_only(cv_env):
    cfg, calls = cv_env
    cv.pulldetails('1234', 'comic')
    cv.pulldetails('12345', 'comic')
    cv.pulldetails('1234', 'issue', None, 0)
    cv.invalidate_cache('1234')
    cv.pulldetails('12345', 'comic')
    assert len(calls) == 3
    cv.pulldetails('1234', 'comic')
    cv.pulldetails('1234', 'issue', None, 0)
    assert len(calls) == 5


@pytest.mark.unit
def test_failed_response_not_cached(cv_env, monkeypatch):
    cfg, calls = cv_env
    monkeypatch.setattr(requests, 'get', lambda url, **kw: calls.append(url) or types.SimpleNamespace(status_code=503, content=VOLUME_XML))
    cv.pulldetails('1234', 'comic')
    cv.pulldetails('1234', 'comic')
    assert len(calls) == 2
