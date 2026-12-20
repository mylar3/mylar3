"""A refresh that changes an issue's data re-tags that issue's file from mylar.db (mylar/retag.py)."""
import errno
import os
import stat
import zipfile
import xml.etree.ElementTree as ET

import pytest

import mylar
from mylar import db, localtag, retag

from tests.test_cmtagmylar import make_config


def _tag_xml(issueid='1066702', series='Spider-Boy', title='Old title'):
    return ('<?xml version="1.0"?><ComicInfo><Title>%s</Title><Series>%s</Series><Number>10</Number>'
            '<Volume>2024</Volume><Summary>Keep me</Summary><Notes>[Issue ID %s]</Notes><Year>2024</Year>'
            '<Month>10</Month><Publisher>Marvel</Publisher></ComicInfo>' % (title, series, issueid))


@pytest.fixture
def lib(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    cfg = make_config(tmp_path, ENABLE_META=True, RETAG_ON_REFRESH=True, CMTAG_START_YEAR_AS_VOLUME=True)
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    folder = tmp_path / 'Spider-Boy (2024)'
    folder.mkdir()
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicVersion TEXT, ComicPublisher TEXT,'
                ' PublisherImprint TEXT, Type TEXT, Corrected_Type TEXT, AgeRating TEXT, ComicLocation TEXT)')
    myDB.action('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, IssueName TEXT, IssueDate TEXT,'
                ' Location TEXT, ComicSize INTEGER)')
    myDB.action('CREATE TABLE annuals (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, IssueName TEXT, IssueDate TEXT,'
                ' Location TEXT, ComicSize INTEGER, ComicName TEXT, ReleaseComicName TEXT)')
    myDB.action("INSERT INTO comics VALUES ('154415', 'Spider-Boy', '2024', 'v1', 'Marvel', NULL, 'Print', NULL, NULL, ?)",
                [str(folder)])
    myDB.action("INSERT INTO issues VALUES ('1066702', '154415', '10', 'Old title', '2024-10-01', 'Spider-Boy 010 (2024).cbz', 0)")
    yield folder, myDB
    db.close_thread_connections()


def _cbz(folder, xml=None, name='Spider-Boy 010 (2024).cbz'):
    p = folder / name
    with zipfile.ZipFile(p, 'w') as z:
        for i in range(2):
            z.writestr('%03d.jpg' % i, b'page%d' % i)
        if xml is not None:
            z.writestr('ComicInfo.xml', xml)
    return p


def _tag(p):
    with zipfile.ZipFile(p) as z:
        return ET.fromstring(z.read('ComicInfo.xml'))


def _refresh(myDB, sql, args=()):
    """A refresh: snapshot, change the data, re-tag what changed."""
    before = retag.safe_snapshot('154415')
    myDB.action(sql, list(args))
    return retag.retag_changed('154415', before)


@pytest.mark.unit
def test_changed_title_is_retagged_and_the_rest_of_the_tag_kept(lib):
    folder, myDB = lib
    p = _cbz(folder, _tag_xml())
    os.chmod(p, 0o640)
    counts = _refresh(myDB, "UPDATE issues SET IssueName = 'Spider-Boy versus...the Spider-Verse!'")
    assert counts == {'retagged': 1}
    t = _tag(p)
    assert t.findtext('Title') == 'Spider-Boy versus...the Spider-Verse!'
    assert t.findtext('Summary') == 'Keep me' and t.findtext('Volume') == '2024'
    assert t.findtext('Notes').count('[Issue ID 1066702]') == 1
    with zipfile.ZipFile(p) as z:
        assert z.read('001.jpg') == b'page1'
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o640
    assert myDB.selectone('SELECT ComicSize FROM issues').fetchone()[0] == os.path.getsize(p)


@pytest.mark.unit
def test_series_level_change_retags_every_issue_of_the_series(lib):
    folder, myDB = lib
    myDB.action("INSERT INTO issues VALUES ('1066703', '154415', '11', 'Next', '2024-11-01', 'Spider-Boy 011 (2024).cbz', 0)")
    _cbz(folder, _tag_xml())
    p2 = _cbz(folder, _tag_xml('1066703', title='Next'), 'Spider-Boy 011 (2024).cbz')
    assert _refresh(myDB, "UPDATE comics SET ComicPublisher = 'Marvel Comics'") == {'retagged': 2}
    assert _tag(p2).findtext('Publisher') == 'Marvel Comics'


@pytest.mark.unit
@pytest.mark.parametrize('sql', ["UPDATE issues SET IssueDate = '2024-10-15'",     # the day isn't in a tag
                                 "UPDATE issues SET Location = Location"])         # nothing changed
