"""Post-processing tags from mylar.db (mylar/localtag.py) without asking ComicVine."""
import os
import sqlite3
import xml.etree.ElementTree as ET
import zipfile

import pytest

import mylar
from mylar import cmtagmylar, localtag

from tests.test_cmtagmylar import comicinfo, make_cbz, make_config

ROW = {'IssueID': '784508', 'Issue_Number': '8', 'IssueName': 'Part Eight', 'IssueDate': '2020-08-12',
       'Series': 'Blade Runner 2019', 'ComicYear': '2019', 'ComicPublisher': 'Titan Comics',
       'PublisherImprint': None, 'Type': 'Print', 'Corrected_Type': None, 'AgeRating': None}


# ---------------------------------------------------------------- fields and tag writing

def test_fields_from_row():
    f = localtag.fields_from_row(ROW, volume=2019)
    assert f == {'IssueID': '784508', 'Series': 'Blade Runner 2019', 'Number': '8', 'Title': 'Part Eight',
                 'Publisher': 'Titan Comics', 'Volume': 2019, 'Year': 2020, 'Month': 8}


def test_fields_type_imprint_and_age_rating():
    row = dict(ROW, IssueDate='2020-08-00', PublisherImprint='Vertigo', Type='Print', Corrected_Type='TPB', AgeRating='Teen')
    f = localtag.fields_from_row(row, volume=None, agerating='Mature')
    assert 'Volume' not in f and 'Day' not in f and f['Month'] == 8
    assert (f['Imprint'], f['Format'], f['AgeRating']) == ('Vertigo', 'TPB', 'Mature')
    assert localtag.fields_from_row(row)['AgeRating'] == 'Teen'


def test_tag_file_writes_a_new_tag_with_page_count(tmp_path):
    p = make_cbz(str(tmp_path / 'a.cbz'))
    assert localtag.tag_file(p, localtag.fields_from_row(ROW, volume=2019)) == 'tagged'
    t = comicinfo(p)
    assert (t.findtext('Series'), t.findtext('Number'), t.findtext('Volume'), t.findtext('PageCount')) == \
        ('Blade Runner 2019', '8', '2019', '2')
    assert t.findtext('Web') == 'https://comicvine.gamespot.com/issue/4000-784508/'
    assert t.findtext('Notes').endswith('[Issue ID 784508]')
    with zipfile.ZipFile(p) as z:
        assert z.namelist() == ['p00.png', 'p01.png', 'ComicInfo.xml']


def test_tag_file_merges_and_keeps_one_issue_id(tmp_path):
    old = (b'<ComicInfo><Series>blade runner</Series><Summary>Ash hunts.</Summary><Writer>Michael Green</Writer>'
           b'<Notes>Scraped metadata from Amazon [ASINB08X]\nTagged with ComicTagger 1.6 [Issue ID 999]</Notes></ComicInfo>')
    p = make_cbz(str(tmp_path / 'a.cbz'), old, comment=b'cbi')
    localtag.tag_file(p, localtag.fields_from_row(ROW), notes_format='CVDB')
    t = comicinfo(p)
    assert (t.findtext('Series'), t.findtext('Summary'), t.findtext('Writer')) == ('Blade Runner 2019', 'Ash hunts.', 'Michael Green')
    notes = t.findtext('Notes')
    assert notes.startswith('Scraped metadata from Amazon') and notes.endswith('[CVDB784508]') and '999' not in notes
    with zipfile.ZipFile(p) as z:
        assert z.comment == b'cbi'


def test_tag_file_keeps_existing_tag_when_asked(tmp_path):
    p = make_cbz(str(tmp_path / 'a.cbz'), b'<ComicInfo><Series>Original</Series></ComicInfo>')
    assert localtag.tag_file(p, localtag.fields_from_row(ROW), keep_existing=True) == 'existing_tags'
    assert comicinfo(p).findtext('Series') == 'Original'


