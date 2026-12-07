"""utilities/tag_from_db.py tags CBZs from mylar.db without touching their pages or other tags."""
import importlib.util
import os
import sqlite3
import xml.etree.ElementTree as ET
import zipfile

import pytest

_spec = importlib.util.spec_from_file_location(
    'tag_from_db', os.path.join(os.path.dirname(os.path.dirname(__file__)), 'utilities', 'tag_from_db.py'))
tfd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tfd)

RETAIL = ('<?xml version="1.0"?><ComicInfo><Series>Spider-Boy </Series><Issue>10</Issue>'
          '<Summary>Meets the Spider-Warriors!</Summary><Notes>Scraped metadata from Amazon [ASINB0D5K3VGJ8]</Notes>'
          '<writer>Dan Slott</writer><Year>2024</Year><Month>8</Month></ComicInfo>')


@pytest.fixture
def lib(tmp_path):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicPublisher TEXT, ComicLocation TEXT)')
    db.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, IssueName TEXT, IssueDate TEXT,'
               ' Location TEXT, ComicSize INTEGER)')
    db.execute("INSERT INTO comics VALUES ('154415', 'Spider-Boy', '2024', 'Marvel', ?)", [str(tmp_path)])
    db.execute("INSERT INTO issues VALUES ('1066702', '154415', '10', 'Spider-Boy versus...the Spider-Verse!',"
               " '2024-10-01', 'Spider-Boy 010 (2024).cbz', 0)")
    return tmp_path, db


def _zip(path, comicinfo=None, name='ComicInfo.xml'):
    with zipfile.ZipFile(path, 'w') as z:
        for i in range(3):
            z.writestr('%03d.jpg' % i, b'page%d' % i)
        if comicinfo:
            z.writestr(name, comicinfo)


def _row(db):
    return tfd.issues(db)[0]


def _tag(path):
    with zipfile.ZipFile(path) as z:
        return ET.fromstring(z.read(tfd.top_comicinfo(z.namelist())))


def _apply(db):
    r = _row(db)
    result, _, name, raw = tfd.plan(r)
    path = os.path.join(r['ComicLocation'], r['Location'])
    tfd.write(path, name, tfd.build(raw, r))
    return result, path


@pytest.mark.unit
def test_untagged_file_gets_a_new_comicinfo_and_keeps_its_pages(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz')
    result, path = _apply(db)
    assert result == 'new'
    t = _tag(path)
    assert (t.findtext('Series'), t.findtext('Number'), t.findtext('Volume'), t.findtext('Year'), t.findtext('Month')) == \
        ('Spider-Boy', '10', '2024', '2024', '10')
    assert t.findtext('Web') == 'https://comicvine.gamespot.com/issue/4000-1066702/'
    assert '[Issue ID 1066702]' in t.findtext('Notes')
    with zipfile.ZipFile(path) as z:
        assert z.namelist() == ['000.jpg', '001.jpg', '002.jpg', 'ComicInfo.xml']
        assert z.read('001.jpg') == b'page1'


@pytest.mark.unit
def test_retail_tag_keeps_its_summary_credits_and_notes(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', RETAIL)
    result, path = _apply(db)
    assert result == 'merge'
    t = _tag(path)
    assert t.findtext('Summary') == 'Meets the Spider-Warriors!'
    assert t.findtext('writer') == 'Dan Slott'
    assert t.findtext('Series') == 'Spider-Boy'
    assert t.findtext('Month') == '10'                       # cover date, as Mylar's own tags use
    notes = t.findtext('Notes')
    assert notes.startswith('Scraped metadata from Amazon') and notes.endswith('[Issue ID 1066702]')
    assert [e.tag for e in t][:3] == ['Title', 'Series', 'Number']   # schema order
    assert tfd.plan(_row(db))[0] == 'tagged'                  # a second run leaves it alone


@pytest.mark.unit
def test_file_tagged_with_an_issue_id_is_left_alone(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', '<ComicInfo><Notes>[Issue ID 1066702]</Notes></ComicInfo>')
    assert tfd.plan(_row(db))[0] == 'tagged'


@pytest.mark.unit
@pytest.mark.parametrize('number, result', [('010', 'merge'), ('10.0', 'merge'), ('10 (of 12)', 'merge'), ('11', 'number-mismatch')])
def test_tag_with_another_number_is_not_touched(lib, number, result):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', '<ComicInfo><Number>%s</Number></ComicInfo>' % number)
    assert tfd.plan(_row(db))[0] == result


@pytest.mark.unit
def test_top_level_comicinfo_is_the_one_replaced(lib):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('Release/ComicInfo.xml', '<ComicInfo><Notes>old</Notes></ComicInfo>')
        z.writestr('000.jpg', b'x')
        z.writestr('ComicInfo.xml', RETAIL)
    _apply(db)
    with zipfile.ZipFile(p) as z:
        assert z.read('Release/ComicInfo.xml') == b'<ComicInfo><Notes>old</Notes></ComicInfo>'
        assert b'[Issue ID 1066702]' in z.read('ComicInfo.xml')


@pytest.mark.unit
def test_cvdb_notes_format_is_honoured(lib):
    _, db = lib
    assert b'[CVDB1066702]' in tfd.build(None, _row(db), 'CVDB')


@pytest.mark.unit
def test_corrupt_page_is_reported_and_the_file_left_alone(lib, monkeypatch, capsys):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p)
    data = bytearray(p.read_bytes())
    data[data.index(b'page1')] = ord('X')                 # breaks that page's CRC
    p.write_bytes(bytes(data))
    row = _row(db)
    monkeypatch.setattr(tfd, 'issues', lambda db_, comic: [row])
    monkeypatch.setattr(tfd, 'backup_db', lambda path: 'backup')
    monkeypatch.setattr(tfd.sqlite3, 'connect', lambda *a, **k: db)
    monkeypatch.setattr('sys.argv', ['tag_from_db.py', '--run', '--report', str(folder / 'r.csv')])
    tfd.main()
    assert 'bad-zip' in capsys.readouterr().out
    assert p.read_bytes() == bytes(data)
    assert sorted(os.listdir(folder)) == ['Spider-Boy 010 (2024).cbz', 'r.csv']


@pytest.mark.unit
def test_failed_rewrite_leaves_the_original(lib, monkeypatch):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p)
    before = p.read_bytes()
    monkeypatch.setattr(zipfile.ZipFile, 'testzip', lambda self: '000.jpg')
    with pytest.raises(OSError):
        _apply(db)
    assert p.read_bytes() == before
    assert os.listdir(folder) == ['Spider-Boy 010 (2024).cbz']
