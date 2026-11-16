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
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: types.SimpleNamespace(select=lambda q, *a: rows if 'issues' in q else []))
    rescans, tagged = [], []
    monkeypatch.setattr(webserve.updater, 'forceRescan', rescans.append)
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/', ANNUALS_ON=False), raising=False)
    monkeypatch.setattr(mylar, 'DATA_DIR', str(data_dir), raising=False)
    monkeypatch.setattr(mylar, 'GLOBAL_MESSAGES', None, raising=False)
    fail = {'b1'}

    def manual_metatag(self, issueid, comicid=None, group=False):
        tagged.append(issueid)
        if issueid not in fail:
            loc = next(r for r in rows if r['IssueID'] == issueid)
            make_cbz(os.path.join(loc['ComicLocation'], loc['Location']), TAGGED)
    monkeypatch.setattr(webserve.WebInterface, 'manual_metatag', manual_metatag)
    return types.SimpleNamespace(rescans=rescans, tagged=tagged, fail=fail, a=a,
                                 progress_file=str(data_dir / 'library_retag.json'))


def new_state(**kw):
    state = {'running': True, 'stop': False, 'stop_reason': None, 'minutes': 0, 'retry_failed': False, 'retag_all': False,
             'total': 0, 'processed': 0, 'tagged': 0, 'skipped': 0, 'skipped_failed': 0, 'failed': 0,
             'remaining': None, 'current': None, 'finished': None}
    state.update(kw)
    return state


def run_batch(**kw):
    state = new_state(**kw)
    webserve.WebInterface()._thread_retag_library(state)
    return state


def progress(library):
    with open(library.progress_file) as fh:
        return json.load(fh)


def test_batch_skips_done_tags_rest_and_counts_failures(library):
    state = run_batch()

    assert library.tagged == ['a2', 'b1']                     # a1 already tagged, pdf ignored
    assert state['total'] == 3
    assert (state['tagged'], state['skipped'], state['failed']) == (1, 1, 1)
    assert library.rescans == ['A']                           # only series where something changed
    assert state['running'] is False and state['finished']
    assert state['remaining'] == 0 and state['stop_reason'] == 'complete'
    saved = progress(library)
    assert sorted(saved['done']) == ['a1', 'a2'] and list(saved['failed']) == ['b1']


def test_next_batch_skips_done_and_failed_without_retagging(library, monkeypatch):
    run_batch()
    library.tagged.clear()
    opened = []
    real = cmtagmylar.tagged_by_current_comictagger
    monkeypatch.setattr(cmtagmylar, 'tagged_by_current_comictagger', lambda p: opened.append(p) or real(p))

    state = run_batch()

    assert library.tagged == []                               # nothing left to do
    assert (state['skipped'], state['skipped_failed']) == (2, 1)
    assert opened == []                                       # done files recognised from the progress file


def test_retry_failed_retries_earlier_failures(library):
    run_batch()
    library.tagged.clear()
    library.fail.clear()                                      # whatever broke b1 is fixed now

    state = run_batch(retry_failed=True)

    assert library.tagged == ['b1']
    assert state['tagged'] == 1
    assert progress(library)['failed'] == {}


def test_changed_file_is_checked_again(library):
    run_batch()
    library.tagged.clear()
    make_cbz(str(library.a / 'A 002.cbz'))                    # replaced by an untagged download
    os.utime(str(library.a / 'A 002.cbz'), (1, 1))

    run_batch()

    assert library.tagged == ['a2']


def test_time_limit_stops_batch_and_next_batch_resumes(library, monkeypatch):
    clock = iter([0, 0, 10 ** 6] + [10 ** 6] * 50)            # deadline passes after the first issue
    monkeypatch.setattr(webserve.time, 'monotonic', lambda: next(clock))

    first = run_batch(minutes=60)
    assert first['stop_reason'] == 'time limit reached'
    assert first['remaining'] == 2

    monkeypatch.setattr(webserve.time, 'monotonic', lambda: 0)
    second = run_batch(minutes=60)
    assert library.tagged == ['a2', 'b1']
    assert second['remaining'] == 0


def test_retag_all_ignores_progress_and_existing_tags(library):
    run_batch()
    library.tagged.clear()
    run_batch(retag_all=True)
    assert library.tagged == ['a1', 'a2', 'b1']


def test_stop_flag(library):
    state = run_batch(stop=True, stop_reason='stop requested')
    assert library.tagged == [] and state['processed'] == 0
    assert 'stop requested' in mylar.GLOBAL_MESSAGES['message']


def test_refuses_real_comicvine_without_force(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://comicvine.gamespot.com/api/'), raising=False)
    started = []
    monkeypatch.setattr(webserve.threading, 'Thread', lambda **kw: types.SimpleNamespace(start=lambda: started.append(kw)))
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': False})

    assert json.loads(webserve.WebInterface().retag_library())['status'] == 'refused'
    assert started == []
    reply = json.loads(webserve.WebInterface().retag_library(force='1', minutes='45'))
    assert reply['status'] == 'started' and reply['minutes'] == 45
    assert len(started) == 1


def test_rejects_bad_minutes(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/'), raising=False)
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': False})
    assert json.loads(webserve.WebInterface().retag_library(minutes='an hour'))['status'] == 'error'


def test_does_not_start_twice(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/'), raising=False)
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': True, 'processed': 5})
    assert json.loads(webserve.WebInterface().retag_library())['status'] == 'already running'


def test_status_reports_overall_progress_when_idle(library, monkeypatch):
    run_batch()
    monkeypatch.setattr(webserve.WebInterface, '_library_retag', {'running': False})
    status = json.loads(webserve.WebInterface().retag_library_status())
    assert (status['done_overall'], status['failed_overall']) == (2, 1)
