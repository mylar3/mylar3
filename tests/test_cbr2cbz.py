"""utilities/cbr2cbz.py swaps an issue's .cbr for the tagged .cbz Mylar makes, and changes nothing else."""
import errno
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import zipfile

import pytest

_spec = importlib.util.spec_from_file_location(
    'cbr2cbz', os.path.join(os.path.dirname(os.path.dirname(__file__)), 'utilities', 'cbr2cbz.py'))
cbr2cbz = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cbr2cbz)


@pytest.fixture
def lib(tmp_path):
    folder = tmp_path / 'Image' / 'Saga (2012)'
    folder.mkdir(parents=True)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE comics (ComicID TEXT, ComicLocation TEXT)')
    db.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,'
               ' Location TEXT, ComicSize INTEGER, Status TEXT)')
    db.execute("INSERT INTO comics VALUES ('46568', ?)", [str(folder)])
    db.execute("INSERT INTO issues VALUES ('421660', '46568', 'Saga', '13', 'Saga 013 (2013).cbr', 100, 'Downloaded')")
    db.execute("INSERT INTO issues VALUES ('421661', '46568', 'Saga', '14', 'Saga 014 (2013).cbz', 100, 'Downloaded')")
    db.commit()
    return folder, db


def _row(db, issueid='421660'):
    return [r for r in cbr2cbz.cbr_issues(db) if r['IssueID'] == issueid][0]


def _issue(db, issueid='421660'):
    return tuple(db.execute('SELECT Location, ComicSize, Status FROM issues WHERE IssueID=?', [issueid]).fetchone())


def _write_zip(path, tagged=True):
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('001.jpg', b'x' * 50)
        if tagged:
            z.writestr('ComicInfo.xml', '<ComicInfo/>')


def fake_mylar(folder, tagged=True, produce=True):
    """Stands in for manual_metatag: writes a tagged .cbz and removes the .cbr, like Mylar does."""
    calls = []

    def tag(url, issueid, comicid):
        calls.append((issueid, comicid))
        src = folder / 'Saga 013 (2013).cbr'
        if not src.exists():
            src = folder / 'Saga 013 (2013).cbz'
        if produce:
            _write_zip(folder / 'Saga 013 (2013).cbz', tagged)
            if src.suffix == '.cbr':
                src.unlink()
    return tag, calls


@pytest.mark.unit
def test_only_issues_pointing_at_a_cbr_are_listed(lib):
    _, db = lib
    assert [r['IssueID'] for r in cbr2cbz.cbr_issues(db)] == ['421660']


@pytest.mark.unit
def test_rar_is_replaced_by_the_tagged_cbz(lib, monkeypatch):
    folder, db = lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'Rar!\x1a\x07\x00 not a zip')
    tag, calls = fake_mylar(folder)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'converted'
    assert calls == [('421660', '46568')]
    size = os.path.getsize(folder / 'Saga 013 (2013).cbz')
    assert _issue(db) == ('Saga 013 (2013).cbz', size, 'Downloaded')
    assert cbr2cbz.cbr_issues(db) == []


@pytest.mark.unit
def test_zip_named_cbr_is_renamed_before_tagging(lib, monkeypatch):
    folder, db = lib
    _write_zip(folder / 'Saga 013 (2013).cbr', tagged=False)
    seen = []

    def tag(url, issueid, comicid):
        # Mylar finds the file through the issue's Location, so it must already name the .cbz
        seen.append(_issue(db)[0])
        _write_zip(folder / 'Saga 013 (2013).cbz')
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar') == ('converted', 'renamed zip, then tagged')
    assert seen == ['Saga 013 (2013).cbz']
    assert not (folder / 'Saga 013 (2013).cbr').exists()


@pytest.mark.unit
def test_failed_conversion_leaves_the_cbr_and_the_database_alone(lib, monkeypatch):
    folder, db = lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'Rar!\x1a\x07\x00 corrupt')
    tag, _ = fake_mylar(folder, produce=False)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'failed'
    assert (folder / 'Saga 013 (2013).cbr').exists()
    assert _issue(db) == ('Saga 013 (2013).cbr', 100, 'Downloaded')


@pytest.mark.unit
def test_converted_but_untagged_is_reported(lib, monkeypatch):
    folder, db = lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'Rar!')
    tag, _ = fake_mylar(folder, tagged=False)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'untagged'
    assert _issue(db)[0] == 'Saga 013 (2013).cbz'


@pytest.mark.unit
def test_existing_cbz_of_the_same_name_is_not_overwritten(lib, monkeypatch):
    folder, db = lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'Rar!')
    _write_zip(folder / 'Saga 013 (2013).cbz')
    tag, calls = fake_mylar(folder)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'skipped'
    assert calls == []
    assert _issue(db)[0] == 'Saga 013 (2013).cbr'


@pytest.mark.unit
def test_missing_file_is_only_reported(lib, monkeypatch):
    folder, db = lib
    tag, calls = fake_mylar(folder)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'missing'
    assert calls == []


