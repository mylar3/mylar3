"""coveronly tells a cover-only release from a whole issue by its name and by counting its pages."""
import zipfile

from mylar import coveronly


def _cbz(path, pages, extra=('ComicInfo.xml',)):
    with zipfile.ZipFile(path, 'w') as zf:
        for i in range(pages):
            zf.writestr('page_%03d.jpg' % i, b'x')
        for name in extra:
            zf.writestr(name, b'<ComicInfo/>')
    return str(path)


def test_cover_tag_in_any_spelling():
    assert coveronly.cover_tag('X-Men 023 (2012) (Cover ONLY) (ScanDog).cbz')
    assert coveronly.cover_tag('Venom_002_(2011)_(Covers_Only).cbr')
    assert coveronly.cover_tag('/dl/Earth 2 001 (2012) (cover-only).cbz')
    assert not coveronly.cover_tag('Batman 050 (2018) (Variant Cover) (Digital).cbz')
    assert not coveronly.cover_tag('Coverage 001 (2020).cbz')


def test_one_or_two_images_is_a_cover(tmp_path):
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'Venom 002 (2011).cbz', 1)) == 'it has only 1 page'
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'She-Hulk 008 (2006).cbz', 2)) == 'it has only 2 pages'


def test_a_whole_issue_passes(tmp_path):
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'Saga 001 (2012).cbz', 24)) is None


def test_mac_resource_forks_are_not_pages(tmp_path):
    path = _cbz(tmp_path / 'Saga 002 (2012).cbz', 1, extra=('__MACOSX/._page_000.jpg', '._cover.jpg'))
    assert coveronly.page_count(path) == 1


def test_short_against_its_series(tmp_path):
    series = tmp_path / 'Earth 2 (2012)'
    series.mkdir()
    for n in range(1, 6):
        _cbz(series / ('Earth 2 %03d (2012).cbz' % n), 22)
    incoming = _cbz(tmp_path / 'Earth 2 006 (2012).cbz', 5)
    assert coveronly.cover_only_reason(incoming) is None
    assert coveronly.cover_only_reason(incoming, str(series)) == "it has 5 pages where the series' issues usually have 22"
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'Earth 2 007 (2012).cbz', 20), str(series)) is None


def test_short_series_are_not_held_against_a_file(tmp_path):
    # Fear Itself: The Worthy issues are 7 pages each - a new one is not short for its series.
    series = tmp_path / 'Fear Itself The Worthy (2011)'
    series.mkdir()
    for n in range(1, 6):
        _cbz(series / ('Fear Itself The Worthy %03d (2011).cbz' % n), 7)
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'Fear Itself The Worthy 006 (2011).cbz', 7), str(series)) is None


def test_too_few_series_issues_to_judge(tmp_path):
    series = tmp_path / 'New (2026)'
    series.mkdir()
    _cbz(series / 'New 001 (2026).cbz', 40)
    _cbz(series / 'New 002 (2026).cbz', 40)
    assert coveronly.series_page_count(str(series)) is None
    assert coveronly.cover_only_reason(_cbz(tmp_path / 'New 003 (2026).cbz', 6), str(series)) is None


def test_the_file_itself_is_not_counted_with_its_series(tmp_path):
    series = tmp_path / 'S (2020)'
    series.mkdir()
    for n in range(1, 4):
        _cbz(series / ('S %03d (2020).cbz' % n), 24)
    upgraded = _cbz(series / 'S 004 (2020).cbz', 24)
    assert coveronly.series_page_count(str(series), exclude=upgraded) == 24


def test_unreadable_or_missing_files_are_left_to_the_corrupt_checks(tmp_path):
    junk = tmp_path / 'broken.cbz'
    junk.write_bytes(b'not an archive')
    assert coveronly.page_count(str(junk)) is None
    assert coveronly.cover_only_reason(str(junk)) is None
    assert coveronly.cover_only_reason(str(tmp_path / 'missing.cbz')) is None
    assert coveronly.series_page_count(str(tmp_path / 'no such folder')) is None
