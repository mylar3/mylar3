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


def _stub_db(folder):
    """A non-empty file for --db (main()'s connect is patched to the in-memory db), kept outside folder."""
    path = os.path.join(os.path.dirname(str(folder)), os.path.basename(str(folder)) + '-mylar.db')
    with open(path, 'wb') as fh:
        fh.write(b'x')
    return path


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
    monkeypatch.setattr('sys.argv', ['tag_from_db.py', '--run', '--report', str(folder / 'r.csv'), '--db', _stub_db(folder)])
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


# ---------------------------------------------------------------- --drift

def _tagged(number='10', series='Spider-Boy', title='Spider-Boy versus...the Spider-Verse!', year='2024',
            month='10', volume='2024', publisher='Marvel', issueid='1066702', extra=''):
    """A ComicInfo.xml as tag_from_db / post-processing write it, with a summary and pages list to keep."""
    return ('<?xml version="1.0"?><ComicInfo><Title>%s</Title><Series>%s</Series><Number>%s</Number>'
            '<Volume>%s</Volume><Summary>Keep me</Summary><Notes>Tagged from mylar.db. [Issue ID %s]</Notes>'
            '<Year>%s</Year><Month>%s</Month><Writer>Dan Slott</Writer><Publisher>%s</Publisher>%s'
            '<Pages><Page Image="0" Type="FrontCover" /></Pages></ComicInfo>'
            % (title, series, number, volume, issueid, year, month, publisher, extra))


def _drift_main(db, monkeypatch, folder, *args):
    rows = tfd.issues(db)
    monkeypatch.setattr(tfd, 'issues', lambda db_, comic=None: rows)
    monkeypatch.setattr(tfd, 'backup_db', lambda path: 'backup')
    monkeypatch.setattr(tfd.sqlite3, 'connect', lambda *a, **k: db)
    monkeypatch.setattr('sys.argv', ['tag_from_db.py', '--drift', '--report', str(folder / 'r.csv'),
                                      '--db', _stub_db(folder)] + list(args))
    tfd.main()


@pytest.mark.unit
def test_drift_tag_matching_the_db_is_in_sync(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', _tagged())
    assert tfd.plan_drift(_row(db))[0] == 'in-sync'


@pytest.mark.unit
@pytest.mark.parametrize('kw', [dict(number='010'), dict(number='10.0'), dict(number='#10'), dict(month='010'),
                                dict(series='  Spider-Boy '), dict(title='Spider-Boy  versus...the Spider-Verse! '),
                                dict(year=' 2024'), dict(volume='02024')])
def test_drift_ignores_cosmetic_differences(lib, kw):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', _tagged(**kw))
    assert tfd.plan_drift(_row(db))[0] == 'in-sync'


@pytest.mark.unit
def test_drift_lists_each_field_that_differs(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', _tagged(series='Spiderboy', title='Spider-Boy vs. the Spider-Verse',
                                                       month='9', publisher='Marvel Comics'))
    result, detail, diffs = tfd.plan_drift(_row(db))
    assert result == 'drift'
    assert diffs == [('Series', 'Spiderboy', 'Spider-Boy'),
                     ('Title', 'Spider-Boy vs. the Spider-Verse', 'Spider-Boy versus...the Spider-Verse!'),
                     ('Month', '9', '10'), ('Publisher', 'Marvel Comics', 'Marvel')]
    assert 'Series' in detail and 'Publisher' in detail


@pytest.mark.unit
def test_drift_missing_field_in_the_tag_counts(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz',
         '<ComicInfo><Series>Spider-Boy</Series><Number>10</Number><Notes>[Issue ID 1066702]</Notes></ComicInfo>')
    assert [d[0] for d in tfd.plan_drift(_row(db))[2]] == ['Volume', 'Title', 'Year', 'Month', 'Publisher']


@pytest.mark.unit
def test_drift_skips_fields_the_db_has_no_value_for(lib):
    folder, db = lib
    db.execute("UPDATE issues SET IssueName = NULL")
    _zip(folder / 'Spider-Boy 010 (2024).cbz', _tagged(title='Whatever the retail tag said'))
    assert tfd.plan_drift(_row(db))[0] == 'in-sync'


@pytest.mark.unit
@pytest.mark.parametrize('xml', [_tagged(issueid='999999'),
                                 _tagged(extra='<Web>https://comicvine.gamespot.com/issue/4000-999999/</Web>')])
def test_drift_tag_with_another_issue_id_is_id_mismatch(lib, xml):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', xml)
    result, detail, _ = tfd.plan_drift(_row(db))
    assert result == 'id-mismatch' and '999999' in detail


@pytest.mark.unit
def test_drift_leaves_untagged_files_to_the_plain_mode(lib):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', RETAIL)
    assert tfd.plan_drift(_row(db))[0] == 'untagged'


