#  This file is part of Mylar.
#
#  Mylar is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mylar is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mylar.  If not, see <http://www.gnu.org/licenses/>.

"""Spot a download that holds only a cover, not the issue it was grabbed for.

Variant-cover scans get posted under the issue's own name, eg. a "(Cover ONLY)" release or an incentive variant
cover with a scanner's tag page. The search side only rejects a result whose title says "cover only", so these got
filed into the library as the issue. Opening the archive and counting its pages catches them whatever they are
called."""

import os
import re
import statistics
import zipfile

from lib.rarfile import rarfile

PAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.avif', '.jxl')
ARCHIVE_EXTENSIONS = ('.cbz', '.cbr', '.zip', '.rar')

# A file with this many pages or fewer is a cover (or a cover and a scanner's tag page), not an issue.
MAX_COVER_PAGES = 3
# A file with fewer than this share of the pages its series' other issues have is not the whole issue...
SERIES_PAGE_SHARE = 0.25
# ...when at least this many of the series' other issues could be counted.
MIN_SERIES_SAMPLE = 3
# How many of the series' other issues to open (spread across the folder) to get its usual page count.
SERIES_SAMPLE = 9

_COVER_TAG = re.compile(r'covers?only')


def cover_tag(filename):
    """True when a filename says it is covers only, eg. 'X-Men 023 (2012) (Cover ONLY) (ScanDog).cbz'."""
    return bool(_COVER_TAG.search(re.sub(r'[\s_.\-]', '', os.path.basename(filename)).lower()))


def page_count(path):
    """The number of images in a cbz/cbr (whatever its extension says it is), or None if it can't be read."""
    try:
        with open(path, 'rb') as f:
            head = f.read(4)
        if head[:2] == b'PK':
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
        elif head == b'Rar!':
            with rarfile.RarFile(path) as rf:
                names = rf.namelist()
        else:
            return None
    except Exception:
        return None
    return sum(1 for n in names
               if n.lower().endswith(PAGE_EXTENSIONS) and '__macosx' not in n.lower()
               and not os.path.basename(n).startswith('._'))


def series_page_count(series_dir, exclude=None):
    """The median page count of the issues already in series_dir (a sample of them), or None when fewer than
    MIN_SERIES_SAMPLE of them could be counted."""
    try:
        names = sorted(n for n in os.listdir(series_dir) if n.lower().endswith(ARCHIVE_EXTENSIONS))
    except OSError:
        return None
    if exclude:
        names = [n for n in names if n != os.path.basename(exclude)]
    step = max(1, len(names) // SERIES_SAMPLE)
    counts = [c for c in (page_count(os.path.join(series_dir, n)) for n in names[::step][:SERIES_SAMPLE]) if c]
    if len(counts) < MIN_SERIES_SAMPLE:
        return None
    return statistics.median(counts)


def cover_only_reason(path, series_dir=None):
    """Why the archive at path is not a whole issue - a cover-only release - or None if it looks like one.
    With series_dir (the series' folder in the library) it is also compared with the series' other issues.
    A file that can't be opened is left alone here: the corrupt-file checks deal with that."""
    if cover_tag(path):
        return 'its name says it is covers only'
    pages = page_count(path)
    if pages is None:
        return None
    if pages <= MAX_COVER_PAGES:
        return 'it has only %s page%s' % (pages, '' if pages == 1 else 's')
    if series_dir:
        usual = series_page_count(series_dir, exclude=path)
        if usual and pages < SERIES_PAGE_SHARE * usual:
            return 'it has %s pages where the series\' issues usually have %s' % (pages, int(usual))
    return None
