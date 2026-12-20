"""requeue_bad_issues.py and sort_process_folder.py: matching, dry runs, and the moves done by --run."""
import importlib.util
import os
import sqlite3
import sys
import zipfile

import pytest

UTILITIES = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'utilities')
sys.path.insert(0, UTILITIES)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(UTILITIES, name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rq = _load('requeue_bad_issues')
sp = _load('sort_process_folder')
cc = _load('cleanup_common')


def cbz(path, pages, pad=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        for i in range(pages):
            zf.writestr('p%03d.jpg' % i, b'x' * (10 + pad))
    return path


def make_db(tmp_path, comics, issues, annuals=()):
    """comics: (ComicID, ComicName, ComicYear, ComicLocation[, AlternateSearch]);
    issues/annuals: (IssueID, ComicID, Issue_Number, Status, Location, IssueDate)."""
    db = str(tmp_path / 'mylar.db')
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE comics (ComicID, ComicName, ComicYear, ComicLocation, AlternateSearch)')
    for t in ('issues', 'annuals'):
        conn.execute('CREATE TABLE %s (IssueID, ComicID, Issue_Number, Status, Location, ComicSize, IssueDate, '
                     'ReleaseDate)' % t)
    for c in comics:
        conn.execute('INSERT INTO comics VALUES (?,?,?,?,?)', tuple(c) + (None,) * (5 - len(c)))
    for t, rows in (('issues', issues), ('annuals', annuals)):
        for r in rows:
            conn.execute('INSERT INTO %s VALUES (?,?,?,?,?,NULL,?,NULL)' % t, r)
    conn.commit()
    conn.close()
    return db


def config(tmp_path, check=None):
    cfg = tmp_path / 'config.ini'
    cfg.write_text('[General]\nlog_dir = %s\ncheck_folder = %s\nhttp_port = 8090\nhttp_host = 0.0.0.0\n'
                   '[API]\napi_key = abc\n' % (tmp_path / 'logs', check or (tmp_path / 'process')))
    return str(cfg)


# ---------------------------------------------------------------- cleanup_common

@pytest.mark.unit
@pytest.mark.parametrize('a, b', [('001', '1'), ('#26.50', '26.5'), ('1A', '1a'), ('0', '000'), ('1000', '1000')])
def test_num_key_equal(a, b):
    assert cc.num_key(a) == cc.num_key(b)


@pytest.mark.unit
def test_norm_name():
    assert cc.norm_name("The Punisher: War Zone") == cc.norm_name('Punisher War Zone')
    assert cc.norm_name('X-Force/Cable Messiah War (2009)', keep_year=True) == \
        cc.norm_name('X-Force-Cable Messiah War (2009)', keep_year=True)
    assert cc.norm_name('Nightwing (1996)', keep_year=True) != cc.norm_name('Nightwing (2016)', keep_year=True)
    assert cc.norm_name('Batman & Robin') == cc.norm_name('Batman and Robin')


@pytest.mark.unit
def test_review_root_is_beside_the_check_folder(tmp_path):
    cp = cc.read_config(config(tmp_path, check='/x/Downloads/process/'))
    assert cc.default_review_root(cp) == '/x/Downloads/process-review'
    assert cc.api_base(cp) == 'http://127.0.0.1:8090/api'


@pytest.mark.unit
def test_move_file_never_overwrites(tmp_path):
    a, b = tmp_path / 'a.cbz', tmp_path / 'b.cbz'
    a.write_bytes(b'1')
    b.write_bytes(b'2')
    dest = tmp_path / 'out' / 'f.cbz'
    assert cc.move_file(str(a), str(dest)) == str(dest)
    assert cc.move_file(str(b), str(dest)) == str(tmp_path / 'out' / 'f (2).cbz')
    assert dest.read_bytes() == b'1'


# ---------------------------------------------------------------- requeue_bad_issues

@pytest.fixture
def library(tmp_path):
    lib = tmp_path / 'lib'
    series = lib / 'Earth 2 (2012)'
    for n in range(1, 11):
        cbz(str(series / ('Earth 2 %03d (2012).cbz' % n)), 22)
    cbz(str(series / 'Earth 2 002 (2012).cbz'), 1)                   # cover only
    tpb = lib / 'Avengers Assemble (2012)'
    for n in range(1, 6):
        cbz(str(tpb / ('Avengers Assemble %03d (2012).cbz' % n)), 23)
    cbz(str(tpb / 'Avengers Assemble 004 (2012).cbz'), 400)            # a whole TPB
    comics = [(1, 'Earth 2', '2012', str(series)), (2, 'Avengers Assemble', '2012', str(tpb)),
              (3, 'Nightwing', '1996', str(lib / 'Nightwing (1996)'))]
    issues = [(100 + n, 1, str(n), 'Downloaded', 'Earth 2 %03d (2012).cbz' % n, '2012-01-01') for n in range(1, 11)]
    issues += [(200 + n, 2, str(n), 'Downloaded', 'Avengers Assemble %03d (2012).cbz' % n, '2012-01-01')
               for n in range(1, 6)]
    issues += [(300, 3, '150', 'Wanted', None, '2018-01-01')]
    db = make_db(tmp_path, comics, issues, annuals=[(900, 1, '1', 'Downloaded', 'x.cbz', '2013-01-01')])
    rows = tmp_path / 'list.csv'
    rows.write_text('group,series_folder,issue,action,note\n'
                    'A,Earth 2 (2012),002,requeue,cover only\n'
                    'A,Earth 2 (2012),003,requeue,already fixed\n'
                    'A,Nightwing (1996),150,requeue,file gone\n'
                    'A,Nowhere (1999),001,requeue,\n'
                    'C,Avengers Assemble (2012),004,refile,TPB\n'
                    'B,Earth 2 (2012),005,skip,check by hand\n')
    return {'tmp': tmp_path, 'db': db, 'list': str(rows), 'cfg': config(tmp_path), 'lib': lib}


def _plans(library, force=False):
    conn = sqlite3.connect(library['db'])
    conn.row_factory = sqlite3.Row
    index = rq.comic_index(conn)
    return {(p['series_folder'], p['issue']): p for p in
            (rq.plan_row(conn, index, r, force) for r in rq.load_list(library['list']))}


@pytest.mark.unit
def test_requeue_plan(library):
    plans = _plans(library)
    assert plans[('Earth 2 (2012)', '002')]['verdict'] == 'queue'
    assert plans[('Earth 2 (2012)', '002')]['issueid'] == 102
    assert plans[('Earth 2 (2012)', '003')]['verdict'] == 'looks-complete'
    assert plans[('Nightwing (1996)', '150')]['verdict'] == 'queue'
    assert 'no file' in plans[('Nightwing (1996)', '150')]['detail']
    assert plans[('Nowhere (1999)', '001')]['verdict'] == 'not-found'
    assert plans[('Avengers Assemble (2012)', '004')]['verdict'] == 'refile'
    assert plans[('Earth 2 (2012)', '005')]['verdict'] == 'skip'
    assert _plans(library, force=True)[('Earth 2 (2012)', '003')]['verdict'] == 'queue'


@pytest.mark.unit
def test_sibling_median_spreads_over_the_folder(tmp_path):
    folder = tmp_path / 's'
    for n in range(1, 41):
        cbz(str(folder / ('S %03d.cbz' % n)), 8 if 20 <= n <= 30 else 32)   # a bad run in the middle
    assert rq.sibling_median(str(folder), 'S 025.cbz') == 32


@pytest.mark.unit
def test_requeue_dry_run_changes_nothing(library, monkeypatch):
    called = []
    monkeypatch.setattr(rq.cc, 'queue_issue', lambda *a, **k: called.append(a) or (True, 'queued'))
    rq.main(['--list', library['list'], '--db', library['db'], '--config', library['cfg']])
    assert called == []
    assert (library['lib'] / 'Avengers Assemble (2012)' / 'Avengers Assemble 004 (2012).cbz').exists()
    report = (library['tmp'] / 'logs' / 'requeue-report.csv').read_text()
    assert 'dry-run' in report and 'Earth 2 (2012)' in report


@pytest.mark.unit
def test_requeue_run_queues_then_moves_refiles(library, monkeypatch):
    called = []
    monkeypatch.setattr(rq.cc, 'queue_issue', lambda cp, iid, **k: called.append(iid) or (True, 'queued'))
    rq.main(['--list', library['list'], '--db', library['db'], '--config', library['cfg'],
             '--review', str(library['tmp'] / 'review'), '--run'])
    assert sorted(called) == [102, 204, 300]
    assert not (library['lib'] / 'Avengers Assemble (2012)' / 'Avengers Assemble 004 (2012).cbz').exists()
    assert (library['tmp'] / 'review' / 'wrong-book' / 'Avengers Assemble (2012)' /
            'Avengers Assemble 004 (2012).cbz').exists()
    assert (library['lib'] / 'Earth 2 (2012)' / 'Earth 2 002 (2012).cbz').exists()   # requeue leaves the file


@pytest.mark.unit
def test_requeue_refile_not_moved_when_mylar_refuses(library, monkeypatch):
    monkeypatch.setattr(rq.cc, 'queue_issue', lambda *a, **k: (False, 'Mylar not reachable: refused'))
    rq.main(['--list', library['list'], '--db', library['db'], '--config', library['cfg'], '--run'])
    assert (library['lib'] / 'Avengers Assemble (2012)' / 'Avengers Assemble 004 (2012).cbz').exists()
    report = (library['tmp'] / 'logs' / 'requeue-report.csv').read_text()
    assert report.count('failed') == 1           # stopped at the first unreachable call


@pytest.mark.unit
def test_requeue_missing_db(tmp_path):
    with pytest.raises(SystemExit):
        rq.main(['--list', str(tmp_path / 'l.csv'), '--db', str(tmp_path / 'none.db')])


# ---------------------------------------------------------------- sort_process_folder

@pytest.mark.unit
@pytest.mark.parametrize('name, series, issue, annual, years', [
    ('Daredevil Noir #1 (2009) (digital-HD) (G85-Empire).cbr', 'Daredevil Noir', '1', False, (2009, 2009)),
    ('Green Arrow 005 (2001) (digital-Empire).cbz', 'Green Arrow', '005', False, (2001, 2001)),
    ('Black Widow Vol. 4 03 (2010).cbr', 'Black Widow', '03', False, (2010, 2010)),
    ('Marvel Team-Up v1 Annual 02 - 1979.cbr', 'Marvel Team-Up', '02', True, (1979, 1979)),
    ('The Punisher War Zone #13 - Psychoville, U.S.A. #02.cbr', 'The Punisher War Zone', '13', False, None),
    ('Strange Tales 058 24p.cbr', 'Strange Tales', '058', False, None),
    ('Ghost Rider 026.5 (X-Men 009) (1992).cbz', 'Ghost Rider', '026.5', False, (1992, 1992)),
])
def test_parse_name(name, series, issue, annual, years):
    p = sp.parse_name(name)
    assert (p['series'], p['issue'], p['annual'], p['years']) == (series, issue, annual, years)


@pytest.mark.unit
def test_parse_name_flags():
    assert sp.parse_name('Black Widow #01 & #02 (2010) (Variant Covers Only).cbr')['covers']
    assert sp.parse_name('Black Widow Flyer (2010).cbr')['issue'] is None


@pytest.mark.unit
def test_folder_years():
    assert sp.folder_years('Punisher War Zone (1992)/x/P 23.cbr') == (1992, 1992 + sp.FOLDER_YEAR_SPAN)
    assert sp.folder_years('Ghost Rider v3 (1990-1994)/G 26.cbz') == (1990, 1994)
    assert sp.folder_years('plain/G 26.cbz') is None


@pytest.fixture
def process(tmp_path):
    lib = tmp_path / 'lib'
    proc = tmp_path / 'process'
    ga = lib / 'Green Arrow (2001)'
    cbz(str(ga / 'Green Arrow 002 (2001).cbz'), 20)
    cbz(str(ga / 'Green Arrow 003 (2001).cbz'), 1)
    an2001, an2011 = lib / 'Action Comics (1938)', lib / 'Action Comics (2011)'
    comics = [(1, 'Green Arrow', '2001', str(ga)), (2, 'Action Comics', '1938', str(an2001)),
              (3, 'Action Comics', '2011', str(an2011)),
              (4, 'The Punisher: War Zone', '1992', str(lib / 'The Punisher War Zone (1992)'))]
    issues = [(10, 1, '2', 'Downloaded', 'Green Arrow 002 (2001).cbz', '2001-05-01'),
              (11, 1, '3', 'Downloaded', 'Green Arrow 003 (2001).cbz', '2001-06-01'),
              (12, 1, '4', 'Downloaded', 'Green Arrow 004 (2001).cbz', '2001-07-01'),
              (13, 1, '5', 'Wanted', None, '2001-08-01'),
              (20, 2, '2', 'Downloaded', 'a.cbz', '1938-07-01'), (30, 3, '2', 'Wanted', None, '2011-12-01'),
              (40, 4, '23', 'Wanted', None, '1994-01-01')]
    db = make_db(tmp_path, comics, issues)
    pack = proc / 'Green Arrow (2001-2007) pack'
    cbz(str(pack / 'Green Arrow 002 (2001) (digital-Empire).cbz'), 20)       # have it
    cbz(str(pack / 'Green Arrow 003 (2001) (digital-Empire).cbz'), 20, pad=400)   # library copy is a cover
    cbz(str(pack / 'Green Arrow 004 (2001) (digital-Empire).cbz'), 20)       # library file gone
    cbz(str(pack / 'Green Arrow 005 (2001) (digital-Empire).cbz'), 20)       # wanted
    (pack / 'Green Arrow 006 (2001).cbr').write_bytes(b'')                    # empty, not in series
    cbz(str(proc / 'Action Comics 002.cbz'), 20)                              # two series have #2
    cbz(str(proc / 'Action Comics 002 (1938).cbz'), 20)                       # the year decides
    cbz(str(proc / 'Action Comics 002 (1975).cbz'), 20)
    cbz(str(proc / 'Punisher War Zone (1992)' / 'The Punisher War Zone #23 - Suicide Run #02.cbr'), 20)
    cbz(str(proc / 'Doctor Who 001 (2014).cbz'), 20)
    return {'tmp': tmp_path, 'db': db, 'proc': proc, 'cfg': config(tmp_path)}


@pytest.mark.unit
def test_sort_verdicts(process):
    conn = sqlite3.connect(process['db'])
    conn.row_factory = sqlite3.Row
    index = sp.build_index(conn)
    v = {rel: sp.classify(conn, index, str(process['proc']), rel)['verdict']
         for rel in sp.comic_files(str(process['proc']))}
    pack = 'Green Arrow (2001-2007) pack/'
    assert v[pack + 'Green Arrow 002 (2001) (digital-Empire).cbz'] == 'ALREADY_HAVE'
    assert v[pack + 'Green Arrow 003 (2001) (digital-Empire).cbz'] == 'UPGRADE'
    assert v[pack + 'Green Arrow 004 (2001) (digital-Empire).cbz'] == 'HAVE_NO_FILE'
    assert v[pack + 'Green Arrow 005 (2001) (digital-Empire).cbz'] == 'WANTED'
    assert v[pack + 'Green Arrow 006 (2001).cbr'] == 'NOT_IN_SERIES+NOT_ARCHIVE'
    assert v['Action Comics 002.cbz'] == 'AMBIGUOUS'
    assert v['Action Comics 002 (1938).cbz'] == 'HAVE_NO_FILE'
    assert v['Action Comics 002 (1975).cbz'] == 'AMBIGUOUS'
    assert v['Punisher War Zone (1992)/The Punisher War Zone #23 - Suicide Run #02.cbr'] == 'WANTED'
    assert v['Doctor Who 001 (2014).cbz'] == 'NOT_WATCHED'


@pytest.mark.unit
def test_sort_dry_run_moves_nothing(process):
    before = sorted(sp.comic_files(str(process['proc'])))
    sp.main(['--db', process['db'], '--config', process['cfg']])
    assert sorted(sp.comic_files(str(process['proc']))) == before
    assert 'would move' in (process['tmp'] / 'logs' / 'process-folder-report.csv').read_text()


@pytest.mark.unit
def test_sort_run_moves_only_already_have(process):
    sp.main(['--db', process['db'], '--config', process['cfg'], '--run'])
    moved = process['tmp'] / 'process-review' / 'already-in-library' / 'Green Arrow (2001-2007) pack'
    assert sorted(os.listdir(moved)) == ['Green Arrow 002 (2001) (digital-Empire).cbz']
    left = sorted(sp.comic_files(str(process['proc'])))
    assert 'Green Arrow (2001-2007) pack/Green Arrow 003 (2001) (digital-Empire).cbz' in left
    assert len(left) == 9


@pytest.mark.unit
def test_sort_run_removes_folders_it_emptied(process):
    solo = process['proc'] / 'solo' / 'inner'
    cbz(str(solo / 'Green Arrow 002 (2001).cbz'), 20)
    sp.main(['--db', process['db'], '--config', process['cfg'], '--run'])
    assert not (process['proc'] / 'solo').exists()
    assert process['proc'].exists()


@pytest.mark.unit
def test_sort_refuses_review_inside_process(process):
    with pytest.raises(SystemExit):
        sp.main(['--db', process['db'], '--config', process['cfg'], '--review', str(process['proc'] / 'r')])
