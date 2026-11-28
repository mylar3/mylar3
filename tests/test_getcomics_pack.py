import pytest

from mylar import getcomics


@pytest.fixture
def gc():
    g = object.__new__(getcomics.GC)   # check_for_pack only needs the pack markers
    g.pack_receipts = ['+ TPBs', '+TPBs', '+ TPB', '+TPB', 'TPB', '+ Deluxe Books', '+ Annuals', '+Annuals', ' & ']
    return g


@pytest.mark.unit
@pytest.mark.parametrize('title', [
    'Captain Marvel Vol. 4 (TPB (2014-2015)',                  # unbalanced bracket
    'Captain Marvel Vol. 4 (TPB) (2015) (Collected (Edition)',   # nested brackets
    'Saga Vol. 1 + (TPB) (2012)',
    'Batman [Rebirth] #1-50 (2016-2018)',
])
def test_titles_with_regex_characters_are_parsed(gc, title):
    # parts of the title were used as regex patterns, so brackets in a release name raised
    # re.error and aborted the whole GetComics search page
    result = gc.check_for_pack(title)
    assert result['filename'] == title and result['year']


@pytest.mark.unit
def test_pack_parsing_is_unchanged(gc):
    # same result as before the regex escaping
    result = gc.check_for_pack('X-Men Vol. 2 #1 - 10 + Annuals (1991-1992)')
    assert result == {'title': 'X-Men Vol. 2 (1991-1992)', 'filename': 'X-Men Vol. 2 #1 - 10 + Annuals (1991-1992)',
                      'series': 'X-Men', 'year': '1991-1992', 'pack': True, 'volume': '2', 'annuals': True,
                      'gc_booktype': 'issue', 'issues': '#1 - 10'}
