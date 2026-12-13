import os
import queue
import types

import pytest

import mylar
from mylar import db, PostProcessor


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
    myDB.action("INSERT INTO issues VALUES ('460311', '71', 'Deadpool', '32', 'Snatched')")
    myDB.action("INSERT INTO snatched (IssueID, ComicName, Issue_Number, Status, ComicID, Provider)"
                " VALUES ('460311', 'Deadpool', '32', 'Snatched', '71', 'althub')")
    myDB.action("INSERT INTO nzblog VALUES ('460311', 'Deadpool.32.(2014)', NULL, 'althub', 'abc123',"
                " 'DeadpoolVol.30322011DigitalGKing-Empire', NULL)")

    process = tmp_path / 'process'
    folder = process / 'Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)'
    folder.mkdir(parents=True)
    bad = folder / 'Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire).cbr'
    bad.write_bytes(b'\0' * 64)
    pp = object.__new__(PostProcessor.PostProcessor)
    pp.nzb_folder = str(process)
    yield types.SimpleNamespace(db=myDB, pp=pp, bad=str(bad), process=process)
    db.close_thread_connections()


def _status(env):
    return env.db.selectone("SELECT Status FROM issues WHERE IssueID='460311'").fetchone()['Status']


@pytest.mark.unit
def test_download_key_matches_the_stored_alt_name():
    assert PostProcessor.download_key('Fables - The Wolf Among Us 013 (2015) (digital-Empire)') == \
        PostProcessor.download_key('Fables-TheWolfAmongUs0132015digital-Empire')


@pytest.mark.unit
def test_corrupt_snatched_download_is_failed_and_searched_again(env):
    assert env.pp.fail_corrupt_download(env.bad) is True
    failed = env.db.select('SELECT ID, Provider, Status, IssueID FROM failed')
    assert [tuple(r) for r in failed] == [('abc123', 'althub', 'Failed', '460311')]
    assert _status(env) == 'Wanted'
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '460311', 'comicid': '71'}


@pytest.mark.unit
def test_already_failed_download_is_not_failed_again(env):
    env.pp.fail_corrupt_download(env.bad)
    mylar.SEARCH_QUEUE.get_nowait()
    assert env.pp.fail_corrupt_download(env.bad) is False     # the next folder scan finds the same file
    assert mylar.SEARCH_QUEUE.empty()


@pytest.mark.unit
def test_without_automatic_handling_the_issue_is_left_failed(env):
    mylar.CONFIG.FAILED_AUTO = False
    assert env.pp.fail_corrupt_download(env.bad) is True
    assert _status(env) == 'Failed' and mylar.SEARCH_QUEUE.empty()


@pytest.mark.unit
def test_nothing_happens_with_failed_handling_off(env):
    mylar.CONFIG.FAILED_DOWNLOAD_HANDLING = False
    assert env.pp.fail_corrupt_download(env.bad) is False
    assert _status(env) == 'Snatched'


@pytest.mark.unit
def test_unrelated_file_is_not_matched(env):
    other = env.process / 'Saga 001 (2012)' / 'Saga 001 (2012).cbz'
    other.parent.mkdir()
    other.write_bytes(b'\0')
    assert env.pp.fail_corrupt_download(str(other)) is False
    assert _status(env) == 'Snatched'


@pytest.mark.unit
def test_download_that_is_no_longer_snatched_is_not_matched(env):
    env.db.action("UPDATE snatched SET Status='Post-Processed'")
    assert env.pp.fail_corrupt_download(env.bad) is False
    assert _status(env) == 'Snatched'


@pytest.mark.unit
def test_file_directly_in_the_process_folder_matches_on_its_name(env):
    loose = env.process / os.path.basename(env.bad)
    os.rename(env.bad, loose)
    assert env.pp.fail_corrupt_download(str(loose)) is True


# -- downloadFailed API (eg. MacNZB reporting a failed par2 repair) --------------------------------------

def _api_report(env, **kwargs):
    import json
    from mylar import api
    a = api.Api()
    a._downloadFailed(**kwargs)
    return json.loads(a.data)


