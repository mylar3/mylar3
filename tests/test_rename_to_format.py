"""utilities/rename_to_format.py renames files to Mylar's format and keeps the issues pointing at them."""
import importlib.util
import os
import sqlite3
import zipfile

import pytest

_spec = importlib.util.spec_from_file_location(
    'rename_to_format', os.path.join(os.path.dirname(os.path.dirname(__file__)), 'utilities', 'rename_to_format.py'))
rtf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rtf)


def fake_rename_param(comicid, comicname, issue, ofilename, comicyear=None, issueid=None):
    ext = os.path.splitext(ofilename)[1]
    if ext != '.cbz' and ext != '.cbr':
        raise UnboundLocalError("cannot access local variable 'ext'")
    return {'nfilename': '%s %03d (%s)%s' % (comicname, int(issue), comicyear, ext)}


def _zip(path, pages=3, issueid=None):
    with zipfile.ZipFile(path, 'w') as z:
        for i in range(pages):
            z.writestr('%03d.jpg' % i, b'x')
        if issueid:
            z.writestr('ComicInfo.xml', '<ComicInfo><Notes>Tagged [Issue ID %s]</Notes></ComicInfo>' % issueid)


@pytest.fixture
def lib(tmp_path):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, ComicLocation TEXT)')
    db.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, Location TEXT, ComicSize INTEGER)')
    db.execute("INSERT INTO comics VALUES ('1', 'Hulk', '1968', ?)", [str(tmp_path)])

    def issue(issueid, num, location):
        db.execute("INSERT INTO issues VALUES (?, '1', ?, ?, 0)", [issueid, num, location])
    return tmp_path, db, issue


def _plan(db):
    return {r['IssueID']: (result, new) for r, new, result, _ in rtf.plan(db, fake_rename_param)}


@pytest.mark.unit
def test_misnamed_file_is_renamed_and_correct_one_left(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital) (Group).cbz')
    issue('11', '2', 'Hulk 002 (1968).cbz')
    _zip(folder / 'Hulk 1 (Digital) (Group).cbz')
    _zip(folder / 'Hulk 002 (1968).cbz')
    assert _plan(db) == {'10': ('rename', 'Hulk 001 (1968).cbz')}


@pytest.mark.unit
def test_pdf_keeps_its_extension(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1.pdf')
    (folder / 'Hulk 1.pdf').write_bytes(b'%PDF')
    assert _plan(db) == {'10': ('rename', 'Hulk 001 (1968).pdf')}


@pytest.mark.unit
def test_file_already_renamed_on_disk_is_relinked(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 001 (1968).cbz')
    assert _plan(db) == {'10': ('relink', 'Hulk 001 (1968).cbz')}


@pytest.mark.unit
def test_no_file_at_all_is_reported(lib):
    _, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital).cbz')
    assert _plan(db)['10'][0] == 'missing'


@pytest.mark.unit
def test_untagged_copy_beside_a_tagged_one_is_a_duplicate(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 001 (1968).cbz', issueid='10')
    assert _plan(db)['10'][0] == 'duplicate'


@pytest.mark.unit
@pytest.mark.parametrize('pages, tag', [(4, '10'), (3, '99'), (3, None)])
def test_a_different_file_with_the_new_name_is_a_clash(lib, pages, tag):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 001 (1968).cbz', pages=pages, issueid=tag)
    assert _plan(db)['10'][0] == 'clash'


@pytest.mark.unit
def test_name_used_by_another_issue_is_a_clash(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 (Digital).cbz')
    issue('12', '1', 'Hulk 001 (1968).cbz')       # a variant already holding the name
    _zip(folder / 'Hulk 1 (Digital).cbz')
    _zip(folder / 'Hulk 001 (1968).cbz')
    assert _plan(db)['10'][0] == 'clash'


@pytest.mark.unit
def test_two_issues_wanting_one_name_only_the_first_gets_it(lib):
    folder, db, issue = lib
    issue('10', '1', 'Hulk 1 a.cbz')
    issue('11', '1', 'Hulk 1 b.cbz')
    _zip(folder / 'Hulk 1 a.cbz')
    _zip(folder / 'Hulk 1 b.cbz')
    assert _plan(db) == {'10': ('rename', 'Hulk 001 (1968).cbz'), '11': ('clash', 'Hulk 001 (1968).cbz')}


@pytest.mark.unit
def test_case_only_rename_goes_through_a_temporary_name(tmp_path):
    (tmp_path / 'hulk 001.cbz').write_bytes(b'x')
    rtf.rename(str(tmp_path / 'hulk 001.cbz'), str(tmp_path / 'Hulk 001.cbz'))
    assert os.listdir(tmp_path) == ['Hulk 001.cbz']


@pytest.mark.unit
def test_top_level_comicinfo_wins_over_one_in_a_subfolder(tmp_path):
    p = tmp_path / 'a.cbz'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('Release Folder/ComicInfo.xml', '<ComicInfo><Notes>Scraped from Amazon</Notes></ComicInfo>')
        z.writestr('001.jpg', b'x')
        z.writestr('ComicInfo.xml', '<ComicInfo><Notes>Tagged [Issue ID 42]</Notes></ComicInfo>')
    assert rtf.comicinfo(str(p)) == (1, '42')
