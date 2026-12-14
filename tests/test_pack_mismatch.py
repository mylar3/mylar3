"""pack_mismatch against the packs Mylar really grabbed, with each series' issue numbers and same-name series
as they are in the library's db."""
import pytest

from mylar.search_filer import pack_mismatch, pack_numbers


def run(*ranges):
    return [n for a, b in ranges for n in range(a, b + 1)]


WOLVERINE_2010 = run((1, 20), (300, 317), (1000, 1000))
THOR_2007 = run((1, 12), (600, 621))


@pytest.mark.unit
@pytest.mark.parametrize('issues, numbers', [
    ('#1 - 90', list(range(1, 91))),
    ('#1-4', [1, 2, 3, 4]),
    ('1 - 3', [1, 2, 3]),
    ('#600 - 621', list(range(600, 622))),
    ('#5', [5]),
    ('None', None),
    ('#10 - 2', None),
])
def test_pack_numbers(issues, numbers):
    assert pack_numbers(issues) == numbers


# (pack series, issues, years, searched series, smode, series year, series numbers, other same-name starts)
WRONG = [
    pytest.param('Wolverine', '#1 - 90', None, 'Wolverine', None, '2010', WOLVERINE_2010, ['2003', '2020', '2024'],
                 'only 20 of its 90', id='Wolverine Vol. 3 #1-90 for Wolverine (2010)'),
    pytest.param('Thor Annual', '#1 - 24', '1965-2012', 'Thor', None, '2007', THOR_2007, ['1966', '1998'],
                 'pack of annuals', id='Thor (Annual) #1-24 for Thor (2007) #1'),
    pytest.param('Earth 2', '#0 - 29', '2012-2014', 'Earth 2 Annual', None, '2013', run((1, 2)), [],
                 'not a pack of annuals', id='Earth 2 #0-29 + Annual for Earth 2 Annual #2'),
    pytest.param('The Punisher', '#1 - 16', '2011-2012', 'Punisher', None, '2009', run((1, 16)), [],
                 'series started in 2009', id='The Punisher Vol. 8 (2011-2012) for Punisher (2009)'),
    pytest.param('Nova', '#1 - 7', '2017', 'Nova', None, '2016', run((1, 11)), ['1976', '2013', '2017'],
                 'other Nova series', id='Nova #1-7 (2017) for Nova (2016)'),
    pytest.param('Thor Annual', '#1 - 24', '1965-2012', 'Thor Annual', 'want_ann', '1966', run((2, 13)), [],
                 'annuals are kept with their series', id='any pack for an annual held with its series'),
]

RIGHT = [
    pytest.param('Thor', '#600 - 621', '2009-2011', 'Thor', None, '2007', THOR_2007, ['1966', '1998', '2014'],
                 id='Thor #600-621 for Thor (2007)'),
    pytest.param('Fantastic Four', '#1 - 416', '1961-1966', 'Fantastic Four', None, '1961', run((1, 416)),
                 ['1996', '1998', '2013'], id='Fantastic Four Vol. 1 #1-416'),
    pytest.param('The Incredible Hulk', '#102 - 474', '1968-1999', 'The Incredible Hulk', None, '1968',
                 run((102, 474)), ['1962'], id='The Incredible Hulk Vol. 2 #102-474'),
    pytest.param('Captain America', '#1 - 19', '2011-2012', 'Captain America', None, '2011', run((1, 19)),
                 ['1968', '2002', '2013'], id='Captain America Vol. 6 #1-19'),
    pytest.param('Action Comics Annual', '#1 - 13', '1991-2011', 'Action Comics Annual', None, '1987',
                 run((1, 13)), ['2012'], id='Action Comics Vol. 1 Annual #1-13 (GetComics years are off)'),
    pytest.param('Giant Size X-Men', '#1 - 4', '1975-2007', 'Giant-Size X-Men', None, '1975', run((1, 4)), [],
                 id='Giant Size X-Men #1-4'),
    pytest.param('Earth 2', '#0 - 29', '2012-2014', 'Earth 2', None, '2012', run((0, 32)), [],
                 id='Earth 2 #0-29 + Annual for Earth 2'),
    pytest.param('Thor Annual', '#1 - 24', '1965-2012', 'Thor Annual', None, '1966', run((2, 13)),
                 ['2009', '2015'], id='Thor Annual #1-24 for Thor Annual (1966)'),
    pytest.param('Nova', '#1 - 7', '2017', 'Nova', None, '2017', run((1, 7)), ['1976', '2016'],
                 id='Nova #1-7 (2017) for Nova (2017)'),
    pytest.param('Wolverine', '#1 - 90', None, 'Wolverine', None, '2003', [], [],
                 id='no issue numbers in the db - range not checked'),
]


