import os
import types

import pytest

import mylar
from mylar import helpers


@pytest.fixture
def file_opts(monkeypatch):
    def _set(mode, os_detect='Linux'):
        cfg = types.SimpleNamespace(FILE_OPTS=mode, ARC_FILEOPS='copy', ARC_FILEOPS_SOFTLINK_RELATIVE=False)
        monkeypatch.setattr(mylar, 'CONFIG', cfg)
        monkeypatch.setattr(mylar, 'OS_DETECT', os_detect)
    return _set


@pytest.fixture
def src(tmp_path):
    f = tmp_path / 'series' / 'Comic 001.cbz'
    f.parent.mkdir()
    f.write_bytes(b'comic')
    (tmp_path / 'dest').mkdir()
    return f


@pytest.mark.unit
@pytest.mark.parametrize('os_detect', ['Linux', 'Windows'])
def test_file_ops_hardlink(file_opts, src, tmp_path, os_detect):
    file_opts('hardlink', os_detect)
    dst = tmp_path / 'dest' / src.name
    assert helpers.file_ops(str(src), str(dst)) is True
    assert src.exists() and dst.exists()
    assert os.stat(src).st_ino == os.stat(dst).st_ino


@pytest.mark.unit
@pytest.mark.parametrize('os_detect', ['Linux', 'Windows'])
def test_file_ops_softlink(file_opts, src, tmp_path, os_detect):
    file_opts('softlink', os_detect)
    dst = tmp_path / 'dest' / src.name
    assert helpers.file_ops(str(src), str(dst)) is True
    # file is moved to the destination and the original location becomes a link to it
    assert dst.is_file() and not dst.is_symlink()
    assert src.is_symlink() and src.read_bytes() == b'comic'


@pytest.mark.unit
def test_file_ops_move(file_opts, src, tmp_path):
    file_opts('move')
    dst = tmp_path / 'dest' / src.name
    assert helpers.file_ops(str(src), str(dst)) is True
    assert dst.exists() and not src.exists()