@pytest.mark.unit
def test_api_failed_download_is_failed_and_searched_again(env):
    reply = _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)', status='failed',
                        message='Repair failed: 50 more recovery blocks are needed than were posted.')
    assert reply == {'success': True, 'data': {'handled': True, 'reason': 'Marked as failed', 'issueid': '460311'}}
    assert _status(env) == 'Wanted'
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '460311', 'comicid': '71'}


@pytest.mark.unit
def test_api_matches_on_the_folder_name_too(env):
    reply = _api_report(env, nzb_name='something-obfuscated', nzb_folder='/x/Incomplete/Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)/')
    assert reply['data']['handled'] is True


@pytest.mark.unit
def test_api_reporting_twice_only_fails_once(env):
    _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)')
    mylar.SEARCH_QUEUE.get_nowait()
    reply = _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)')
    assert reply['data']['handled'] is False and mylar.SEARCH_QUEUE.empty()


@pytest.mark.unit
def test_api_unknown_download_is_not_handled(env):
    reply = _api_report(env, nzb_name='Saga 001 (2012)')
    assert reply['data'] == {'handled': False, 'reason': 'No Snatched download matches that name', 'issueid': None}
    assert _status(env) == 'Snatched'


@pytest.mark.unit
def test_api_incomplete_download_in_the_check_folder_is_left_for_the_scan(env):
    mylar.CONFIG.CHECK_FOLDER = str(env.process)
    reply = _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)', status='incomplete',
                        nzb_folder=os.path.dirname(env.bad))
    assert reply['data']['handled'] is False and _status(env) == 'Snatched'


@pytest.mark.unit
def test_api_incomplete_download_held_back_by_the_client_is_failed(env):
    mylar.CONFIG.CHECK_FOLDER = str(env.process)
    reply = _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)', status='incomplete',
                        nzb_folder='/elsewhere/Incomplete/Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)')
    assert reply['data']['handled'] is True


@pytest.mark.unit
@pytest.mark.parametrize('kwargs, error', [
    ({}, 'Missing parameter: nzb_name'),
    ({'nzb_name': 'x', 'status': 'completed'}, 'Unknown status: completed (expected failed or incomplete)'),
])
def test_api_rejects_bad_requests(env, kwargs, error):
    assert _api_report(env, **kwargs)['error']['message'] == error


@pytest.mark.unit
def test_api_does_nothing_with_failed_handling_off(env):
    mylar.CONFIG.FAILED_DOWNLOAD_HANDLING = False
    reply = _api_report(env, nzb_name='Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)')
    assert reply['data']['handled'] is False and _status(env) == 'Snatched'


# -- retrying a failed blackhole download once with the same NZB -------------------------------------------

DEADPOOL = 'Deadpool Vol. 3 032 (2011) (Digital) (GKing-Empire)'


@pytest.fixture
def retry(env, monkeypatch, tmp_path):
    from mylar import retry_download
    blackhole = tmp_path / 'nzbs'
    blackhole.mkdir()
    monkeypatch.setattr(mylar, 'USE_BLACKHOLE', True)
    mylar.CONFIG.BLACKHOLE_DIR = str(blackhole)
    mylar.CONFIG.CACHE_DIR = str(tmp_path / 'cache')
    mylar.CONFIG.CHECK_FOLDER = str(env.process)
    sent = tmp_path / 'Deadpool.32.(2014).nzb'
    sent.write_text('<nzb/>')
    assert retry_download.keep_sent_nzb(str(sent), sent.name, 'abc123')
    env.blackhole = blackhole
    env.failed_folder = tmp_path / 'process-failed'
    return env


def _failed_rows(env):
    return [tuple(r) for r in env.db.select('SELECT ID, Provider, Status FROM failed')]


@pytest.mark.unit
def test_first_corrupt_download_is_sent_again_and_set_aside(retry):
    assert retry.pp.fail_corrupt_download(retry.bad) is True
    assert os.listdir(retry.blackhole) == ['Deadpool.32.(2014).nzb']
    assert _status(retry) == 'Snatched' and mylar.SEARCH_QUEUE.empty()
    assert _failed_rows(retry) == [('abc123', 'althub', 'Retrysame')]
    # the corrupt file is out of the process folder (and its emptied folder removed), keeping its path
    assert not os.path.exists(retry.bad) and os.listdir(retry.process) == []
    assert (retry.failed_folder / DEADPOOL / (DEADPOOL + '.cbr')).is_file()