@pytest.mark.unit
@pytest.mark.parametrize('pack_series, issues, years, comic, smode, series_year, numbers, others, why', WRONG)
def test_wrong_packs_are_skipped(pack_series, issues, years, comic, smode, series_year, numbers, others, why):
    reason = pack_mismatch(pack_series, issues, years, comic, smode, series_year, numbers, others)
    assert reason and why in reason


@pytest.mark.unit
@pytest.mark.parametrize('pack_series, issues, years, comic, smode, series_year, numbers, others', RIGHT)
def test_right_packs_are_kept(pack_series, issues, years, comic, smode, series_year, numbers, others):
    assert pack_mismatch(pack_series, issues, years, comic, smode, series_year, numbers, others) is None


# --- a real GetComics pack result taken through the search filer ---------------------------------------------

import types

import mylar
from mylar import db, helpers, logger, search_filer


class _Config(mylar.config.Config):
    # settings the filer reads that a bare Config doesn't load are off
    def __getattr__(self, name):
        if name.isupper():
            return None
        raise AttributeError(name)


@pytest.fixture
def filer(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(mylar, 'CONFIG', _Config('./nothing'))
    monkeypatch.setattr(mylar.CONFIG, 'IGNORE_SEARCH_WORDS', [], raising=False)
    monkeypatch.setattr(mylar.CONFIG, 'CUSTOM_ISSUE_EXCEPTIONS', [], raising=False)
    monkeypatch.setattr(mylar.CONFIG, 'DDL_ALLOW_PACKS', True, raising=False)
    monkeypatch.setattr(mylar.CONFIG, 'DDL_PACK_MB_PER_WANTED', 1000, raising=False)
    monkeypatch.setattr(mylar, 'PACK_ISSUEIDS_DONT_QUEUE', {}, raising=False)
    myDB = db.DBConnection()
    myDB.action('CREATE TABLE comics (ComicID TEXT, ComicName TEXT, ComicYear TEXT, AllowPacks INTEGER)')
    myDB.action('CREATE TABLE issues (IssueID TEXT, ComicID TEXT, Issue_Number TEXT, Int_IssueNumber INTEGER,'
                ' Status TEXT)')
    for comicid, year, numbers in (('35263', '2010', WOLVERINE_2010), ('11111', '2003', run((1, 74)))):
        myDB.action('INSERT INTO comics VALUES (?, ?, ?, NULL)', [comicid, 'Wolverine', year])
        for n in numbers:
            myDB.action("INSERT INTO issues VALUES (?, ?, ?, ?, 'Downloaded')",
                        ['%s-%s' % (comicid, n), comicid, str(n), n * 1000])

    skipped, looked_up = [], []
    real_info = logger.info
    monkeypatch.setattr(logger, 'info', lambda msg, *a, **k: skipped.append(msg) if '[PACK]' in msg else real_info(msg, *a, **k))

    real_find = helpers.issue_find_ids

    def issue_find_ids(*args):
        looked_up.append(args)
        return real_find(*args)
    monkeypatch.setattr(helpers, 'issue_find_ids', issue_find_ids)
    yield types.SimpleNamespace(skipped=skipped, looked_up=looked_up, db=myDB)
    db.close_thread_connections()


def _search(comicid, series_year, size='9G'):
    title = 'Wolverine Vol. 3 #1 - 90 + Annuals'
    entry = {'title': 'Wolverine Vol. 3 (2003-2009)', 'filename': title, 'pack': True, 'series': 'Wolverine',
             'issues': '#1 - 90', 'year': '2003-2009', 'gc_booktype': 'issue', 'size': size,
             'link': 'https://getcomics.org/x', 'id': '123', 'site': 'DDL(GetComics)',
             'pubdate': 'Mon, 14 Dec 2026 10:00:00'}
    is_info = {'ComicName': 'Wolverine', 'nzbprov': 'DDL(GetComics)', 'RSS': 'no', 'UseFuzzy': None,
               'StoreDate': None, 'IssueDate': '%s-01-01' % series_year, 'digitaldate': None, 'booktype': None,
               'ignore_booktype': False, 'SeriesYear': series_year, 'ComicVersion': None, 'IssDateFix': 'no',
               'ComicYear': series_year, 'IssueID': '%s-3' % comicid, 'ComicID': comicid, 'IssueNumber': '3',
               'manual': False, 'newznab_host': None, 'torznab_host': None, 'oneoff': False, 'tmpprov': None,
               'SARC': None, 'IssueArcID': None, 'cmloopit': 1, 'findcomiciss': '3', 'intIss': 3000,
               'chktpb': 0, 'provider_stat': {}, 'smode': None}
    return search_filer.search_check()._process_entry(entry, is_info)


@pytest.mark.unit
def test_a_pack_of_another_series_is_skipped_by_the_filer(filer):
    assert _search('35263', '2010') is None
    assert filer.looked_up == []
    assert len(filer.skipped) == 1 and 'only 20 of its 90' in filer.skipped[0]


@pytest.mark.unit
def test_a_pack_of_the_series_goes_on_to_the_issue_lookup(filer):
    _search('11111', '2003')
    assert filer.skipped == []
    assert len(filer.looked_up) == 1


# --- step 4: whether a matching pack is worth grabbing --------------------------------------------------------

from mylar.search_filer import pack_size_mb, pack_too_big


@pytest.mark.unit
@pytest.mark.parametrize('size, mb', [('472M', 472), ('17.5G', 17920), ('9G', 9216), ('850K', 850 / 1024),
                                      ('1.2 GB', 1228.8), ('0M', None), (None, None), ('', None), ('big', None)])
def test_pack_size_mb(size, mb):
    assert pack_size_mb(size) == (pytest.approx(mb) if mb else None)


@pytest.mark.unit
@pytest.mark.parametrize('size, wanted, limit, too_big', [
    ('17.5G', 1, 1000, True),      # Fantastic Four Vol. 1 #1-416 for one issue
    ('16.4G', 3, 1000, True),      # The Incredible Hulk Vol. 2 #102-474
    ('472M', 1, 1000, False),      # Superior Spider-Man Team-Up #1-12 & Special
    ('6.7G', 8, 1000, False),
    ('2.5G', 2, 1000, True),
    ('17.5G', 1, 0, False),        # limit off
    (None, 1, 1000, False),        # size unknown
    ('900M', 0, 1000, False),      # the issue searched for always counts
])
def test_pack_too_big(size, wanted, limit, too_big):
    assert bool(pack_too_big(size, wanted, limit)) is too_big


def _statuses(filer, **status):
    for number, value in status.items():
        filer.db.action("UPDATE issues SET Status=? WHERE IssueID=?", [value, '11111-%s' % number[1:]])


@pytest.mark.unit
def test_pack_lookup_leaves_owned_issues_and_counts_wanted(filer):
    _statuses(filer, n3='Wanted', n4='Failed', n5='Skipped', n6='Archived', n7='Snatched')
    info = helpers.issue_find_ids('Wolverine', '11111', '#1 - 90', '3', 'pack1')
    assert info['valid'] is True
    assert sorted(x['issuenumber'] for x in info['issues']) == ['3', '4', '5', '7']   # not the Archived #6
    assert info['wanted'] == 2          # #3 searched for and #4 Failed; Skipped and Snatched don't count
    assert info['owned'] == 70          # 69 Downloaded + #6 Archived
    assert mylar.PACK_ISSUEIDS_DONT_QUEUE == {}   # nothing is held until the pack is chosen


@pytest.mark.unit
def test_packs_turned_off(filer, monkeypatch):
    monkeypatch.setattr(mylar.CONFIG, 'DDL_ALLOW_PACKS', False, raising=False)
    assert _search('11111', '2003') is None
    assert filer.looked_up == [] and 'turned off' in filer.skipped[0]


@pytest.mark.unit
def test_series_with_allow_packs_unticked_gets_no_packs(filer):
    filer.db.action("UPDATE comics SET AllowPacks=0 WHERE ComicID='11111'")
    assert _search('11111', '2003') is None
    assert filer.looked_up == [] and 'not allowed for Wolverine' in filer.skipped[0]


@pytest.mark.unit
def test_pack_too_big_for_what_it_would_fill_is_skipped(filer):
    _statuses(filer, n3='Wanted', n4='Failed')
    assert _search('11111', '2003', size='9G') is None
    assert len(filer.looked_up) == 1
    assert 'more than 1000 MB for each of the 2 issues' in filer.skipped[0]
    assert mylar.PACK_ISSUEIDS_DONT_QUEUE == {}


@pytest.mark.unit
def test_pack_worth_grabbing_holds_its_issues(filer):
    _statuses(filer, n3='Wanted', n4='Failed', n6='Archived')
    try:
        _search('11111', '2003', size='1.5G')
    except Exception:
        pass   # what follows (queueing the download) isn't set up here
    assert filer.skipped == []
    assert mylar.PACK_ISSUEIDS_DONT_QUEUE == {'11111-3': '123', '11111-4': '123'}



# --- booktype: what Mylar's own booktype check makes of a pack, for a Print series ----------------------------

from mylar import getcomics


def _gc_entry(title, size='500M'):
    g = object.__new__(getcomics.GC)
    g.pack_receipts = ['+ TPBs', '+TPBs', '+ TPB', '+TPB', 'TPB', '+ Deluxe Books', '+ Annuals', '+Annuals', ' & ']
    g.query = {'issue': '3', 'year': '2003'}
    p = g.check_for_pack(title)
    return {'title': p['title'], 'filename': p['filename'], 'pack': p['pack'], 'series': p['series'],
            'issues': p['issues'], 'year': p['year'], 'gc_booktype': p['gc_booktype'], 'size': size,
            'link': 'https://getcomics.org/x', 'id': '123', 'site': 'DDL(GetComics)',
            'pubdate': 'Mon, 14 Dec 2026 10:00:00'}


def _search_entry(entry):
    is_info = {'ComicName': 'Wolverine', 'nzbprov': 'DDL(GetComics)', 'RSS': 'no', 'UseFuzzy': None,
               'StoreDate': None, 'IssueDate': '2003-01-01', 'digitaldate': None, 'booktype': 'Print',
               'ignore_booktype': False, 'SeriesYear': '2003', 'ComicVersion': None, 'IssDateFix': 'no',
               'ComicYear': '2003', 'IssueID': '11111-3', 'ComicID': '11111', 'IssueNumber': '3',
               'manual': False, 'newznab_host': None, 'torznab_host': None, 'oneoff': False, 'tmpprov': None,
               'SARC': None, 'IssueArcID': None, 'cmloopit': 1, 'findcomiciss': '3', 'intIss': 3000,
               'chktpb': 0, 'provider_stat': {}, 'smode': None}
    try:
        search_filer.search_check()._process_entry(entry, is_info)
    except Exception:
        pass   # what follows a pack being chosen (queueing the download) isn't set up here


@pytest.mark.unit
def test_an_issue_pack_with_trades_reaches_the_issue_lookup(filer):
    _statuses(filer, n3='Wanted')
    _search_entry(_gc_entry('Wolverine #1 - 74 + TPBs (2003-2009)'))
    assert len(filer.looked_up) == 1 and filer.skipped == []


@pytest.mark.unit
def test_a_run_of_collected_volumes_is_not_taken_for_issues(filer):
    _statuses(filer, n3='Wanted')
    _search_entry(_gc_entry('Wolverine Vol. 1 - 5 (Collection) (2003-2009)'))
    assert filer.looked_up == []
