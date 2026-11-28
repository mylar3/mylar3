import json
import os
import time

import pytest
import requests

import mylar
from mylar import cv

LISTING = {'publishers': [{'Marvel': [{'name': 'Epic', 'publication_run': '1982 - 1996'}]}]}


class FakeResponse:
    def __init__(self, data=None, error=None):
        self.data = data
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class Calls(list):
    state = None


@pytest.fixture
def fetches(monkeypatch):
    calls = Calls()
    state = {'response': FakeResponse(LISTING)}

    def get(url, **kw):
        calls.append(url)
        if isinstance(state['response'], Exception):
            raise state['response']
        return state['response']
    monkeypatch.setattr(mylar.requests, 'get', get)
    calls.state = state
    return calls


def _write(path, data, age=0):
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    if age:
        old = time.time() - age
        os.utime(path, (old, old))


@pytest.mark.unit
def test_missing_file_is_downloaded_and_saved(tmp_path, fetches):
    path = tmp_path / 'imprints.json'
    assert mylar.load_publisher_imprints(str(path)) == LISTING
    assert fetches == [mylar.IMPRINTS_URL]
    assert json.loads(path.read_text()) == LISTING


@pytest.mark.unit
def test_empty_file_is_downloaded(tmp_path, fetches):
    path = tmp_path / 'imprints.json'
    _write(path, '')
    assert mylar.load_publisher_imprints(str(path)) == LISTING
    assert len(fetches) == 1


@pytest.mark.unit
def test_fresh_file_is_used_without_downloading(tmp_path, fetches):
    path = tmp_path / 'imprints.json'
    _write(path, LISTING)
    assert mylar.load_publisher_imprints(str(path)) == LISTING
    assert fetches == []


@pytest.mark.unit
def test_corrupt_fresh_file_is_downloaded_again(tmp_path, fetches):
    path = tmp_path / 'imprints.json'
    _write(path, '{not json')
    assert mylar.load_publisher_imprints(str(path)) == LISTING
    assert len(fetches) == 1


@pytest.mark.unit
def test_stale_file_is_kept_when_the_refresh_fails(tmp_path, fetches):
    path = tmp_path / 'imprints.json'
    _write(path, LISTING, age=mylar.IMPRINTS_MAX_AGE + 60)
    fetches.state['response'] = requests.exceptions.ConnectionError('offline')
    assert mylar.load_publisher_imprints(str(path)) == LISTING
    assert len(fetches) == 1


@pytest.mark.unit
@pytest.mark.parametrize('response', [
    requests.exceptions.ConnectionError('offline'),
    FakeResponse(error=requests.exceptions.HTTPError('404')),
    FakeResponse(ValueError('not json')),
    FakeResponse({'unexpected': True}),
])
def test_no_listing_when_nothing_can_be_loaded(tmp_path, fetches, response):
    path = tmp_path / 'imprints.json'
    fetches.state['response'] = response
    assert mylar.load_publisher_imprints(str(path)) is None
    assert not path.exists()     # a bad download isn't saved


@pytest.mark.unit
def test_imprint_lookup_without_a_listing_keeps_the_publisher(monkeypatch):
    monkeypatch.setattr(mylar, 'PUBLISHER_IMPRINTS', None)
    errors = []
    monkeypatch.setattr(cv.logger, 'error', lambda msg, *a: errors.append(msg))
    comic = cv.get_imprint_volume_and_booktype(True, '1990', 'Marvel', None, None, None)
    assert comic['ComicPublisher'] == 'Marvel' and comic['PublisherImprint'] is None
    assert errors == []