@pytest.mark.unit
def test_second_failure_marks_the_download_failed(retry):
    from mylar import retry_download
    retry.pp.fail_corrupt_download(retry.bad)
    # the retried download arrives, and is corrupt again
    again = retry.process / DEADPOOL / (DEADPOOL + '.cbr')
    again.parent.mkdir()
    again.write_bytes(b'\0' * 64)
    assert retry.pp.fail_corrupt_download(str(again)) is True
    assert _failed_rows(retry) == [('abc123', 'althub', 'Failed')]
    assert _status(retry) == 'Wanted'
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '460311', 'comicid': '71'}
    assert retry_download.kept_nzb('abc123') is None
    # both copies are kept, the second with a timestamp
    assert len(list((retry.failed_folder / DEADPOOL).iterdir())) == 2


@pytest.mark.unit
def test_without_a_kept_nzb_it_is_failed_straight_away(retry):
    from mylar import retry_download
    retry_download.discard_kept_nzb('abc123')
    retry.pp.fail_corrupt_download(retry.bad)
    assert _failed_rows(retry) == [('abc123', 'althub', 'Failed')] and _status(retry) == 'Wanted'


@pytest.mark.unit
def test_api_retries_first_then_fails(retry):
    first = _api_report(retry, nzb_name=DEADPOOL, status='failed')
    assert first['data'] == {'handled': True, 'reason': 'Sent to the download client again', 'issueid': '460311'}
    assert os.listdir(retry.blackhole) == ['Deadpool.32.(2014).nzb']
    second = _api_report(retry, nzb_name=DEADPOOL, status='failed')
    assert second['data']['reason'] == 'Marked as failed' and _status(retry) == 'Wanted'


@pytest.mark.unit
def test_api_matches_on_the_nzb_file_name(env):
    reply = _api_report(env, nzb_name='a1b2c3-obfuscated', nzb_file='Deadpool.32.(2014).nzb')
    assert reply['data']['handled'] is True


@pytest.mark.unit
def test_old_kept_nzbs_are_pruned(retry, tmp_path):
    from mylar import retry_download
    folder = retry_download._folder_for('abc123')
    os.utime(folder, (0, 0))
    other = tmp_path / 'other.nzb'
    other.write_text('<nzb/>')
    retry_download.keep_sent_nzb(str(other), other.name, 'zzz')
    assert retry_download.kept_nzb('abc123') is None and retry_download.kept_nzb('zzz')


@pytest.mark.unit
def test_annual_listed_as_its_own_series_and_as_an_annual_is_reset_in_both(env):
    # eg. Nightwing 2024 Annual #1: its own series in issues, and an annual of Nightwing in annuals
    env.db.action("INSERT INTO issues VALUES ('1053531', '157937', 'Nightwing 2024 Annual', '1', 'Snatched')")
    env.db.action("INSERT INTO annuals VALUES ('1053531', '92569', 'Nightwing Annual', '1', 'Snatched', 0)")
    row = {'IssueID': '1053531', 'ComicID': '157937', 'PROVIDER': 'DDL(GetComics)', 'NZBName': 'Nightwing 2024 Annual #1',
           'AltNZBName': None, 'ID': '337254', 'OneOff': None}
    PostProcessor.fail_snatched_download(row, 'matched none of its issues')
    statuses = [env.db.selectone("SELECT Status FROM %s WHERE IssueID='1053531'" % t).fetchone()['Status']
                for t in ('issues', 'annuals')]
    assert statuses == ['Wanted', 'Wanted']
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '1053531', 'comicid': '157937'}


# -- queueIssue API only queues the search --------------------------------------------------------