def test_issue_fields_reads_issues_and_annuals(tmp_path, monkeypatch):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    db = sqlite3.connect(str(tmp_path / 'mylar.db'))
    db.executescript('''
        CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicPublisher TEXT, PublisherImprint TEXT,
                             Type TEXT, Corrected_Type TEXT, AgeRating TEXT);
        CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, IssueName TEXT, IssueDate TEXT);
        CREATE TABLE annuals (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, IssueName TEXT, IssueDate TEXT,
                              ComicName TEXT, ReleaseComicName TEXT);
        INSERT INTO comics VALUES ('1', 'Daredevil', '2019', 'Marvel', NULL, 'Print', NULL, NULL);
        INSERT INTO issues VALUES ('10', '1', '5', 'Know Fear', '2019-06-01');
        INSERT INTO annuals VALUES ('20', '1', '1', NULL, '2020-10-01', 'Daredevil', 'Daredevil Annual');
    ''')
    db.commit()
    db.close()
    assert localtag.issue_fields('10', volume=2019)['Series'] == 'Daredevil'
    assert localtag.issue_fields('20')['Series'] == 'Daredevil Annual'
    assert localtag.issue_fields('30') is None


# ---------------------------------------------------------------- post-processing: cmtagmylar.run()

@pytest.fixture
def pp(tmp_path, monkeypatch):
    """cmtagmylar.run() with ComicTagger faked: the cbz export succeeds, a tag run reports `tag_status`."""
    cfg = make_config(tmp_path, CT_TAG_SOURCE='local')
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    monkeypatch.setattr(mylar, 'CMTAGGER_PATH', str(tmp_path), raising=False)
    monkeypatch.setattr(cmtagmylar, 'ct_check_version', lambda cmd: 'ComicTagger 1.6.0')
    monkeypatch.setattr(cmtagmylar.time, 'sleep', lambda s: None)
    state = {'calls': [], 'tag_status': 'success', 'fields': localtag.fields_from_row(ROW, volume=2019)}

    def run_ct(cmd, module, redact):
        state['calls'].append(cmd)
        if '-e' in cmd:
            return {'status': 'success'}, '', ''
        if state['tag_status'] == 'rate_limited':
            return {'status': 'fetch_data_failure'}, '', 'Rate Limit Error: Check your current API usage limit'
        return {'status': state['tag_status']}, '', ''
    monkeypatch.setattr(cmtagmylar, 'run_ct', run_ct)
    monkeypatch.setattr(localtag, 'issue_fields', lambda issueid, volume=None, agerating=None:
                        dict(state['fields'], Volume=volume) if state['fields'] and issueid == '784508' else None)
    src = tmp_path / 'incoming'
    src.mkdir()
    state['file'] = make_cbz(str(src / 'Blade Runner 2019 008 (2020).cbz'))
    return state


def _tag_runs(state):
    return [c for c in state['calls'] if '-s' in c]


def test_post_processing_tags_from_the_database_without_comicvine(pp):
    result = cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', comversion='2019', filename=pp['file'],
                            readingorder=[('Blade Runner Saga', 8)])
    assert _tag_runs(pp) == []
    t = comicinfo(result)
    assert (t.findtext('Series'), t.findtext('Volume'), t.findtext('StoryArc'), t.findtext('StoryArcNumber')) == \
        ('Blade Runner 2019', '2019', 'Blade Runner Saga', '8')
    assert '[Issue ID 784508]' in t.findtext('Notes')


def test_issue_not_in_the_database_asks_comicvine(pp):
    pp['fields'] = None
    cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', comversion='2019', filename=pp['file'])
    (cmd,) = _tag_runs(pp)
    assert cmd[cmd.index('--id') + 1] == '784508'


@pytest.mark.parametrize('source', ['comicvine', None])
def test_comicvine_source_still_uses_comictagger(pp, source):
    if source is None:
        mylar.CONFIG.CT_TAG_SOURCE = 'comicvine'
    cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', filename=pp['file'], source=source)
    assert len(_tag_runs(pp)) == 1


def test_rate_limited_comicvine_falls_back_to_the_database(pp):
    mylar.CONFIG.CT_TAG_SOURCE = 'comicvine'
    pp['tag_status'] = 'rate_limited'
    result = cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', comversion='2019', filename=pp['file'])
    assert result not in ('fail', 'corrupt')
    assert comicinfo(result).findtext('Series') == 'Blade Runner 2019'


def test_other_comicvine_failures_still_fail(pp):
    mylar.CONFIG.CT_TAG_SOURCE = 'comicvine'
    pp['tag_status'] = 'match_failure'
    assert cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', filename=pp['file']) == 'fail'


def test_corrupt_file_fails_cleanly(pp):
    with open(pp['file'], 'wb') as fh:
        fh.write(b'PK\x03\x04 broken')
    assert cmtagmylar.run(os.path.dirname(pp['file']), issueid='784508', filename=pp['file']) == 'fail'
