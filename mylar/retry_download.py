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

"""Give a failed blackhole download one more try with the same NZB before it is marked as failed.

A download can fail because of the download client rather than the release itself (a dropped connection,
a client bug), so the first time a blackhole download fails Mylar drops the very same NZB back into the
blackhole folder and leaves the issue Snatched. If that second download fails too, the result is marked as
failed as usual (and, with automatic failed handling on, the issue is searched for again).

To do that, a copy of every NZB sent to the blackhole folder is kept in <cache dir>/blackhole_nzbs for
KEEP_DAYS days. The retry is recorded in the failed table with the status RETRY_STATUS, which markFailed
later overwrites with 'Failed'.
"""

import hashlib
import os
import shutil
import time

import mylar
from mylar import db, helpers, logger

KEEP_DAYS = 30
RETRY_STATUS = 'Retrysame'
FOLDER_NAME = 'blackhole_nzbs'


def _root():
    cache_dir = getattr(mylar.CONFIG, 'CACHE_DIR', None)
    return os.path.join(cache_dir, FOLDER_NAME) if cache_dir else None


def _folder_for(nzbid):
    root = _root()
    if root is None or not nzbid:
        return None
    return os.path.join(root, hashlib.sha1(str(nzbid).encode('utf-8')).hexdigest())


def _prune(root):
    cutoff = time.time() - KEEP_DAYS * 86400
    for entry in os.scandir(root):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry.path)
        except OSError:
            pass


def keep_sent_nzb(nzbpath, nzbname, nzbid):
    """Keep a copy of an NZB that is about to be moved into the blackhole folder, so the same download can be
    sent again if it fails. Never raises - without a copy a failure is simply marked as failed straight away."""
    folder = _folder_for(nzbid)
    if folder is None:
        return None
    try:
        if os.path.isdir(folder):
            shutil.rmtree(folder)
        os.makedirs(folder)
        dest = os.path.join(folder, os.path.basename(nzbname))
        shutil.copy2(nzbpath, dest)
        _prune(os.path.dirname(folder))
        return dest
    except (OSError, IOError) as e:
        logger.warn('[RETRY-DOWNLOAD] Unable to keep a copy of %s for a retry: %s' % (nzbname, e))
        return None


def kept_nzb(nzbid):
    """The kept copy of the NZB with this id, or None."""
    folder = _folder_for(nzbid)
    if folder is None or not os.path.isdir(folder):
        return None
    files = [f for f in os.listdir(folder) if os.path.isfile(os.path.join(folder, f))]
    return os.path.join(folder, files[0]) if files else None


def discard_kept_nzb(nzbid):
    folder = _folder_for(nzbid)
    if folder is not None and os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)


def already_retried(row):
    """True if this download (an nzblog row) has already been sent to the download client a second time."""
    myDB = db.DBConnection()
    return myDB.selectone('SELECT 1 FROM failed WHERE ID=? AND Provider=? AND Status=?',
                          [row['ID'], row['PROVIDER'], RETRY_STATUS]).fetchone() is not None


def resend(row, reason):
    """Send a failed download (an nzblog row of a Snatched download) to the blackhole folder again, unless it
    has been retried already. Returns True if it was sent again, False if it should be marked as failed."""
    if not mylar.USE_BLACKHOLE:
        return False
    blackhole = getattr(mylar.CONFIG, 'BLACKHOLE_DIR', None)
    if not blackhole or not os.path.isdir(blackhole):
        return False
    if already_retried(row):
        logger.info('[RETRY-DOWNLOAD] %s - the download %s already failed once before, so it will not be retried again.'
                    % (reason, row['NZBName']))
        return False
    nzb = kept_nzb(row['ID'])
    if nzb is None:
        logger.fdebug('[RETRY-DOWNLOAD] No copy of the NZB for %s was kept, so it cannot be retried.' % row['NZBName'])
        return False
    try:
        shutil.copy2(nzb, os.path.join(blackhole, os.path.basename(nzb)))
    except (OSError, IOError) as e:
        logger.warn('[RETRY-DOWNLOAD] Unable to put %s back in the blackhole folder: %s' % (os.path.basename(nzb), e))
        return False

    myDB = db.DBConnection()
    myDB.upsert('failed',
                {'Status': RETRY_STATUS, 'IssueID': row['IssueID'], 'ComicID': row['ComicID'], 'DateFailed': helpers.now()},
                {'ID': row['ID'], 'Provider': row['PROVIDER'], 'NZBName': row['NZBName'] or row['AltNZBName'] or ''})
    logger.info('[RETRY-DOWNLOAD] %s - sent the same download (%s) to the download client again (IssueID %s). It will be'
                ' marked as failed if it fails a second time.' % (reason, os.path.basename(nzb), row['IssueID']))
    return True
