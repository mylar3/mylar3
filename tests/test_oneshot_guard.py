"""A series typed One-Shot is searched without an issue number; one with several issues must not be."""
import sqlite3

import pytest

import mylar
from mylar import search


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    db = sqlite3.connect(str(tmp_path / 'mylar.db'))
    db.execute('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT)')
    # Ghost Rider (2022): 21 issues that ComicVine's type guess called a One-Shot
    db.executemany("INSERT INTO issues VALUES (?, '141707', ?)", [(str(1000 + n), str(n)) for n in range(1, 22)])
    db.execute("INSERT INTO issues VALUES ('2000', '555', '1')")      # a real one-shot
    db.commit()
    db.close()


@pytest.mark.unit
def test_one_shot_with_many_issues_is_searched_by_number(library):
    assert search.numbered_booktype('One-Shot', '141707') == 'Print'
    assert search.numbered_booktype('One-Shot', 141707) == 'Print'


@pytest.mark.unit
def test_real_one_shot_keeps_its_type(library):
    assert search.numbered_booktype('One-Shot', '555') == 'One-Shot'


@pytest.mark.unit
@pytest.mark.parametrize('comicid', [None, '', '999'])      # one-offs and series not on the watchlist
def test_unknown_series_keeps_its_type(library, comicid):
    assert search.numbered_booktype('One-Shot', comicid) == 'One-Shot'


@pytest.mark.unit
@pytest.mark.parametrize('booktype', ['Print', 'TPB', 'HC', 'GN', 'Digital', None])
def test_other_types_are_untouched(library, booktype):
    assert search.numbered_booktype(booktype, '141707') == booktype


@pytest.mark.unit
def test_database_error_keeps_the_type(tmp_path, monkeypatch):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path / 'missing'))
    assert search.numbered_booktype('One-Shot', '141707') == 'One-Shot'
