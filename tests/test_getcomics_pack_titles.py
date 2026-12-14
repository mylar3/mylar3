"""What check_for_pack makes of real GetComics post titles.

Each pack title below was seen on GetComics (in ddl_info or the logs) or is one Mylar grabbed for the wrong
issue. The expected values are what the matcher needs to pick the right series:
  series  - the name to match against, without the issue range, year or volume. An annuals-only pack keeps
            'Annual' in the name (Mylar keeps annuals as their own series, eg. 'Action Comics Annual').
  issues  - the main issue range (spaces ignored when comparing).
  year    - the year or year range, None when the title has none.
  volume  - the volume number as a string, None when the title has none.
  annuals - True when annuals come along with the main issues ('+ Annuals').
"""
import os

import pytest

from mylar import getcomics

DATA = os.path.join(os.path.dirname(__file__), 'data', 'getcomics_single_titles.txt')


@pytest.fixture
def gc():
    g = object.__new__(getcomics.GC)   # check_for_pack only needs the pack markers and the query
    g.pack_receipts = ['+ TPBs', '+TPBs', '+ TPB', '+TPB', 'TPB', '+ Deluxe Books', '+ Annuals', '+Annuals', ' & ']
    g.query = {'issue': '1', 'year': '2000'}
    return g


def pack(series, issues, year=None, volume=None, annuals=False):
    return {'series': series, 'issues': issues, 'year': year, 'volume': volume, 'annuals': annuals}


PACKS = [
    # parsed correctly today
    ('Batman and Robin Vol. 1 #1 - 26 (2009-2011)', pack('Batman and Robin', '#1 - 26', '2009-2011', '1')),
    ('Captain America Vol. 6 #1 - 19', pack('Captain America', '#1 - 19', None, '6')),
    ('Captain America Vol. 6 #1 - 19 (2011-2012)', pack('Captain America', '#1 - 19', '2011-2012', '6')),
    ('Fantastic Four Vol. 1 #1 - 416 + Annuals (1961-1966)',
     pack('Fantastic Four', '#1 - 416', '1961-1966', '1', annuals=True)),
    ('Guardians 3000 #1 - 4 (2015)', pack('Guardians 3000', '#1 - 4', '2015')),
    ('Iron Fist Vol. 1 #1 - 15', pack('Iron Fist', '#1 - 15', None, '1')),
    ('Justice League 3000 #1 - 12 (2014-2015)', pack('Justice League 3000', '#1 - 12', '2014-2015')),
    ('Nova Vol. 5 #1 - 31 (2013-2015)', pack('Nova', '#1 - 31', '2013-2015', '5')),
    ('Red Robin #1 - 26 (2009-2011)', pack('Red Robin', '#1 - 26', '2009-2011')),
    ('Spider-Man 2099 #1 - 12 (2014-2015)', pack('Spider-Man 2099', '#1 - 12', '2014-2015')),
    ('Spider-Man 2099 #1 - 46 (1992-1996)', pack('Spider-Man 2099', '#1 - 46', '1992-1996')),
    ('Star Wars - Darth Maul - Son Of Dathomir #1 - 4', pack('Star Wars - Darth Maul - Son Of Dathomir', '#1 - 4')),
    ('Superior Spider-Man Team-Up #1 - 12 & Special', pack('Superior Spider-Man Team-Up', '#1 - 12')),
    ('The Incredible Hulk Vol. 2 #102 - 474 + Annuals (1968-1999)',
     pack('The Incredible Hulk', '#102 - 474', '1968-1999', '2', annuals=True)),
    ('The Monarchy Vol. 1 #1 - 12 (2001-2002)', pack('The Monarchy', '#1 - 12', '2001-2002', '1')),
    ('The Punisher Vol. 8 #1 - 16 (2011-2012)', pack('The Punisher', '#1 - 16', '2011-2012', '8')),
    ('Thunderbolts Vol. 1 #1 - 174 (1997-2012)', pack('Thunderbolts', '#1 - 174', '1997-2012', '1')),
    ('WildCats #1 - 30 (2008-2011)', pack('WildCats', '#1 - 30', '2008-2011')),
    ('X-Factor #1 - 262 (2004-2013) (HD-Upscaled)', pack('X-Factor', '#1 - 262', '2004-2013')),
    ('Tales to Astonish Vol. 1 #1 - 101 (1959-1968)', pack('Tales to Astonish', '#1 - 101', '1959-1968', '1')),
    ('Arkham Asylum: Living Hell #1 - 6 (2003)', pack('Arkham Asylum: Living Hell', '#1 - 6', '2003')),
    ('Giant Size X-Men #1 - 4 (1975-2007)', pack('Giant Size X-Men', '#1 - 4', '1975-2007')),
    ('Thor #600 - 621 (2009-2011)', pack('Thor', '#600 - 621', '2009-2011')),
    ('Wolverine Vol. 3 #1 - 90 + Annuals', pack('Wolverine', '#1 - 90', None, '3', annuals=True)),
    ('Thor Annual #1 - 24 (1965-2012)', pack('Thor Annual', '#1 - 24', '1965-2012')),
    ('Alias #1 - 28 (2001)', pack('Alias', '#1 - 28', '2001')),

    # issues with trades thrown in: still a pack of issues, named without the extras
    ('Howard the Duck Vol. 1 #1 - 33 + TPBs (1976-1979 + 2015-2016)',
     pack('Howard the Duck', '#1 - 33', '1976-1979', '1')),
    ('Alias #1 - 28 + TPB Vol. 2 - 3 (2001-2004+2015)', pack('Alias', '#1 - 28', '2001-2004')),

    # these were parsed wrongly, and each was grabbed for the wrong series or broke the search page
    # was: ' & ' is taken for a pack add-on, so the series became 'Superman'
    ('Superman & Bugs Bunny #1 - 4 (2000)', pack('Superman & Bugs Bunny', '#1 - 4', '2000')),
    # was: ' & ' cut the series down to 'Deadpool'
    ('Deadpool & Cable Ultimate Collection Book 1 - 3 (2010-2019)',
     pack('Deadpool & Cable Ultimate Collection', '1 - 3', '2010-2019')),
    # was: '(Annual)' is dropped with the brackets, so it matched the main Thor series
    ('Thor (Annual) #1 - 24 (1965-2012)', pack('Thor Annual', '#1 - 24', '1965-2012')),
    # was: '+ Annual' (singular) isn't a known add-on, so it stays in the series name
    ('Earth 2 #0 - 29 + Annual (2012-2014)', pack('Earth 2', '#0 - 29', '2012-2014', annuals=True)),
    # was: removing the volume leaves a double space in the series name
    ('Action Comics Vol. 1 Annual #1 - 13 (1991-2011)',
     pack('Action Comics Annual', '#1 - 13', '1991-2011', '1')),
    # was: the annuals' own range is left in the series name
    ('The Adventures of Superman #424 - 649 + Annuals #1 - 9 (1986-2006)',
     pack('The Adventures of Superman', '#424 - 649', '1986-2006', annuals=True)),
    # was: a range without spaces raises IndexError
    ('X-Men 92 #1-4 (2016)', pack('X-Men 92', '#1-4', '2016')),
    # was: a range without spaces raises IndexError
    ('Amazing Spider-Man Presents - Anti-Venom - New Ways to Live #1-3',
     pack('Amazing Spider-Man Presents - Anti-Venom - New Ways to Live', '#1-3')),
]


