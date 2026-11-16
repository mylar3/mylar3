"""Tests for the whole-library (re)tag job in mylar/webserve.py."""
import json
import os
import types

import pytest

import mylar
from mylar import cmtagmylar, webserve

from .test_cmtagmylar import make_cbz

TAGGED = b'<ComicInfo><Notes>Tagged with ComicTagger 1.6.0b10 on 2026-11-16. [Issue ID 1]</Notes></ComicInfo>'


@pytest.fixture
def library(tmp_path, monkeypatch):
    """Two series on disk plus a fake DB, manual_metatag and rescan."""
    a, b = tmp_path / 'A (2000)', tmp_path / 'B (2001)'
    a.mkdir(), b.mkdir()
    make_cbz(str(a / 'A 001.cbz'), TAGGED)          # already done -> skipped
    make_cbz(str(a / 'A 002.cbz'))                  # untagged -> tagged
    make_cbz(str(b / 'B 001.cbz'))                  # untagged -> manual_metatag fails
    (b / 'B 002.pdf').write_bytes(b'%PDF')         # not taggable -> ignored
    rows = [
        dict(ComicID='A', ComicName='A', ComicYear='2000', ComicLocation=str(a), IssueID='a1', Location='A 001.cbz'),
        dict(ComicID='A', ComicName='A', ComicYear='2000', ComicLocation=str(a), IssueID='a2', Location='A 002.cbz'),
        dict(ComicID='B', ComicName='B', ComicYear='2001', ComicLocation=str(b), IssueID='b1', Location='B 001.cbz'),
        dict(ComicID='B', ComicName='B', ComicYear='2001', ComicLocation=str(b), IssueID='b2', Location='B 002.pdf'),
    ]
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: types.SimpleNamespace(select=lambda q, *a: rows if 'issues' in q else []))
    rescans, tagged = [], []
    monkeypatch.setattr(webserve.updater, 'forceRescan', rescans.append)
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/', ANNUALS_ON=False), raising=False)
    monkeypatch.setattr(mylar, 'GLOBAL_MESSAGES', None, raising=False)

    def manual_metatag(self, issueid, comicid=None, group=False):
        tagged.append(issueid)
        if issueid == 'a2':
            make_cbz(str(a / 'A 002.cbz'), TAGGED)
    monkeypatch.setattr(webserve.WebInterface, 'manual_metatag', manual_metatag)
    return types.SimpleNamespace(rescans=rescans, tagged=tagged, a=a)


def new_state(**kw):
    state = {'running': True, 'stop': False, 'total': 0, 'processed': 0, 'tagged': 0, 'skipped': 0,
             'failed': 0, 'current': None, 'retag_all': False, 'finished': None}
    state.update(kw)
    return state


def test_retag_skips_done_tags_rest_and_counts_failures(library):
    state = new_state()
    webserve.WebInterface()._thread_retag_library(state)

    assert library.tagged == ['a2', 'b1']                     # a1 skipped, pdf ignored
    assert (state['total'], state['processed']) == (3, 3)
    assert (state['tagged'], state['skipped'], state['failed']) == (1, 1, 1)
    assert library.rescans == ['A']                           # only series where something changed
    assert state['running'] is False and state['finished']
    assert '1 failed' in mylar.GLOBAL_MESSAGES['message']


def test_retag_all_ignores_existing_tags(library):
    state = new_state(retag_all=True)
    webserve.WebInterface()._thread_retag_library(state)
    assert library.tagged == ['a1', 'a2', 'b1']


def test_retag_stop_flag(library):
    state = new_state(stop=True)
    webserve.WebInterface()._thread_retag_library(state)
    assert library.tagged == [] and state['processed'] == 0
    assert 'stopped early' in mylar.GLOBAL_MESSAGES['message']


def test_retag_refuses_real_comicvine_without_force(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://comicvine.gamespot.com/api/'), raising=False)
    started = []
    monkeypatch.setattr(webserve.threading, 'Thread', lambda **kw: types.SimpleNamespace(start=lambda: started.append(kw)))
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': False})

    assert json.loads(webserve.WebInterface().retag_library())['status'] == 'refused'
    assert started == []
    assert json.loads(webserve.WebInterface().retag_library(force='1'))['status'] == 'started'
    assert len(started) == 1


def test_retag_does_not_start_twice(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/'), raising=False)
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': True, 'processed': 5})
    assert json.loads(webserve.WebInterface().retag_library())['status'] == 'already running'
