import importlib.util
import io
import json
import os
import urllib.parse

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), '..', 'post-processing', 'macnzb', 'MacNZBToMylar.py')


@pytest.fixture
def script(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('macnzb_to_mylar', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # run as though the script (and its config) lived in tmp_path
    monkeypatch.setattr(mod, '__file__', str(tmp_path / 'MacNZBToMylar.py'))
    (tmp_path / 'autoProcessComics.cfg').write_text('[Mylar]\nhost=localhost\nport=8090\napikey=k123\nweb_root=mylar\nssl=0\n')
    return mod


class Opener:
    def __init__(self, reply):
        self.reply = reply
        self.urls = []

    def __call__(self, url, timeout=None):
        self.urls.append(url)
        if isinstance(self.reply, Exception):
            raise self.reply
        return io.BytesIO(json.dumps(self.reply).encode())


def _env(status, name='Deadpool 027 (2014) (Digital) (Nahga-Empire)', message='Repair failed'):
    return {'MACNZB_STATUS': status, 'MACNZB_NAME': name, 'MACNZB_MESSAGE': message,
            'MACNZB_DIRECTORY': '/Users/x/Downloads/MacNZB/Incomplete/%s/' % name}


@pytest.mark.unit
def test_failed_job_is_reported_to_mylar(script):
    opener = Opener({'success': True, 'data': {'handled': True, 'reason': 'Marked as failed', 'issueid': '1'}})
    assert script.main(_env('failed'), [], opener) == 0
    (url,) = opener.urls
    base, query = url.split('?', 1)
    assert base == 'http://localhost:8090/mylar/api'
    params = dict(urllib.parse.parse_qsl(query))
    assert params == {'cmd': 'downloadFailed', 'apikey': 'k123', 'nzb_name': 'Deadpool 027 (2014) (Digital) (Nahga-Empire)',
                      'nzb_folder': '/Users/x/Downloads/MacNZB/Incomplete/Deadpool 027 (2014) (Digital) (Nahga-Empire)/',
                      'status': 'failed', 'message': 'Repair failed'}


@pytest.mark.unit
def test_completed_job_is_left_to_the_folder_monitor(script):
    opener = Opener({'success': True})
    assert script.main(_env('completed'), [], opener) == 0
    assert opener.urls == []


@pytest.mark.unit
def test_arguments_are_used_without_environment(script):
    opener = Opener({'success': True, 'data': {'handled': False, 'reason': 'No Snatched download matches that name'}})
    assert script.main({}, ['/dl/Saga 001', 'Saga 001', 'incomplete'], opener) == 0
    params = dict(urllib.parse.parse_qsl(opener.urls[0].split('?', 1)[1]))
    assert (params['nzb_name'], params['nzb_folder'], params['status']) == ('Saga 001', '/dl/Saga 001', 'incomplete')


@pytest.mark.unit
@pytest.mark.parametrize('reply', [OSError('connection refused'), {'success': False, 'error': {'message': 'Incorrect API key'}}])
def test_errors_exit_non_zero(script, reply):
    assert script.main(_env('failed'), [], Opener(reply)) == 1


@pytest.mark.unit
def test_missing_config_exits_non_zero(script, tmp_path):
    os.remove(tmp_path / 'autoProcessComics.cfg')
    assert script.main(_env('failed'), [], Opener({'success': True})) == 1


@pytest.mark.unit
def test_missing_apikey_exits_non_zero(script, tmp_path):
    (tmp_path / 'autoProcessComics.cfg').write_text('[Mylar]\nhost=localhost\nport=8090\napikey=\n')
    assert script.main(_env('failed'), [], Opener({'success': True})) == 1


@pytest.mark.unit
def test_nzb_file_name_is_passed_on(script):
    opener = Opener({'success': True, 'data': {'handled': True, 'reason': 'Sent to the download client again'}})
    env = dict(_env('failed'), MACNZB_NZB_NAME='Deadpool.27.(2014).nzb')
    assert script.main(env, [], opener) == 0
    assert dict(urllib.parse.parse_qsl(opener.urls[0].split('?', 1)[1]))['nzb_file'] == 'Deadpool.27.(2014).nzb'


def _completed_in(tmp_path, *files, empty=()):
    job = tmp_path / 'process' / 'Deadpool 012 (2013) (Digital) (G85-Empire)'
    job.mkdir(parents=True)
    for f in files:
        (job / f).write_bytes(b'x')
    for f in empty:
        (job / f).write_bytes(b'')
    env = _env('completed', name=job.name, message='')
    env['MACNZB_DIRECTORY'] = str(job)
    return env


@pytest.mark.unit
@pytest.mark.parametrize('files', [(), ('Deadpool 012 (2013) (Digital) (G85-Empire).r00',),
                                   ('Deadpool 012.par2', 'Deadpool 012.sfv', '._Deadpool 012.cbr')])
def test_completed_job_without_a_comic_is_reported_as_failed(script, tmp_path, files):
    opener = Opener({'success': True, 'data': {'handled': True, 'reason': 'Sent to the download client again'}})
    assert script.main(_completed_in(tmp_path, *files), [], opener) == 0
    params = dict(urllib.parse.parse_qsl(opener.urls[0].split('?', 1)[1]))
    assert params['status'] == 'failed'
    assert params['message'] == 'completed, but the download holds no comic file'


@pytest.mark.unit
def test_incomplete_job_without_a_comic_is_reported_as_failed(script, tmp_path):
    env = _completed_in(tmp_path, 'Swamp Thing 018 (2013).r01')
    env['MACNZB_STATUS'] = 'incomplete'
    opener = Opener({'success': True, 'data': {'handled': True, 'reason': 'Marked as failed'}})
    assert script.main(env, [], opener) == 0
    params = dict(urllib.parse.parse_qsl(opener.urls[0].split('?', 1)[1]))
    assert (params['status'], params['message']) == ('failed', 'incomplete, but the download holds no comic file')


@pytest.mark.unit
@pytest.mark.parametrize('files', [('Deadpool 012 (2013).cbr',), ('Deadpool 012.rar', 'Deadpool 012.r00'), ('DP012.CBZ',)])
def test_completed_job_with_a_comic_is_left_to_the_folder_monitor(script, tmp_path, files):
    opener = Opener({'success': True})
    assert script.main(_completed_in(tmp_path, *files), [], opener) == 0
    assert opener.urls == []


@pytest.mark.unit
def test_completed_job_with_only_an_empty_comic_is_reported_as_failed(script, tmp_path):
    opener = Opener({'success': True, 'data': {'handled': True, 'reason': 'Marked as failed'}})
    assert script.main(_completed_in(tmp_path, empty=('Catwoman 013 (2012) (digital-Empire).cbr',)), [], opener) == 0
    assert dict(urllib.parse.parse_qsl(opener.urls[0].split('?', 1)[1]))['status'] == 'failed'