@pytest.mark.unit
def test_api_queue_issue_queues_without_searching(env, monkeypatch):
    from mylar import api, search

    def no_inline_search(*a, **k):
        raise AssertionError('queueIssue must not search inside the API call')
    monkeypatch.setattr(search, 'searchforissue', no_inline_search)
    env.db.action("UPDATE issues SET Status='Skipped' WHERE IssueID='460311'")
    a = api.Api()
    a._queueIssue(id='460311')
    assert _status(env) == 'Wanted'
    assert mylar.SEARCH_QUEUE.get_nowait() == {'issueid': '460311', 'comicid': '71'}


@pytest.mark.unit
def test_api_queue_issue_unknown_id(env):
    import json
    from mylar import api
    a = api.Api()
    a._queueIssue(id='999999')
    assert json.loads(a.data)['success'] is False
    assert mylar.SEARCH_QUEUE.empty()


# -- issues a DDL pack was grabbed for but didn't contain ------------------------------------------

@pytest.fixture
def pack(env):
    env.db.action('CREATE TABLE ddl_info (ID TEXT, issueid TEXT, updated_date TEXT, status TEXT)')
    env.db.action("INSERT INTO ddl_info VALUES ('73', '451741', '2026-12-08 06:19', 'Completed')")
    # Adventures of Superman (2013): the pack was grabbed for #1-17 but only held #1-11
    for issueid, num, status in (('451741', '1', 'Downloaded'), ('451753', '12', 'Snatched'), ('451754', '13', 'Snatched'),
                                 ('451760', '14', 'Wanted')):
        env.db.action("INSERT INTO issues VALUES (?, '62344', 'Adventures of Superman', ?, ?)", [issueid, num, status])
        env.db.action("INSERT INTO nzblog VALUES (?, 'Adventures.of.Superman.1.(2013)', NULL, 'DDL(GetComics)', '73', NULL, NULL)",
                      [issueid])
    return env


def _issue_status(env, issueid):
    return env.db.selectone('SELECT Status FROM issues WHERE IssueID=?', [issueid]).fetchone()['Status']


@pytest.mark.unit
def test_issues_missing_from_a_pack_are_failed_and_searched_again(pack):
    reset = PostProcessor.reset_unfiled_pack_issues('Adventures of Superman #1 - 51 (2013-2014)[__451741__]')
    assert sorted(reset) == ['451753', '451754']
    assert [_issue_status(pack, i) for i in ('451741', '451753', '451754', '451760')] == \
        ['Downloaded', 'Wanted', 'Wanted', 'Wanted']
    failed = pack.db.select("SELECT ID, Provider, Status FROM failed")
    assert [tuple(r) for r in failed] == [('73', 'DDL(GetComics)', 'Failed')]     # one entry blocks the whole pack
    queued = sorted(mylar.SEARCH_QUEUE.get_nowait()['issueid'] for _ in range(2))
    assert queued == ['451753', '451754'] and mylar.SEARCH_QUEUE.empty()


@pytest.mark.unit
def test_pack_reset_does_nothing_without_a_ddl_grab(pack):
    assert PostProcessor.reset_unfiled_pack_issues('Some Comic 001 (2020)') == []
    assert _issue_status(pack, '451753') == 'Snatched'


@pytest.mark.unit
def test_pack_reset_runs_after_a_clean_ddl_run_only(pack, monkeypatch):
    calls = []
    monkeypatch.setattr(PostProcessor, 'reset_unfiled_pack_issues', lambda name, issueid=None: calls.append(name))
    monkeypatch.setattr(PostProcessor.PostProcessor, '_process', lambda self: None)
    p = object.__new__(PostProcessor.PostProcessor)
    p.nzb_name, p.nzb_folder, p.issueid, p.module, p.log = 'Pack[__451741__]', '/tmp', None, '[PP]', ''
    p.apicall, p._owns_lock, p.valreturn = False, False, []
    p.queue = PostProcessor._ResultQueue(queue.Queue())
    p.ddl, p.failed_files = True, 1
    p.Process()
    assert calls == []                 # a file failed to move - don't blame the pack
    p.failed_files = 0
    p.Process()
    assert calls == ['Pack[__451741__]']
    p.ddl = False
    p.Process()
    assert calls == ['Pack[__451741__]']
