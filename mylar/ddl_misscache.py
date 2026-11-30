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

"""Remember GetComics live searches that found nothing, so the same issue
isn't searched again (several queries, several pages, each throttled) on every
search cycle. New uploads are still picked up from the RSS feed, which is
checked locally and is never skipped."""

import datetime
import time

import mylar
from mylar import db, logger

# Days to skip after the 1st, 2nd and 3rd+ consecutive miss, capped by DDL_MISS_CACHE_DAYS.
BACKOFF_DAYS = (1, 3, 7)
# Issues released this recently are always searched: that's when they get posted.
NEW_RELEASE_DAYS = 7


def _max_days():
    return int(getattr(mylar.CONFIG, 'DDL_MISS_CACHE_DAYS', 0) or 0)


def _skip_days(misses):
    return min(BACKOFF_DAYS[min(misses, len(BACKOFF_DAYS)) - 1], _max_days())


def _recent_release(dates, now):
    today = datetime.date.fromtimestamp(now)
    for value in dates:
        try:
            released = datetime.datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
        except (TypeError, ValueError):
            continue  # None, '0000-00-00' and the like
        if (today - released).days < NEW_RELEASE_DAYS:
            return True
    return False


def should_skip(issueid, release_dates=(), manual=False, now=None):
    """True when a recent live search for this issue found nothing and it's
    too soon to ask GetComics again."""
    if manual or not issueid or _max_days() <= 0:
        return False
    now = time.time() if now is None else now
    if _recent_release(release_dates, now):
        return False
    row = db.DBConnection().selectone(
        'SELECT LastSearched, Misses FROM ddl_misscache WHERE IssueID=?', [issueid]
    ).fetchone()
    if row is None or not row['Misses']:
        return False
    due = row['LastSearched'] + _skip_days(row['Misses']) * 86400
    if now < due:
        logger.fdebug('[DDL-MISS-CACHE] GetComics had nothing for IssueID %s on the last %s search(es) - skipping the live search until %s.'
                      % (issueid, row['Misses'], datetime.datetime.fromtimestamp(due).strftime('%Y-%m-%d %H:%M')))
        return True
    return False


def record_miss(issueid, comicid=None, now=None):
    if not issueid or _max_days() <= 0:
        return
    now = time.time() if now is None else now
    myDB = db.DBConnection()
    row = myDB.selectone('SELECT Misses FROM ddl_misscache WHERE IssueID=?', [issueid]).fetchone()
    misses = (row['Misses'] or 0) + 1 if row is not None else 1
    myDB.upsert('ddl_misscache',
                {'ComicID': comicid, 'LastSearched': now, 'Misses': misses},
                {'IssueID': issueid})


def clear(issueid=None, comicid=None):
    if not issueid and not comicid:
        return
    myDB = db.DBConnection()
    if issueid:
        myDB.action('DELETE FROM ddl_misscache WHERE IssueID=?', [issueid])
    if comicid:
        myDB.action('DELETE FROM ddl_misscache WHERE ComicID=?', [comicid])