@pytest.mark.unit
def test_drift_dry_run_lists_but_changes_nothing(lib, monkeypatch, capsys):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p, _tagged(series='Spiderboy'))
    before = p.read_bytes()
    _drift_main(db, monkeypatch, folder)
    out = capsys.readouterr().out
    assert 'drift' in out and "Series: 'Spiderboy' -> 'Spider-Boy'" in out and 'Dry run' in out
    assert p.read_bytes() == before
    assert os.listdir(folder) == ['Spider-Boy 010 (2024).cbz']


@pytest.mark.unit
def test_drift_run_retags_and_keeps_pages_and_other_fields(lib, monkeypatch, capsys):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p, _tagged(series='Spiderboy', month='9'))
    _drift_main(db, monkeypatch, folder, '--run')
    assert 'retagged' in capsys.readouterr().out
    t = _tag(str(p))
    assert (t.findtext('Series'), t.findtext('Month')) == ('Spider-Boy', '10')
    assert t.findtext('Summary') == 'Keep me' and t.findtext('Writer') == 'Dan Slott'
    assert t.find('Pages/Page').get('Type') == 'FrontCover'
    assert t.findtext('Notes').count('[Issue ID 1066702]') == 1
    with zipfile.ZipFile(p) as z:
        assert z.read('001.jpg') == b'page1'
    assert db.execute('SELECT ComicSize FROM issues').fetchone()[0] == os.path.getsize(p)
    assert tfd.plan_drift(_row(db))[0] == 'in-sync'
    assert 'retagged' in (folder / 'r.csv').read_text()


@pytest.mark.unit
def test_drift_run_never_retags_an_id_mismatch(lib, monkeypatch, capsys):
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p, _tagged(series='Spiderboy', issueid='999999'))
    before = p.read_bytes()
    _drift_main(db, monkeypatch, folder, '--run')
    assert 'id-mismatch' in capsys.readouterr().out
    assert p.read_bytes() == before
    assert 'id-mismatch' in (folder / 'r.csv').read_text()


@pytest.mark.unit
def test_drift_run_skips_a_locked_file(lib, monkeypatch, capsys):
    import errno
    folder, db = lib
    p = folder / 'Spider-Boy 010 (2024).cbz'
    _zip(p, _tagged(series='Spiderboy'))
    before = p.read_bytes()

    def locked(*a, **k):
        raise OSError(errno.EBUSY, 'Resource busy')
    monkeypatch.setattr(tfd.localtag, 'write', locked)
    _drift_main(db, monkeypatch, folder, '--run')
    assert 'busy' in capsys.readouterr().out
    assert p.read_bytes() == before


@pytest.mark.unit
def test_missing_db_stops_before_anything_is_created(tmp_path, monkeypatch):
    monkeypatch.setattr('sys.argv', ['tag_from_db.py', '--drift', '--run', '--db', str(tmp_path / 'mylar.db')])
    with pytest.raises(SystemExit):
        tfd.main()
    assert os.listdir(tmp_path) == []


@pytest.mark.unit
def test_backup_goes_in_a_backup_folder_next_to_the_db(tmp_path):
    src = tmp_path / 'mylar.db'
    with sqlite3.connect(src) as c:
        c.execute('CREATE TABLE t (x)')
    dest = tfd.backup_db(str(src))
    assert os.path.dirname(dest) == str(tmp_path / 'backup') and os.path.getsize(dest) > 0


@pytest.mark.unit
def test_report_defaults_to_mylars_log_dir(tmp_path):
    cfg = tmp_path / 'config.ini'
    cfg.write_text('[General]\nlog_dir = %s\n' % (tmp_path / 'mylogs'))
    assert tfd.default_report(str(cfg), str(tmp_path / 'mylar.db')) == str(tmp_path / 'mylogs' / 'tag-from-db-report.csv')
    assert tfd.default_report(str(tmp_path / 'none.ini'), str(tmp_path / 'mylar.db')) == \
        str(tmp_path / 'logs' / 'tag-from-db-report.csv')


@pytest.mark.unit
def test_report_folder_is_created(lib, monkeypatch):
    folder, db = lib
    _zip(folder / 'Spider-Boy 010 (2024).cbz', _tagged())
    report = folder.parent / (folder.name + '-new') / 'logs' / 'r.csv'
    monkeypatch.setattr(tfd, 'backup_db', lambda path: 'backup')
    monkeypatch.setattr(tfd.sqlite3, 'connect', lambda *a, **k: db)
    monkeypatch.setattr('sys.argv', ['tag_from_db.py', '--drift', '--run', '--report', str(report), '--db', _stub_db(folder)])
    tfd.main()
    assert report.read_text().startswith('time,result')