def test_refresh_that_changes_no_tag_field_leaves_the_file_alone(lib, sql):
    folder, myDB = lib
    p = _cbz(folder, _tag_xml())
    before = p.read_bytes()
    assert _refresh(myDB, sql) == {}
    assert p.read_bytes() == before


@pytest.mark.unit
@pytest.mark.parametrize('xml, result', [(_tag_xml('999999'), 'id-mismatch'), (None, 'untagged'),
                                         ('<ComicInfo><Series>Spider-Boy</Series></ComicInfo>', 'untagged')])
def test_file_not_tagged_for_this_issue_is_left_alone(lib, xml, result):
    folder, myDB = lib
    p = _cbz(folder, xml)
    before = p.read_bytes()
    assert _refresh(myDB, "UPDATE issues SET IssueName = 'New'") == {result: 1}
    assert p.read_bytes() == before


@pytest.mark.unit
def test_missing_or_cbr_file_is_skipped(lib):
    folder, myDB = lib
    assert _refresh(myDB, "UPDATE issues SET IssueName = 'New'") == {'no-cbz': 1}
    myDB.action("UPDATE issues SET Location = 'Spider-Boy 010 (2024).cbr'")
    (folder / 'Spider-Boy 010 (2024).cbr').write_bytes(b'Rar!')
    assert _refresh(myDB, "UPDATE issues SET IssueName = 'Newer'") == {'no-cbz': 1}


@pytest.mark.unit
def test_locked_file_is_logged_not_raised(lib, monkeypatch):
    folder, myDB = lib
    p = _cbz(folder, _tag_xml())
    before = p.read_bytes()

    def locked(*a, **k):
        raise OSError(errno.EBUSY, 'Resource busy')
    monkeypatch.setattr(localtag, 'write', locked)
    assert _refresh(myDB, "UPDATE issues SET IssueName = 'New'") == {'failed': 1}
    assert p.read_bytes() == before


@pytest.mark.unit
@pytest.mark.parametrize('setting', [dict(RETAG_ON_REFRESH=False), dict(ENABLE_META=False), dict(CT_TAG_CR=False)])
def test_nothing_is_retagged_when_turned_off(lib, setting):
    folder, myDB = lib
    for k, v in setting.items():
        setattr(mylar.CONFIG, k, v)
    p = _cbz(folder, _tag_xml())
    before = p.read_bytes()
    assert retag.safe_snapshot('154415') is None
    assert _refresh(myDB, "UPDATE issues SET IssueName = 'New'") == {}
    assert p.read_bytes() == before


@pytest.mark.unit
def test_volume_follows_mylars_volume_settings(lib):
    folder, myDB = lib
    mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME = False
    assert retag.snapshot('154415')['1066702'][0]['Volume'] == 1          # ComicVersion v1
    mylar.CONFIG.CMTAG_VOLUME = False
    assert 'Volume' not in retag.snapshot('154415')['1066702'][0]


@pytest.mark.unit
def test_annuals_are_covered(lib):
    folder, myDB = lib
    myDB.action("INSERT INTO annuals VALUES ('2000', '154415', '1', 'Annual tale', '2025-06-01',"
                " 'Spider-Boy Annual 001 (2025).cbz', 0, 'Spider-Boy Annual', '')")
    p = _cbz(folder, _tag_xml('2000', series='Spider-Boy Annual', title='Annual tale'), 'Spider-Boy Annual 001 (2025).cbz')
    assert _refresh(myDB, "UPDATE annuals SET IssueName = 'Annual tale, corrected'") == {'retagged': 1}
    assert _tag(p).findtext('Title') == 'Annual tale, corrected'


@pytest.mark.unit
def test_localtag_write_keeps_the_files_permissions(tmp_path):
    p = _cbz(tmp_path, None, 'a.cbz')
    os.chmod(p, 0o600)
    localtag.tag_file(str(p), {'IssueID': '1', 'Series': 'S', 'Number': '1'})
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


@pytest.mark.unit
def test_weekly_pull_refresh_retags_around_its_update(monkeypatch):
    from mylar import updater
    calls = []
    monkeypatch.setattr(updater.time, 'sleep', lambda s: None)
    monkeypatch.setattr(retag, 'safe_snapshot', lambda cid: calls.append(('snapshot', cid)) or 'before')
    monkeypatch.setattr(retag, 'retag_changed', lambda cid, before: calls.append(('retag', cid, before)))
    monkeypatch.setattr(mylar.importer, 'updateissuedata', lambda *a, **k: calls.append(('update',)), raising=False)
    updater._mass_refresh_item({'r_mode': 'updateissuedata', 'comicid': '154415', 'comicname': 'Spider-Boy'}, None)
    assert calls == [('snapshot', '154415'), ('update',), ('retag', '154415', 'before')]