def _ids(param):
    return param[0]


@pytest.mark.unit
@pytest.mark.parametrize('title, expected', PACKS, ids=[_ids(p) for p in PACKS])
def test_pack_title(gc, title, expected):
    result = gc.check_for_pack(title)
    assert result['pack'] is True
    got = {k: result[k] for k in expected}
    got['issues'] = got['issues'].replace(' ', '')
    want = dict(expected, issues=expected['issues'].replace(' ', ''))
    assert got == want


def _single_titles():
    with open(DATA, encoding='utf-8') as f:
        return [line.rstrip('\n') for line in f if line.strip() and not line.startswith('#')]


@pytest.mark.unit
def test_single_issue_titles_are_not_packs(gc):
    titles = _single_titles()
    assert len(titles) > 200
    packs = [t for t in titles if gc.check_for_pack(t)['pack'] is not False]
    assert packs == []


@pytest.mark.unit
def test_single_issue_titles_keep_their_whole_name(gc):
    # a title that isn't a pack is matched on as it is - nothing (eg. after an '&') may be cut off
    changed = [t for t in _single_titles() if gc.check_for_pack(t)['series'] != t]
    assert changed == []


@pytest.mark.unit
@pytest.mark.parametrize('title', ['X-23 (2010)', 'X-23', 'Spider-Man 2099 #1 (2014)', 'Batman - Year One (2005)'])
def test_hyphenated_names_are_not_ranges(gc, title):
    assert gc.check_for_pack(title)['pack'] is False


@pytest.mark.unit
def test_a_title_that_cannot_be_parsed_is_not_a_pack(gc, monkeypatch):
    # one odd title used to raise out of check_for_pack and abort the whole search page
    def boom(*a, **k):
        raise IndexError('string index out of range')
    monkeypatch.setattr(gc, '_check_for_pack', boom)
    result = gc.check_for_pack('Some Odd Title #1-')
    assert result['pack'] is False and result['series'] == 'Some Odd Title #1-'


@pytest.mark.unit
@pytest.mark.parametrize('title, booktype', [
    # issue packs - matched against a series' issues
    ('Alias #1 - 28 (2001)', 'issue'),
    ('Howard the Duck Vol. 1 #1 - 33 + TPBs (1976-1979 + 2015-2016)', 'issue'),
    ('Alias #1 - 28 + TPB Vol. 2 - 3 (2001-2004+2015)', 'issue'),
    ('X-Men Vol. 2 #1 - 10 + Annuals (1991-1992)', 'issue'),
    # runs of collected volumes - 'Vol. 1 - 5' isn't issues #1-5, so they never match a series' issues
    ('Strange Tales Vol. 1 - 5 (Collection) (1951-2011)', 'TPB/GN/HC/One-Shot'),
    ('Marvel Spotlight Vol. 1 - 3 (Collection) (1971-2011)', 'TPB/GN/HC/One-Shot'),
    ('Jungle Action Vol. 1 - 2 (1954-1976)', 'TPB/GN/HC/One-Shot'),
    ('Saga Vol. 1 - 9 (TPB) (2012-2018)', 'TPB/GN/HC/One-Shot'),
])
def test_pack_booktype(gc, title, booktype):
    assert gc.check_for_pack(title)['gc_booktype'] == booktype
