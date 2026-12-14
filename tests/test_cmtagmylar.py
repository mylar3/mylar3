"""Tests for the ComicTagger 1.6 integration (mylar/cmtagmylar.py + comictagger.py launcher).

Unit tests need nothing extra. Integration tests run the real installed ComicTagger
offline (the online ComicVine lookup is swapped for filename parsing) and are skipped
when ComicTagger isn't installed.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import types
import xml.etree.ElementTree as ET
import zipfile

import pytest

import mylar
from mylar import cmtagmylar

PROG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE_CT = importlib.util.find_spec('comictaggerlib') is not None
needs_ct = pytest.mark.skipif(not HAVE_CT, reason='ComicTagger is not installed')


def make_config(tmp_path, **overrides):
    cfg = dict(
        CMTAG_VOLUME=True, CMTAG_START_YEAR_AS_VOLUME=False, SETDEFAULTVOLUME=False,
        CT_TAG_CR=True, CT_TAG_CBL=False, CT_CBZ_OVERWRITE=True, CBR2CBZ_ONLY=False,
        CT_NOTES_FORMAT='Issue ID', CT_TAG_SOURCE='comicvine', COMICVINE_API='secretkey', COMICVINE_URL='https://cv.example/api',
        FILE_OPTS='copy', CACHE_DIR=str(tmp_path / 'cache'), CT_SETTINGSPATH=str(tmp_path / 'ctcfg'),
        PROWL_ENABLED=False, PUSHOVER_ENABLED=False, BOXCAR_ENABLED=False, PUSHBULLET_ENABLED=False,
        TELEGRAM_ENABLED=False, SLACK_ENABLED=False, MATTERMOST_ENABLED=False, DISCORD_ENABLED=False,
        EMAIL_ENABLED=False, EMAIL_ONPOST=False, GOTIFY_ENABLED=False,
    )
    cfg.update(overrides)
    os.makedirs(cfg['CACHE_DIR'], exist_ok=True)
    os.makedirs(cfg['CT_SETTINGSPATH'], exist_ok=True)
    return types.SimpleNamespace(**cfg)


def make_cbz(path, comicinfo=None, comment=b''):
    from PIL import Image
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i in range(2):
            buf = io.BytesIO()
            Image.new('RGB', (40, 60), (i * 90, 30, 60)).save(buf, 'PNG')
            zf.writestr('p%02d.png' % i, buf.getvalue(), compress_type=zipfile.ZIP_STORED)
        if comicinfo is not None:
            zf.writestr('ComicInfo.xml', comicinfo)
        zf.comment = comment
    return path


def comicinfo(path):
    with zipfile.ZipFile(path) as zf:
        return ET.fromstring(zf.read('ComicInfo.xml'))


# ---------------------------------------------------------------- unit: metadata

def test_build_metadata_volume_and_reading_order(tmp_path):
    cfg = make_config(tmp_path)
    md, arcs, numbers = cmtagmylar.build_metadata('v2', [('Big Event', 3), ('Side, Arc', 12)], 'Teen', cfg)
    assert json.loads(md) == {'volume': 2, 'story_arcs': ['Big Event', 'Side, Arc'], 'maturity_rating': 'Teen'}
    assert arcs == ['Big Event', 'Side, Arc']
    assert numbers == ['3', '12']


def test_build_metadata_defaults(tmp_path):
    cfg = make_config(tmp_path, SETDEFAULTVOLUME=True)
    md, arcs, numbers = cmtagmylar.build_metadata(None, None, 'None', cfg)
    assert json.loads(md) == {'volume': 1}
    assert arcs == [] and numbers == []


def test_build_metadata_nothing_to_send(tmp_path):
    cfg = make_config(tmp_path, CMTAG_VOLUME=False)
    assert cmtagmylar.build_metadata('2019', None, None, cfg) == (None, [], [])


def test_build_metadata_single_reading_order_value(tmp_path):
    # the old code crashed here (assigned `roder` instead of `rorder`)
    cfg = make_config(tmp_path, CMTAG_VOLUME=False)
    md, arcs, numbers = cmtagmylar.build_metadata(None, 5, None, cfg)
    assert md is None and arcs == [] and numbers == ['5']


# ---------------------------------------------------------------- unit: command line

def test_build_tag_args_with_issue_id(tmp_path):
    cfg = make_config(tmp_path)
    args = cmtagmylar.build_tag_args('/x/f.cbz', ['cr', 'cbi'], '{"volume": 1}', 1234, False, cfg)
    assert args == ['-s', '--json', '--tags-write', 'cr,cbi', '-m', '{"volume": 1}', '-o', '--id', '1234',
                    '--comicvine-key', 'secretkey', '--comicvine-url', 'https://cv.example/api/', '/x/f.cbz']


def test_build_tag_args_without_issue_id_or_key(tmp_path):
    cfg = make_config(tmp_path, COMICVINE_API='None', COMICVINE_URL='')
    args = cmtagmylar.build_tag_args('/x/f.cbz', ['cr'], None, None, True, cfg)
    assert args == ['-s', '--json', '--tags-write', 'cr', '--skip-existing-tags', '-f', '-o', '/x/f.cbz']


def test_selected_tag_types(tmp_path):
    assert [t for t, _ in cmtagmylar.selected_tag_types(make_config(tmp_path, CT_TAG_CBL=True))] == ['cr', 'cbi']
    assert cmtagmylar.selected_tag_types(make_config(tmp_path, CT_TAG_CR=False)) == []


def test_redaction():
    assert cmtagmylar.redacted(['ct', '--comicvine-key', 'abc123', 'f'], ['abc123']) == 'ct --comicvine-key REDACTED f'


# ---------------------------------------------------------------- unit: output parsing

def test_parse_ct_json_handles_noise_and_multiple_objects():
    text = 'noise {not json\n{\n  "action": "save",\n  "status": "success",\n  "md": {"notes": "x {y}"}\n}\n{"status": "existing_tags"}\n'
    results = cmtagmylar.parse_ct_json(text)
    assert [r['status'] for r in results] == ['success', 'existing_tags']


def test_parse_ct_json_empty():
    assert cmtagmylar.parse_ct_json('') == []
    assert cmtagmylar.parse_ct_json(None) == []


@pytest.mark.parametrize('result,expected', [
    ({'status': 'match_failure', 'match_status': 'low_confidence_match'}, 'low-confidence'),
    ({'status': 'match_failure', 'match_status': 'no_match'}, 'No match'),
    ({'status': 'fetch_data_failure'}, 'retrieve issue details'),
    ({'status': 'write_failure'}, 'Unable to write'),
    (None, 'boom'),
])
def test_describe_failure(result, expected):
    assert expected in cmtagmylar.describe_failure(result, 'trace\nboom')


# ---------------------------------------------------------------- unit: ComicVine retry

def fake_runs(monkeypatch, statuses):
    calls, sleeps = [], []
    results = iter(statuses)

    def run_ct(cmd, module, redact):
        calls.append(cmd)
        status = next(results)
        if status == 'timeout':
            return None
        if status == 'rate_limited':
            return {'status': 'fetch_data_failure'}, '', 'Comic Vine encountered a Network error. Rate Limit Error: Check your current API usage limit'
        return ({'status': status} if status else None), '', ''
    monkeypatch.setattr(cmtagmylar, 'run_ct', run_ct)
    monkeypatch.setattr(cmtagmylar.time, 'sleep', sleeps.append)
    return calls, sleeps


def test_retry_recovers_from_comicvine_network_error(monkeypatch):
    calls, sleeps = fake_runs(monkeypatch, ['fetch_data_failure', 'success'])
    result, _, _ = cmtagmylar.run_ct_retrying(['ct'], '', [], delays=(10, 30))
    assert result['status'] == 'success'
    assert len(calls) == 2 and sleeps == [10]


def test_retry_gives_up_after_all_delays(monkeypatch):
    calls, sleeps = fake_runs(monkeypatch, ['fetch_data_failure'] * 3)
    result, _, _ = cmtagmylar.run_ct_retrying(['ct'], '', [], delays=(10, 30))
    assert result['status'] == 'fetch_data_failure'
    assert len(calls) == 3 and sleeps == [10, 30]


def test_rate_limit_is_flagged_and_not_retried(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(COMICVINE_URL='https://cvcache.example/api/'), raising=False)
    monkeypatch.setattr(cmtagmylar, 'LAST_RATE_LIMITED', 0.0)
    calls, sleeps = fake_runs(monkeypatch, ['rate_limited'])

    result, _, err = cmtagmylar.run_ct_retrying(['ct'], '', [], delays=(10, 30))

    assert len(calls) == 1 and sleeps == []              # CT already waited on the limit itself
    assert cmtagmylar.LAST_RATE_LIMITED > 0
    assert 'rate limit' in cmtagmylar.describe_failure(result, err)


def test_is_rate_limited():
    assert cmtagmylar.is_rate_limited({'status': 'fetch_data_failure'}, 'x Rate Limit Error: y')
    assert not cmtagmylar.is_rate_limited({'status': 'fetch_data_failure'}, 'Connection aborted')
    assert not cmtagmylar.is_rate_limited({'status': 'match_failure'}, 'rate limit')
    assert not cmtagmylar.is_rate_limited(None, 'rate limit')


@pytest.mark.parametrize('status', ['success', 'match_failure', 'write_failure', 'existing_tags', None, 'timeout'])
def test_no_retry_for_other_outcomes(monkeypatch, status):
    calls, sleeps = fake_runs(monkeypatch, [status])
    cmtagmylar.run_ct_retrying(['ct'], '', [], delays=(10, 30))
    assert len(calls) == 1 and sleeps == []


# ---------------------------------------------------------------- unit: ComicInfo overrides

CT_XML = (b"<?xml version='1.0' encoding='utf-8'?>\n<ComicInfo xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\">"
          b"<Series>S</Series><Notes>Tagged with ComicTagger 1.6.0b10 using info from Comic Vine on 2026-01-01 00:00:00. [Issue ID 4242]</Notes>"
          b"<StoryArc>CV Arc</StoryArc><Year>2020</Year></ComicInfo>")


def test_overrides_story_arc_numbers_and_cvdb(tmp_path):
    path = make_cbz(str(tmp_path / 'a.cbz'), CT_XML, comment=b'{"cbi": true}')
    before = {i.filename: (i.compress_type, i.date_time) for i in zipfile.ZipFile(path).infolist()}

    assert cmtagmylar.apply_comicinfo_overrides(path, ['Mylar Arc', 'Second'], ['3', '12'], 'CVDB')

    root = comicinfo(path)
    assert root.findtext('StoryArc') == 'Mylar Arc,Second'
    assert root.findtext('StoryArcNumber') == '3,12'
    assert root.findtext('Notes').endswith('[CVDB4242]')
    tags = [el.tag for el in root]
    assert tags.index('StoryArcNumber') == tags.index('StoryArc') + 1
    with zipfile.ZipFile(path) as zf:
        assert zf.comment == b'{"cbi": true}'      # CBI tags live in the zip comment
        assert zf.testzip() is None
        after = {i.filename: (i.compress_type, i.date_time) for i in zf.infolist()}
    assert {k: v for k, v in after.items() if k != 'ComicInfo.xml'} == {k: v for k, v in before.items() if k != 'ComicInfo.xml'}


def test_overrides_noop_leaves_file_untouched(tmp_path):
    path = make_cbz(str(tmp_path / 'b.cbz'), CT_XML)
    mtime = os.stat(path).st_mtime_ns
    assert cmtagmylar.apply_comicinfo_overrides(path, [], [], 'Issue ID') is False
    assert os.stat(path).st_mtime_ns == mtime
    assert comicinfo(path).findtext('Notes').endswith('[Issue ID 4242]')


@pytest.mark.parametrize('notes,expected', [
    ('Tagged with ComicTagger 1.6.0b10 using info from Comic Vine on 2026-11-16. [Issue ID 1]', True),
    ('Tagged with ComicTagger 1.12.0 on 2030-01-01.', True),
    ('Tagged with ComicTagger 1.3.5 [ninjas.walk.alone] using info from Comic Vine on 2024-01-01. [Issue ID 1]', False),
    ('Scanned by someone', False),
])
def test_tagged_by_current_comictagger(tmp_path, notes, expected):
    path = make_cbz(str(tmp_path / 'n.cbz'), ('<ComicInfo><Notes>%s</Notes></ComicInfo>' % notes).encode())
    assert cmtagmylar.tagged_by_current_comictagger(path) is expected


def test_tagged_by_current_comictagger_untagged_or_unreadable(tmp_path):
    assert cmtagmylar.tagged_by_current_comictagger(make_cbz(str(tmp_path / 'u.cbz'))) is False
    junk = tmp_path / 'j.cbz'
    junk.write_bytes(b'nope')
    assert cmtagmylar.tagged_by_current_comictagger(str(junk)) is False
    assert cmtagmylar.tagged_by_current_comictagger(str(tmp_path / 'missing.cbz')) is False


def test_overrides_without_comicinfo(tmp_path):
    assert cmtagmylar.apply_comicinfo_overrides(make_cbz(str(tmp_path / 'c.cbz')), ['A'], ['1'], 'CVDB') is False


# ---------------------------------------------------------------- integration: real ComicTagger

@pytest.fixture
def ct_env(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'CMTAGGER_PATH', PROG_DIR, raising=False)
    # no network: replace the ComicVine lookup with filename parsing
    real = cmtagmylar.build_tag_args

    def offline(*a, **kw):
        args = real(*a, **kw)
        for flag in ('--comicvine-key', '--comicvine-url', '--id'):
            if flag in args:
                i = args.index(flag)
                del args[i:i + 2]
        return [x for x in args if x not in ('-o', '-f')][:-1] + ['-f', args[-1]]
    monkeypatch.setattr(cmtagmylar, 'build_tag_args', offline)
    src = tmp_path / 'incoming'
    src.mkdir()
    return cfg, src


@needs_ct
def test_launcher_runs_installed_comictagger(tmp_path):
    version = cmtagmylar.ct_check_version([sys.executable, os.path.join(PROG_DIR, 'comictagger.py'), '--config', str(tmp_path)])
    assert version is not None and version.startswith('ComicTagger 1.6')


@needs_ct
def test_run_tags_cr_and_cbi_with_mylar_fields(ct_env):
    cfg, src = ct_env
    cfg.CT_TAG_CBL = True
    cfg.CT_NOTES_FORMAT = 'CVDB'
    f = make_cbz(str(src / 'Test Series 007 (2020).cbz'))

    result = cmtagmylar.run(str(src), issueid='4242', comversion='2020', filename=f,
                            readingorder=[('Big Event', 4)], agerating='Teen')

    assert os.path.isfile(result) and result != f
    root = comicinfo(result)
    assert root.findtext('Series') == 'Test Series'
    assert root.findtext('Volume') == '2020'
    assert root.findtext('AgeRating') == 'Teen'
    assert root.findtext('StoryArc') == 'Big Event'
    assert root.findtext('StoryArcNumber') == '4'
    assert 'Tagged with ComicTagger 1.6' in root.findtext('Notes')
    with zipfile.ZipFile(result) as zf:
        assert b'ComicBookInfo/1.0' in zf.comment   # CBI written despite no language (launcher patch)


@needs_ct
def test_run_keeps_existing_tags_when_overwrite_disabled(ct_env):
    cfg, src = ct_env
    cfg.CT_CBZ_OVERWRITE = False
    f = make_cbz(str(src / 'Kept 001 (2020).cbz'), b'<ComicInfo><Series>Original</Series></ComicInfo>')

    result = cmtagmylar.run(str(src), issueid='1', comversion='1', filename=f)

    assert os.path.isfile(result)
    assert comicinfo(result).findtext('Series') == 'Original'


@needs_ct
@pytest.mark.skipif(shutil.which('rar') is None, reason='rar binary needed to build a cbr fixture')
def test_run_cbr_to_cbz_only(ct_env, tmp_path):
    cfg, src = ct_env
    cfg.CBR2CBZ_ONLY = True
    cfg.FILE_OPTS = 'move'
    pages = tmp_path / 'pages'
    pages.mkdir()
    make_cbz(str(tmp_path / 'tmp.cbz'))
    with zipfile.ZipFile(str(tmp_path / 'tmp.cbz')) as zf:
        zf.extractall(str(pages))
    cbr = str(src / 'Rar Series 002 (2021).cbr')
    subprocess.run(['rar', 'a', '-inul', '-ep', cbr] + sorted(str(p) for p in pages.iterdir()), check=True)

    result = cmtagmylar.run(str(src), issueid='1', filename=cbr)

    assert result.endswith('Rar Series 002 (2021).cbz')
    with zipfile.ZipFile(result) as zf:
        assert sorted(zf.namelist()) == ['p00.png', 'p01.png']


@needs_ct
def test_run_unreadable_archive_reports_file_not_found(ct_env):
    cfg, src = ct_env
    f = str(src / 'Junk 001 (2020).cbr')
    with open(f, 'wb') as fh:
        fh.write(b'definitely not an archive')

    assert cmtagmylar.run(str(src), issueid='1', filename=f) == 'file not found||Junk 001 (2020).cbr'


@needs_ct
def test_launcher_drops_rar_directory_entries_with_bogus_size(monkeypatch):
    # Old RAR 1.5 archives can store a directory entry with a non-zero size; CT 1.6.0b10
    # then lists it as a page, fails to read it and aborts the whole cbr -> cbz export.
    from comicapi.archivers import rar

    class Info:
        def __init__(self, name, size, is_dir=False):
            self.filename, self.file_size, self._dir = name, size, is_dir

        def is_dir(self):
            return self._dir

    infos = [Info('Annual 03/', 21286166, True), Info('Annual 03/01.jpg', 100), Info('Annual 03/02.jpg', 200)]
    rarc = types.SimpleNamespace(infolist=lambda: infos)
    monkeypatch.setattr(rar.RarArchiver, 'get_filename_list',
                        lambda self: [i.filename for i in infos if i.file_size != 0])
    monkeypatch.setattr(rar.RarArchiver, 'get_rar_obj', lambda self: rarc)

    spec = importlib.util.spec_from_file_location('mylar_ct_launcher', os.path.join(PROG_DIR, 'comictagger.py'))
    launcher = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    try:
        spec.loader.exec_module(launcher)
    finally:
        sys.path[:] = saved_path
    launcher._patch_rar_directory_entries()

    archiver = rar.RarArchiver.__new__(rar.RarArchiver)
    archiver._filename_list = []
    assert archiver.get_filename_list() == ['Annual 03/01.jpg', 'Annual 03/02.jpg']


@pytest.mark.unit
@pytest.mark.parametrize('name', ['Action Comics 020 (2013).pdf', 'Saga 001 (2012).epub'])
def test_non_archive_is_filed_untagged(tmp_path, monkeypatch, name):
    monkeypatch.setattr(mylar, 'CONFIG', make_config(tmp_path), raising=False)
    monkeypatch.setattr(mylar, 'CMTAGGER_PATH', str(tmp_path), raising=False)
    f = tmp_path / name
    f.write_bytes(b'%PDF-1.4 not a comic archive')
    assert cmtagmylar.run(str(tmp_path), issueid='400116', filename=str(f)) == str(f)
    assert f.read_bytes() == b'%PDF-1.4 not a comic archive'      # left alone, not copied or converted
    assert os.listdir(tmp_path / 'cache') == []