@pytest.mark.unit
def test_zero_filled_file_is_reported_without_asking_mylar(lib, monkeypatch):
    folder, db = lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'\0' * 4096)
    tag, calls = fake_mylar(folder)
    monkeypatch.setattr(cbr2cbz, 'tag', tag)
    assert cbr2cbz.convert(db, _row(db), 'http://mylar')[0] == 'corrupt'
    assert calls == []
    assert (folder / 'Saga 013 (2013).cbr').exists()


# --local: convert here and tag from mylar.db, without Mylar or ComicVine

@pytest.fixture
def local_lib(tmp_path):
    folder = tmp_path / 'Image' / 'Saga (2012)'
    folder.mkdir(parents=True)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicPublisher TEXT, ComicLocation TEXT)')
    db.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT, IssueName TEXT,'
               ' IssueDate TEXT, Location TEXT, ComicSize INTEGER, Status TEXT)')
    db.execute("INSERT INTO comics VALUES ('46568', 'Saga', '2012', 'Image', ?)", [str(folder)])
    db.execute("INSERT INTO issues VALUES ('421660', '46568', 'Saga', '13', 'Chapter Thirteen', '2013-08-01',"
               " 'Saga 013 (2013).cbr', 100, 'Downloaded')")
    db.commit()
    return folder, db


def _pages_dir(path, n=3):
    path.mkdir()
    for i in range(n):
        (path / ('%03d.jpg' % i)).write_bytes(b'page%d' % i)
    return path


def _comicinfo(cbz):
    with zipfile.ZipFile(cbz) as z:
        return z.read('ComicInfo.xml').decode()


@pytest.mark.unit
def test_local_zip_named_cbr_becomes_a_tagged_cbz(local_lib):
    folder, db = local_lib
    with zipfile.ZipFile(folder / 'Saga 013 (2013).cbr', 'w') as z:
        z.writestr('001.jpg', b'x')
    assert cbr2cbz.convert_local(db, _row(db))[0] == 'converted'
    cbz = folder / 'Saga 013 (2013).cbz'
    assert not (folder / 'Saga 013 (2013).cbr').exists()
    assert '[Issue ID 421660]' in _comicinfo(cbz)
    assert _issue(db) == ('Saga 013 (2013).cbz', os.path.getsize(cbz), 'Downloaded')


@pytest.mark.unit
@pytest.mark.skipif(shutil.which('7z') is None, reason='needs 7z')
def test_local_7z_archive_is_repacked_with_every_page(local_lib, tmp_path):
    folder, db = local_lib
    src = _pages_dir(tmp_path / 'pages')
    subprocess.run(['7z', 'a', '-t7z', str(folder / 'Saga 013 (2013).cbr'), str(src / '*')], check=True, capture_output=True)
    assert cbr2cbz.convert_local(db, _row(db)) == ('converted', 'repacked and tagged from mylar.db')
    with zipfile.ZipFile(folder / 'Saga 013 (2013).cbz') as z:
        assert [n for n in z.namelist() if n.endswith('.jpg')] == ['000.jpg', '001.jpg', '002.jpg']
        assert z.read('001.jpg') == b'page1'


@pytest.mark.unit
@pytest.mark.skipif(shutil.which('unrar') is None, reason='needs unrar')
def test_local_unreadable_rar_is_left_alone(local_lib):
    folder, db = local_lib
    cbr = folder / 'Saga 013 (2013).cbr'
    cbr.write_bytes(b'Rar!\x1a\x07\x00 not really a rar')
    assert cbr2cbz.convert_local(db, _row(db))[0] == 'corrupt'
    assert cbr.read_bytes() == b'Rar!\x1a\x07\x00 not really a rar'
    assert sorted(os.listdir(folder)) == ['Saga 013 (2013).cbr']
    assert _issue(db) == ('Saga 013 (2013).cbr', 100, 'Downloaded')


@pytest.mark.unit
def test_local_archive_without_pages_is_left_alone(local_lib, monkeypatch, tmp_path):
    folder, db = local_lib
    (folder / 'Saga 013 (2013).cbr').write_bytes(b'Rar!\x1a\x07\x00')
    monkeypatch.setattr(cbr2cbz, 'unpack', lambda src, dest: open(os.path.join(dest, 'readme.txt'), 'w').close())
    assert cbr2cbz.convert_local(db, _row(db))[0] == 'corrupt'
    assert sorted(os.listdir(folder)) == ['Saga 013 (2013).cbr']


@pytest.mark.unit
def test_local_locked_cbr_is_renamed_for_later_deletion(local_lib, monkeypatch):
    folder, db = local_lib
    with zipfile.ZipFile(folder / 'Saga 013 (2013).cbr', 'w') as z:
        z.writestr('001.jpg', b'x')
    real_remove = os.remove

    def busy(path):
        if path.endswith('.cbr'):
            raise OSError(errno.EBUSY, 'Resource busy')
        real_remove(path)
    monkeypatch.setattr(cbr2cbz.os, 'remove', busy)
    result, detail = cbr2cbz.convert_local(db, _row(db))
    assert result == 'converted' and '.delete' in detail
    assert sorted(os.listdir(folder)) == ['Saga 013 (2013).cbr.delete', 'Saga 013 (2013).cbz']
