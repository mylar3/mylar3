"""Completed Download Handling for SABnzbd must hand a download that failed during repair or unpack to
Failed Download Handling. SABnzbd's history gives each stage_log entry's actions as a list of messages,
such as ["Repair failed, not enough repair blocks (5 short)"], so the failure has to be found inside them."""
import types

import pytest

import mylar
from mylar import sabnzbd

NZO = 'SABnzbd_nzo_abc123'
NZBINFO = {'nzo_id': NZO, 'issueid': '42', 'comicid': '7', 'download_info': {'id': 'x', 'provider': 'p'}}


@pytest.fixture
def sab(monkeypatch):
    cfg = types.SimpleNamespace(SAB_HOST='http://127.0.0.1:8085', SAB_APIKEY='k', SAB_CATEGORY=None,
                                SAB_VERSION='4.3.3', SAB_VERIFY=False, SAB_MOVING_DELAY=0,
                                SAB_REMOVE_FAILED=False, SAB_REMOVE_COMPLETED=False,
                                FAILED_DOWNLOAD_HANDLING=True)
    monkeypatch.setattr(mylar, 'CONFIG', cfg, raising=False)
    for name in ('fdebug', 'info', 'warn', 'error'):
        monkeypatch.setattr(sabnzbd.logger, name, lambda *a, **k: None)
    return cfg


def history_with(monkeypatch, stage_log):
    slot = {'nzo_id': NZO, 'status': 'Failed', 'script': None, 'nzb_name': 'Batman 001 (2024).nzb',
            'storage': '/Downloads/Complete/comics/Batman 001 (2024)', 'stage_log': stage_log, 'bytes': 1}

    class Reply:
        def json(self):
            return {'history': {'slots': [slot]}}

    monkeypatch.setattr(sabnzbd.requests, 'get', lambda *a, **k: Reply())


@pytest.mark.parametrize('stage_log', [
    [{'name': 'Repair', 'actions': ['Repair failed, not enough repair blocks (5 short)']}],
    [{'name': 'Unpack', 'actions': ['[Batman 001] Unpacking failed, archive requires a password']}],
    [{'name': 'Source', 'actions': ['x.nzb']}, {'name': 'Repair', 'actions': ['Repair failed']}],
])
def test_repair_or_unpack_failure_goes_to_failed_handling(sab, monkeypatch, stage_log):
    history_with(monkeypatch, stage_log)
    found = sabnzbd.SABnzbd(params=None).historycheck(NZBINFO)
    assert found['status'] is True
    assert found['failed'] is True
    assert found['name'] == 'Batman 001 (2024)'
    assert found['location'] == '/Downloads/Complete/comics'
    assert found['issueid'] == '42'


def test_failure_while_moving_is_not_treated_as_a_bad_file(sab, monkeypatch):
    history_with(monkeypatch, [{'name': 'Unpack', 'actions': ['Unpacking failed while moving files']}])
    found = sabnzbd.SABnzbd(params=None).historycheck(NZBINFO)
    assert found == {'status': 'failed_in_sab', 'failed': False}


def test_failed_handling_off_reports_failed_in_sab(sab, monkeypatch):
    sab.FAILED_DOWNLOAD_HANDLING = False
    history_with(monkeypatch, [{'name': 'Repair', 'actions': ['Repair failed']}])
    found = sabnzbd.SABnzbd(params=None).historycheck(NZBINFO)
    assert found == {'status': 'failed_in_sab', 'failed': False}


def test_stage_actions_text_accepts_a_list_or_a_string():
    assert sabnzbd.stage_actions_text({'actions': ['Repair FAILED', 'x']}) == 'repair failed x'
    assert sabnzbd.stage_actions_text({'actions': 'Unpacking failed'}) == 'unpacking failed'
    assert sabnzbd.stage_actions_text({}) == ''
