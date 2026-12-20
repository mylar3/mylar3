"""The utilities write their CSV reports to Mylar's log_dir, creating the folder if needed."""
import importlib.util
import os

import pytest

UTILITIES = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'utilities')


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(UTILITIES, name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.unit
@pytest.mark.parametrize('name, report', [('rename_to_format', 'rename-report.csv'),
                                          ('cbr_cleanup', 'cbr-cleanup-report.csv'),
                                          ('cbr2cbz', 'cbr2cbz-report.csv')])
def test_report_defaults_to_log_dir_and_its_folder_is_created(tmp_path, name, report):
    mod = _load(name)
    cfg = tmp_path / 'config.ini'
    cfg.write_text('[General]\nlog_dir = %s\n' % (tmp_path / 'mylogs'))
    db = str(tmp_path / 'mylar.db')
    assert mod.default_report(db, str(cfg)) == str(tmp_path / 'mylogs' / report)
    assert mod.default_report(db, str(tmp_path / 'none.ini')) == str(tmp_path / 'logs' / report)

    path = tmp_path / 'new' / 'logs' / report
    fh, out = mod.open_report(str(path), ['time', 'result'])
    out.writerow(['t', 'ok'])
    fh.close()
    fh, out = mod.open_report(str(path), ['time', 'result'])      # header only on a new file
    fh.close()
    assert path.read_text().splitlines() == ['time,result', 't,ok']


@pytest.mark.unit
@pytest.mark.parametrize('name', ['rename_to_format', 'cbr_cleanup', 'cbr2cbz'])
def test_missing_db_stops_before_anything_is_created(tmp_path, monkeypatch, name):
    mod = _load(name)
    monkeypatch.setattr('sys.argv', [name + '.py', '--run', '--db', str(tmp_path / 'mylar.db'),
                                     '--report', str(tmp_path / 'logs' / 'r.csv')])
    with pytest.raises(SystemExit):
        mod.main()
    assert os.listdir(tmp_path) == []


@pytest.mark.unit
@pytest.mark.parametrize('name', ['cbr_cleanup', 'cbr2cbz'])
def test_backup_goes_in_a_backup_folder_next_to_the_db(tmp_path, name):
    import sqlite3
    src = tmp_path / 'mylar.db'
    with sqlite3.connect(src) as c:
        c.execute('CREATE TABLE t (x)')
    dest = _load(name).backup_db(str(src))
    assert os.path.dirname(dest) == str(tmp_path / 'backup') and os.path.getsize(dest) > 0


@pytest.mark.unit
def test_rename_backup_folder_is_next_to_the_db(tmp_path):
    assert _load('rename_to_format').backup_folder(str(tmp_path / 'mylar.db')) == str(tmp_path / 'backup')
    assert os.path.isdir(tmp_path / 'backup')
