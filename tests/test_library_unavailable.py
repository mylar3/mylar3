"""The library share being unmounted must not change statuses or fill the local disk."""
import types

import pytest

import mylar
from mylar import filechecker, libraryroot, updater


@pytest.fixture
def library(tmp_path, monkeypatch):
    dest = tmp_path / 'library'
    dest.mkdir()
    (dest / 'Marvel').mkdir()
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(DESTINATION_DIR=str(dest), ENFORCE_PERMS=False, CHMOD_DIR='0777'), raising=False)
    return dest


def test_reachable_library_is_fine(library):
    assert libraryroot.library_unavailable() is None
    assert libraryroot.library_unavailable(str(library / 'Marvel' / 'Thor (1966)'), expect_content=True) is None


def test_missing_library_folder(library):
    library.joinpath('Marvel').rmdir()
    library.rmdir()
    assert 'not there' in libraryroot.library_unavailable(str(library / 'Marvel' / 'Thor (1966)'))


def test_empty_library_only_matters_when_content_expected(library):
    library.joinpath('Marvel').rmdir()
    assert libraryroot.library_unavailable() is None
    assert 'is empty' in libraryroot.library_unavailable(expect_content=True)


def test_unmounted_volume(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', types.SimpleNamespace(DESTINATION_DIR='/Volumes/nas/comics'), raising=False)
    monkeypatch.setattr(libraryroot.os.path, 'ismount', lambda p: False)
    assert libraryroot.library_unavailable() == '/Volumes/nas is not mounted'
    # any folder on that share, inside the library or not
    assert libraryroot.library_unavailable('/Volumes/nas/other') == '/Volumes/nas is not mounted'


def test_volume_check_only_for_volumes_paths():
    assert libraryroot._volume_of('/Volumes/nas/comics/Thor') == '/Volumes/nas'
    assert libraryroot._volume_of('/Users/me/Volumes/x') is None
    assert libraryroot._volume_of('/Volumes') is None


def test_folders_outside_the_library_are_not_checked(library, tmp_path):
    library.joinpath('Marvel').rmdir()
    library.rmdir()
    assert libraryroot.library_unavailable(str(tmp_path / 'dump')) is None


def test_no_series_folder_created_when_library_missing(library):
    library.joinpath('Marvel').rmdir()
    library.rmdir()
    target = library / 'Marvel' / 'Thor (1966)'
    assert filechecker.validateAndCreateDirectory(str(target), create=True) is False
    assert not library.exists()


def test_series_folder_created_when_library_there(library):
    target = library / 'Marvel' / 'Thor (1966)'
    assert filechecker.validateAndCreateDirectory(str(target), create=True) is True
    assert target.is_dir()


class _DB:
    def __init__(self, row):
        self.row = row

    def selectone(self, *args):
        return types.SimpleNamespace(fetchone=lambda: self.row)


def _never(*args, **kwargs):
    raise AssertionError('the rescan went on with the library unavailable')


def test_rescan_skipped_when_library_unmounted(monkeypatch, library):
    row = {'ComicName': 'Thor', 'ComicYear': '1966', 'ComicLocation': str(library / 'Marvel' / 'Thor (1966)'), 'AlternateSearch': None}
    monkeypatch.setattr(updater.db, 'DBConnection', lambda: _DB(row))
    monkeypatch.setattr(updater.filechecker, 'FileChecker', _never)
    library.joinpath('Marvel').rmdir()   # the empty mount point left by an unmounted share
    assert updater.forceRescan('2134') is None


def test_rescan_runs_when_library_there(monkeypatch, library):
    row = {'ComicName': 'Thor', 'ComicYear': '1966', 'ComicLocation': str(library / 'Marvel' / 'Thor (1966)'), 'AlternateSearch': None,
           'Status': 'Active', 'Type': 'Print', 'Corrected_Type': None}

    class Reached(Exception):
        pass

    class DB(_DB):
        def select(self, *args):
            raise Reached

    monkeypatch.setattr(updater.db, 'DBConnection', lambda: DB(row))
    with pytest.raises(Reached):
        updater.forceRescan('2134')
