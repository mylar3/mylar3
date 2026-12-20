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

import os
import shutil
import datetime
import re
import shlex
import time
import threading
import traceback
import logging
from queue import Queue
import json
import subprocess
import urllib.request, urllib.error, urllib.parse
import sys
import pathlib
import random
from xml.dom.minidom import parseString
import mylar

from mylar import logger, db, helpers, updater, notifiers, filechecker, weeklypull, getimage, coveronly


# how long an API/DDL post-processing run waits for another one to finish before giving up
PP_LOCK_WAIT = 60 * 60
_apilock_guard = threading.Lock()


def _acquire_apilock(wait=0):
    """Atomically take mylar.APILOCK, optionally waiting up to `wait` seconds for it."""
    deadline = time.time() + wait
    while True:
        with _apilock_guard:
            if not mylar.APILOCK:
                mylar.APILOCK = True
                return True
        if time.time() >= deadline:
            return False
        time.sleep(2)



def watch_digits(watch_values, watchmatch):
    """The issue number (or volume number, for collected editions) a parsed file gives for a series.

    None when the file has no number - for a one-shot that is fine: it can only be #1.
    """
    collected = any([watch_values['Type'] == 'TPB', watch_values['Type'] == 'HC', watch_values['Type'] == 'GN']) and watch_values['Total'] > 1
    one_shot = watch_values['Type'] == 'One-Shot' and watch_values['Total'] == 1
    if not (collected or one_shot):
        return watchmatch['justthedigits']
    if watchmatch['series_volume'] is not None:
        return re.sub(r'[^0-9]', '', watchmatch['series_volume']).strip()
    if watchmatch['justthedigits'] is None:
        return None
    return re.sub(r'[^0-9.\-\u00BC-\u00BE\u2150-\u215E\u221E]', '', watchmatch['justthedigits']).strip()


def import_volume(fl):
    """The volume of a parsed file as Import Results stores it ('v2'), or None."""
    volume = fl.get('series_volume')
    if volume is None or str(volume).strip() in ('', 'None'):
        return None
    volume = str(volume).strip()
    return volume if volume.lower().startswith('v') else 'v' + volume


def queue_untracked_for_import(untracked):
    """Put files whose series isn't on the watchlist onto Import Results for review.

    untracked is a list of (full path, parsed file) pairs. Nothing here asks ComicVine anything:
    the rows are the same ones a library scan writes, so picking the volume (and the CV calls
    that costs) happens only when the series is confirmed on the Import Results page.
    Returns the number of files queued; a file already listed there is left as it is.
    """
    if not untracked:
        return 0
    myDB = db.DBConnection()
    queued = 0
    series = set()
    for path, fl in untracked:
        if not os.path.isfile(path):
            continue
        if myDB.selectone('SELECT impID FROM importresults WHERE ComicLocation=?', [path]).fetchone():
            continue
        dynamicname = filechecker.FileChecker().dynamic_replace(fl['series_name'])['mod_seriesname']
        dynamicname = re.sub(r'[\|\s]', '', dynamicname.lower()).strip()
        myDB.upsert('importresults',
                    {'Status':        'Not Imported',
                     'ComicName':     fl['series_name'],
                     'DisplayName':   fl['series_name'],
                     'DynamicName':   dynamicname,
                     'ComicID':       None,
                     'IssueID':       None,
                     'Volume':        import_volume(fl),
                     'IssueNumber':   fl.get('issue_number'),
                     'ComicYear':     fl.get('issue_year'),
                     'ComicFilename': os.path.basename(path),
                     'ComicLocation': path,
                     'ImportDate':    helpers.today(),
                     'WatchMatch':    None},
                    {'impID': str(random.randint(1000000, 99999999))})
        queued += 1
        series.add(fl['series_name'])
    if queued:
        logger.info('[POST-PROCESSING] %s file(s) from %s series not on the watchlist were added to Import Results for review: %s'
                    % (queued, len(series), ', '.join(sorted(series))))
    return queued


def is_meta_cache_dir(path):
    """True only for a metatagging work folder (tempfile.mkdtemp(prefix='mylar_', dir=CACHE_DIR)).

    tidyup empties this folder, so it must never match a download folder that merely has
    'mylar_' somewhere in its path."""
    if not path or not mylar.CONFIG.CACHE_DIR or not os.path.isdir(path):
        return False
    path = os.path.realpath(path.rstrip('/\\'))
    return (os.path.basename(path).startswith('mylar_')
            and os.path.dirname(path) == os.path.realpath(mylar.CONFIG.CACHE_DIR))

def download_key(name):
    """A download name as Mylar stores it in nzblog.AltNZBName - eg. 'Deadpool Vol. 3 032 (2011) (Digital)'
    -> 'DeadpoolVol.30322011Digital' (spaces and brackets dropped), lower-cased for comparing."""
    return re.sub(r'[\s\(\)\[\]]', '', name or '').lower()


def _snatched_download_matching(keys):
    """The nzblog entry of a still-Snatched download whose name matches one of keys (see download_key),
    skipping downloads already recorded as failed."""
    keys = set(keys) - {''}
    if not keys:
        return None
    myDB = db.DBConnection()
    rows = myDB.select("SELECT n.IssueID, n.NZBName, n.AltNZBName, n.PROVIDER, n.ID, n.OneOff, s.ComicID FROM nzblog n"
                       " JOIN snatched s ON s.IssueID = n.IssueID AND s.Provider = n.PROVIDER"
                       " WHERE s.Status = 'Snatched' AND n.ID IS NOT NULL AND n.ID != ''"
                       " AND NOT EXISTS (SELECT 1 FROM failed f WHERE f.ID = n.ID AND f.Provider = n.PROVIDER AND f.Status = 'Failed')")
    for row in rows or []:
        if download_key(row['AltNZBName']) in keys or download_key(row['NZBName']) in keys:
            return row
    return None


def find_snatched_download(path, root=None):
    """The nzblog entry of the still-Snatched download that the file at path (inside the folder root) came
    from, matched on the names of the file and the folders it is in. None when nothing matches, or when
    that download has already been marked as failed."""
    rel = os.path.relpath(path, root) if root else os.path.basename(path)
    parts = [p for p in rel.split(os.sep) if p not in ('', os.curdir, os.pardir)]
    if not parts:
        return None
    names = [os.path.splitext(parts[-1])[0]] + parts[:-1]
    return _snatched_download_matching(download_key(n) for n in names)


def find_snatched_download_by_name(name):
    """The nzblog entry of the still-Snatched download called name (eg. a download client's job name)."""
    if not name:
        return None
    return _snatched_download_matching([download_key(name), download_key(os.path.splitext(name)[0])])


def fail_snatched_download(row, reason):
    """Mark a snatched download (an entry from find_snatched_download*) as failed, so that result is never
    grabbed again, and - with automatic failed handling on - search for the issue again. Returns the IssueID."""
    from mylar import Failed
    issueid, comicid = row['IssueID'], row['ComicID']
    logger.info('[FAILED-DOWNLOAD] %s - marking the %s download %s (IssueID %s) as failed.'
                % (reason, row['PROVIDER'], row['NZBName'], issueid))
    oneoffinfo = None
    if row['OneOff']:
        oneoffinfo = {'ComicName': row['NZBName'], 'IssueNumber': None}
    Failed.FailedProcessor(nzb_name=row['NZBName'] or row['AltNZBName'] or '', id=row['ID'], issueid=issueid, comicid=comicid,
                           prov=row['PROVIDER'], oneoffinfo=oneoffinfo).markFailed()

    if mylar.CONFIG.FAILED_AUTO and not row['OneOff']:
        myDB = db.DBConnection()
        # An annual can be both its own series (issues) and an annual of its parent series (annuals) under the
        # same IssueID. markFailed flags only one of the two, so reset both, or the other copy stays Snatched.
        for table in ('issues', 'annuals'):
            myDB.action("UPDATE %s SET Status='Wanted' WHERE IssueID=? AND Status IN ('Failed', 'Snatched')" % table,
                        [issueid])
        logger.info('[FAILED-DOWNLOAD] Searching for IssueID %s again, ignoring the failed result.' % issueid)
        mylar.SEARCH_QUEUE.put({'issueid': issueid, 'comicid': comicid})
    return issueid


WRITE_QUIET_SECONDS = 10


def wait_while_being_written(path, quiet=WRITE_QUIET_SECONDS):
    """Wait until the file at path hasn't been modified for `quiet` seconds, in case it is still being written.
    Only the modification time counts: renaming a file changes its ctime (on macOS among others), and
    post-processing renames every DDL download to drop the [__issueid__] from its name - going by ctime made each
    of those wait 10-20 seconds for nothing. Returns at once for a missing file or a time in the future."""
    while True:
        try:
            age = time.time() - os.path.getmtime(path)
        except OSError:
            return
        if age < 0 or age >= quiet:
            return
        time.sleep(quiet - age)


DDL_ISSUEID = re.compile(r'\[__(\d+)__\]')


def find_snatched_ddl_download(nzb_name, issueid=None):
    """The nzblog entry of the still-Snatched DDL download a post-processing request came from. The IssueID is
    the one passed in, or else the one Mylar puts in a DDL download's name (eg. 'Black Widow 01-03 (1999)[__528502__]').
    None when there's no IssueID, nothing matches, or the download has already been marked as failed."""
    if issueid is None or not str(issueid).isdigit():
        m = DDL_ISSUEID.search(nzb_name or '')
        if m is None:
            return None
        issueid = m.group(1)
    myDB = db.DBConnection()
    return myDB.selectone("SELECT n.IssueID, n.NZBName, n.AltNZBName, n.PROVIDER, n.ID, n.OneOff, s.ComicID FROM nzblog n"
                          " JOIN snatched s ON s.IssueID = n.IssueID AND s.Provider = n.PROVIDER"
                          " WHERE n.IssueID = ? AND n.PROVIDER LIKE 'DDL%' AND s.Status = 'Snatched'"
                          " AND n.ID IS NOT NULL AND n.ID != ''"
                          " AND NOT EXISTS (SELECT 1 FROM failed f WHERE f.ID = n.ID AND f.Provider = n.PROVIDER AND f.Status = 'Failed')",
                          [str(issueid)]).fetchone()


def reset_pack_issues(row):
    """A pack is snatched for one issue but marks every issue it covers as Snatched, all at the same moment. When
    the pack (row) is failed, put the other issues that are still Snatched from that grab back to Wanted - and,
    with automatic failed handling on, search for them again. Returns their IssueIDs."""
    myDB = db.DBConnection()
    grabbed = myDB.selectone("SELECT DateAdded FROM snatched WHERE IssueID=? AND Provider=? AND Status='Snatched'",
                             [row['IssueID'], row['PROVIDER']]).fetchone()
    if grabbed is None or not grabbed['DateAdded']:
        return []
    others = myDB.select("SELECT IssueID FROM snatched WHERE ComicID=? AND Provider=? AND DateAdded=? AND Status='Snatched'"
                         " AND IssueID != ?", [row['ComicID'], row['PROVIDER'], grabbed['DateAdded'], row['IssueID']])
    reset = []
    for other in others or []:
        issueid = other['IssueID']
        for table in ('issues', 'annuals'):
            current = myDB.selectone("SELECT Status FROM %s WHERE IssueID=?" % table, [issueid]).fetchone()
            if current is not None:
                if current['Status'] == 'Snatched':
                    myDB.action("UPDATE %s SET Status='Wanted' WHERE IssueID=?" % table, [issueid])
                    reset.append(issueid)
                break
    if reset:
        logger.info('[FAILED-DOWNLOAD] Set %s other issue(s) from the same pack back to Wanted: %s' % (len(reset), ', '.join(reset)))
        if mylar.CONFIG.FAILED_AUTO:
            for issueid in reset:
                mylar.SEARCH_QUEUE.put({'issueid': issueid, 'comicid': row['ComicID']})
    return reset


def reset_unfiled_pack_issues(nzb_name, issueid=None):
    """After a DDL download has been post-processed, any issue it was grabbed for that is still Snatched wasn't
    in it (eg. a pack missing a few issues, or a pack of another volume). Those used to stay Snatched forever,
    never searched again. Mark the download as failed (one failed entry per download, which stops it being
    grabbed again for any issue) and put them back to Wanted (searched again with automatic failed handling on). Returns their IssueIDs."""
    if issueid is None or not str(issueid).isdigit():
        m = DDL_ISSUEID.search(nzb_name or '')
        if m is None:
            return []
        issueid = m.group(1)
    myDB = db.DBConnection()
    grab = myDB.selectone("SELECT ID FROM ddl_info WHERE issueid=? ORDER BY updated_date DESC", [str(issueid)]).fetchone()
    if grab is None:
        return []
    rows = myDB.select("SELECT IssueID, NZBName, AltNZBName, PROVIDER, ID, OneOff FROM nzblog"
                       " WHERE ID=? AND PROVIDER LIKE 'DDL%'", [str(grab['ID'])])
    reset = []
    for r in rows or []:
        issue = None
        for table in ('issues', 'annuals'):
            issue = myDB.selectone("SELECT ComicID, Status FROM %s WHERE IssueID=?" % table, [r['IssueID']]).fetchone()
            if issue is not None:
                break
        if issue is None or issue['Status'] != 'Snatched':
            continue
        row = dict(r)
        row['ComicID'] = issue['ComicID']
        fail_snatched_download(row, '%s did not contain this issue' % nzb_name)
        reset.append(r['IssueID'])
    if reset:
        logger.info('[POST-PROCESSING] %s did not contain %s of the issues it was grabbed for - set back to Wanted: %s'
                    % (nzb_name, len(reset), ', '.join(reset)))
    return reset


def retry_or_fail_snatched_download(row, reason):
    """The first time a snatched download fails, send the same download to a blackhole client again (see
    retry_download.resend); after that - or when it can't be sent again - mark it as failed with
    fail_snatched_download. Returns (IssueID, True if it was sent again)."""
    from mylar import retry_download
    try:
        if retry_download.resend(row, reason):
            return row['IssueID'], True
    except Exception as e:
        logger.warn('[RETRY-DOWNLOAD] Unable to retry %s, marking it as failed instead: %s' % (row['NZBName'], e))
    issueid = fail_snatched_download(row, reason)
    retry_download.discard_kept_nzb(row['ID'])
    return issueid, False


def failed_downloads_folder():
    """Where corrupt files are moved out of the folder monitor folder to: '<check folder>-failed' beside it."""
    return os.path.realpath(mylar.CONFIG.CHECK_FOLDER).rstrip(os.sep) + '-failed'


def set_aside_corrupt_file(path):
    """Move a corrupt file that's been dealt with out of the folder monitor folder - keeping its path below that
    folder - so it isn't checked (and failed) again on the next scan, and a retried download of the same name
    has a clear path. Folders that are left empty are removed. Returns the new path, or None if it wasn't moved
    (eg. a file outside the folder monitor folder)."""
    check_folder = getattr(mylar.CONFIG, 'CHECK_FOLDER', None)
    if not check_folder or not os.path.isdir(check_folder):
        return None
    root = os.path.realpath(check_folder)
    real = os.path.realpath(path)
    if not real.startswith(root.rstrip(os.sep) + os.sep):
        return None
    dest = os.path.join(failed_downloads_folder(), os.path.relpath(real, root))
    if os.path.exists(dest):
        stem, ext = os.path.splitext(dest)
        dest = '%s (%s)%s' % (stem, time.strftime('%Y%m%d-%H%M%S'), ext)
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(real, dest)
    except (OSError, IOError) as e:
        logger.warn('[FAILED-DOWNLOAD] Unable to move %s out of the folder monitor folder: %s' % (path, e))
        return None
    logger.info('[FAILED-DOWNLOAD] Moved %s to %s' % (os.path.basename(real), dest))
    folder = os.path.dirname(real)
    while folder != root and folder.startswith(root + os.sep):
        try:
            os.rmdir(folder)
        except OSError:
            break
        folder = os.path.dirname(folder)
    return dest


class _ResultQueue(object):
    """Wraps the caller's queue and records whether a result has been put on it."""

    def __init__(self, queue):
        self._queue = queue
        self.result_sent = False

    def put(self, item, *args, **kwargs):
        self.result_sent = True
        return self._queue.put(item, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._queue, name)

def first_release_year(comicid):
    """Year the series' earliest issue went on sale (None if unknown)."""
    try:
        row = db.DBConnection().selectone("SELECT MIN(ReleaseDate) FROM issues WHERE ComicID=? AND ReleaseDate IS NOT NULL"
                                          " AND ReleaseDate != '' AND ReleaseDate NOT LIKE '0000%'", [comicid]).fetchone()
        return int(row[0][:4]) if row and row[0] else None
    except Exception:
        return None


def pull_entry_by_name(myDB, dynamic_name, comicid=None):
    """Most recent weekly pull entry whose title matches the series (Comic, DynamicName, Issue, weeknumber, year).

    Only entries not yet linked to a series (or linked to this one) count: an entry linked to another ComicID
    belongs to a different volume with the same name - e.g. the current Uncanny X-Men #39 must not make the
    1981-2011 volume look ongoing and reject its #501 as a wrong match."""
    if not dynamic_name:
        return None
    try:
        return myDB.selectone('SELECT Comic, DynamicName, Issue, weeknumber, year FROM weekly WHERE DynamicName = ? COLLATE NOCASE'
                              " AND (ComicID IS NULL OR ComicID = '' OR ComicID = ?)"
                              ' ORDER BY year DESC, CAST(weeknumber AS INTEGER) DESC', [dynamic_name, comicid]).fetchone()
    except Exception:
        return None


def cover_year_matches(isc, file_year):
    """Filenames usually carry the cover year, but the year checks compare against the on-sale date: an issue
    cover-dated January 1982 that went on sale in October 1981 is named '(1982)'. A file whose year matches
    the issue's cover date (IssueDate) is that issue."""
    try:
        return int(isc['IssueDate'][:4]) == int(file_year)
    except (TypeError, ValueError, KeyError, IndexError):
        return False


DOWNLOAD_FOLDER_ID = re.compile(r' - (\d+)$')


def refresh_could_find_issue(myDB, comicid, int_issue, file_year=None, annual=False):
    """Whether refreshing a series from ComicVine could turn up the issue a file claims to be.

    Only a newer issue than any we know of can appear on a refresh: a higher number than the series'
    latest, and not from a year before its latest release. Anything else (eg. Adventures of Superman
    #436 (1988) checked against the 2013 volume) would refresh the series on every folder check and
    never find it."""
    if int_issue is None:
        return False
    if annual:
        row = myDB.selectone('SELECT MAX(Int_IssueNumber), MAX(IssueDate) FROM annuals WHERE ComicID=? AND NOT Deleted',
                             [comicid]).fetchone()
    else:
        row = myDB.selectone('SELECT MAX(Int_IssueNumber), MAX(IssueDate) FROM issues WHERE ComicID=?', [comicid]).fetchone()
    latest_int, latest_date = (row[0], row[1]) if row else (None, None)
    if latest_int is None:
        return True     # no issues loaded yet - a refresh is the only way to get them
    try:
        if int(int_issue) <= int(latest_int):
            return False
    except (TypeError, ValueError):
        return False
    latest_year = str(latest_date or '')[:4]
    if file_year and latest_year.isdigit() and str(file_year)[:4].isdigit():
        if int(str(file_year)[:4]) < int(latest_year):
            return False
    return True


def issueid_from_download_folder(sub):
    """JD2 / DDL downloads land in '<series> #<n> (<year>) - <ddl id>' - map that folder back to the IssueID it
    was downloaded for, so the folder monitor knows which issue the file is even when its name is mislabelled."""
    if not sub:
        return None
    folder = os.path.normpath(sub).split(os.sep)[0]
    m = DOWNLOAD_FOLDER_ID.search(folder)
    if not m:
        return None
    try:
        myDB = db.DBConnection()
        row = myDB.selectone('SELECT issueid, pack FROM ddl_info WHERE ID=?', [m.group(1)]).fetchone()
        if row:
            # a pack's row carries just one of its issues (and packs can be the wrong volume) - it says nothing about each file
            if not row[0] or row[1] in (1, '1', True):
                return None
            return row[0]
        # the queue row is gone once it's cleared - the snatch log keeps the download id -> issue link (a pack logs several)
        logged = myDB.select("SELECT DISTINCT IssueID FROM nzblog WHERE ID=? AND PROVIDER LIKE 'DDL%'", [m.group(1)])
        return logged[0][0] if len(logged) == 1 and logged[0][0] else None
    except Exception:
        return None


class PostProcessor(object):
    """
    A class which will process a media file according to the post processing settings in the config.
    """

    EXISTS_LARGER = 1
    EXISTS_SAME = 2
    EXISTS_SMALLER = 3
    DOESNT_EXIST = 4

    NZB_NAME = 1
    FOLDER_NAME = 2
    FILE_NAME = 3

    def __init__(self, nzb_name, nzb_folder, issueid=None, module=None, queue=None, comicid=None, apicall=False, ddl=False):
        """
        Creates a new post processor with the given file path and optionally an NZB name.

        file_path: The path to the file to be processed
        nzb_name: The name of the NZB which resulted in this file being downloaded (optional)
        """
        # name of the NZB that resulted in this folder
        self.nzb_name = nzb_name
        self.nzb_folder = nzb_folder
        if module is not None:
            self.module = module + '[POST-PROCESSING]'
        else:
            self.module = '[POST-PROCESSING]'

        # results are always reported through this queue - wrapped so Process() can tell
        # whether a result was produced and supply one if the run ended without it
        self.queue = _ResultQueue(queue if queue else Queue())

        self._owns_lock = False
        if apicall is True:
            self.apicall = True
            # API / DDL runs are serialised through mylar.APILOCK - take it now if it is free,
            # otherwise Process() waits for the current run to release it
            self._owns_lock = _acquire_apilock()
        else:
            self.apicall = False

        if ddl is True:
            self.ddl = True
        else:
            self.ddl = False

        if mylar.CONFIG.FILE_OPTS == 'copy':
            self.fileop = shutil.copy
        else:
            self.fileop = shutil.move

        self.valreturn = []
        self.extensions = ('.cbr', '.cbz', '.pdf', '.cb7')

        self.extensions = tuple(x for x in self.extensions if x not in mylar.CONFIG.IGNORE_SEARCH_WORDS)

        self.failed_files = 0
        self.log = ''
        if issueid is not None:
            self.issueid = issueid
        else:
            self.issueid = None

        if comicid is not None:
            self.comicid = comicid
        else:
            self.comicid = None

        self.issuearcid = None

    def _log(self, message, level=logger): #.message):  #level=logger.MESSAGE):
        """
        A wrapper for the internal logger which also keeps track of messages and saves them to a string for sabnzbd post-processing logging functions.

        message: The string to log (unicode)
        level: The log level to use (optional)
        """
#        logger.log(message, level)
        self.log += message + '\n'

    def fail_unmatched_download(self):
        """A DDL download whose files matched none of the issues it was grabbed for - usually a pack of a different
        volume of the series. Say so (this used to end silently, leaving the files in the download folder and the
        issues Snatched), and with failed download handling on, mark the download as failed so it isn't grabbed
        again, put the other issues of a pack back to Wanted and - with automatic handling - search again.
        The files are left where they are. Returns True if the download was marked failed."""
        logger.warn('%s %s matched none of the issues it was downloaded for - its files are left in %s.'
                    % (self.module, self.nzb_name, self.nzb_folder))
        self._log('No issues matched - the files are left in %s' % self.nzb_folder)
        if not mylar.CONFIG.FAILED_DOWNLOAD_HANDLING:
            logger.info('%s Failed download handling is off - the issues stay Snatched.' % self.module)
            return False
        try:
            row = find_snatched_ddl_download(self.nzb_name, self.issueid)
            if row is None:
                logger.fdebug('%s %s does not match a DDL download that is still marked as Snatched.' % (self.module, self.nzb_name))
                return False
            fail_snatched_download(row, '%s matched none of its issues' % self.nzb_name)
            reset_pack_issues(row)
        except Exception as e:
            logger.warn('%s Unable to mark %s as failed: %s' % (self.module, self.nzb_name, e))
            return False
        return True

    def fail_corrupt_download(self, path, reason=None):
        """A file in the folder being scanned is corrupt (eg. a usenet download missing articles, that the
        client still reported as complete). If it's a download Mylar snatched, the first time it fails the same
        download is sent to a blackhole client again (see retry_download); otherwise it's marked as failed - so
        that result is never grabbed again - and, with automatic failed handling on, the issue is searched for
        again. Otherwise the issue would stay 'Snatched' forever. The corrupt file is moved out of the folder
        monitor folder (see set_aside_corrupt_file) so it isn't checked again on every scan.
        A file that is intact but isn't the issue (eg. only its cover - see coveronly) is handled the same way;
        reason then says what is wrong with it, in place of 'is corrupt'.
        Returns True if the download was retried or marked failed."""
        if not mylar.CONFIG.FAILED_DOWNLOAD_HANDLING:
            return False
        try:
            row = find_snatched_download(path, self.nzb_folder if self.nzb_folder and os.path.isdir(self.nzb_folder) else None)
        except Exception as e:
            logger.warn('[FAILED-DOWNLOAD] Unable to look up the download %s came from: %s' % (path, e))
            return False
        if row is None:
            logger.fdebug('[FAILED-DOWNLOAD] %s does not match a download that is still marked as Snatched.' % path)
            return False

        retry_or_fail_snatched_download(row, '%s %s' % (os.path.basename(path), reason or 'is corrupt'))
        set_aside_corrupt_file(path)
        return True

    def _run_pre_scripts(self, nzb_name, nzb_folder, seriesmetadata, filename, file_path):
        """
        Executes any pre scripts defined in the config.

        ep_obj: The object to use when calling the pre script
        """
        logger.fdebug('initiating pre script detection.')
        self._log('initiating pre script detection.')
        logger.fdebug('mylar.PRE_SCRIPTS : %s' % mylar.CONFIG.PRE_SCRIPTS)
        self._log('mylar.PRE_SCRIPTS : %s' % mylar.CONFIG.PRE_SCRIPTS)
#        for currentScriptName in mylar.CONFIG.PRE_SCRIPTS:
        with open(mylar.CONFIG.PRE_SCRIPTS, 'r') as f:
            first_line = f.readline()

        if mylar.CONFIG.PRE_SCRIPTS.endswith('.sh'):
            shell_cmd = re.sub('#!', '', first_line).strip()
            if shell_cmd == '' or shell_cmd is None:
                shell_cmd = '/bin/bash'
        else:
            #forces mylar to use the executable that it was run with to run the extra script.
            if mylar.CONFIG.PRE_SHELL_LOCATION is not None:
                if 'powershell' in os.path.basename(mylar.CONFIG.PRE_SHELL_LOCATION.lower()):
                    shell_cmd = '%s -%s' % (mylar.CONFIG.PRE_SHELL_LOCATION, 'File')
                else:
                    shell_cmd = mylar.CONFIG.PRE_SHELL_LOCATION
            else:
                shell_cmd = sys.executable

        currentScriptName = shell_cmd + ' ' + str(mylar.CONFIG.PRE_SCRIPTS) #.decode("string_escape")
        logger.fdebug('pre script detected...enabling: %s' % currentScriptName)
            # generate a safe command line string to execute the script and provide all the parameters
        script_cmd = shlex.split(currentScriptName, posix=False) + [str(nzb_name), str(nzb_folder), str(filename), str(file_path), json.dumps(seriesmetadata)]
        logger.fdebug('cmd to be executed: %s' % (script_cmd,))
        self._log('cmd to be executed: %s' % (script_cmd,))

            # use subprocess to run the cosmmand and capture output
        logger.fdebug('Executing command %s' % (script_cmd,))
        logger.fdebug('Absolute path to script: %s' % (script_cmd[0],))
        try:
            p = subprocess.Popen(script_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=mylar.PROG_DIR)
            out, err = p.communicate() #@UnusedVariable
            logger.fdebug('Script result: %s' % (out,))
            self._log('Script result: %s' % (out,))
        except OSError as e:
           logger.warn('Unable to run pre_script: %s' % (script_cmd,))
           self._log('Unable to run pre_script: %s' % (script_cmd,))

    def _run_extra_scripts(self, nzb_name, nzb_folder, filen, folderp, seriesmetadata):
        """
        Executes any extra scripts defined in the config.

        ep_obj: The object to use when calling the extra script
        """
        logger.fdebug('initiating extra script detection.')
        self._log('initiating extra script detection.')
        logger.fdebug('mylar.EXTRA_SCRIPTS : %s' % mylar.CONFIG.EXTRA_SCRIPTS)
        self._log('mylar.EXTRA_SCRIPTS : %s' % mylar.CONFIG.EXTRA_SCRIPTS)
#        for curScriptName in mylar.CONFIG.EXTRA_SCRIPTS:
        with open(mylar.CONFIG.EXTRA_SCRIPTS, 'r') as f:
            first_line = f.readline()

        if mylar.CONFIG.EXTRA_SCRIPTS.endswith('.sh'):
            shell_cmd = re.sub('#!', '', first_line).strip()
            if shell_cmd == '' or shell_cmd is None:
                shell_cmd = '/bin/bash'
        else:
            if mylar.CONFIG.ES_SHELL_LOCATION is not None:
                #forces mylar to use the executable that it was run with to run the extra script.
                if 'powershell' in os.path.basename(mylar.CONFIG.ES_SHELL_LOCATION.lower()):
                    shell_cmd = '%s -%s' % (mylar.CONFIG.ES_SHELL_LOCATION, 'File')
                else:
                    shell_cmd = mylar.CONFIG.ES_SHELL_LOCATION
            else:
                shell_cmd = sys.executable

        curScriptName = shell_cmd + ' ' + str(mylar.CONFIG.EXTRA_SCRIPTS) #.decode("string_escape")
        logger.fdebug('extra script detected...enabling: %s' % curScriptName)
            # generate a safe command line string to execute the script and provide all the parameters
        script_cmd = shlex.split(curScriptName, posix=False) + [str(nzb_name), str(nzb_folder), str(filen), str(folderp), json.dumps(seriesmetadata)]
        logger.fdebug('cmd to be executed: %s' % (script_cmd,))
        self._log('cmd to be executed: %s' % (script_cmd,))

            # use subprocess to run the command and capture output
        logger.fdebug('Executing command %s' % (script_cmd,))
        logger.fdebug('Absolute path to script: %s' % (script_cmd[0],))
        try:
            p = subprocess.Popen(script_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=mylar.PROG_DIR, text=True)
            out, err = p.communicate() #@UnusedVariable
            logger.fdebug('Script result: %s' % (out,))
            self._log('Script result: %s' % (out,))
        except OSError as e:
            logger.warn('Unable to run extra_script: %s' % (script_cmd,))
            self._log('Unable to run extra_script: %s' % (script_cmd,))


    def duplicate_process(self, dupeinfo):
            #path to move 'should' be the entire path to the given file
            path_to_move = dupeinfo['to_dupe']
            file_to_move = os.path.split(path_to_move)[1]

            if dupeinfo['action'] == 'dupe_src' and mylar.CONFIG.FILE_OPTS == 'move':
                logger.info('[DUPLICATE-CLEANUP] New File will be post-processed. Moving duplicate [%s] to Duplicate Dump Folder for manual intervention.' % path_to_move)
            else:
                if mylar.CONFIG.FILE_OPTS == 'move':
                    logger.info('[DUPLICATE-CLEANUP][MOVE-MODE] New File will not be post-processed. Moving duplicate [%s] to Duplicate Dump Folder for manual intervention.' % path_to_move)
                else:
                    logger.info('[DUPLICATE-CLEANUP][COPY-MODE] NEW File will not be post-processed. Retaining file in original location [%s]' % path_to_move)
                    return True

            #this gets tricky depending on if it's the new filename or the existing filename, and whether or not 'copy' or 'move' has been selected.
            if mylar.CONFIG.FILE_OPTS == 'move':
                #check to make sure duplicate_dump directory exists:
                checkdirectory = filechecker.validateAndCreateDirectory(mylar.CONFIG.DUPLICATE_DUMP, True, module='[DUPLICATE-CLEANUP]')

                if mylar.CONFIG.DUPLICATE_DATED_FOLDERS is True:
                    todaydate = datetime.datetime.now().strftime("%Y-%m-%d")
                    dump_folder = os.path.join(mylar.CONFIG.DUPLICATE_DUMP, todaydate)
                    checkdirectory = filechecker.validateAndCreateDirectory(dump_folder, True, module='[DUPLICATE-DATED CLEANUP]')
                else:
                    dump_folder = mylar.CONFIG.DUPLICATE_DUMP

                dump_path = os.path.join(dump_folder, file_to_move)
                if os.path.exists(dump_path):
                    # never overwrite an earlier duplicate that is still waiting for manual review
                    base, ext = os.path.splitext(file_to_move)
                    dump_path = os.path.join(dump_folder, '%s.%s%s' % (base, datetime.datetime.now().strftime('%Y%m%d%H%M%S'), ext))
                try:
                    shutil.move(path_to_move, dump_path)
                except (OSError, IOError):
                    logger.warn('[DUPLICATE-CLEANUP] Failed to move %s ... to ... %s' % (path_to_move, dump_path))
                    return False

                logger.warn('[DUPLICATE-CLEANUP] Successfully moved %s ... to ... %s' % (path_to_move, dump_path))
                return True

    def tidyup(self, odir=None, del_nzbdir=False, sub_path=None, cacheonly=False, filename=None):
        # del_nzbdir will remove the original directory location. Must be set to False for manual pp or else will delete manual dir that's provided (if empty).
        # move = cleanup/delete original location (self.nzb_folder) AND cache location (odir) if metatagging is enabled.
        # copy = cleanup/delete cache location (odir) only if enabled.
        # cacheonly = will only delete the cache location (useful if there's an error during metatagging, and/or the final location is out of space)
        try:
            #tidyup old path
            if cacheonly is False:
                logger.fdebug('File Option: %s [META-ENABLED: %s]' % (mylar.CONFIG.FILE_OPTS, mylar.CONFIG.ENABLE_META))
                logger.fdebug('odir: %s [filename: %s][self.nzb_folder: %s]' % (odir, filename, self.nzb_folder))
                logger.fdebug('sub_path: %s [cacheonly: %s][del_nzbdir: %s]' % (sub_path, cacheonly, del_nzbdir))
                #if sub_path exists, then we need to use that in place of self.nzb_folder since the file was in a sub-directory within self.nzb_folder
                if all([sub_path is not None, sub_path != self.nzb_folder, sub_path != os.path.join(self.nzb_folder, 'mega')]): #, self.issueid is not None]):
                    if self.issueid is None:
                        logger.fdebug('Sub-directory detected during cleanup. Will attempt to remove if empty: %s' % sub_path)
                        orig_folder = sub_path
                    else:
                        logger.fdebug('Direct post-processing was performed against specific issueid. Using supplied filepath for deletion.')
                        orig_folder = self.nzb_folder
                else:
                    orig_folder = self.nzb_folder

                #make sure we don't delete the directory passed via manual-pp and ajust for trailling slashes or not
                if orig_folder.endswith('/') or orig_folder.endswith('\\'):
                    tmp_folder = orig_folder[:-1]
                else:
                    tmp_folder = orig_folder

                if os.path.split(tmp_folder)[1] == filename and not os.path.isdir(tmp_folder):
                    logger.fdebug('%s item to be deleted is file, not folder due to direct submission: %s' % (self.module, tmp_folder))
                    tmp_folder = os.path.split(tmp_folder)[0]

                #if all([os.path.isdir(odir), self.nzb_folder != tmp_folder]) or any([odir.startswith('mylar_'),del_nzbdir is True]):
                    # check to see if the directory is empty or not.

                if all([mylar.CONFIG.FILE_OPTS == 'move', self.nzb_name == 'Manual Run', tmp_folder != self.nzb_folder]):
                    if not os.listdir(tmp_folder):
                        logger.fdebug('%s Tidying up. Deleting sub-folder location : %s' % (self.module, tmp_folder))
                        shutil.rmtree(tmp_folder)
                        self._log("Removed temporary directory : %s" % tmp_folder)
                    else:
                        if filename is not None:
                            if os.path.isfile(os.path.join(tmp_folder,filename)):
                                logger.fdebug('%s Attempting to remove file: %s' % (self.module, os.path.join(tmp_folder, filename)))
                                try:
                                    os.remove(os.path.join(tmp_folder, filename))
                                except Exception as e:
                                    logger.warn('%s [%s] Unable to remove file : %s' % (self.module, e, os.path.join(tmp_folder, filename)))
                                else:
                                    if not os.listdir(tmp_folder):
                                       logger.fdebug('%s Tidying up. Deleting original folder location : %s' % (self.module, tmp_folder))
                                       try:
                                           shutil.rmtree(tmp_folder)
                                       except Exception as e:
                                           logger.warn('%s [%s] Unable to delete original folder location: %s' % (self.module, e, tmp_folder))
                                       else:
                                           logger.fdebug('%s Removed original folder location: %s' % (self.module, tmp_folder))
                                           self._log("Removed temporary directory : %s" % tmp_folder)
                                    else:
                                        # other files still to do (eg. the rest of a pack) - removed after the last one
                                        logger.fdebug('%s %s still holds other files - leaving it for now.' % (self.module, tmp_folder))
                        else:
                            self._log('Failed to remove temporary directory: ' + tmp_folder)
                            logger.error('%s %s not empty. Skipping removal of directory - this will either be caught in further post-processing or it will have to be manually deleted.' % (self.module, tmp_folder))

                elif all([mylar.CONFIG.FILE_OPTS == 'move', self.nzb_name == 'Manual Run', filename is not None]):
                    if os.path.isfile(os.path.join(tmp_folder,filename)):
                        logger.fdebug('%s Attempting to remove original file: %s' % (self.module, os.path.join(tmp_folder, filename)))
                        try:
                            os.remove(os.path.join(tmp_folder, filename))
                        except Exception as e:
                            logger.warn('%s [%s] Unable to remove file : %s' % (self.module, e, os.path.join(tmp_folder, filename)))

                elif mylar.CONFIG.FILE_OPTS == 'move' and all([del_nzbdir is True, self.nzb_name != 'Manual Run']): #tmp_folder != self.nzb_folder]):
                    if not os.listdir(tmp_folder):
                        logger.fdebug('%s Tidying up. Deleting original folder location : %s' % (self.module, tmp_folder))
                        shutil.rmtree(tmp_folder)
                        self._log("Removed temporary directory : %s" % tmp_folder)
                    else:
                        if filename is not None:
                            if os.path.isfile(os.path.join(tmp_folder,filename)):
                                logger.fdebug('%s Attempting to remove file: %s' % (self.module, os.path.join(tmp_folder, filename)))
                                try:
                                    os.remove(os.path.join(tmp_folder, filename))
                                except Exception as e:
                                    logger.warn('%s [%s] Unable to remove file : %s' % (self.module, e, os.path.join(tmp_folder, filename)))
                                else:
                                    if not os.listdir(tmp_folder):
                                       if os.path.join(mylar.CONFIG.DDL_LOCATION, 'mega') == tmp_folder:
                                           logger.fdebug('%s Tidying up. %s sub-directory not being removed as is required for mega ddl' % (self.module, tmp_folder))
                                       else:
                                           logger.fdebug('%s Tidying up. Deleting original folder location : %s' % (self.module, tmp_folder))
                                           try:
                                               shutil.rmtree(tmp_folder)
                                           except Exception as e:
                                               logger.warn('%s [%s] Unable to delete original folder location: %s' % (self.module, e, tmp_folder))
                                           else:
                                               logger.fdebug('%s Removed original folder location: %s' % (self.module, tmp_folder))
                                               self._log("Removed temporary directory : " + tmp_folder)
                                               self._remove_empty_parents(tmp_folder)
                                    else:
                                        # other files still to do (eg. the rest of a pack) - removed after the last one
                                        logger.fdebug('%s %s still holds other files - leaving it for now.' % (self.module, tmp_folder))
                        else:
                            self._log('Failed to remove temporary directory: ' + tmp_folder)
                            logger.error('%s %s not empty. Skipping removal of directory - this will either be caught in further post-processing or it will have to be manually deleted.' % (self.module, tmp_folder))

            if mylar.CONFIG.ENABLE_META and odir is not None and is_meta_cache_dir(odir):
                #Regardless of the copy/move operation, we need to delete the files from within the cache directory, then remove the cache directory itself for the given issue.
                #sometimes during a meta, it retains the cbr as well after conversion depending on settings. Make sure to delete too thus the 'walk'.
                for filename in os.listdir(odir):
                    filepath = os.path.join(odir, filename)
                    try:
                        os.remove(filepath)
                    except OSError:
                        pass
                if not os.listdir(odir):
                    logger.fdebug('%s Tidying up. Deleting temporary cache directory : %s' % (self.module, odir))
                    shutil.rmtree(odir)
                    self._log("Removed temporary directory : %s" % odir)
                else:
                    self._log('Failed to remove temporary directory: %s' % odir)
                    logger.error('%s %s not empty. Skipping removal of temporary cache directory - this will either be caught in further post-processing or have to be manually deleted.' % (self.module, odir))

        except (OSError, IOError) as e:
            logger.fdebug('%s[%s] Failed to remove directory - Processing will continue, but manual removal is necessary' % (self.module,e))
            self._log('Failed to remove temporary directory')


    def _remove_empty_parents(self, folder):
        """After a download's sub-folder is removed (a pack unpacks into eg. 'Alias (001 - 028)/... GetComics.INFO'),
        remove the folders above it that are now empty, up to and including the download's own folder."""
        top = os.path.normpath(self.nzb_folder)
        # folders Mylar works in are never removed, empty or not
        keep = set()
        for loc in (mylar.CONFIG.CHECK_FOLDER, mylar.CONFIG.DDL_LOCATION, mylar.CONFIG.CACHE_DIR,
                    mylar.CONFIG.DESTINATION_DIR):
            if loc:
                keep.add(os.path.normpath(str(loc)))
                keep.add(os.path.normpath(os.path.join(str(loc), 'mega')))
        parent = os.path.dirname(os.path.normpath(folder))
        while (parent == top or parent.startswith(top + os.sep)) and os.path.isdir(parent):
            if parent in keep or os.listdir(parent):
                break
            try:
                os.rmdir(parent)
            except OSError as e:
                logger.fdebug('%s Unable to remove empty folder %s: %s' % (self.module, parent, e))
                break
            logger.fdebug('%s Removed empty folder: %s' % (self.module, parent))
            if parent == top:
                break
            parent = os.path.dirname(parent)

    def drop_meta_copy(self, odir):
        """Remove the metatagging work folder (cache/mylar_*) after a failed move. Each one holds a full copy
        of the comic, and nothing else ever cleans them up."""
        if mylar.CONFIG.ENABLE_META and is_meta_cache_dir(odir):
            self.tidyup(odir, True, cacheonly=True)

    def Process(self):
        """Run post-processing. Whatever happens inside, the API lock taken for this run is
        released and a result is placed on the queue, so neither the post-processing queue nor a
        caller waiting on the queue can be left hanging."""
        try:
            if self.apicall and not self._owns_lock:
                self._owns_lock = _acquire_apilock(wait=PP_LOCK_WAIT)
                if not self._owns_lock:
                    logger.warn('%s Another post-processing run has held the lock for over %s minutes - not starting %s.'
                                % (self.module, PP_LOCK_WAIT // 60, self.nzb_name))
                    self.valreturn.append({"self.log": self.log, "mode": 'stop'})
                    return self.queue.put(self.valreturn)
            result = self._process()
            if self.ddl and mylar.CONFIG.FAILED_DOWNLOAD_HANDLING and self.failed_files == 0:
                try:
                    reset_unfiled_pack_issues(self.nzb_name, self.issueid)
                except Exception as e:
                    logger.warn('%s Unable to reset issues missing from %s: %s' % (self.module, self.nzb_name, e))
            return result
        except Exception as e:
            logger.error('%s Post-processing of %s [%s] failed unexpectedly: %s' % (self.module, self.nzb_name, self.nzb_folder, e))
            logger.error(traceback.format_exc())
            self._log('Post-Processing failed unexpectedly: %s' % e)
        finally:
            self._release_apilock()
            if not self.queue.result_sent:
                self.valreturn.append({"self.log": self.log, "mode": 'stop'})
                self.queue.put(self.valreturn)

    def _release_apilock(self):
        # only the run that took the lock may release it
        if self._owns_lock:
            mylar.APILOCK = False
            self._owns_lock = False

    def _process(self):
            module = self.module
            self._log('nzb name: %s' % self.nzb_name)
            self._log('nzb folder: %s' % self.nzb_folder)
            logger.fdebug('%s nzb name: %s' % (module, self.nzb_name))
            logger.fdebug('%s nzb folder: %s' % (module, self.nzb_folder))

            # Reset manual_arclist at the beginning of the process
            manual_arclist = []

            if self.ddl is False:
                if mylar.USE_SABNZBD==1:
                    if self.nzb_name != 'Manual Run':
                        logger.fdebug('%s Using SABnzbd' % module)
                        logger.fdebug('%s NZB name as passed from SABnzbd: %s' % (module, self.nzb_name))

                    if self.nzb_name == 'Manual Run':
                        logger.fdebug('%s Manual Run Post-Processing enabled.' % module)
                    else:
                        # if the SAB Directory option is enabled, let's use that folder name and append the jobname.
                        if all([mylar.CONFIG.SAB_TO_MYLAR, mylar.CONFIG.SAB_DIRECTORY is not None, mylar.CONFIG.SAB_DIRECTORY != 'None']):
                            if os.path.exists(os.path.join(self.nzb_folder, self.nzb_name)):
                                logger.fdebug('%s SABnzbd Download folder option enabled. Using directory of : %s' % (module, self.nzb_folder))
                            else:
                                tmpchk = os.path.join(mylar.CONFIG.SAB_DIRECTORY, self.nzb_name) # .encode(mylar.SYS_ENCODING)
                                if os.path.exists(tmpchk):
                                    self.nzb_folder = tmpchk
                                    logger.fdebug('%s SABnzbd Download folder option enabled. Directory set to : %s' % (module, self.nzb_folder))
                                else:
                                    tmpchk2 = os.path.join(mylar.CONFIG.SAB_DIRECTORY, os.path.basename(self.nzb_folder))
                                    if os.path.exists(tmpchk2):
                                        self.nzb_folder = tmpchk2
                                        logger.fdebug('%s SABnzbd Download folder option enabled. Directory set to : %s' % (module, self.nzb_folder))
                                    else:
                                        logger.warn('Unable to locate directory within %s location. I have unsucessfully attempted to locate the following paths: %s & %s' % (mylar.CONFIG.SAB_DIRECTORY, tmpchk, tmpchk2))
                                        self.valreturn.append({"self.log": self.log,
                                                               "mode": 'stop'})
                                        return self.queue.put(self.valreturn)

                if mylar.USE_NZBGET==1:
                    if self.nzb_name != 'Manual Run':
                        logger.fdebug('%s Using NZBGET' % module)
                        logger.fdebug('%s NZB name as passed from NZBGet: %s' % (module, self.nzb_name))
                    # if the NZBGet Directory option is enabled, let's use that folder name and append the jobname.
                    if self.nzb_name == 'Manual Run':
                        logger.fdebug('%s Manual Run Post-Processing enabled.' % module)
                    elif all([mylar.CONFIG.NZBGET_DIRECTORY is not None, mylar.CONFIG.NZBGET_DIRECTORY != 'None']):
                        logger.fdebug('%s NZB name as passed from NZBGet: %s' % (module, self.nzb_name))
                        self.nzb_folder = os.path.join(mylar.CONFIG.NZBGET_DIRECTORY, self.nzb_name) #.encode(mylar.SYS_ENCODING)
                        logger.fdebug('%s NZBGET Download folder option enabled. Directory set to : %s' % (module, self.nzb_folder))
            else:
                logger.fdebug('%s Now performing post-processing of %s sent from DDL' % (module, self.nzb_name))

            myDB = db.DBConnection()

            self.oneoffinlist = False

            if any([self.nzb_name == 'Manual Run', self.issueid is not None, self.comicid is not None, self.apicall is True]):
                if all([self.issueid is None, self.comicid is not None, self.apicall is True]) or self.nzb_name == 'Manual Run' or all([self.apicall is True, self.comicid is None, self.issueid is None, self.nzb_name.startswith('0-Day')]):
                    if self.comicid is not None:
                        logger.fdebug('%s Now post-processing pack directly against ComicID: %s' % (module, self.comicid))
                    elif all([self.apicall is True, self.issueid is None, self.comicid is None, self.nzb_name.startswith('0-Day')]):
                        logger.fdebug('%s Now post-processing 0-day pack: %s' % (module, self.nzb_name))
                    else:
                        logger.fdebug('%s Manual Run initiated' % module)
                    #Manual postprocessing on a folder.
                    #first we get a parsed results list  of the files being processed, and then poll against the sql to get a short list of hits.
                    flc = filechecker.FileChecker(self.nzb_folder, justparse=True, pp_mode=True)
                    filelist = flc.listFiles()
                    if filelist['comiccount'] == 0: # is None:
                        logger.fdebug('There were no files located - check the debugging logs if you think this is in error.')
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                        return self.queue.put(self.valreturn)
                    logger.info('I have located %s files that I should be able to post-process. Continuing...' % filelist['comiccount'])
                else:
                    if self.comicid is None and self.issueid is not None and '_' not in str(self.issueid):
                        cid = myDB.selectone('SELECT ComicID FROM issues where IssueID=?', [str(self.issueid)]).fetchone()
                        self.comicid = cid[0]
                    else:
                        if self.issueid is not None and '_' in str(self.issueid):
                            logger.fdebug('Story Arc post-processing request detected.')
                            self.issuearcid = self.issueid
                            self.issueid = None
                            logger.fdebug('%s Now post-processing directly against StoryArcs -  ComicID: %s / IssueArcID: %s' % (module, self.comicid, self.issuearcid))
                    if self.issueid is not None:
                        logger.fdebug('%s Now post-processing directly against ComicID: %s / IssueID: %s' % (module, self.comicid, self.issueid))
                    if self.issuearcid is None:
                        if self.nzb_name.lower().endswith(self.extensions):
                            flc = filechecker.FileChecker(self.nzb_folder, file=self.nzb_name, pp_mode=True)
                            fl = flc.listFiles()
                            filelist = {}
                            filelist['comiclist'] = [fl]
                            filelist['comiccount'] = len(filelist['comiclist'])
                        else:
                            flc = filechecker.FileChecker(self.nzb_folder, justparse=True, pp_mode=True)
                            filelist = flc.listFiles()
                    else:
                        filelist = {}
                        filelist['comiclist'] =  []
                        filelist['comiccount'] = 0
                #preload the entire ALT list in here.
                alt_list = []
                alt_db = myDB.select("SELECT * FROM Comics WHERE AlternateSearch != 'None'")
                if alt_db is not None:
                    for aldb in alt_db:
                        as_d = filechecker.FileChecker(AlternateSearch=aldb['AlternateSearch']) #helpers.conversion(aldb['AlternateSearch']))
                        as_dinfo = as_d.altcheck()
                        alt_list.append({'AS_Alt':   as_dinfo['AS_Alt'],
                                         'AS_Tuple': as_dinfo['AS_Tuple'],
                                         'AS_DyComicName': aldb['DynamicComicName']})

                manual_arclist = []
                oneoff_issuelist = []
                manual_list = []
                # A plain folder run (not one aimed at a series, issue or download) offers files of
                # series nobody tracks to Import Results instead of just leaving them behind.
                queue_untracked = all([self.nzb_name == 'Manual Run', self.comicid is None, self.issueid is None, self.ddl is False])
                untracked = []
                for fl in filelist['comiclist']:
                    if os.path.isfile(fl['comiclocation']):
                        full_filename = fl['comiclocation']
                    else:
                        if fl['sub'] is not None:
                            full_filename = os.path.join(fl['comiclocation'], fl['sub'], fl['comicfilename'])
                        else:
                            full_filename = os.path.join(fl['comiclocation'], fl['comicfilename'])

                    # If after all that I still don't have a filename that is a file, something is probably confused.  Skip the integrity check.
                    if os.path.isfile(full_filename):
                        condition_check = helpers.check_file_condition(full_filename)
                        if condition_check['status'] is False:
                            logger.warn(f"CRC Check: File {full_filename} failed condition check ({condition_check['quality']}).  Ignoring file.")
                            self.fail_corrupt_download(full_filename)
                            continue
                        # A cover-only release isn't the issue: fail it like a corrupt download, so another copy is
                        # searched for, rather than filing it into the library. Process_next also compares it with
                        # the series' other issues once it knows the series.
                        if mylar.CONFIG.IGNORE_COVERS is True:
                            cover_reason = coveronly.cover_only_reason(full_filename)
                            if cover_reason:
                                logger.warn('%s %s is not a whole issue - %s. Ignoring it.' % (module, full_filename, cover_reason))
                                self.fail_corrupt_download(full_filename, reason='is cover-only (%s)' % cover_reason)
                                continue
                    else:
                        logger.warn(f"Could not find file {full_filename}.  Skipping condition check.")

                    self.matched = False
                    as_d = filechecker.FileChecker()
                    as_dinfo = as_d.dynamic_replace(fl['series_name']) #helpers.conversion(fl['series_name']))
                    orig_seriesname = as_dinfo['mod_seriesname']
                    mod_seriesname = as_dinfo['mod_seriesname']
                    loopchk = []
                    if fl['alt_series'] is not None:
                        logger.fdebug('%s Alternate series naming detected: %s' % (module, fl['alt_series']))
                        as_sinfo = as_d.dynamic_replace(fl['alt_series']) #helpers.conversion(fl['alt_series']))
                        mod_altseriesname = as_sinfo['mod_seriesname']
                        if all([mylar.CONFIG.ANNUALS_ON, 'annual' in mod_altseriesname.lower()]) or all([mylar.CONFIG.ANNUALS_ON, 'special' in mod_altseriesname.lower()]):
                            mod_altseriesname = re.sub('2021annual', '', mod_altseriesname, flags=re.I).strip()
                            mod_altseriesname = re.sub('annual', '', mod_altseriesname, flags=re.I).strip()
                            mod_altseriesname = re.sub('special', '', mod_altseriesname, flags=re.I).strip()
                        if not any(re.sub(r'[\|\s]', '', mod_altseriesname).lower() == x for x in loopchk):
                            loopchk.append(re.sub(r'[\|\s]', '', mod_altseriesname.lower()))

                    for x in alt_list:
                        cname = x['AS_DyComicName']
                        for ab in x['AS_Alt']:
                            tmp_ab = re.sub(' ', '', ab)
                            tmp_mod_seriesname = re.sub(' ', '', mod_seriesname)
                            if re.sub(r'\|', '', tmp_mod_seriesname.lower()).strip() == re.sub(r'\|', '', tmp_ab.lower()).strip():
                                if not any(re.sub(r'[\|\s]', '', cname.lower()) == x for x in loopchk):
                                    loopchk.append(re.sub(r'[\|\s]', '', cname.lower()))

                    if all([mylar.CONFIG.ANNUALS_ON, 'annual' in mod_seriesname.lower()]) or all([mylar.CONFIG.ANNUALS_ON, 'special' in mod_seriesname.lower()]):
                        mod_seriesname = re.sub('2021annual', '', mod_seriesname, flags=re.I).strip()
                        mod_seriesname = re.sub('annual', '', mod_seriesname, flags=re.I).strip()
                        mod_seriesname = re.sub('special', '', mod_seriesname, flags=re.I).strip()

                    #make sure we add back in the original parsed filename here.
                    if not any(re.sub(r'[\|\s]', '', mod_seriesname).lower() == x for x in loopchk):
                        loopchk.append(re.sub(r'[\|\s]', '', mod_seriesname.lower()))

                    if any([self.issueid is not None, self.comicid is not None]) and fl['issueid'] is None:
                        comicseries = myDB.select('SELECT * FROM comics WHERE ComicID=?', [self.comicid])
                    else:
                        if fl['issueid'] is not None:
                            story_the_arcs = False
                            annchk = 'no'
                            tmp_the_arc = {}
                            tmp_manual_list = {}
                            tmp_oneoff = {}
                            logger.info('issueid detected in filename: %s' % fl['issueid'])
                            try:
                                ssi = myDB.selectone(
                                    'SELECT ComicID, IssueID, IssueArcID, IssueNumber, ComicName, SeriesYear, StoryArc, StoryArcID, Publisher, Volume, ReadingOrder FROM storyarcs WHERE IssueID=?',
                                    [fl['issueid']]).fetchone()
                            except Exception as e:
                                logger.error(f"Database error when querying storyarcs: {e}")
                                ssi = None
                            if ssi is not None:
                                annualtype = None
                                annualseries = None
                                if mylar.CONFIG.ANNUALS_ON:
                                    if 'Annual' in ssi['ComicName']:
                                        annualtype = 'Annual'
                                    elif 'Special' in ssi['ComicName']:
                                        annualtype = 'Special'
                                    annualseries = ssi['ComicName']
                                story_the_arcs = True
                                tmp_the_arc= {"ComicID":         ssi['ComicID'],
                                              "IssueID":         ssi['IssueID'],
                                              "IssueNumber":     ssi['IssueNumber'],
                                              "AnnualType":      annualtype,
                                              "AnnualSeries":    annualseries,
                                              "StoryArc":        ssi['StoryArc'],
                                              "StoryArcID":      ssi['StoryArcID'],
                                              "IssueArcID":      ssi['IssueArcID'],
                                              "SeriesYear":      ssi['SeriesYear'],
                                              "Publisher":       ssi['Publisher'],
                                              "ReadingOrder":    ssi['ReadingOrder'],
                                              "Volume":          ssi['Volume'],
                                              "ComicName":       ssi['ComicName']}

                            try:
                                csi = myDB.selectone(
                                    'SELECT i.ComicID, i.IssueID, i.Issue_Number, c.ComicName, c.ComicYear, c.AgeRating FROM comics as c JOIN issues as i ON c.ComicID = i.ComicID WHERE i.IssueID=?',
                                    [fl['issueid']]).fetchone()
                            except Exception as e:
                                logger.error(f"Database error when querying comics/issues: {e}")
                                csi = None
                            if csi is None:
                                try:
                                    csi = myDB.selectone(
                                        'SELECT i.ComicID, i.IssueID, i.Issue_Number, c.ComicName, c.ComicYear, c.AgeRating FROM comics as c JOIN issues as i ON c.ComicID = i.ComicID WHERE i.IssueID=?',
                                        [fl['issueid']]).fetchone()
                                except Exception as e:
                                    logger.error(f"Database error when querying comics/issues: {e}")
                                    csi = None
                                if csi is not None:
                                    annchk = 'yes'

                            osi = None
                            if all([csi is None, ssi is None]):
                                try:
                                    osi = myDB.selectone(
                                        'select s.Issue_Number, s.ComicName, s.IssueID, s.ComicID, w.seriesyear FROM snatched AS s INNER JOIN nzblog AS n ON s.IssueID = n.IssueID INNER JOIN weekly AS w ON s.IssueID = w.IssueID WHERE s.IssueID = ? AND n.OneOff = 1 AND s.ComicName IS NOT NULL',
                                        [fl['issueid']]).fetchone()
                                except Exception as e:
                                    logger.error(f"Database error when querying snatched/nzblog/weekly: {e}")
                                    osi = None
                                if osi is not None:
                                    tmp_oneoff = {"ComicID": osi['ComicID'],
                                                  "IssueID": osi['IssueID'],
                                                  "IssueNumber": osi['Issue_Number'],
                                                  "ComicName": osi['ComicName'],
                                                  "SeriesYear": osi['seriesyear'],
                                                  "One-Off": True}
                                    self.oneoffinlist = True

                            if any([csi is not None, ssi is not None, osi is not None]):
                                if self.nzb_name == 'Manual Run':
                                    tname = str(pathlib.Path(fl['comicfilename']))
                                else:
                                    if os.path.isfile(fl['comiclocation']):
                                        t_mp = pathlib.Path(fl['comiclocation'])
                                        tpath = str(t_mp.parents[0])
                                        tname = str(pathlib.Path(fl['comiclocation']).name)
                                    elif os.path.isfile(os.path.join(fl['comiclocation'], fl['comicfilename'])) and fl['comicfilename'].lower().endswith((".cbz", ".cbr")):
                                        tname = fl['comicfilename']
                                        tpath = fl['comiclocation']
                                    else:
                                        tname = str(pathlib.Path(fl['comiclocation']).name)
                                        tpath = fl['comiclocation']
                                xyb = tname.find('[__')
                                if xyb != -1:
                                    yyb = tname.find('__]', xyb)
                                    if yyb != -1:
                                        rem_issueid = tname[xyb+3:yyb]
                                        two_add = re.sub(r'\s+', '', tname[yyb+3:]).strip()
                                        if any([two_add == '', two_add == ' ']):
                                            nfilename = '%s' % tname[:xyb].strip()
                                        else:
                                            nfilename = '%s%s' % (tname[:xyb].strip(), two_add)
                                        logger.fdebug('issueid information [%s] removed successfully: %s' % (rem_issueid, nfilename))

                                    path_failure = False
                                    if self.nzb_name == 'Manual Run':
                                        if fl['sub'] is None:
                                            tpath = os.path.join(self.nzb_folder, fl['comicfilename'])
                                        else:
                                            tpath = os.path.join(self.nzb_folder, fl['sub'], fl['comicfilename'])
                                        if pathlib.Path(tpath).is_file():
                                            try:
                                                cloct = pathlib.Path(tpath).with_name(nfilename)
                                                clocation = str(pathlib.Path(tpath).replace(cloct))
                                                if any([clocation is None, clocation == 'None']):
                                                    raise ValueError('clocation returned None value')
                                            except (ValueError, Exception) as err:
                                                try:
                                                    tt = str(pathlib.Path(tpath))
                                                    clocation = str(pathlib.Path(tpath).with_name(nfilename))
                                                    if any([clocation is None, clocation == 'None']):
                                                        raise ValueError('clocation returned None value')
                                                except (ValueError, Exception) as e:
                                                    logger.warn('[%s] Skipping this file due to path conversion error [path: %s]/[name: %s]' % (e, tpath, tname))
                                                    path_failure = True
                                                else:
                                                    os.replace(tt, clocation)
                                        else:
                                            logger.warn('Skipping this file due to path conversion error [path: %s]/[name: %s]' % (tpath, tname))
                                            path_failure = True
                                    else:
                                        logger.fdebug('tpath: %s' % (tpath))
                                        logger.fdebug('tname: %s' % (tname))
                                        if pathlib.Path(tpath).joinpath(tname).is_file():
                                            try:
                                                cloct = pathlib.Path(tpath).joinpath(tname).with_name(nfilename)
                                                logger.fdebug('cloct: %s' % (str(cloct)))
                                                clocation = str(pathlib.Path(tpath).joinpath(tname).replace(cloct))
                                                logger.fdebug('clocation: %s' % (clocation))
                                                if any([clocation is None, clocation == 'None']):
                                                    raise ValueError('clocation returned None value')
                                            except (ValueError, Exception) as err:
                                                logger.fdebug('[%s]error converting/copying path via pathlib - reverting to old method' % (err,))
                                                try:
                                                    tt = str(pathlib.Path(tpath).joinpath(tname))
                                                    logger.fdebug('tt: %s' % (tt))
                                                    clocation = str(pathlib.Path(tpath).joinpath(tname).with_name(nfilename))
                                                    logger.fdebug('clocation: %s' % (clocation))
                                                    if any([clocation is None, clocation == 'None']):
                                                        raise ValueError('clocation returned None value')
                                                except (ValueError, Exception) as e:
                                                    logger.warn('[%s] Skipping this file due to path conversion error [path: %s]/[name: %s]' % (e, tpath, tname))
                                                    path_failure = True
                                                else:
                                                    os.replace(tt, clocation)
                                                    self.nzb_folder = clocation   # this is needed in order to delete after moving.
                                            else:
                                               self.nzb_folder = clocation   # this is needed in order to delete after moving.
                                        else:
                                            try:
                                                if all([pathlib.Path(tpath) != pathlib.Path(mylar.CACHE_DIR), pathlib.Path(tpath) != pathlib.Path(mylar.CONFIG.DDL_LOCATION), pathlib.Path(tpath) != pathlib.Path(mylar.CONFIG.DDL_LOCATION).joinpath('mega')]):
                                                   if pathlib.Path(tpath).is_file():
                                                        try:
                                                            cloct = pathlib.Path(tpath).with_name(nfilename)
                                                            logger.fdebug('cloct: %s' % (str(cloct)))
                                                            clocation = str(pathlib.Path(tpath).replace(cloct))
                                                            logger.fdebug('clocation: %s' % (clocation))
                                                            if any([clocation is None, clocation == 'None']):
                                                                raise ValueError('clocation returned None value')
                                                        except (ValueError, Exception) as err:
                                                            logger.fdebug('[%s]error converting/copying path via pathlib - reverting to old method' % (err,))
                                                            try:
                                                                tt = str(pathlib.Path(tpath).joinpath(tname))
                                                                logger.fdebug('tt: %s' % (tt))
                                                                clocation = str(pathlib.Path(tpath).joinpath(tname).with_name(nfilename))
                                                                logger.fdebug('clocation: %s' % (clocation))
                                                                if any([clocation is None, clocation == 'None']):
                                                                    raise ValueError('clocation returned None value')
                                                            except Exception as e:
                                                                logger.warn('[%s] Skipping this file due to path conversion error [path: %s]/[name: %s]' % (e, tpath, tname))
                                                                path_failure = True
                                                            else:
                                                                os.replace(tt, clocation)
                                                                self.nzb_folder = clocation   # this is needed in order to delete after moving.
                                                        else:
                                                            self.nzb_folder = clocation   # this is needed in order to delete after moving.
                                                   else:
                                                       logger.warn('Skipping this file due to path conversion error [path: %s]/[name: %s]' % (tpath, tname))
                                                       path_failure = True
                                                else:
                                                    logger.warn('Skipping this file due to path conversion error [path: %s]/[name: %s]' % (tpath, tname))
                                                    path_failure = True
                                            except Exception as e:
                                                logger.warn('[%s] Skipping this file due to path conversion error [path: %s]/[name: %s]' % (e, tpath, tname))
                                                path_failure = True

                                    if path_failure is True:
                                        continue

                                    logger.fdebug('path with the issueid removed: %s' % clocation)

                                    if csi is not None:
                                        annualtype = None
                                        annualseries = None
                                        if annchk == 'yes':
                                            if 'Annual' in csi['ReleaseComicName']:
                                                annualtype = 'Annual'
                                            elif 'Special' in csi['ReleaseComicName']:
                                                annualtype = 'Special'
                                            annualseries = csi['ReleaseComicName']
                                        else:
                                            if 'Annual' in csi['ComicName']:
                                                annualtype = 'Annual'
                                            elif 'Special' in csi['ComicName']:
                                                annualtype = 'Special'

                                        tmp_manual_list = {"ComicLocation":   clocation,
                                                           "ComicID":         csi['ComicID'],
                                                           "IssueID":         csi['IssueID'],
                                                           "IssueNumber":     csi['Issue_Number'],
                                                           "AnnualType":      annualtype,
                                                           "AnnualSeries":    annualseries,
                                                           "ComicName":       csi['ComicName'],
                                                           "AgeRating":       csi['AgeRating'],
                                                           "Series":          fl['series_name'],
                                                           "SeriesYear":      csi['ComicYear'],
                                                           "AltSeries":       fl['alt_series'],
                                                           "One-Off":         False,
                                                           "ForcedMatch":     True}

                                    if story_the_arcs is True:
                                        if tmp_manual_list:
                                            if tmp_manual_list['IssueID'] == tmp_the_arc['IssueID']:
                                                tmp_manual_list['IssueArcID'] = ssi['IssueArcID']
                                        else:
                                            tmp_the_arc["ComicLocation"] = clocation
                                            tmp_the_arc["Filename"] = nfilename
                                    if tmp_oneoff is not None:
                                        tmp_oneoff['ComicLocation'] = clocation

                            if tmp_manual_list:
                                manual_list.append(tmp_manual_list)
                            elif tmp_the_arc:
                                manual_arclist.append(tmp_the_arc)
                            elif tmp_oneoff:
                                oneoff_issuelist.append(tmp_oneoff)
                            continue

                        tmpsql = "SELECT * FROM comics WHERE DynamicComicName IN ({seq}) COLLATE NOCASE".format(seq=','.join('?' * len(loopchk)))
                        comicseries = myDB.select(tmpsql, tuple(loopchk))

                    if not comicseries or orig_seriesname != mod_seriesname:
                        if any(['special' in orig_seriesname.lower(), 'annual' in orig_seriesname.lower()]) and all([mylar.CONFIG.ANNUALS_ON, orig_seriesname != mod_seriesname]):
                            if not any(re.sub(r'[\|\s]', '', orig_seriesname).lower() == x for x in loopchk):
                                loopchk.append(re.sub(r'[\|\s]', '', orig_seriesname.lower()))
                            tmpsql = "SELECT * FROM comics WHERE DynamicComicName IN ({seq}) COLLATE NOCASE".format(seq=','.join('?' * len(loopchk)))
                            comicseries = myDB.select(tmpsql, tuple(loopchk))
                                #if not comicseries:
                                #    logger.error('[%s][%s] No Series named %s - checking against Story Arcs (just in case). If I do not find anything, maybe you should be running Import?' % (module, fl['comicfilename'], fl['series_name']))
                                #    continue
                    if queue_untracked and not comicseries and fl['series_name']:
                        untracked.append((full_filename, fl))
                    watchvals = []
                    for wv in comicseries:
                        logger.fdebug('Now checking: %s [%s]' % (wv['ComicName'], wv['ComicID']))
                        #do some extra checks in here to ignore these types:
                        # check for valid issue number - if not, don't even bother checking it
                        # TODO Not sure why this is here.  If it catches any exception, then it's going to cause problems further down.
                        try:
                            tmp_iss = helpers.issue_number_parser(fl['issue_number']).asInt
                        except Exception as e:
                            logger.warn('Unable to determine issue number. This is a no-go, Captain [%s]' % (e,))

                        #check for Paused status /
                        #check for Ended status and 100% completion of issues.
                        if wv['ComicPublished'] is None:
                            logger.fdebug('Publication Run cannot be generated - probably due to an incomplete Refresh. Manually refresh the following series and try again: %s (%s)' % (wv['ComicName'], wv['ComicYear']))
                            continue
                        if (wv['Status'] == 'Paused' and any(
                                [
                                  wv['cv_removed'] == 2,
                                  bool(wv['ForceContinuing']) is True
                                ]
                            )) or (wv['Have'] == wv['Total'] and not any(
                                [
                                  'Present' in wv['ComicPublished'],
                                  helpers.now()[:4] in wv['ComicPublished']
                                ]
                            )
                        ):
                            dbcheck = myDB.selectone('SELECT Status FROM issues WHERE ComicID=? and Int_IssueNumber=?', [wv['ComicID'], tmp_iss]).fetchone()
                            if not dbcheck and mylar.CONFIG.ANNUALS_ON:
                                dbcheck = myDB.selectone('SELECT Status FROM annuals WHERE ComicID=? and Int_IssueNumber=?', [wv['ComicID'], tmp_iss]).fetchone()
                            if dbcheck:
                                if any([dbcheck[0] == 'Wanted', dbcheck[0] == 'Snatched']):
                                    logger.fdebug('Series is 100%s complete, but specific issue %s matched up to a %s status. Let\'s Go!' % ('%', tmp_iss, dbcheck[0]))
                                else:
                                    logger.fdebug('Series is 100%s complete, however status is not Wanted (or Snatched), but %s. Set to Wanted for this to post-process on the next run.' % ('%', dbcheck[0]))
                                    continue
                            else:
                                logger.fdebug('%s [%s] is either Paused or in an Ended status with 100%s completion. Ignoring for match.' % (wv['ComicName'], wv['ComicYear'], '%'))
                                continue
                        wv_comicname = wv['ComicName']
                        wv_dynamicname = wv['DynamicComicName']
                        wv_comicpublisher = wv['ComicPublisher']
                        wv_comicpublished = wv['ComicPublished']
                        wv_alternatesearch = wv['AlternateSearch']
                        wv_comicid = wv['ComicID']
                        if wv['Corrected_Type'] is None:
                            wv_type = wv['Type']
                        else:
                            wv_type = wv['Corrected_Type']
                        wv_seriesyear = wv['ComicYear']
                        wv_comicversion = wv['ComicVersion']
                        wv_publisher = wv['ComicPublisher']
                        wv_total = int(wv['Total'])
                        wv_agerating = wv['AgeRating']
                        wv_latestissue = wv['LatestIssue']
                        wv_intlatestissue = wv['intLatestIssue']
                        wv_forcecontinuing = bool(wv['ForceContinuing'])
                        if mylar.CONFIG.FOLDER_SCAN_LOG_VERBOSE:
                            logger.fdebug('Queuing to Check: %s [%s] -- %s' % (wv['ComicName'], wv['ComicYear'], wv['ComicID']))

                        #force it to use the Publication Date of the latest issue instead of the Latest Date (which could be anything)
                        ld_check = myDB.selectone('SELECT ReleaseDate, Issue_Number, Int_IssueNumber from issues WHERE ComicID=? order by ReleaseDate DESC', [wv['ComicID']]).fetchone()
                        highest_issue_check = myDB.selectone('SELECT Issue_Number, Int_IssueNumber from issues WHERE ComicID=? order by Int_IssueNumber DESC', [wv['ComicID']]).fetchone()
                        if ld_check:
                            if mylar.CONFIG.ANNUALS_ON:
                                ld_check_ann = myDB.selectone('SELECT ReleaseDate, Issue_Number, Int_IssueNumber from annuals WHERE ComicID=? order by ReleaseDate DESC', [wv['ComicID']]).fetchone()
                                highest_issue_check_ann = myDB.selectone('SELECT Issue_Number, Int_IssueNumber from annuals WHERE ComicID=? order by Int_IssueNumber DESC', [wv['ComicID']]).fetchone()
                                if ld_check_ann:
                                    if all([ld_check_ann[0] != '0000-00-00', ld_check_ann[0] is not None]):
                                        if int(re.sub('-', '', ld_check_ann[0]).strip()) > int(re.sub('-', '', ld_check[0]).strip()):
                                            logger.fdebug('Annual date newer than latest issue date - re-assigning latestdate as an annual')
                                            ld_check = ld_check_ann
                                if highest_issue_check_ann:
                                    if highest_issue_check_ann[1] > highest_issue_check[1]:
                                        logger.fdebug('Largest annual issue # higher than issues - re-assigning latestissue as an annual')
                                        highest_issue_check = highest_issue_check_ann
                            #tmplatestdate = latestdate[0]
                            if ld_check[0][:4] != wv['LatestDate'][:4]:
                                if ld_check[0][:4] > wv['LatestDate'][:4]:
                                    latestdate = ld_check[0]
                                else:
                                    latestdate = wv['LatestDate']
                            else:
                                latestdate = ld_check[0]
                            tmplatestissue = highest_issue_check[0]
                            tmplatestissueint = highest_issue_check[1]
                            logger.fdebug('tmplatestissue: %s' %(tmplatestissue))
                            logger.fdebug('tmplatestissueint: %s' %(tmplatestissueint))
                            try:
                                if tmplatestissueint >= wv_intlatestissue:
                                    latestissue_int = tmplatestissueint
                                    latestissue = tmplatestissue
                                else:
                                    latestissue_int = wv_intlatestissue
                                    latestissue = wv_latestissue
                            except Exception as e:
                                latestissue_int = tmplatestissueint
                                latestissue = tmplatestissue
                        else:
                            latestdate = wv['LatestDate']
                            latestissue = wv_latestissue
                            latestissue_int = wv_intlatestissue

                        if latestdate == '0000-00-00' or latestdate == 'None' or latestdate is None:
                            logger.fdebug('Forcing a refresh of series: %s as it appears to have incomplete issue dates.' % wv_comicname)
                            updater.dbUpdate([wv_comicid])
                            logger.fdebug('Refresh complete for %s. Rechecking issue dates for completion.' % wv_comicname)
                            ld_check = myDB.selectone('SELECT ReleaseDate, Issue_Number, Int_IssueNumber from issues WHERE ComicID=? order by ReleaseDate DESC', [wv['ComicID']]).fetchone()
                            if ld_check:
                                #tmplatestdate = latestdate[0]
                                try:
                                    if ld_check[0][:4] != wv['LatestDate'][:4]:
                                        if ld_check[0][:4] > wv['LatestDate'][:4]:
                                            latestdate = ld_check[0]
                                        else:
                                            latestdate = wv['LatestDate']
                                    else:
                                        latestdate = ld_check[0]
                                except Exception as e:
                                    logger.fdebug('Unable to properly attain the Latest Date for series: %s. Cannot check against this series for post-processing.' % wv_comicname)
                                    continue
                                tmplatestissue = ld_check[1]
                                tmplatestissueint = ld_check[2]
                                logger.fdebug('tmplatestissue: %s' %(tmplatestissue))
                                logger.fdebug('tmplatestissueint: %s' %(tmplatestissueint))
                                try:
                                    if tmplatestissueint >= wv_intlatestissue:
                                        latestissue_int = tmplatestissueint
                                        latestissue = tmplatestissue
                                    else:
                                        latestissue_int = wv_intlatestissue
                                        latestissue = wv_latestissue
                                except Exception as e:
                                    latestissue_int = tmplatestissueint
                                    latestissue = tmplatestissue
                            else:
                                latestdate = wv['LatestDate']
                                latestissue = wv_latestissue
                                latestissue_int = wv_intlatestissue

                            logger.fdebug('Latest Date (after forced refresh) set to :' + str(latestdate))

                            if latestdate == '0000-00-00' or latestdate == 'None' or latestdate is None:
                                logger.fdebug('Unable to properly attain the Latest Date for series: %s. Cannot check against this series for post-processing.' % wv_comicname)
                                continue

                        watchvals.append({"ComicName":       wv_comicname,
                                          "DynamicName":     wv_dynamicname,
                                          "ComicPublisher":  wv_comicpublisher,
                                          "ComicPublished":  wv_comicpublished,
                                          "AlternateSearch": wv_alternatesearch,
                                          "ComicID":         wv_comicid,
                                          "LastUpdated":     wv['LastUpdated'],
                                          "WatchValues": {"SeriesYear":   wv_seriesyear,
                                                          "LatestDate":   latestdate,
                                                          "ForceContinuing": wv_forcecontinuing,
                                                          "LatestIssue":  latestissue,
                                                          "LatestIssueInt":  latestissue_int,
                                                          "ComicVersion": wv_comicversion,
                                                          "AgeRating":    wv_agerating,
                                                          "Type":         wv_type,
                                                          "Publisher":    wv_publisher,
                                                          "Total":        wv_total,
                                                          "ComicID":      wv_comicid,
                                                          "IsArc":        False}
                                         })

                    ccnt=0
                    nm=0
                    for cs in watchvals:
                        wm = filechecker.FileChecker(watchcomic=cs['ComicName'], Publisher=cs['ComicPublisher'], AlternateSearch=cs['AlternateSearch'], manual=cs['WatchValues'])
                        watchmatch = wm.matchIT(fl)
                        
                        if watchmatch['process_status'] == 'fail':
                            nm+=1
                            continue
                        else:
                            try:
                                just_the_digits = watch_digits(cs['WatchValues'], watchmatch)
                            except Exception as e:
                                logger.warn('[Exception: %s] Unable to properly match up/retrieve issue number (or volume) for this [CS: %s] [WATCHMATCH: %s]' % (e, cs, watchmatch))
                                nm+=1
                                continue

                            if just_the_digits is not None:
                                temploc= just_the_digits.replace('_', ' ')
                                temploc = re.sub(r'[\#\']', '', temploc)
                                #logger.fdebug('temploc: %s' % temploc)
                            else:
                                # a series with a single issue (eg. a one-shot ComicVine lists as a regular 'Print' series)
                                # is often released without an issue number - it can only be #1.
                                if any([cs['WatchValues']['Type'] == 'TPB', cs['WatchValues']['Type'] == 'GN', cs['WatchValues']['Type'] == 'HC', cs['WatchValues']['Type'] == 'One-Shot', cs['WatchValues']['Total'] == 1]):
                                   temploc = '1'
                                else:
                                   temploc = None
                            datematch = "False"

                            if temploc is None and all([cs['WatchValues']['Type'] != 'TPB', cs['WatchValues']['Type'] != 'GN', cs['WatchValues']['Type'] != 'HC', cs['WatchValues']['Type'] != 'One-Shot']):
                                logger.fdebug('this should have an issue number to match to this particular series: %s' % cs['ComicID'])
                                continue

                            if temploc is not None and (any(['annual' in temploc.lower(), 'special' in temploc.lower()]) and mylar.CONFIG.ANNUALS_ON is True):
                                biannchk = re.sub('-', '', temploc.lower()).strip()
                                if 'biannual' in biannchk:
                                    logger.fdebug('%s Bi-Annual detected.' % module)
                                    fcdigit = helpers.issue_number_parser(re.sub('biannual', '', str(biannchk)).strip()).asInt
                                else:
                                    if 'annual' in temploc.lower():
                                        year_check = re.findall(r'(\d{4})(?=[\s]|annual\b|$)', temploc, flags=re.I)
                                        if year_check:
                                            ann_line = '%s annual' % year_check[0]
                                            fcdigit = helpers.issue_number_parser(re.sub(ann_line, '', str(temploc.lower())).strip()).asInt
                                        fcdigit = helpers.issue_number_parser(re.sub('annual', '', str(temploc.lower())).strip()).asInt
                                    else:
                                        fcdigit = helpers.issue_number_parser(re.sub('special', '', str(temploc.lower())).strip()).asInt
                                    logger.fdebug('%s Annual/Special detected [%s]. ComicID assigned as %s' % (module, fcdigit, cs['ComicID']))
                                annchk = "yes"
                                issuechk = myDB.select("SELECT * from annuals WHERE ComicID=? AND Int_IssueNumber=? AND NOT Deleted", [cs['ComicID'], fcdigit])
                            else:
                                annchk = "no"
                                if temploc is not None:
                                    fcdigit = helpers.issue_number_parser(temploc).asInt
                                    issuechk = myDB.select("SELECT * from issues WHERE ComicID=? AND Int_IssueNumber=?", [cs['ComicID'], fcdigit])
                                else:
                                    fcdigit = None
                                    issuechk = myDB.select("SELECT * from issues WHERE ComicID=?", [cs['ComicID']])

                            if not issuechk:
                                try:
                                    logger.fdebug('%s No corresponding issue #%s found for %s' % (module, temploc, cs['ComicID']))
                                except Exception:
                                    continue
                                if not refresh_could_find_issue(myDB, cs['ComicID'], fcdigit, watchmatch.get('issue_year'), annchk == 'yes'):
                                    logger.fdebug('%s Issue #%s can\'t be a new issue of %s [%s] - not refreshing the series.'
                                                  % (module, temploc, cs['ComicName'], cs['ComicID']))
                                    continue
                                #check the last refresh date of the series, and if > than an hr try again:
                                c_date = cs['LastUpdated']
                                if c_date is None:
                                    logger.error('%s %s failed during a previous add /refresh as it has no Last Update timestamp. Forcing refresh now.' % (module, cs['ComicName']))
                                else:
                                    c_obj_date = datetime.datetime.strptime(c_date, "%Y-%m-%d %H:%M:%S")
                                    n_date = datetime.datetime.now()
                                    absdiff = abs(n_date - c_obj_date)
                                    hours = (absdiff.days * 24 * 60 * 60 + absdiff.seconds) / 3600.0
                                    if hours < 1:
                                        logger.fdebug('%s %s [%s] Was refreshed less than 1 hours ago. Skipping Refresh at this time so we don\'t hammer things unnecessarily.' % (module, cs['ComicName'], cs['ComicID']))
                                        continue

                                try:
                                    updater.dbUpdate([cs['ComicID']])
                                    logger.fdebug('%s Succssfully refreshed series - now re-querying against new data for issue #%s.' % (module, temploc))
                                except Exception:
                                    logger.error('%s %s failed to update comic.' % (module, cs['ComicName']))
                                    continue

                                if annchk == 'yes':
                                    issuechk = myDB.select("SELECT * from annuals WHERE ComicID=? AND Int_IssueNumber=? AND NOT Deleted", [cs['ComicID'], fcdigit])
                                else:
                                    issuechk = myDB.select("SELECT * from issues WHERE ComicID=? AND Int_IssueNumber=?", [cs['ComicID'], fcdigit])
                                if not issuechk:
                                    logger.fdebug('%s No corresponding issue #%s found for %s even after refreshing. It might not have the information available as of yet...' % (module, temploc, cs['ComicID']))
                                    continue

                            for isc in issuechk:
                                if (any([temploc is not None, temploc != 999999999999999]) and 
                                        all([annchk =='no', helpers.issue_number_parser(temploc).asInt != helpers.issue_number_parser(isc['Issue_Number']).asInt]) or 
                                        all([annchk == 'yes', helpers.issue_number_parser(re.sub('annual', '', temploc.lower()).strip()).asInt != helpers.issue_number_parser(isc['Issue_Number']).asInt])):
                                    logger.fdebug('issues dont match. Skipping')
                                    continue

                                datematch = "True"
                                datechkit = False
                                if isc['ReleaseDate'] is not None and isc['ReleaseDate'] != '0000-00-00':
                                    try:
                                        if isc['DigitalDate'] != '0000-00-00' and int(re.sub('-', '', isc['DigitalDate']).strip()) <= int(re.sub('-', '', isc['ReleaseDate']).strip()):
                                            monthval = isc['DigitalDate']
                                            watch_issueyear = isc['DigitalDate'][:4]
                                        else:
                                            monthval = isc['ReleaseDate']
                                            watch_issueyear = isc['ReleaseDate'][:4]
                                    except Exception:
                                        monthval = isc['ReleaseDate']
                                        watch_issueyear = isc['ReleaseDate'][:4]

                                else:
                                    try:
                                        if isc['DigitalDate'] != '0000-00-00' and int(re.sub('-', '', isc['DigitalDate']).strip()) <= int(re.sub('-', '', isc['ReleaseDate']).strip()):
                                            monthval = isc['DigitalDate']
                                            watch_issueyear = isc['DigitalDate'][:4]
                                        else:
                                            monthval = isc['IssueDate']
                                            watch_issueyear = isc['IssueDate'][:4]
                                    except Exception:
                                        monthval = isc['IssueDate']
                                        watch_issueyear = isc['IssueDate'][:4]

                                if len(watchmatch) >= 1 and watchmatch['issue_year'] is not None:
                                    #if the # of matches is more than 1, we need to make sure we get the right series
                                    #compare the ReleaseDate for the issue, to the found issue date in the filename.
                                    #if ReleaseDate doesn't exist, use IssueDate
                                    #if no issue date was found, then ignore.
                                    logger.fdebug('%s[ISSUE-VERIFY] Now checking against %s - %s' % (module, cs['ComicName'], cs['ComicID']))
                                    issyr = None
                                    #logger.fdebug(module + ' issuedate:' + str(isc['IssueDate']))
                                    #logger.fdebug(module + ' isc: ' + str(isc['IssueDate'][5:7]))

                                    #logger.info(module + ' ReleaseDate: ' + str(isc['ReleaseDate']))
                                    #logger.info(module + ' IssueDate: ' + str(isc['IssueDate']))
                                    if isc['DigitalDate'] is not None and isc['DigitalDate'] != '0000-00-00':
                                        if int(isc['DigitalDate'][:4]) < int(watchmatch['issue_year']):
                                            logger.fdebug('%s[ISSUE-VERIFY] %s is before the issue year of %s that was discovered in the filename' % (module, isc['DigitalDate'], watchmatch['issue_year']))
                                            datematch = "False"

                                    elif isc['ReleaseDate'] is not None and isc['ReleaseDate'] != '0000-00-00':
                                        if int(isc['ReleaseDate'][:4]) < int(watchmatch['issue_year']):
                                            logger.fdebug('%s[ISSUE-VERIFY] %s is before the issue year of %s that was discovered in the filename' % (module, isc['ReleaseDate'], watchmatch['issue_year']))
                                            datematch = "False"
                                    else:
                                        if int(isc['IssueDate'][:4]) < int(watchmatch['issue_year']):
                                            logger.fdebug('%s[ISSUE-VERIFY] %s is before the issue year %s that was discovered in the filename' % (module, isc['IssueDate'], watchmatch['issue_year']))
                                            datematch = "False"

                                    if int(watch_issueyear) != int(watchmatch['issue_year']):
                                        if int(monthval[5:7]) == 11 or int(monthval[5:7]) == 12:
                                            issyr = int(monthval[:4]) + 1
                                            logger.fdebug('%s[ISSUE-VERIFY] IssueYear (issyr) is %s' % (module, issyr))
                                            datechkit = True
                                        elif int(monthval[5:7]) == 1 or int(monthval[5:7]) == 2 or int(monthval[5:7]) == 3:
                                            issyr = int(monthval[:4]) - 1
                                            datechkit = True

                                        if datechkit is True and issyr is not None:
                                            logger.fdebug('%s[ISSUE-VERIFY] %s comparing to %s : rechecking by month-check versus year.' % (module, issyr, watchmatch['issue_year']))
                                            datematch = "True"
                                            if int(issyr) != int(watchmatch['issue_year']):
                                                logger.fdebug('%s[ISSUE-VERIFY][.:FAIL:.] Issue is before the modified issue year of %s' % (module, issyr))
                                                datematch = "False"

                                    if datematch == "False" and cover_year_matches(isc, watchmatch['issue_year']):
                                        logger.fdebug('%s[ISSUE-VERIFY] Cover date %s matches the year %s found in the filename.' % (module, isc['IssueDate'], watchmatch['issue_year']))
                                        datematch = "True"

                                else:
                                    if fcdigit is None:
                                        logger.info('%s[ISSUE-VERIFY] Found matching issue for ComicID: %s / IssueID: %s' % (module, cs['ComicID'], isc['IssueID']))
                                    else:
                                        logger.fdebug('%s[ISSUE-VERIFY] Found matching issue # %s for ComicID: %s / IssueID: %s' % (module, fcdigit, cs['ComicID'], isc['IssueID']))

                                known_issueid = self.issueid if self.issueid is not None else issueid_from_download_folder(watchmatch.get('sub'))
                                direct_issue_match = known_issueid is not None and str(known_issueid) == str(isc['IssueID'])
                                if datematch != "True" and direct_issue_match:
                                    datematch = "True"

                                if datematch == "True":
                                    #need to reset this to False here so that the True doesn't carry down and avoid the year checks due to the True
                                    datematch = "False"
                                    lonevol = False
                                    # if we get to here, we need to do some more comparisons just to make sure we have the right volume
                                    # first we chk volume label if it exists, then we drop down to issue year
                                    # if the above both don't exist, and there's more than one series on the watchlist (or the series is > v1)
                                    # then spit out the error message and don't post-process it.
                                    watch_values = cs['WatchValues']
                                    second_check = False
                                    if watch_values['LatestIssueInt'] >= fcdigit:
                                        logger.fdebug('possible match - issue in dB (%s) is greater than issue in file (%s)' % (watch_values['LatestIssueInt'], fcdigit))

                                        #dynamic-name generation here.
                                        as_d = filechecker.FileChecker(watchcomic=watchmatch['series_name'])
                                        as_dinfo = as_d.dynamic_replace(watchmatch['series_name'])
                                        tmpseriesname = as_dinfo['mod_seriesname']
                                        if all([mylar.CONFIG.ANNUALS_ON, 'annual' in tmpseriesname.lower(), 'annual' not in cs['DynamicName']]) or all([mylar.CONFIG.ANNUALS_ON, 'special' in tmpseriesname.lower()]):
                                            tmpseriesname = re.sub('2021annual', '', tmpseriesname, flags=re.I).strip()
                                            tmpseriesname = re.sub('annual', '', tmpseriesname, flags=re.I).strip()
                                            tmpseriesname = re.sub('special', '', tmpseriesname, flags=re.I).strip()
                                        dynamic_seriesname = re.sub(r'[\|\s]','', tmpseriesname.lower()).strip()

                                        alts = []
                                        for x in alt_list:
                                            if x['AS_DyComicName'] == cs['DynamicName']:
                                                alts = x['AS_Alt']
                                        # alternate names keep their '|' separators/spaces - normalise them the same way as dynamic_seriesname
                                        alt_listing = [re.sub(r'[\|\s]', '', x.lower()).strip() == dynamic_seriesname for x in alts]

                                        if any([cs['DynamicName'] == dynamic_seriesname, any(alt_listing)]) and all([cs['WatchValues']['Type'] != 'TPB', cs['WatchValues']['Type'] != 'GN', cs['WatchValues']['Type'] != 'HC', cs['WatchValues']['Type'] != 'One-Shot']):
                                            logger.fdebug('name match exact : %s - %s' % (cs['DynamicName'], dynamic_seriesname))
                                            test = myDB.selectone('SELECT Comic, DynamicName, Issue, weeknumber, year FROM weekly WHERE ComicID = ? ORDER BY year DESC, CAST(weeknumber AS INTEGER) DESC', [cs['ComicID']]).fetchone()
                                            if not test:
                                                # pull entries built before the series was added to the watchlist aren't linked to its ComicID
                                                test = pull_entry_by_name(myDB, cs['DynamicName'], cs['ComicID'])
                                            if test:
                                                logger.fdebug('test matched to ComicID: %s' % (cs['ComicID']))
                                                week_comic = test[0]
                                                week_dynamicname = test[1]
                                                if all([mylar.CONFIG.ANNUALS_ON, 'annual' in week_dynamicname.lower(), 'annual' not in dynamic_seriesname]) or all([mylar.CONFIG.ANNUALS_ON, 'special' in week_dynamicname.lower()]):
                                                    week_dynamicname = re.sub('2021annual', '', week_dynamicname, flags=re.I).strip()
                                                    week_dynamicname = re.sub('annual', '', week_dynamicname, flags=re.I).strip()
                                                    week_dynamicname = re.sub('special', '', week_dynamicname, flags=re.I).strip()
                                                week_issue = test[2]
                                                week_intissue = helpers.issue_number_parser(week_issue).asInt
                                                logger.fdebug('week_dynamicname: %s / dynamic_seriesname: %s' % (week_dynamicname,dynamic_seriesname))
                                                logger.fdebug('week_intissue: %s / fcdigit: %s' % (week_intissue, fcdigit))
                                                logger.fdebug('last issue for series listed as #%s in week %s, %s' % (week_issue, test[3], test[4]))
                                                # the pull entry was looked up by ComicID, so it is this series even when the pull lists it under a
                                                # different title (eg. a subtitle) - a title mismatch here must not reject the file.
                                                if week_dynamicname != dynamic_seriesname and not any(alt_listing):
                                                    logger.fdebug('Pull-list title %s differs from filename title %s, but the pull entry is linked to ComicID %s - treating it as the same series.' % (week_dynamicname, dynamic_seriesname, cs['ComicID']))
                                                if any(['Present' in cs['ComicPublished'], watch_values['ForceContinuing'] is True]):
                                                    if week_intissue == fcdigit:
                                                        logger.fdebug('Matched exactly on Series Title, IssueNumber, present on the pull.')
                                                        second_check = True
                                                    else:
                                                        logger.fdebug('Matched to Series Title - but Issue Number is not on pull and series is ongoing. Bypassing this check to let the dates verify.')
                                                        second_check = True
                                                else:
                                                    # only worry about the last 2 weeks of the pull (basically where the data might be available due to CV being late / not updatin$
                                                    tmp_weeknumber = int(test[3])
                                                    tmp_weekyear = int(test[4])
                                                    #logger.info('tmp_weeknumber: %s / tmp_weekyear: %s' % (tmp_weeknumber, tmp_weekyear))
                                                    #logger.info('mylar.currentyear: %s / mylar.current_weeknumber: %s' % (mylar.CURRENT_YEAR, mylar.CURRENT_WEEKNUMBER))
                                                    # will have to modify the line below to acocmodate when the current year changes and the weeknumber flips back to 0/1.
                                                    # migth need to extend +2 to +4 so that it covers the entire month
                                                    if (tmp_weekyear == int(mylar.CURRENT_YEAR)) and tmp_weeknumber + 2 >= int(mylar.CURRENT_WEEKNUMBER):
                                                        logger.fdebug('%s %s should have current weekly data if this was an ongoing publication.' % (watchmatch['series_name'], watchmatch['justthedigits']))
                                                        second_check = False
                                                    else:
                                                        second_check = True
                                            else:
                                                if any(['Present' not in cs['ComicPublished'], watch_values['ForceContinuing'] is True, helpers.now()[:4] not in cs['ComicPublished']]):
                                                    logger.fdebug('%s %s is not part of an ongoing publication. Bypassing this check and letting the dates verify below' % (watchmatch['series_name'],watchmatch['justthedigits']))
                                                    second_check = True
                                                else:
                                                    # if the name matches, but the data isn't present on the pull from a previous week (due to being a new install)
                                                    # it won't be able to post-process. Get current issue date, resolve to week and see if week is present in pull.
                                                    # The pull list doesn't list this series at all (by ComicID or by name) - a new series, or a
                                                    # week whose pull data is incomplete. Missing pull data says nothing against the file, so
                                                    # leave it to the year/volume checks below rather than rejecting it as a wrong match.
                                                    logger.fdebug('%s %s is not on the pull list - nothing there contradicts it. Letting the dates verify below.'
                                                                  % (watchmatch['series_name'], watchmatch['justthedigits']))
                                                    second_check = True
                                        else:
                                            pass
                                            #logger.info('name in dB (%s) does not match name in file (%s)' % (cs['ComicName'], watchmatch['series_name']))
                                    else:
                                        logger.fdebug('not a match')

                                    # a run that was handed the IssueID (API / completed-download handling) already knows which issue this is
                                    if all([second_check is False, direct_issue_match is False, cs['WatchValues']['Type'] != 'TPB', cs['WatchValues']['Type'] != 'GN', cs['WatchValues']['Type'] != 'HC', cs['WatchValues']['Type'] != 'One-Shot']):
                                        logger.fdebug('%s %s in filename don\'t match up to what\'s in the dB for %s [%s]. This is a wrong match. Continuing...' % (watchmatch['series_name'], watchmatch['justthedigits'], cs['ComicName'], cs['ComicID']))
                                        continue

                                    if any([watch_values['ComicVersion'] is None, watch_values['ComicVersion'] == 'None']):
                                        tmp_watchlist_vol = '1'
                                    else:
                                        tmp_watchlist_vol = re.sub("[^0-9]", "", watch_values['ComicVersion']).strip()
                                    if all([watchmatch['series_volume'] != 'None', watchmatch['series_volume'] is not None]):
                                        tmp_watchmatch_vol = re.sub("[^0-9]","", watchmatch['series_volume']).strip()
                                        if len(tmp_watchmatch_vol) == 4:
                                            # '(2025-)' / '[2025]' labels give the year the series started coming out, while the
                                            # series year is ComicVine's cover year - a Nov/Dec debut has a cover date in the next year.
                                            if int(tmp_watchmatch_vol) == int(watch_values['SeriesYear']) or \
                                                    int(tmp_watchmatch_vol) == first_release_year(cs['ComicID']):
                                                logger.fdebug('%s[ISSUE-VERIFY][SeriesYear-Volume MATCH] Series Year of %s matched to volume/year label of %s' % (module, watch_values['SeriesYear'], tmp_watchmatch_vol))
                                                if len(watchvals) == 1:
                                                    logger.fdebug('%s[ISSUE-VERIFY][Lone Volume MATCH] Series Volume Year of %s indicates only volume for this series on your watchlist.' % (module, watch_values['SeriesYear']))
                                                    lonevol = True
                                            else:
                                                logger.fdebug('%s[ISSUE-VERIFY][SeriesYear-Volume FAILURE] Series Year of %s DID NOT match to volume/year label of %s' % (module, watch_values['SeriesYear'], tmp_watchmatch_vol))
                                                datematch = "False"
                                        elif (len(watchvals) > 1 and int(tmp_watchmatch_vol) >= 1):
                                            if int(tmp_watchmatch_vol) == int(tmp_watchlist_vol):
                                                logger.fdebug('%s[ISSUE-VERIFY][SeriesYear-Volume MATCH] Volume label of series Year of %s matched to volume label of %s' % (module, watch_values['ComicVersion'], watchmatch['series_volume']))
                                                lonevol = True
                                            else:
                                                logger.fdebug('%s[ISSUE-VERIFY][SeriesYear-Volume FAILURE] Volume label of Series Year of %s DID NOT match to volume label of %s' % (module, watch_values['ComicVersion'], watchmatch['series_volume']))
                                                datematch = "False"
                                        elif (len(watchvals) == 1 and int(tmp_watchmatch_vol) == int(tmp_watchlist_vol)):
                                            logger.fdebug('%s[ISSUE-VERIFY][SeriesYear-Volume MATCH] Volume label of series Year of %s matched to volume label of %s' % (module, watch_values['ComicVersion'], watchmatch['series_volume']))
                                            lonevol = True
                                    else:
                                        if any([tmp_watchlist_vol is None, tmp_watchlist_vol == 'None', tmp_watchlist_vol == '']):
                                            logger.fdebug('%s[ISSUE-VERIFY][NO VOLUME PRESENT] No Volume label present for series. Dropping down to Issue Year matching.' % module)
                                            datematch = "False"
                                        elif len(watchvals) == 1 and int(tmp_watchlist_vol) == 1:
                                            logger.fdebug('%s[ISSUE-VERIFY][Lone Volume MATCH] Volume label of %s indicates only volume for this series on your watchlist.' % (module, watch_values['ComicVersion']))
                                            lonevol = True
                                        elif int(tmp_watchlist_vol) > 1:
                                            logger.fdebug('%s[ISSUE-VERIFY][Lone Volume FAILURE] Volume label of %s indicates that there is more than one volume for this series, but the one on your watchlist has no volume label set.' % (module, watch_values['ComicVersion']))
                                            datematch = "False"

                                    if datematch == "False" and all([watchmatch['issue_year'] is not None, watchmatch['issue_year'] != 'None', watch_issueyear is not None]):
                                        #now we see if the issue year matches exactly to what we have within Mylar.
                                        if int(watch_issueyear) == int(watchmatch['issue_year']):
                                            logger.fdebug('%s[ISSUE-VERIFY][Issue Year MATCH] Issue Year of %s is a match to the year found in the filename of : %s' % (module, watch_issueyear, watchmatch['issue_year']))
                                            datematch = 'True'
                                        else:
                                            logger.fdebug('%s[ISSUE-VERIFY][Issue Year FAILURE] Issue Year of %s does NOT match the year found in the filename of : %s' % (module, watch_issueyear, watchmatch['issue_year']))
                                            logger.fdebug('%s[ISSUE-VERIFY] Checking against complete date to see if month published could allow for different publication year.' % module)
                                            if issyr is not None:
                                                if int(issyr) != int(watchmatch['issue_year']):
                                                    logger.fdebug('%s[ISSUE-VERIFY][Issue Year FAILURE] Modified Issue year of %s is before the modified issue year of %s' % (module, issyr, watchmatch['issue_year']))
                                                else:
                                                    logger.fdebug('%s[ISSUE-VERIFY][Issue Year MATCH] Modified Issue Year of %s is a match to the year found in the filename of : %s' % (module, issyr, watchmatch['issue_year']))
                                                    datematch = 'True'
                                            if datematch == 'False' and cover_year_matches(isc, watchmatch['issue_year']):
                                                logger.fdebug('%s[ISSUE-VERIFY][Cover Year MATCH] Cover date %s is a match to the year found in the filename of : %s' % (module, isc['IssueDate'], watchmatch['issue_year']))
                                                datematch = 'True'
                                    elif datematch == 'False' and watchmatch['issue_year'] is None and lonevol is True:
                                        logger.fdebug('%s[LONE-VOLUME/NO YEAR][MATCH] Only Volume on watchlist matches, no year present in filename. Assuming match based on volume and title.' % module)
                                        datematch = 'True'

                                    # an explicit 'v4'-style label that disagrees is real evidence of another volume - only a year
                                    # label (or none) is overridden by the IssueID.
                                    labelled_volume = re.sub('[^0-9]', '', str(watchmatch['series_volume'] or ''))
                                    conflicting_label = 0 < len(labelled_volume) < 4 and labelled_volume != str(tmp_watchlist_vol)
                                    if datematch == 'False' and direct_issue_match and not conflicting_label:
                                        # a download handed its IssueID (JD2 / DDL / API) is already known to be this issue - a release
                                        # group labelling it with the series start year (or a wrong year) shouldn't stop it being imported.
                                        logger.info('%s[ISSUE-VERIFY] Filename year/volume (%s / %s) disagrees with %s #%s, but this download was made for IssueID %s - accepting it.'
                                                    % (module, watchmatch['issue_year'], watchmatch['series_volume'], cs['ComicName'], isc['Issue_Number'], isc['IssueID']))
                                        datematch = 'True'

                                    if datematch == 'True':
                                        if watchmatch['sub']:
                                            logger.fdebug('%s[SUB: %s][CLOCATION: %s]' % (module, watchmatch['sub'], watchmatch['comiclocation']))
                                            clocation = os.path.join(watchmatch['comiclocation'], watchmatch['sub'], watchmatch['comicfilename']) #helpers.conversion(watchmatch['comicfilename']))
                                            if not os.path.exists(clocation):
                                                scrubs = re.sub(watchmatch['comiclocation'], '', watchmatch['sub']).strip()
                                                if scrubs[:2] == '//' or scrubs[:2] == '\\':
                                                    scrubs = scrubs[1:]
                                                    if os.path.exists(scrubs):
                                                        logger.fdebug('[MODIFIED CLOCATION] %s' % scrubs)
                                                        clocation = scrubs
                                        else:
                                            logger.fdebug('%s[CLOCATION] %s' % (module, watchmatch['comiclocation']))
                                            if self.issueid is not None and os.path.isfile(watchmatch['comiclocation']):
                                                clocation = watchmatch['comiclocation']
                                            else:
                                                clocation = os.path.join(watchmatch['comiclocation'],watchmatch['comicfilename']) #helpers.conversion(watchmatch['comicfilename']))
                                        annualtype = None
                                        if annchk == 'yes':
                                            if 'Annual' in isc['ReleaseComicName']:
                                                annualtype = 'Annual'
                                            elif 'Special' in isc['ReleaseComicName']:
                                                annualtype = 'Special'
                                        else:
                                            if 'Annual' in isc['ComicName']:
                                                annualtype = 'Annual'
                                            elif 'Special' in isc['ComicName']:
                                                annualtype = 'Special'

                                        manual_list.append({"ComicLocation":   clocation,
                                                            "ComicID":         cs['ComicID'],
                                                            "IssueID":         isc['IssueID'],
                                                            "IssueNumber":     isc['Issue_Number'],
                                                            "AnnualType":      annualtype,
                                                            "ComicName":       cs['ComicName'],
                                                            "AgeRating":       cs['WatchValues']['AgeRating'],
                                                            "Series":          watchmatch['series_name'],
                                                            "SeriesYear":      cs['WatchValues']['SeriesYear'],
                                                            "AltSeries":       watchmatch['alt_series'],
                                                            "One-Off":         False,
                                                            "ForcedMatch":     False})
                                        break
                                    else:
                                        logger.fdebug('%s[NON-MATCH: %s-%s] Incorrect series - not populating..continuing post-processing' % (module, cs['ComicName'], cs['ComicID']))
                                        continue
                                else:
                                    logger.fdebug('%s[NON-MATCH: %s-%s] Incorrect series - not populating..continuing post-processing' % (module, cs['ComicName'], cs['ComicID']))
                                    continue

                        if datematch == 'True':
                            xmld = filechecker.FileChecker()
                            xmld1 = xmld.dynamic_replace(cs['ComicName']) #helpers.conversion(cs['ComicName']))
                            xseries = xmld1['mod_seriesname'].lower()
                            xmld2 = xmld.dynamic_replace(watchmatch['series_name']) #helpers.conversion(watchmatch['series_name']))
                            xfile = xmld2['mod_seriesname'].lower()

                            if re.sub(r'\|', '', xseries) == re.sub(r'\|', '', xfile):
                                logger.fdebug('%s[DEFINITIVE-NAME MATCH] Definitive name match exactly to : %s [%s]' % (module, watchmatch['series_name'], cs['ComicID']))
                                if len(manual_list) > 1:
                                    manual_list = [item for item in manual_list if all([item['IssueID'] == isc['IssueID'], item['AnnualType'] is not None]) or all([item['IssueID'] == isc['IssueID'], item['ComicLocation'] == clocation]) or all([item['IssueID'] != isc['IssueID'], item['ComicLocation'] != clocation])]
                                self.matched = True
                            else:
                                continue #break

                        if datematch == 'True':
                            logger.fdebug('%s[SUCCESSFUL MATCH: %s-%s] Match verified for %s' % (module, cs['ComicName'], cs['ComicID'], fl['comicfilename'])) #helpers.conversion(fl['comicfilename'])))
                            break
                        elif self.matched is True:
                            logger.warn('%s[MATCH: %s - %s] We matched by name for this series, but cannot find a corresponding issue number in the series list.' % (module, cs['ComicName'], cs['ComicID']))

                    #we should setup for manual post-processing of story-arc issues here
                    #we can also search by ComicID to just grab those particular arcs as an alternative as well (not done)

                    #as_d = filechecker.FileChecker()
                    #as_dinfo = as_d.dynamic_replace(helpers.conversion(fl['series_name']))
                    #mod_seriesname = as_dinfo['mod_seriesname']
                    #arcloopchk = []
                    #for x in alt_list:
                    #    cname = x['AS_DyComicName']
                    #    for ab in x['AS_Alt']:
                    #        if re.sub('[\|\s]', '', mod_seriesname.lower()).strip() in re.sub('[\|\s]', '', ab.lower()).strip():
                    #            if not any(re.sub('[\|\s]', '', cname.lower()) == x for x in arcloopchk):
                    #                arcloopchk.append(re.sub('[\|\s]', '', cname.lower()))

                    ##make sure we add back in the original parsed filename here.
                    #if not any(re.sub('[\|\s]', '', mod_seriesname).lower() == x for x in arcloopchk):
                    #    arcloopchk.append(re.sub('[\|\s]', '', mod_seriesname.lower()))
                    if self.issuearcid is None:
                        tmpsql = "SELECT * FROM storyarcs WHERE DynamicComicName IN ({seq}) COLLATE NOCASE".format(seq=','.join('?' * len(loopchk))) #len(arcloopchk)))
                        arc_series = myDB.select(tmpsql, tuple(loopchk)) #arcloopchk))
                    else:
                        if self.issuearcid[0] == 'S':
                            self.issuearcid = self.issuearcid[1:]
                        arc_series = myDB.select("SELECT * FROM storyarcs WHERE IssueArcID=?", [self.issuearcid])

                    if arc_series is None:
                        logger.error('%s No Story Arcs in Watchlist that contain that particular series - aborting Manual Post Processing. Maybe you should be running Import?' % module)
                        return
                    else:
                        tmp_arclist = []
                        arcvals = []
                        for av in arc_series:
                            arcvals.append({"ComicName":       av['ComicName'],
                                            "ArcValues":       {"StoryArc":         av['StoryArc'],
                                                                "StoryArcID":       av['StoryArcID'],
                                                                "IssueArcID":       av['IssueArcID'],
                                                                "ComicName":        av['ComicName'],
                                                                "DynamicComicName": av['DynamicComicName'],
                                                                "ComicPublisher":   av['IssuePublisher'],
                                                                "Publisher":        av['Publisher'],
                                                                "IssueID":          av['IssueID'],
                                                                "IssueNumber":      av['IssueNumber'],
                                                                "IssueYear":        av['IssueYear'],   #for some reason this is empty
                                                                "ReadingOrder":     av['ReadingOrder'],
                                                                "IssueDate":        av['IssueDate'],
                                                                "Status":           av['Status'],
                                                                "Location":         av['Location']},
                                            "WatchValues":     {"SeriesYear":       av['SeriesYear'],
                                                                "LatestDate":       av['IssueDate'],
                                                                "ComicVersion":     av['Volume'],
                                                                "ComicID":          av['ComicID'],
                                                                "Publisher":        av['IssuePublisher'],
                                                                "Total":            int(av['TotalIssues']),   # this will return the total issues in the arc (not needed for this)
                                                                "Type":             av['Type'],
                                                                "IsArc":            True}
                                            })

                        ccnt=0
                        nm=0
                        from collections import defaultdict
                        res = defaultdict(list)
                        for acv in arcvals:
                            if len(manual_list) == 0:
                                res[acv['ComicName']].append({"ArcValues":     acv['ArcValues'],
                                                              "WatchValues":   acv['WatchValues']})
                            else:
                                acv_check = [x for x in manual_list if x['ComicID'] == acv['WatchValues']['ComicID']]
                                if acv_check:
                                    res[acv['ComicName']].append({"ArcValues":     acv['ArcValues'],
                                                                  "WatchValues":   acv['WatchValues']})
                    if len(res) > 0:
                        logger.fdebug('%s Now Checking if this issue(s) may also reside in one of %s storyarc\'s that I am watching.' % (module, len(res)))
                    for k,v in list(res.items()):
                        i = 0
                        #k is ComicName
                        #v is ArcValues and WatchValues
                        while i < len(v):
                            if k is None or k == 'None':
                                pass
                            else:
                                arcm = filechecker.FileChecker(watchcomic=k, Publisher=v[i]['ArcValues']['ComicPublisher'], manual=v[i]['WatchValues'])
                                arcmatch = arcm.matchIT(fl)
                                #logger.fdebug('arcmatch: %s' % arcmatch)
                                if arcmatch['process_status'] == 'fail':
                                    nm+=1
                                else:
                                    try:
                                        if (any([v[i]['WatchValues']['Type'] == 'TPB', v[i]['WatchValues']['Type'] == 'GN', v[i]['WatchValues']['Type'] == 'HC']) and v[i]['WatchValues']['Total'] > 1) or all([v[i]['WatchValues']['Type'] == 'One-Shot', v[i]['WatchValues']['Total'] == 1]):
                                            if arcmatch['series_volume'] is not None:
                                                just_the_digits = re.sub('[^0-9]', '', arcmatch['series_volume']).strip()
                                            else:
                                                just_the_digits = re.sub('[^0-9.]', '', arcmatch['justthedigits']).strip()
                                        else:
                                            just_the_digits = arcmatch['justthedigits']
                                    except Exception as e:
                                        logger.warn('[Exception: %s] Unable to properly match up/retrieve issue number (or volume) for this [CS: %s] [WATCHMATCH: %s]' % (e, v[i]['ArcValues'], v[i]['WatchValues']))
                                        nm+=1
                                        continue

                                    if just_the_digits is not None:
                                        temploc= just_the_digits.replace('_', ' ')
                                        temploc = re.sub(r'[\#\']', '', temploc)
                                        #logger.fdebug('temploc: %s' % temploc)
                                    else:
                                        if any([v[i]['WatchValues']['Type'] == 'TPB', v[i]['WatchValues']['Type'] == 'GN', v[i]['WatchValues']['Type'] == 'HC', v[i]['WatchValues']['Type'] == 'One-Shot']):
                                            temploc = '1'
                                        else:
                                            temploc = None

                                    if (any([temploc is not None ,temploc != 999999999999999]) and 
                                            helpers.issue_number_parser(temploc).asInt != helpers.issue_number_parser(v[i]['ArcValues']['IssueNumber']).asInt):
                                        #logger.fdebug('issues dont match. Skipping')
                                        i+=1
                                        continue
                                    else:
                                        annualtype = None
                                        if temploc is not None and (any(['annual' in temploc.lower(), 'special' in temploc.lower()]) and mylar.CONFIG.ANNUALS_ON is True):
                                            biannchk = re.sub('-', '', temploc.lower()).strip()
                                            if 'biannual' in biannchk:
                                                logger.fdebug('%s Bi-Annual detected.' % module)
                                                fcdigit = helpers.issue_number_parser(re.sub('biannual', '', str(biannchk)).strip()).asInt
                                                annualtype = 'BiAnnual'
                                            else:
                                                if 'annual' in temploc.lower():
                                                    year_check = re.findall(r'(\d{4})(?=[\s]|annual\b|$)', temploc, flags=re.I)
                                                    if year_check:
                                                        ann_line = '%s annual' % year_check[0]
                                                        fcdigit = helpers.issue_number_parser(re.sub(ann_line, '', str(temploc.lower())).strip()).asInt
                                                    fcdigit = helpers.issue_number_parser(re.sub('annual', '', str(temploc.lower())).strip()).asInt
                                                    annualtype = 'Annual'
                                                else:
                                                    fcdigit = helpers.issue_number_parser(re.sub('special', '', str(temploc.lower())).strip()).asInt
                                                    annualtype = 'Special'
                                                logger.fdebug('%s %s detected [%s]. ComicID assigned as %s' % (module, annualtype, fcdigit, v[i]['WatchValues']['ComicID']))
                                            annchk = "yes"
                                            issuechk = myDB.selectone("SELECT * from storyarcs WHERE ComicID=? AND Int_IssueNumber=?", [v[i]['WatchValues']['ComicID'], fcdigit]).fetchone()
                                        else:
                                            annchk = "no"
                                            if temploc is not None:
                                                fcdigit = helpers.issue_number_parser(temploc).asInt
                                                issuechk = myDB.select("SELECT * from storyarcs WHERE ComicID=? AND Int_IssueNumber=?", [v[i]['WatchValues']['ComicID'], fcdigit])
                                            else:
                                                fcdigit = None
                                                issuechk = myDB.select("SELECT * from storyarcs WHERE ComicID=?", [v[i]['WatchValues']['ComicID']])

                                    if issuechk is None:
                                        try:
                                            logger.fdebug('%s No corresponding issue # found for %s' % (module, v[i]['WatchValues']['ComicID']))
                                        except Exception:
                                            continue
                                    else:
                                        for isc in issuechk:
                                            datematch = "True"
                                            datechkit = False
                                            if isc['ReleaseDate'] is not None and isc['ReleaseDate'] != '0000-00-00':
                                                try:
                                                    if isc['DigitalDate'] != '0000-00-00' and int(re.sub('-', '', isc['DigitalDate']).strip()) <= int(re.sub('-', '', isc['ReleaseDate']).strip()):
                                                        monthval = isc['DigitalDate']
                                                        arc_issueyear = isc['DigitalDate'][:4]
                                                    else:
                                                        monthval = isc['ReleaseDate']
                                                        arc_issueyear = isc['ReleaseDate'][:4]
                                                except Exception:
                                                    monthval = isc['ReleaseDate']
                                                    arc_issueyear = isc['ReleaseDate'][:4]

                                            else:
                                                try:
                                                    if isc['DigitalDate'] != '0000-00-00' and int(re.sub('-', '', isc['DigitalDate']).strip()) <= int(re.sub('-', '', isc['ReleaseDate']).strip()):
                                                        monthval = isc['DigitalDate']
                                                        arc_issueyear = isc['DigitalDate'][:4]
                                                    else:
                                                        monthval = isc['IssueDate']
                                                        arc_issueyear = isc['IssueDate'][:4]
                                                except Exception:
                                                    monthval = isc['IssueDate']
                                                    arc_issueyear = isc['IssueDate'][:4]


                                            if len(arcmatch) >= 1 and arcmatch['issue_year'] is not None:
                                                #if the # of matches is more than 1, we need to make sure we get the right series
                                                #compare the ReleaseDate for the issue, to the found issue date in the filename.
                                                #if ReleaseDate doesn't exist, use IssueDate
                                                #if no issue date was found, then ignore.
                                                logger.fdebug('%s[ARC ISSUE-VERIFY] Now checking against %s - %s' % (module, k, v[i]['WatchValues']['ComicID']))
                                                issyr = None
                                                #logger.fdebug('issuedate: %s' % isc['IssueDate'])
                                                #logger.fdebug('issuechk: %s' % isc['IssueDate'][5:7])
                                                #logger.fdebug('StoreDate %s' % isc['ReleaseDate'])
                                                #logger.fdebug('IssueDate: %s' % isc['IssueDate'])
                                                if isc['DigitalDate'] is not None and isc['DigitalDate'] != '0000-00-00':
                                                    if int(isc['DigitalDate'][:4]) < int(arcmatch['issue_year']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] %s is before the issue year of %s that was discovered in the filename' % (module, isc['DigitalDate'], arcmatch['issue_year']))
                                                        datematch = "False"

                                                elif all([isc['ReleaseDate'] is not None, isc['ReleaseDate'] != '0000-00-00']):
                                                    if isc['ReleaseDate'] == '0000-00-00':
                                                        datevalue = isc['IssueDate']
                                                    else:
                                                        datevalue = isc['ReleaseDate']
                                                    if int(datevalue[:4]) < int(arcmatch['issue_year']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] %s is before the issue year %s that was discovered in the filename' % (module, datevalue[:4], arcmatch['issue_year']))
                                                        datematch = "False"
                                                elif all([isc['IssueDate'] is not None, isc['IssueDate'] != '0000-00-00']):
                                                    if isc['IssueDate'] == '0000-00-00':
                                                        datevalue = isc['ReleaseDate']
                                                    else:
                                                        datevalue = isc['IssueDate']
                                                    if int(datevalue[:4]) < int(arcmatch['issue_year']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] %s is before the issue year of %s that was discovered in the filename' % (module, datevalue[:4], arcmatch['issue_year']))
                                                        datematch = "False"
                                                else:
                                                    if int(isc['IssueDate'][:4]) < int(arcmatch['issue_year']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] %s is before the issue year %s that was discovered in the filename' % (module, isc['IssueDate'], arcmatch['issue_year']))
                                                        datematch = "False"

                                                if int(arc_issueyear) != int(arcmatch['issue_year']):
                                                    if int(monthval[5:7]) == 11 or int(monthval[5:7]) == 12:
                                                        issyr = int(monthval[:4]) + 1
                                                        datechkit = True
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] IssueYear (issyr) is %s' % (module, issyr))
                                                    elif int(monthval[5:7]) == 1 or int(monthval[5:7]) == 2 or int(monthval[5:7]) == 3:
                                                        issyr = int(monthval[:4]) - 1
                                                        datechkit = True

                                                    if datechkit is True and issyr is not None:
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] %s comparing to %s : rechecking by month-check versus year.' % (module, issyr, arcmatch['issue_year']))
                                                        datematch = "True"
                                                        if int(issyr) != int(arcmatch['issue_year']):
                                                            logger.fdebug('%s[.:FAIL:.] Issue is before the modified issue year of %s' % (module, issyr))
                                                            datematch = "False"

                                            else:
                                                if fcdigit is None:
                                                    logger.info('%s Found matching issue for ComicID: %s / IssueID: %s' % (module, v[i]['WatchValues']['ComicID'], isc['IssueID']))
                                                else:
                                                    logger.fdebug('%s Found matching issue # %s for ComicID: %s / IssueID: %s' % (module, fcdigit, v[i]['WatchValues']['ComicID'], isc['IssueID']))

                                            #logger.fdebug('datematch: %s' % datematch)
                                            #logger.fdebug('temploc: %s' % helpers.issuedigits(temploc))
                                            #logger.fdebug('arcissue: %s' % helpers.issuedigits(v[i]['ArcValues']['IssueNumber']))
                                            if datematch == "True": # and helpers.issuedigits(temploc) == helpers.issuedigits(v[i]['ArcValues']['IssueNumber']):
                                                #reset datematch here so it doesn't carry the value down and avoid year checks
                                                datematch = "False"
                                                lonevol = False
                                                arc_values = v[i]['WatchValues']
                                                if any([arc_values['ComicVersion'] is None, arc_values['ComicVersion'] == 'None']):
                                                    tmp_arclist_vol = '1'
                                                else:
                                                    tmp_arclist_vol = re.sub("[^0-9]", "", arc_values['ComicVersion']).strip()
                                                if all([arcmatch['series_volume'] != 'None', arcmatch['series_volume'] is not None]):
                                                    tmp_arcmatch_vol = re.sub("[^0-9]","", arcmatch['series_volume']).strip()
                                                    if len(tmp_arcmatch_vol) == 4:
                                                        if int(tmp_arcmatch_vol) == int(arc_values['SeriesYear']):
                                                            logger.fdebug('%s[ARC ISSUE-VERIFY][SeriesYear-Volume MATCH] Series Year of %s matched to volume/year label of %s' % (module, arc_values['SeriesYear'], tmp_arcmatch_vol))
                                                        else:
                                                            logger.fdebug('%s[ARC ISSUE-VERIFY][SeriesYear-Volume FAILURE] Series Year of %s DID NOT match to volume/year label of %s' % (module, arc_values['SeriesYear'], tmp_arcmatch_vol))
                                                            datematch = "False"
                                                    elif len(arcvals) > 1 and int(tmp_arcmatch_vol) >= 1:
                                                        if int(tmp_arcmatch_vol) == int(tmp_arclist_vol):
                                                            logger.fdebug('%s[ARC ISSUE-VERIFY][SeriesYear-Volume MATCH] Volume label of series Year of %s matched to volume label of %s' % (module, arc_values['ComicVersion'], arcmatch['series_volume']))
                                                            lonevol = True
                                                        else:
                                                            logger.fdebug('%s[ARC ISSUE-VERIFY][SeriesYear-Volume FAILURE] Volume label of Series Year of %s DID NOT match to volume label of %s' % (module, arc_values['ComicVersion'], arcmatch['series_volume']))
                                                            datematch = "False"
                                                    elif (len(arcvals) == 1 and int(tmp_arcmatch_vol) == int(tmp_arclist_vol)):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][SeriesYear-Volume MATCH] Volume label of series Year of %s matched to volume label of %s' % (module, arc_values['ComicVersion'], arcmatch['series_volume']))
                                                        lonevol = True
                                                else:
                                                    if any([tmp_arclist_vol is None, tmp_arclist_vol == 'None', tmp_arclist_vol == '']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][NO VOLUME PRESENT] No Volume label present for series. Dropping down to Issue Year matching.' % module)
                                                        datematch = "False"
                                                    elif len(arcvals) == 1 and int(tmp_arclist_vol) == 1:
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][Lone Volume MATCH] Volume label of %s indicates only volume for this series on your watchlist.' % (module, arc_values['ComicVersion']))
                                                        lonevol = True
                                                    elif int(tmp_arclist_vol) > 1:
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][Lone Volume FAILURE] Volume label of %s indicates that there is more than one volume for this series, but the one on your watchlist has no volume label set.' % (module, arc_values['ComicVersion']))
                                                        datematch = "False"

                                                if datematch == "False" and all([arcmatch['issue_year'] is not None, arcmatch['issue_year'] != 'None', arc_issueyear is not None]):
                                                    #now we see if the issue year matches exactly to what we have within Mylar.
                                                    if int(arc_issueyear) == int(arcmatch['issue_year']):
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][Issue Year MATCH] Issue Year of %s is a match to the year found in the filename of : %s' % (module, arc_issueyear, arcmatch['issue_year']))
                                                        datematch = 'True'
                                                    else:
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY][Issue Year FAILURE] Issue Year of %s does NOT match the year found in the filename of : %s' % (module, arc_issueyear, arcmatch['issue_year']))
                                                        logger.fdebug('%s[ARC ISSUE-VERIFY] Checking against complete date to see if month published could allow for different publication year.' % module)
                                                        if issyr is not None:
                                                            if int(issyr) != int(arcmatch['issue_year']):
                                                                logger.fdebug('%s[ARC ISSUE-VERIFY][Issue Year FAILURE] Modified Issue year of %s is before the modified issue year of %s' % (module, issyr, arcmatch['issue_year']))
                                                            else:
                                                                logger.fdebug('%s[ARC ISSUE-VERIFY][Issue Year MATCH] Modified Issue Year of %s is a match to the year found in the filename of : %s' % (module, issyr, arcmatch['issue_year']))
                                                                datematch = 'True'

                                                elif datematch == 'False' and arcmatch['issue_year'] is None and lonevol is True:
                                                    logger.fdebug('%s[LONE-VOLUME/NO YEAR][MATCH] Only Volume on arc watchlist matches, no year present in filename. Assuming match based on volume and title.' % module)
                                                    datematch = 'True'

                                                if datematch == 'True':
                                                    passit = False
                                                    if len(manual_list) > 0:
                                                        if any([ v[i]['ArcValues']['IssueID'] == x['IssueID'] for x in manual_list ]):
                                                            logger.info('[STORY-ARC POST-PROCESSING] IssueID %s exists in your watchlist. Bypassing Story-Arc post-processing performed later.' % v[i]['ArcValues']['IssueID'])
                                                            #add in the storyarcid into the manual list so it will perform story-arc functions after normal manual PP is finished.
                                                            for a in manual_list:
                                                                if a['IssueID'] == v[i]['ArcValues']['IssueID']:
                                                                    a['IssueArcID'] = v[i]['ArcValues']['IssueArcID']
                                                                    break
                                                            passit = True

                                                    if passit == False:
                                                        tmpfilename = arcmatch['comicfilename'] #helpers.conversion(arcmatch['comicfilename'])
                                                        if arcmatch['sub']:
                                                            clocation = os.path.join(arcmatch['comiclocation'], arcmatch['sub'], tmpfilename)
                                                            if not os.path.exists(clocation):
                                                                scrubs = re.sub(watchmatch['comiclocation'], '', watchmatch['sub']).strip()
                                                                if scrubs[:2] == '//' or scrubs[:2] == '\\':
                                                                    scrubs = scrubs[1:]
                                                                    if os.path.exists(scrubs):
                                                                        logger.fdebug('[MODIFIED CLOCATION] %s' % scrubs)
                                                                        clocation = scrubs
                                                        else:
                                                            logger.fdebug('%s[CLOCATION] %s' % (module, arcmatch['comiclocation']))
                                                            if os.path.isfile(arcmatch['comiclocation']):
                                                                clocation = arcmatch['comiclocation']
                                                            else:
                                                                clocation = os.path.join(arcmatch['comiclocation'], tmpfilename)

                                                        logger.info('[%s #%s] MATCH: %s / %s / %s' % (k, isc['IssueNumber'], clocation, isc['IssueID'], v[i]['ArcValues']['IssueID']))
                                                        if v[i]['ArcValues']['Publisher'] is None:
                                                            arcpublisher = v[i]['ArcValues']['ComicPublisher']
                                                        else:
                                                            arcpublisher = v[i]['ArcValues']['Publisher']

                                                        manual_arclist.append({"ComicLocation":   clocation,
                                                                               "Filename":        tmpfilename,
                                                                               "ComicID":         v[i]['WatchValues']['ComicID'],
                                                                               "IssueID":         v[i]['ArcValues']['IssueID'],
                                                                               "IssueNumber":     v[i]['ArcValues']['IssueNumber'],
                                                                               "IssueYear":       arc_issueyear,
                                                                               "StoryArc":        v[i]['ArcValues']['StoryArc'],
                                                                               "StoryArcID":      v[i]['ArcValues']['StoryArcID'],
                                                                               "IssueArcID":      v[i]['ArcValues']['IssueArcID'],
                                                                               "SeriesYear":      v[i]['WatchValues']['SeriesYear'],
                                                                               "Publisher":       arcpublisher,
                                                                               "AnnualType":      annualtype,
                                                                               "ReadingOrder":    v[i]['ArcValues']['ReadingOrder'],
                                                                               "Volume":          v[i]['WatchValues']['ComicVersion'],
                                                                               "ComicName":       k})
                                                        tmp_arclist.append({"ComicName": k,
                                                                            "ComicID":   v[i]['WatchValues']['ComicID'],
                                                                            "IssueID":   v[i]['ArcValues']['IssueID']})

                                                        logger.info('%s[SUCCESSFUL MATCH: %s-%s] Match verified for %s' % (module, k, v[i]['WatchValues']['ComicID'], arcmatch['comicfilename']))
                                                        self.matched = True
                                                        break
                                                else:
                                                    logger.fdebug('%s[NON-MATCH: %s-%s] Incorrect series - not populating..continuing post-processing' % (module, k, v[i]['WatchValues']['ComicID']))

                            i+=1
                        if len(tmp_arclist) > 1:
                            logger.info('[STORY-ARC VERIFICATION] %s matches to storyarcs - probably due to invalid name matching above. Let\'s try to correct this.' % len(tmp_arclist))
                            keep_match = []
                            drop_match = []
                            for x in tmp_arclist:
                                xmld = filechecker.FileChecker()
                                xmld1 = xmld.dynamic_replace(x['ComicName']) #helpers.conversion(cs['ComicName']))
                                xseries = xmld1['mod_seriesname'].lower()
                                xmld2 = xmld.dynamic_replace(arcmatch['series_name']) #helpers.conversion(watchmatch['series_name']))
                                xfile = xmld2['mod_seriesname'].lower()
                                if re.sub(r'\|', '', xseries) == re.sub(r'\|', '', xfile):
                                    logger.fdebug('%s[DEFINITIVE-NAME MATCH] Definitive name match exactly to : %s [%s]' % (module, arcmatch['series_name'], x['ComicID']))
                                    keep_match.append(x['IssueID'])
                                    self.matched = True
                                else:
                                    logger.fdebug('INVALID MATCH DETECTED: %s' % x['ComicName'])
                                    drop_match.append(x['IssueID'])

                            tmp_list = []
                            for xy in manual_arclist:
                                if [True for dm in drop_match if xy['IssueID'] == dm]:
                                    continue
                                else:
                                    tmp_list.append(xy)
                            manual_arclist = tmp_list
                            #logger.fdebug('new_manualarclist: %s' % (manual_arclist,))

                    if self.matched is False:
                        #one-off manual pp'd of torrents
                        if all(['0-Day Week' in self.nzb_name, mylar.CONFIG.PACK_0DAY_WATCHLIST_ONLY is True]):
                            pass
                        else:
                            oneofflist = myDB.select("select s.Issue_Number, s.ComicName, s.IssueID, s.ComicID, s.Provider, w.format, w.PUBLISHER, w.weeknumber, w.year from snatched as s inner join nzblog as n on s.IssueID = n.IssueID inner join weekly as w on s.IssueID = w.IssueID WHERE n.OneOff = 1 AND s.ComicName is not NULL;") #(s.Provider ='32P' or s.Provider='WWT' or s.Provider='DEM') AND n.OneOff = 1;")
                            #oneofflist = myDB.select("select s.Issue_Number, s.ComicName, s.IssueID, s.ComicID, s.Provider, w.PUBLISHER, w.weeknumber, w.year from snatched as s inner join nzblog as n on s.IssueID = n.IssueID and s.Hash is not NULL inner join weekly as w on s.IssueID = w.IssueID WHERE n.OneOff = 1;") #(s.Provider ='32P' or s.Provider='WWT' or s.Provider='DEM') AND n.OneOff = 1;")
                            if not oneofflist:
                                pass #continue
                            else:
                                logger.fdebug('%s[ONEOFF-SELECTION][self.nzb_name: %s]' % (module, self.nzb_name))
                                oneoffvals = []
                                for ofl in oneofflist:
                                    #logger.info('[ONEOFF-SELECTION] ofl: %s' % ofl)
                                    oneoffvals.append({"ComicName":       ofl['ComicName'],
                                                       "ComicPublisher":  ofl['PUBLISHER'],
                                                       "Issue_Number":    ofl['Issue_Number'],
                                                       "AlternateSearch": None,
                                                       "ComicID":         ofl['ComicID'],
                                                       "IssueID":         ofl['IssueID'],
                                                       "WatchValues": {"SeriesYear":   ofl['year'],
                                                                       "LatestDate":   None,
                                                                       "ComicVersion": None,
                                                                       "Publisher":    ofl['PUBLISHER'],
                                                                       "Total":        0,
                                                                       "Type":         ofl['format'],
                                                                       "ComicID":      ofl['ComicID'],
                                                                       "IsArc":        False}})

                                #this seems redundant to scan in all over again...
                                #for fl in filelist['comiclist']:
                                for ofv in oneoffvals:
                                    #logger.info('[ONEOFF-SELECTION] ofv: %s' % ofv)
                                    wm = filechecker.FileChecker(watchcomic=ofv['ComicName'], Publisher=ofv['ComicPublisher'], AlternateSearch=None, manual=ofv['WatchValues'])
                                    #if fl['sub'] is not None:
                                    #    pathtofile = os.path.join(fl['comiclocation'], fl['sub'], fl['comicfilename'])
                                    #else:
                                    #    pathtofile = os.path.join(fl['comiclocation'], fl['comicfilename'])
                                    watchmatch = wm.matchIT(fl)
                                    if watchmatch['process_status'] == 'fail':
                                        nm+=1
                                        continue
                                    else:
                                        try:
                                            if ofv['WatchValues']['Type'] is not None and ofv['WatchValues']['Total'] > 1:
                                                if watchmatch['series_volume'] is not None:
                                                    just_the_digits = re.sub('[^0-9]', '', watchmatch['series_volume']).strip()
                                                else:
                                                    just_the_digits = re.sub('[^0-9]', '', watchmatch['justthedigits']).strip()
                                            else:
                                                just_the_digits = watchmatch['justthedigits']
                                        except Exception as e:
                                            logger.warn('[Exception: %s] Unable to properly match up/retrieve issue number (or volume) for this [CS: %s] [WATCHMATCH: %s]' % (e, cs, watchmatch))
                                            nm+=1
                                            continue

                                        if just_the_digits is not None:
                                            temploc= just_the_digits.replace('_', ' ')
                                            temploc = re.sub(r'[\#\']', '', temploc)
                                            logger.fdebug('temploc: %s' % temploc)
                                        else:
                                            temploc = None

                                    logger.info('watchmatch: %s' % watchmatch)
                                    if temploc is not None:
                                        if 'annual' in temploc.lower():
                                            biannchk = re.sub('-', '', temploc.lower()).strip()
                                            if 'biannual' in biannchk:
                                                logger.fdebug('%s Bi-Annual detected.' % module)
                                                fcdigit = helpers.issue_number_parser(re.sub('biannual', '', str(biannchk)).strip()).asInt
                                            else:
                                                year_check = re.findall(r'(\d{4})(?=[\s]|annual\b|$)', temploc, flags=re.I)
                                                if year_check:
                                                    ann_line = '%s annual' % year_check[0]
                                                    fcdigit = helpers.issue_number_parser(re.sub(ann_line, '', str(temploc.lower())).strip()).asInt
                                                    #fcdigit = helpers.issuedigits(re.sub('2021 annual', '', str(temploc.lower())).strip())
                                                fcdigit = helpers.issue_number_parser(re.sub('annual', '', str(temploc.lower())).strip()).asInt
                                                logger.fdebug('%s Annual detected [%s]. ComicID assigned as %s' % (module, fcdigit, ofv['ComicID']))
                                            annchk = "yes"
                                        else:
                                            fcdigit = helpers.issue_number_parser(temploc).asInt

                                    if (temploc is not None and 
                                        fcdigit == helpers.issue_number_parser(ofv['Issue_Number']).asInt or
                                        # TODO Is this check not redundant?  The helper always returns a (large) integer
                                          all([temploc is None, helpers.issue_number_parser(ofv['Issue_Number']).asInt == '1'])):
                                        if watchmatch['sub']:
                                            clocation = os.path.join(watchmatch['comiclocation'], watchmatch['sub'], watchmatch['comicfilename']) #helpers.conversion(watchmatch['comicfilename']))
                                            if not os.path.exists(clocation):
                                                scrubs = re.sub(watchmatch['comiclocation'], '', watchmatch['sub']).strip()
                                                if scrubs[:2] == '//' or scrubs[:2] == '\\':
                                                    scrubs = scrubs[1:]
                                                    if os.path.exists(scrubs):
                                                        logger.fdebug('[MODIFIED CLOCATION] %s' % scrubs)
                                                        clocation = scrubs

                                        else:
                                            if self.issueid is not None and os.path.isfile(watchmatch['comiclocation']):
                                                clocation = watchmatch['comiclocation']
                                            else:
                                                clocation = os.path.join(watchmatch['comiclocation'],watchmatch['comicfilename']) #helpers.conversion(watchmatch['comicfilename']))
                                        oneoff_issuelist.append({"ComicLocation":   clocation,
                                                                 "ComicID":         ofv['ComicID'],
                                                                 "IssueID":         ofv['IssueID'],
                                                                 "IssueNumber":     ofv['Issue_Number'],
                                                                 "ComicName":       ofv['ComicName'],
                                                                 "SeriesYear":      ofv['WatchValues']['SeriesYear'],
                                                                 "One-Off":         True})
                                        self.oneoffinlist = True
                                    else:
                                        logger.fdebug('%s No corresponding issue # in dB found for %s # %s' % (module, ofv['ComicName'], ofv['Issue_Number']))
                                        continue

                                    logger.fdebug('%s[SUCCESSFUL MATCH: %s-%s] Match Verified for %s' % (module, ofv['ComicName'], ofv['ComicID'], fl['comicfilename'])) #helpers.conversion(fl['comicfilename'])))
                                    self.matched = True
                                    break

                if untracked:
                    # a file can still have matched a story arc or a one-off on the pull list
                    # (by file name: a matched entry's path can leave out the sub-folder)
                    claimed = set(os.path.basename(x['ComicLocation']) for x in manual_list + manual_arclist + oneoff_issuelist)
                    try:
                        queue_untracked_for_import([u for u in untracked if os.path.basename(u[0]) not in claimed])
                    except Exception as e:
                        logger.warn('%s Unable to add untracked series to Import Results: %s' % (module, e))

                if filelist['comiccount'] > 0:
                    logger.fdebug('%s There are %s files found that match on your watchlist, %s files are considered one-off\'s, and %s files do not match anything' % (module, len(manual_list), len(oneoff_issuelist), int(filelist['comiccount']) - len(manual_list)))

                delete_arc = []
                if len(manual_arclist) > 0:
                    logger.info('[STORY-ARC MANUAL POST-PROCESSING] I have found %s issues that belong to Story Arcs. Flinging them into the correct directories.' % len(manual_arclist))
                    multiple_arcs = None
                    ml_cnt = 0
                    for ml in manual_arclist:
                        ml_cnt +=1
                        issueid = ml['IssueID']
                        ofilename = orig_filename = ml['ComicLocation']
                        logger.info('[STORY-ARC POST-PROCESSING] Enabled for %s' % ml['StoryArc'])

                        if all([mylar.CONFIG.STORYARCDIR is True, mylar.CONFIG.COPY2ARCDIR is True]):
                            grdst = helpers.arcformat(ml['StoryArc'], helpers.spantheyears(ml['StoryArcID']), ml['Publisher'])
                            logger.info('grdst: %s' % grdst)

                            #tag the meta.
                            metaresponse = None

                            crcvalue = helpers.crc(ofilename)

                            # Set default values
                            odir = os.path.split(ofilename)[0]
                            dfilename = os.path.split(ofilename)[1]
                            grab_src = ofilename
                            grab_dst = os.path.join(grdst, dfilename)
                            src_location = ofilename

                            if mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME:
                                vol_label = ml['SeriesYear']
                            else:
                                vol_label = ml['Volume']

                            if not multiple_arcs:
                                roders = myDB.select('SELECT StoryArc, ReadingOrder from storyarcs WHERE ComicID=? AND IssueID=?', [ml['ComicID'], issueid])
                                readingorder = None
                                if roders is not None:
                                    readingorder = []
                                    for rd in roders:
                                        readingorder.append((rd['StoryArc'], rd['ReadingOrder']))
                                    multiple_arcs = len(readingorder)

                                logger.fdebug('readingorder: %s' % (readingorder))

                                if any([mylar.CONFIG.ENABLE_META, mylar.CONFIG.CBR2CBZ_ONLY]):
                                    logger.info('[STORY-ARC POST-PROCESSING] Metatagging enabled - proceeding...')
                                    try:
                                        from . import cmtagmylar
                                        metaresponse = cmtagmylar.run(self.nzb_folder, issueid=issueid, comversion=vol_label, filename=ofilename, readingorder=readingorder, agerating=None)
                                    except ImportError:
                                        logger.warn('%s metatagging could not be loaded. Check ComicTagger is installed (pip install -r requirements.txt).' % module)
                                        metaresponse = "fail"

                                    if metaresponse == "fail":
                                        logger.fdebug('%s Unable to write metadata successfully - check mylar.log file. Attempting to continue without metatagging...' % module)
                                    elif any([metaresponse == "unrar error", metaresponse == "corrupt"]):
                                        logger.error('%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying it.' % module)
                                        continue
                                        #launch failed download handling here.
                                    elif metaresponse.startswith('file not found'):
                                        filename_in_error = metaresponse.split('||')[1]
                                        self._log("The file cannot be found in the location provided for metatagging to be used [%s]. Please verify it exists, and re-run if necessary. Attempting to continue without metatagging..." % (filename_in_error))
                                        logger.error('%s The file cannot be found in the location provided for metatagging to be used [%s]. Please verify it exists, and re-run if necessary. Attempting to continue without metatagging...' % (module, filename_in_error))
                                    else:
                                        odir = os.path.split(metaresponse)[0]
                                        ofilename = os.path.split(metaresponse)[1]
                                        ext = os.path.splitext(metaresponse)[1]
                                        logger.info('%s Sucessfully wrote metadata to .cbz (%s) - Continuing..' % (module, metaresponse))
                                        self._log('Sucessfully wrote metadata to .cbz (%s) - proceeding...' % metaresponse)

                                        src_location = os.path.split(metaresponse)[0]
                                        grab_src = metaresponse

                                    dfilename = ofilename
                                else:
                                    dfilename = ml['Filename']

                                logger.fdebug('%s Source Path : %s' % (module, grab_src))

                            checkdirectory = filechecker.validateAndCreateDirectory(grdst, True, module=module)
                            if not checkdirectory:
                                logger.warn('%s Error trying to validate/create story-arc directory %s - skipping this item.' % (module, grdst))
                                self.failed_files += 1
                                continue

                            #send to renamer here if valid.
                            if mylar.CONFIG.RENAME_FILES:
                                renamed_file = helpers.rename_param(ml['ComicID'], ml['ComicName'], ml['IssueNumber'], dfilename, issueid=ml['IssueID'], arc=ml['StoryArc'])
                                if renamed_file:
                                    dfilename = renamed_file['nfilename']
                                    logger.fdebug('%s Renaming file to conform to configuration: %s' % (module, ofilename))

                            #if from a StoryArc, check to see if we're appending the ReadingOrder to the filename
                            if mylar.CONFIG.READ2FILENAME:
                                if multiple_arcs > 1:
                                    # make sure we don't append the previous reading order to the next arc match if belonging to multiple arcs
                                    new_path_f = dfilename[dfilename.find('-')+1:].strip()
                                else:
                                    new_path_f = os.path.split(dfilename)[1]
                                logger.fdebug('%s readingorder#: %s' % (module, ml['ReadingOrder']))
                                if int(ml['ReadingOrder']) < 10: readord = "00" + str(ml['ReadingOrder'])
                                elif int(ml['ReadingOrder']) >= 10 and int(ml['ReadingOrder']) <= 99: readord = "0" + str(ml['ReadingOrder'])
                                else: readord = str(ml['ReadingOrder'])
                                dfilename = '%s-%s' % (readord, new_path_f)

                            grab_dst = os.path.join(grdst, dfilename)

                            logger.fdebug('%s Destination Path : %s' % (module, grab_dst))
                            logger.fdebug('%s Source Path : %s' % (module, grab_src))

                            logger.info('%s[ONE-OFF MODE][%s] %s into directory : %s' % (module, mylar.CONFIG.ARC_FILEOPS.upper(), grab_src, grab_dst))
                            #this is also for issues that are part of a story arc, and don't belong to a watchlist series (ie. one-off's)

                            try:
                                checkspace = helpers.get_free_space(grdst)
                                if checkspace is False:
                                    if all([metaresponse is not None, metaresponse != 'fail']):  # meta was done
                                        self.tidyup(src_location, True, cacheonly=True)
                                    raise OSError
                                mult_count = False
                                if ml_cnt != multiple_arcs:
                                    mult_count = True
                                logger.fdebug('ml_cnt: %s / multiple_arcs: %s --- multiple arc entry: %s' % (ml_cnt, multiple_arcs, mult_count))
                                fileoperation = helpers.file_ops(grab_src, grab_dst, one_off=True, multiple=mult_count)
                                if not fileoperation:
                                    raise OSError
                            except Exception as e:
                                logger.error('%s [ONE-OFF MODE] Failed to %s %s: %s - skipping this item.' % (module, mylar.CONFIG.ARC_FILEOPS, grab_src, e))
                                self.failed_files += 1
                                continue

                            #tidyup old path
                            if any([mylar.CONFIG.FILE_OPTS == 'move', mylar.CONFIG.FILE_OPTS == 'copy']):
                                if mult_count is False:
                                    self.tidyup(src_location, True, filename=os.path.basename(orig_filename))
                                else:
                                    logger.fdebug('Not deleting %s due to belonging to multiple arcs - will delete in subsequent pass(es)' % os.path.basename(orig_filename))
                            #delete entry from nzblog table
                            #if it was downloaded via mylar from the storyarc section, it will have an 'S' in the nzblog
                            #if it was downloaded outside of mylar and/or not from the storyarc section, it will be a normal issueid in the nzblog
                            #IssArcID = 'S' + str(ml['IssueArcID'])
                            myDB.action('DELETE from nzblog WHERE IssueID=? AND SARC=?', ['S' + str(ml['IssueArcID']),ml['StoryArc']])
                            myDB.action('DELETE from nzblog WHERE IssueID=? AND SARC=?', [ml['IssueArcID'],ml['StoryArc']])

                            logger.fdebug('%s IssueArcID: %s' % (module, ml['IssueArcID']))
                            newVal = {"Status":       "Downloaded",
                                      "Location":     grab_dst}
                        else:
                            newVal = {"Status":       "Downloaded",
                                      "Location":     ml['ComicLocation']}
                        ctrlVal = {"IssueArcID":  ml['IssueArcID']}
                        logger.fdebug('writing: %s -- %s' % (newVal, ctrlVal))
                        myDB.upsert("storyarcs", newVal, ctrlVal)
                        updater.foundsearch(ComicID=ml['ComicID'], mode='story_arc', IssueID=ml['IssueID'], IssueArcID=ml['IssueArcID'], down='PP', module=module)
                        if all([mylar.CONFIG.STORYARCDIR is True, mylar.CONFIG.COPY2ARCDIR is True]):
                            logger.fdebug('%s [%s] Post-Processing completed for: %s' % (module, ml['StoryArc'], grab_dst))
                        else:
                            logger.fdebug('%s [%s] Post-Processing completed for: %s' % (module, ml['StoryArc'], ml['ComicLocation']))

                        if any([all([mylar.CONFIG.PUSHOVER_IMAGE, mylar.CONFIG.PUSHOVER_ENABLED]), all([mylar.CONFIG.TELEGRAM_IMAGE, mylar.CONFIG.TELEGRAM_ENABLED]), mylar.CONFIG.DISCORD_ENABLED, mylar.CONFIG.GOTIFY_ENABLED, mylar.CONFIG.MATTERMOST_ENABLED ]):
                            try:
                                get_cover = getimage.extract_image(grab_dst, single=True, imquality='notif')
                                imageFile = get_cover['ComicImage']
                            except Exception as e:
                                logger.info('[WARNING] Could not extract image from download in order to send notification')
                                imageFile = None
                        else:
                            imageFile = None

                        try:
                            self.sendnotify(ml['ComicName'], issueyear=ml['IssueYear'], issuenumOG=ml['IssueNumber'], annchk=annchk, module=module, imageFile=imageFile, issueid=issueid)
                        except Exception:
                            pass

            if (all([self.nzb_name != 'Manual Run', self.apicall is False]) or (self.oneoffinlist is True or all([self.issuearcid is not None, self.issueid is None]))) and not self.nzb_name.startswith('0-Day'): # and all([self.issueid is None, self.comicid is None, self.apicall is False]):
                ppinfo = []
                if self.oneoffinlist is False:
                    self.oneoff = False
                    if any([self.issueid is not None, self.issuearcid is not None]):
                        if self.issuearcid is not None:
                            s_id = self.issuearcid
                        else:
                            s_id = self.issueid
                        nzbiss = myDB.selectone('SELECT * FROM nzblog WHERE IssueID=?', [s_id]).fetchone()
                        if nzbiss is None and self.issuearcid is not None:
                            nzbiss = myDB.selectone('SELECT * FROM nzblog WHERE IssueID=?', ['S'+s_id]).fetchone()

                    else:
                        nzbname = self.nzb_name
                        #remove extensions from nzb_name if they somehow got through (Experimental most likely)
                        if nzbname.lower().endswith(self.extensions):
                            fd, ext = os.path.splitext(nzbname)
                            self._log("Removed extension from nzb: " + ext)
                            nzbname = re.sub(str(ext), '', str(nzbname))

                        #replace spaces
                        # let's change all space to decimals for simplicity
                        logger.fdebug('[NZBNAME]: ' + nzbname)
                        #gotta replace & or escape it
                        nzbname = re.sub(r"\&", 'and', nzbname)
                        nzbname = re.sub(r'[\,\:\?\'\+]', '', nzbname)
                        nzbname = re.sub(r'[\(\)]', ' ', nzbname)
                        logger.fdebug('[NZBNAME] nzbname (remove chars): ' + nzbname)
                        nzbname = re.sub('.cbr', '', nzbname).strip()
                        nzbname = re.sub('.cbz', '', nzbname).strip()
                        nzbname = re.sub(r'[\.\_]', ' ', nzbname).strip()
                        nzbname = re.sub(r'\s+', ' ', nzbname)  #make sure we remove the extra spaces.
                        logger.fdebug('[NZBNAME] nzbname (remove extensions, double spaces, convert underscores to spaces): ' + nzbname)
                        nzbname = re.sub(r'\s', '.', nzbname)

                        logger.fdebug('%s After conversions, nzbname is : %s' % (module, nzbname))
                        self._log("nzbname: %s" % nzbname)

                        nzbiss = myDB.selectone("SELECT * from nzblog WHERE nzbname=? or altnzbname=?", [nzbname, nzbname]).fetchone()

                        if nzbiss is None:
                            self._log("Failure - could not initially locate nzbfile in my database to rename.")
                            logger.fdebug('%s Failure - could not locate nzbfile initially' % module)
                            # if failed on spaces, change it all to decimals and try again.
                            nzbname = re.sub(r'[\(\)]', '', str(nzbname))
                            self._log("trying again with this nzbname: %s" % nzbname)
                            logger.fdebug('%s Trying to locate nzbfile again with nzbname of : %s' % (module, nzbname))
                            nzbiss = myDB.selectone("SELECT * from nzblog WHERE nzbname=? or altnzbname=?", [nzbname, nzbname]).fetchone()
                            if nzbiss is None:
                                logger.error('%s Unable to locate downloaded file within items I have snatched. Attempting to parse the filename directly and process.' % module)
                                #set it up to run manual post-processing on self.nzb_folder
                                self._log('Unable to locate downloaded file within items I have snatched. Attempting to parse the filename directly and process.')
                                self.valreturn.append({"self.log": self.log,
                                                       "mode": 'outside'})
                                return self.queue.put(self.valreturn)
                            else:
                                self._log("I corrected and found the nzb as : %s" % nzbname)
                                logger.fdebug('%s Auto-corrected and found the nzb as : %s' % (module, nzbname))
                                #issueid = nzbiss['IssueID']

                    issueid = nzbiss['IssueID']
                    logger.fdebug('%s Issueid: %s' % (module, issueid))
                    sarc = nzbiss['SARC']
                    self.oneoff = nzbiss['OneOff']
                    logger.fdebug('sarc: %s / oneoff: %s' % (sarc, self.oneoff))
                    tmpiss = myDB.selectone('SELECT a.ComicYear, a.ComicVersion, b.* FROM comics as a LEFT JOIN issues as b ON a.ComicID=b.ComicID WHERE IssueID=?', [issueid]).fetchone()
                    if tmpiss is None:
                        tmpiss = myDB.selectone('SELECT * FROM annuals WHERE IssueID=? AND NOT Deleted', [issueid]).fetchone()
                    comicid = None
                    comicname = None
                    issuenumber = None
                    if tmpiss is not None:
                        ppinfo.append({'comicid':       tmpiss['ComicID'],
                                       'issueid':       issueid,
                                       'comicname':     tmpiss['ComicName'],
                                       'seriesyear':    tmpiss['ComicYear'],
                                       'seriesvolume':  tmpiss['ComicVersion'],
                                       'issuenumber':   tmpiss['Issue_Number'],
                                       'comiclocation': None,
                                       'publisher':     None,
                                       'sarc':          sarc,
                                       'oneoff':        self.oneoff})

                    elif self.oneoff is not None and any([issueid[0] == 'S', '_' in issueid]):
                        issuearcid = re.sub('S', '', issueid).strip()
                        oneinfo = myDB.selectone("SELECT * FROM storyarcs WHERE IssueArcID=?", [issuearcid]).fetchone()
                        if oneinfo is None:
                            logger.warn('Unable to locate issue as previously snatched arc issue - it might be something else...')
                            self._log('Unable to locate issue as previously snatched arc issue - it might be something else...')
                        else:
                            #reverse lookup the issueid here to see if it possible exists on watchlist...
                            tmplookup = myDB.selectone('SELECT * FROM comics WHERE ComicID=?', [oneinfo['ComicID']]).fetchone()
                            if tmplookup is not None:
                                logger.fdebug('[WATCHLIST-DETECTION-%s] Processing as Arc, detected on watchlist - will PP for both.' % tmplookup['ComicName'])
                                self.oneoff = False
                            else:
                                self.oneoff = True
                            ppinfo.append({'comicid':       oneinfo['ComicID'],
                                           'comicname':     oneinfo['ComicName'],
                                           'seriesyear':    oneinfo['SeriesYear'],
                                           'seriesvolume':  oneinfo['Volume'],
                                           'issuenumber':   oneinfo['IssueNumber'],
                                           'publisher':     oneinfo['IssuePublisher'],
                                           'comiclocation': None,
                                           'issueid':       issueid, #need to keep it so the 'S' is present to denote arc.
                                           'sarc':          sarc,
                                           'oneoff':        self.oneoff})


                    if all([len(ppinfo) == 0, self.oneoff is not None, mylar.CONFIG.ALT_PULL == 2]):
                        oneinfo = myDB.selectone('SELECT * FROM weekly WHERE IssueID=?', [issueid]).fetchone()
                        if oneinfo is None:
                            oneinfo = myDB.selectone('SELECT * FROM oneoffhistory WHERE IssueID=?', [issueid]).fetchone()
                            if oneinfo is None:
                                logger.warn('Unable to locate issue as previously snatched one-off')
                                self._log('Unable to locate issue as previously snatched one-off')
                                self.valreturn.append({"self.log": self.log,
                                                       "mode": 'stop'})
                                return self.queue.put(self.valreturn)
                            else:
                                OComicname = oneinfo['ComicName']
                                OIssue = oneinfo['IssueNumber']
                                OPublisher = None
                                OSeriesYear = oneinfo['year']
                                OSeriesVolume = oneinfo['year']
                        else:
                            OComicname = oneinfo['COMIC']
                            OIssue = oneinfo['ISSUE']
                            OPublisher = oneinfo['PUBLISHER']
                            OSeriesYear = oneinfo['SHIPDATE'][:4]
                            OSeriesVolume = oneinfo['volume']

                        ppinfo.append({'comicid':       oneinfo['ComicID'],
                                       'comicname':     OComicname,
                                       'seriesyear':    OSeriesYear,
                                       'seriesvolume':  OSeriesVolume,
                                       'issuenumber':   OIssue,
                                       'publisher':     OPublisher,
                                       'comiclocation': None,
                                       'issueid':       issueid,
                                       'sarc':          None,
                                       'oneoff':        True})

                        self.oneoff = True
                        #logger.info(module + ' Discovered %s # %s by %s [comicid:%s][issueid:%s]' % (comicname, issuenumber, publisher, comicid, issueid))
                    #use issueid to get publisher, series, year, issue number
                else:
                    for x in oneoff_issuelist:
                        if x['One-Off'] is True:
                            oneinfo = myDB.selectone('SELECT * FROM weekly WHERE IssueID=?', [x['IssueID']]).fetchone()
                            if oneinfo is not None:
                                ppinfo.append({'comicid':       oneinfo['ComicID'],
                                               'comicname':     oneinfo['COMIC'],
                                               'seriesyear':    oneinfo['SHIPDATE'][:4],
                                               'seriesvolume':  oneinfo['volume'],
                                               'issuenumber':   oneinfo['ISSUE'],
                                               'publisher':     oneinfo['PUBLISHER'],
                                               'issueid':       x['IssueID'],
                                               'comiclocation': x['ComicLocation'],
                                               'sarc':          None,
                                               'oneoff':        x['One-Off']})
                                self.oneoff = True

                if len(ppinfo) > 0:
                    for pp in ppinfo:
                        logger.info('[PPINFO-POST-PROCESSING-ATTEMPT] %s' % pp)
                        self.nzb_or_oneoff_pp(tinfo=pp)

            if any([self.nzb_name == 'Manual Run', self.issueid is not None, self.comicid is not None, self.apicall is True]):
                #loop through the hits here.
                annualtype = None
                issuenumOG = None
                if len(manual_list) == 0 and len(manual_arclist) == 0:
                    if self.nzb_name == 'Manual Run':
                        logger.info('%s No matches for Manual Run ... exiting.' % module)
                    elif self.ddl is True:
                        self.fail_unmatched_download()
                    self._release_apilock()
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)
                #elif len(manual_arclist) > 0: # and len(manual_list) == 0:
                #    logger.info('%s Manual post-processing completed for %s story-arc issues.' % (module, len(manual_arclist)))
                    #if mylar.APILOCK is True:
                    #    mylar.APILOCK = False
                    #self.valreturn.append({"self.log": self.log,
                    #                       "mode": 'stop'})
                    #return self.queue.put(self.valreturn)
                elif len(manual_arclist) > 0:
                    if len(manual_arclist) > 1:
                        logger.info('%s Manual post-processing completed for %s story-arc issues.' % (module, len(manual_arclist)))
                    try:
                        dspcname = None
                        dspcyear = None
                        if len(manual_arclist) == 1:
                            dspcname = ml['ComicName']
                            dspcyear = ml['SeriesYear']
                            annualtype = ml['AnnualType']
                            issuenumOG = ml['IssueNumber']
                            logger.info('%s[STORY-ARC] Manual post-processing completed for %s issue belonging to %s' % (module, len(manual_arclist), ml['StoryArc']))
                    except Exception:
                        dspcname = None
                        dspcyear = None
                i = 0

                for ml in manual_list:
                    i+=1
                    comicid = ml['ComicID']
                    issueid = ml['IssueID']
                    issuenumOG = ml['IssueNumber']
                    dspcname = ml['ComicName']
                    dspcyear = ml['SeriesYear']
                    wait_while_being_written(ml['ComicLocation'])

                    dupthis = helpers.duplicate_filecheck(ml['ComicLocation'], ComicID=comicid, IssueID=issueid)
                    if dupthis['action'] == 'dupe_src' or dupthis['action'] == 'dupe_file':
                        #check if duplicate dump folder is enabled and if so move duplicate file in there for manual intervention.
                        #'dupe_file' - do not write new file as existing file is better quality
                        #'dupe_src' - write new file, as existing file is a lesser quality (dupe)
                        if mylar.CONFIG.DDUMP and not all([mylar.CONFIG.DUPLICATE_DUMP is None, mylar.CONFIG.DUPLICATE_DUMP == '']): #DUPLICATE_DUMP
                            dupchkit = self.duplicate_process(dupthis)
                            if dupchkit == False:
                                logger.warn('Unable to move duplicate file - skipping post-processing of this file.')
                                continue

                    if any([dupthis['action'] == "write", dupthis['action'] == 'dupe_src']):
                        stat = ' [%s/%s]' % (i, len(manual_list))
                        self.Process_next(comicid, issueid, issuenumOG, ml, stat)
                        dupthis = None

                m_event = None
                if self.failed_files == 0:
                    if all([self.comicid is not None, self.issueid is None]):
                        try:
                            logger.info('%s post-processing of pack completed for %s issues of %s (%s).' % (module, i, dspcname, dspcyear))
                            global_line = 'Successfully post-processed pack for %s issues of %s (%s)' % (i, dspcname, dspcyear)
                        except Exception:
                            logger.info('%s post-processing of pack completed for %s issues.' % (module, i))
                            global_line = 'Successfully post-processed pack for %s issues.' % (i)

                    elif self.issueid is not None:
                        if ml:
                            t_comicname = ml['ComicName']
                            t_annualtype = ml['AnnualType']
                            if t_annualtype is not None:
                                try:
                                    t_comicname = ml['AnnualSeries']
                                except Exception:
                                    pass
                                else:
                                    if t_annualtype == 'Annual':
                                        t_annualtype = None
                            t_issuenumber = ml['IssueNumber']
                        else:
                            t_comicname = dspcname
                            t_annualtype = annualtype
                            t_issuenumber = issuenumOG
                        if t_annualtype is not None:
                            logger.info('%s direct post-processing of issue completed for %s %s #%s.' % (module, t_comicname, t_annualtype, t_issuenumber))
                            global_line = 'Successfully post-processed</br> %s %s %s' % (t_comicname, t_annualtype, t_issuenumber)
                        else:
                            if t_issuenumber is not None:
                                logger.info('%s direct post-processing of issue completed for %s #%s.' % (module, t_comicname, t_issuenumber))
                                global_line = 'Successfully post-processed</br> %s #%s' % (t_comicname, t_issuenumber)
                            else:
                                logger.info('%s direct post-processing of issue completed for %s.' % (module, t_comicname))
                                global_line = 'Successfully post-processed</br> %s' % (t_comicname)
                    else:
                        if i == 0 and len(manual_arclist) >=1:
                            global_line = 'Successfully post-processed</br> %s storyarc issues' % len(manual_arclist)
                        else:
                            logger.info('%s Manual post-processing completed for %s issues.' % (module, i))
                            global_line = 'Manual post-processing completed for %s issues' % (i)
                        m_event = 'scheduler_message'
                        dspcname = None
                        dspcyear = None
                else:
                    dspcname = None
                    dspcyear = None
                    if self.comicid is not None:
                        logger.info('%s post-processing of pack completed for %s issues [FAILED: %s]' % (module, i, self.failed_files))
                        global_line = 'Successfully post-processing of pack completed for %s issues [FAILED: %s]' % (i, self.failed_files)
                    else:
                        logger.info('%s Manual post-processing completed for %s issues [FAILED: %s]' % (module, i, self.failed_files))
                        global_line = 'Successfully post-processed %s issues [FAILED: %s]' % (i, self.failed_files)

                d_line = {'status': 'success', 'comicid': self.comicid, 'comicname': dspcname, 'seriesyear': dspcyear, 'tables': 'both', 'message': global_line}

                if m_event is not None:
                    d_line['event'] = m_event

                mylar.GLOBAL_MESSAGES = d_line

                self._release_apilock()
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop'})
                return self.queue.put(self.valreturn)
            else:
                pass

    def nzb_or_oneoff_pp(self, tinfo=None, manual=None):
        module = self.module
        myDB = db.DBConnection()
        manual_list = None
        manual_arclist = None

        if tinfo is not None: #manual is None:
            sandwich = None
            issueid = tinfo['issueid']
            comicid = tinfo['comicid']
            comicname = tinfo['comicname']
            seriesyear = tinfo['seriesyear']
            seriesvolume = tinfo['seriesvolume']
            issuearcid = None
            issuenumber = tinfo['issuenumber']
            publisher = tinfo['publisher']
            sarc = tinfo['sarc']
            oneoff = tinfo['oneoff']
            if all([oneoff is True, tinfo['comiclocation'] is not None]):
                location = os.path.abspath(os.path.join(tinfo['comiclocation'], os.pardir))
            else:
                location = self.nzb_folder
            annchk = "no"
            issuenzb = myDB.selectone("SELECT * from issues WHERE IssueID=? AND ComicName NOT NULL", [issueid]).fetchone()
            if issuenzb is None:
                logger.info('%s Could not detect as a standard issue - checking against annuals.' % module)
                issuenzb = myDB.selectone("SELECT * from annuals WHERE IssueID=? AND ComicName NOT NULL AND NOT Deleted", [issueid]).fetchone()
                if issuenzb is None:
                    logger.info('%s issuenzb not found.' % module)
                    #if it's non-numeric, it contains a 'G' at the beginning indicating it's a multi-volume
                    #using GCD data. Set sandwich to 1 so it will bypass and continue post-processing.
                    if 'S' in issueid:
                        sandwich = issueid
                        if oneoff is False:
                            onechk = myDB.selectone('SELECT * FROM storyarcs WHERE IssueArcID=?', [re.sub('S','', issueid).strip()]).fetchone()
                            if onechk is not None:
                                issuearcid = onechk['IssueArcID']
                                issuenzb = myDB.selectone('SELECT * FROM issues WHERE IssueID=? AND ComicName NOT NULL', [onechk['IssueID']]).fetchone()
                                if issuenzb is None:
                                    issuenzb = myDB.selectone("SELECT * from annuals WHERE IssueID=? AND ComicName NOT NULL AND NOT Deleted", [onechk['IssueID']]).fetchone()
                            if issuenzb is not None:
                                issueid = issuenzb['IssueID']
                                logger.fdebug('Reverse lookup discovered watchlisted series [issueid: %s] - adjusting so we can PP both properly.' % issueid)
                    elif 'G' in issueid or '-' in issueid:
                        sandwich = 1
                    elif any([oneoff is True, issueid >= '900000', issueid == '1']):
                        logger.info('%s [ONE-OFF POST-PROCESSING] One-off download detected. Post-processing as a non-watchlist item.' % module)
                        sandwich = None #arbitrarily set it to None just to force one-off downloading below.
                    else:
                        logger.error('%s Unable to locate downloaded file as being initiated via Mylar. Attempting to parse the filename directly and process.' % module)
                        self._log('Unable to locate downloaded file within items I have snatched. Attempting to parse the filename directly and process.')
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'outside'})
                        return self.queue.put(self.valreturn)
                else:
                    logger.info('%s Successfully located issue as an annual. Continuing.' % module)
                    annchk = "yes"

            if issuenzb is not None:
                logger.info('%s issuenzb found.' % module)
                if helpers.is_number(issueid):
                    sandwich = int(issuenzb['IssueID'])
            if all([sandwich is not None, helpers.is_number(sandwich), sarc is None]):
                if sandwich < 900000:
                    # if sandwich is less than 900000 it's a normal watchlist download. Bypass.
                    pass
            else:
                if any([oneoff is True, issuenzb is None]) or all([sandwich is not None, 'S' in str(sandwich), oneoff is True]) or int(sandwich) >= 900000:
                    # this has no issueID, therefore it's a one-off or a manual post-proc.
                    # At this point, let's just drop it into the Comic Location folder and forget about it..
                    if sandwich is not None and 'S' in sandwich:
                        self._log("One-off STORYARC mode enabled for Post-Processing for %s" % sarc)
                        logger.info('%s One-off STORYARC mode enabled for Post-Processing for %s' % (module, sarc))
                    else:
                        self._log("One-off mode enabled for Post-Processing. All I'm doing is moving the file untouched into the Grab-bag directory.")
                        if mylar.CONFIG.GRABBAG_DIR is None:
                            mylar.CONFIG.GRABBAG_DIR = os.path.join(mylar.CONFIG.DESTINATION_DIR, 'Grabbag')
                        logger.info('%s One-off mode enabled for Post-Processing. Will move into Grab-bag directory: %s' % (module, mylar.CONFIG.GRABBAG_DIR))
                        self._log("Grab-Bag Directory set to : %s" % mylar.CONFIG.GRABBAG_DIR)
                        grdst = mylar.CONFIG.GRABBAG_DIR

                    odir = location

                    if odir is None:
                        odir = self.nzb_folder

                    ofilename = orig_filename = tinfo['comiclocation']
                    if ofilename is not None:
                        path, ext = os.path.splitext(ofilename)
                    else:
                        if os.path.isfile(odir):
                            logger.fdebug('%s Assumed directory location (%s) is actually file location. Correcting...' % (module, odir))
                            ofilename = orig_filename = os.path.basename(odir)
                            _, ext = os.path.splitext(ofilename)
                        else:
                            #os.walk the location to get the filename...(coming from sab kinda thing) where it just passes the path.
                            for root, dirnames, filenames in os.walk(odir, followlinks=True):
                                for filename in filenames:
                                    if filename.lower().endswith(self.extensions):
                                        ofilename = orig_filename = filename
                                        logger.fdebug('%s Valid filename located as : %s' % (module, ofilename))
                                        path, ext = os.path.splitext(ofilename)
                                        break

                    if ofilename is None:
                        logger.error('%s Unable to post-process file as it is not in a valid cbr/cbz format or cannot be located in path. PostProcessing aborted.' % module)
                        self._log('Unable to locate downloaded file to rename. PostProcessing aborted.')
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                        return self.queue.put(self.valreturn)

                    rdorder = None
                    arcdata = None
                    if sandwich is not None and 'S' in sandwich:
                        issuearcid = re.sub('S', '', issueid)
                        logger.fdebug('%s issuearcid:%s' % (module, issuearcid))
                        arcdata = myDB.selectone("SELECT * FROM storyarcs WHERE IssueArcID=?", [issuearcid]).fetchone()
                        if arcdata is None:
                            logger.warn('%s Unable to locate issue within Story Arcs. Cannot post-process at this time - try to Refresh the Arc and manual post-process if necessary.' % module)
                            self._log('Unable to locate issue within Story Arcs in orde to properly assign metadata. PostProcessing aborted.')
                            self.valreturn.append({"self.log": self.log,
                                                   "mode": 'stop'})
                            return self.queue.put(self.valreturn)

                        if arcdata['Publisher'] is None:
                            arcpub = arcdata['IssuePublisher']
                        else:
                            arcpub = arcdata['Publisher']

                        grdst = helpers.arcformat(arcdata['StoryArc'], helpers.spantheyears(arcdata['StoryArcID']), arcpub)

                        if comicid is None:
                            comicid = arcdata['ComicID']
                        if comicname is None:
                            comicname = arcdata['ComicName']
                        if issuenumber is None:
                            issuenumber = arcdata['IssueNumber']
                        issueid = arcdata['IssueID']
                        rdorder = arcdata['ReadingOrder']

                    if mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME:
                        if arcdata:
                            vol_label = arcdata['SeriesYear']
                        else:
                            vol_label = seriesyear
                    else:
                        if arcdata:
                            vol_label = arcdata['ComicVersion']
                        else:
                            vol_label = seriesvolume

                    if rdorder is not None:
                        roders = myDB.select('SELECT StoryArc, ReadingOrder from storyarcs WHERE ComicID=? AND IssueID=?', [comicid, issueid])
                        readingorder = None
                        if roders is not None:
                            readingorder = []
                            for rd in roders:
                                readingorder.append((rd['StoryArc'], rd['ReadingOrder']))
                    else:
                        readingorder = rdorder
                    logger.fdebug('readingorder: %s' % (readingorder))

                    #tag the meta
                    metaresponse = None
                    crcvalue = helpers.crc(os.path.join(location, ofilename))

                    #if a one-off download from the pull-list, will not have an issueid associated with it, and will fail to due conversion/tagging.
                    #if altpull/2 method is being used, issueid may already be present so conversion/tagging is possible with some additional fixes.
                    if all([mylar.CONFIG.ENABLE_META, issueid is not None]) or mylar.CONFIG.CBR2CBZ_ONLY:
                        self._log("Metatagging enabled - proceeding...")
                        try:
                            from . import cmtagmylar
                            if os.path.isfile(odir):
                                tmp_ppdir = odir
                            else:
                                tmp_ppdir = os.path.join(odir, ofilename)
                            metaresponse = cmtagmylar.run(location, issueid=issueid, comversion=vol_label, filename=tmp_ppdir, readingorder=readingorder, agerating=None)
                        except ImportError:
                            logger.warn('%s metatagging could not be loaded. Check ComicTagger is installed (pip install -r requirements.txt).' % module)
                            metaresponse = "fail"

                        if metaresponse == "fail":
                            logger.fdebug('%s Unable to write metadata successfully - check mylar.log file. Attempting to continue without metatagging...' % module)
                        elif any([metaresponse == "unrar error", metaresponse == "corrupt"]):
                            logger.error('%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying it.' %module)
                            #launch failed download handling here.
                        elif metaresponse.startswith('file not found'):
                            filename_in_error = metaresponse.split('||')[1]
                            self._log("The file cannot be found in the location provided for metatagging [%s]. Please verify it exists, and re-run if necessary." % filename_in_error)
                            logger.error('%s The file cannot be found in the location provided for metagging [%s]. Please verify it exists, and re-run if necessary.' % (module, filename_in_error))
                        else:
                            odir = os.path.split(metaresponse)[0]
                            ofilename = os.path.split(metaresponse)[1]
                            ext = os.path.splitext(metaresponse)[1]
                            logger.info('%s Sucessfully wrote metadata to .cbz (%s) - Continuing..' % (module, ofilename))
                            self._log('Sucessfully wrote metadata to .cbz (%s) - proceeding...' % ofilename)

                    dfilename = ofilename
                    if metaresponse:
                        src_location = odir
                    else:
                        src_location = location

                    grab_src = os.path.join(src_location, ofilename)
                    self._log("Source Path : %s" % grab_src)
                    logger.info('%s Source Path : %s' % (module, grab_src))

                    checkdirectory = filechecker.validateAndCreateDirectory(grdst, True, module=module)
                    if not checkdirectory:
                        logger.warn('%s Error trying to validate/create directory. Aborting this process at this time.' % module)
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                        return self.queue.put(self.valreturn)

                    #send to renamer here if valid.
                    if mylar.CONFIG.RENAME_FILES:
                        renamed_file = helpers.rename_param(comicid, comicname, issuenumber, dfilename, issueid=issueid, arc=sarc)
                        if renamed_file:
                            dfilename = renamed_file['nfilename']
                            logger.fdebug('%s Renaming file to conform to configuration: %s' % (module, dfilename))

                    if sandwich is not None and 'S' in sandwich:
                        #if from a StoryArc, check to see if we're appending the ReadingOrder to the filename
                        if mylar.CONFIG.READ2FILENAME:
                            logger.fdebug('%s readingorder#: %s' % (module, arcdata['ReadingOrder']))
                            if int(arcdata['ReadingOrder']) < 10: readord = "00" + str(arcdata['ReadingOrder'])
                            elif int(arcdata['ReadingOrder']) >= 10 and int(arcdata['ReadingOrder']) <= 99: readord = "0" + str(arcdata['ReadingOrder'])
                            else: readord = str(arcdata['ReadingOrder'])
                            dfilename = str(readord) + "-" + dfilename
                        else:
                            dfilename = ofilename
                        grab_dst = os.path.join(grdst, dfilename)
                    else:
                        grab_dst = os.path.join(grdst, dfilename)

                    if not os.path.exists(grab_dst) or grab_src == grab_dst:
                        #if it hits this, ofilename is the full path so we need to extract just the filename to path it back to a possible grab_bag dir
                        grab_dst = os.path.join(grdst, os.path.split(dfilename)[1])

                    self._log("Destination Path : %s" % grab_dst)

                    logger.info('%s Destination Path : %s' % (module, grab_dst))
                    logger.info('%s[%s] %s into directory : %s' % (module, mylar.CONFIG.FILE_OPTS, ofilename, grab_dst))

                    try:
                        checkspace = helpers.get_free_space(grdst)
                        if checkspace is False:
                            if all([metaresponse != 'fail', metaresponse is not None]):  # meta was done
                                self.tidyup(src_location, True, cacheonly=True)
                            raise OSError
                        fileoperation = helpers.file_ops(grab_src, grab_dst)
                        if not fileoperation:
                            raise OSError
                    except Exception as e:
                        logger.error('%s Failed to %s %s: %s' % (module, mylar.CONFIG.FILE_OPTS, grab_src, e))
                        self._log("Failed to %s %s: %s" % (mylar.CONFIG.FILE_OPTS, grab_src, e))
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                        return self.queue.put(self.valreturn)

                    #tidyup old path
                    if any([mylar.CONFIG.FILE_OPTS == 'move', mylar.CONFIG.FILE_OPTS == 'copy']):
                        self.tidyup(src_location, True, filename=os.path.basename(orig_filename))

                    #delete entry from nzblog table
                    myDB.action('DELETE from nzblog WHERE issueid=?', [issueid])

                    if (sandwich is not None and 'S' in sandwich) or '_' in issueid:
                        logger.info('%s IssueArcID is : %s' % (module, issuearcid))
                        ctrlVal = {"IssueArcID":  issuearcid}
                        newVal = {"Status":       "Downloaded",
                                  "Location":     grab_dst}
                        myDB.upsert("storyarcs", newVal, ctrlVal)
                        updater.foundsearch(ComicID=comicid, mode='story_arc', IssueID=issueid, IssueArcID=issuearcid, down='PP', module=module)
                        logger.info('%s Updated status to Downloaded' % module)

                        logger.info('%s Post-Processing completed for: [%s] %s' % (module, sarc, grab_dst))
                        self._log("Post Processing SUCCESSFUL! ")
                    elif oneoff is True:
                        logger.info('%s IssueID is : %s' % (module, issueid))
                        ctrlVal = {"IssueID":  issueid}
                        newVal = {"Status":       "Downloaded"}
                        logger.info('%s Writing to db: %s -- %s' % (module, newVal, ctrlVal))
                        myDB.upsert("weekly", newVal, ctrlVal)
                        logger.info('%s Updated status to Downloaded' % module)
                        myDB.upsert("oneoffhistory", newVal, ctrlVal)
                        logger.info('%s Updated history for one-off\'s for tracking purposes' % module)
                        logger.info('%s Post-Processing completed for: [ %s #%s ] %s' % (module, comicname, issuenumber, grab_dst))
                        self._log("Post Processing SUCCESSFUL! ")

                    if any([all([mylar.CONFIG.PUSHOVER_IMAGE, mylar.CONFIG.PUSHOVER_ENABLED]), all([mylar.CONFIG.TELEGRAM_IMAGE, mylar.CONFIG.TELEGRAM_ENABLED]), mylar.CONFIG.DISCORD_ENABLED, mylar.CONFIG.GOTIFY_ENABLED, mylar.CONFIG.MATTERMOST_ENABLED ]):
                        try:
                            get_cover = getimage.extract_image(grab_dst, single=True, imquality='notif')
                            imageFile = get_cover['ComicImage']
                        except Exception as e:
                            logger.info('[WARNING] Could not extract image from download in order to send notification')
                            imageFile = None
                    else:
                        imageFile = None

                    try:
                        self.sendnotify(comicname, issueyear=None, issuenumOG=issuenumber, annchk=annchk, module=module, imageFile=imageFile, issueid=issueid)
                    except Exception:
                        pass

                    self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})

                    return self.queue.put(self.valreturn)

                else:
                    try:
                        len(manual_arclist)
                    except Exception:
                        manual_arclist = []

                    if tinfo['comiclocation'] is None:
                        cloc = self.nzb_folder
                    else:
                        cloc = tinfo['comiclocation']

                    clocation = cloc
                    if os.path.isdir(cloc):
                        for root, dirnames, filenames in os.walk(cloc, followlinks=True):
                            for filename in filenames:
                                if filename.lower().endswith(self.extensions):
                                    clocation = os.path.join(root, filename)

                    manual_list = {'ComicID':       tinfo['comicid'],
                                   'IssueID':       tinfo['issueid'],
                                   'ComicLocation': clocation,
                                   'SARC':          tinfo['sarc'],
                                   'IssueArcID':    issuearcid,
                                   'ComicName':     tinfo['comicname'],
                                   'IssueNumber':   tinfo['issuenumber'],
                                   'Publisher':     tinfo['publisher'],
                                   'OneOff':        tinfo['oneoff'],
                                   'ForcedMatch':   False}


        else:
            manual_list = manual

        if self.nzb_name == 'Manual Run':
            #loop through the hits here.
            if len(manual_list) == 0 and len(manual_arclist) == 0:
                logger.info('%s No matches for Manual Run ... exiting.' % module)
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop'})
                return self.queue.put(self.valreturn)
            elif len(manual_arclist) > 0 and len(manual_list) == 0:
                logger.info('%s Manual post-processing completed for %s story-arc issues.' % (module, len(manual_arclist)))
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop'})
                return self.queue.put(self.valreturn)
            elif len(manual_arclist) > 0:
                logger.info('%s Manual post-processing completed for %s story-arc issues.' % (module, len(manual_arclist)))
            i = 0

            for ml in manual_list:
                i+=1
                comicid = ml['ComicID']
                issueid = ml['IssueID']
                issuenumOG = ml['IssueNumber']
                wait_while_being_written(ml['ComicLocation'])

                dupthis = helpers.duplicate_filecheck(ml['ComicLocation'], ComicID=comicid, IssueID=issueid)
                if dupthis['action'] == 'dupe_src' or dupthis['action'] == 'dupe_file':
                    #check if duplicate dump folder is enabled and if so move duplicate file in there for manual intervention.
                    #'dupe_file' - do not write new file as existing file is better quality
                    #check if duplicate dump folder is enabled and if so move duplicate file in there for manual intervention.
                    #'dupe_file' - do not write new file as existing file is better quality
                    #'dupe_src' - write new file, as existing file is a lesser quality (dupe)
                    if mylar.CONFIG.DDUMP and not all([mylar.CONFIG.DUPLICATE_DUMP is None, mylar.CONFIG.DUPLICATE_DUMP == '']): #DUPLICATE_DUMP
                        dupchkit = self.duplicate_process(dupthis)
                        if dupchkit == False:
                            logger.warn('Unable to move duplicate file - skipping post-processing of this file.')
                            continue

                if any([dupthis['action'] == "write", dupthis['action'] == 'dupe_src']):
                    stat = ' [%s/%s]' % (i, len(manual_list))
                    self.Process_next(comicid, issueid, issuenumOG, ml, stat)
                    dupthis = None

            if self.failed_files == 0:
                logger.info('%s Manual post-processing completed for %s issues.' % (module, i))
            else:
                logger.info('%s Manual post-processing completed for %s issues [FAILED: %s]' % (module, i, self.failed_files))
            self.valreturn.append({"self.log": self.log,
                                   "mode": 'stop'})
            return self.queue.put(self.valreturn)

        else:
            comicid = issuenzb['ComicID']
            issuenumOG = issuenzb['Issue_Number']
            #the self.nzb_folder should contain only the existing filename
            dupthis = helpers.duplicate_filecheck(self.nzb_folder, ComicID=comicid, IssueID=issueid)
            if dupthis['action'] == 'dupe_src' or dupthis['action'] == 'dupe_file':
                #check if duplicate dump folder is enabled and if so move duplicate file in there for manual intervention.
                #'dupe_file' - do not write new file as existing file is better quality
                #'dupe_src' - write new file, as existing file is a lesser quality (dupe)
                if mylar.CONFIG.DUPLICATE_DUMP:
                    if mylar.CONFIG.DDUMP and not all([mylar.CONFIG.DUPLICATE_DUMP is None, mylar.CONFIG.DUPLICATE_DUMP == '']):
                        dupchkit = self.duplicate_process(dupthis)
                        if dupchkit == False:
                            logger.warn('Unable to move duplicate file - skipping post-processing of this file.')
                            self.valreturn.append({"self.log": self.log,
                                                   "mode": 'stop',
                                                   "issueid": issueid,
                                                   "comicid": comicid})
                            return self.queue.put(self.valreturn)

            if dupthis['action'] == "write" or dupthis['action'] == 'dupe_src':
                if manual_list is None:
                    return self.Process_next(comicid, issueid, issuenumOG)
                else:
                    logger.info('Post-processing issue is found in more than one destination - let us do this!')
                    return self.Process_next(comicid, issueid, issuenumOG, manual_list)
            else:
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop',
                                       "issueid": issueid,
                                       "comicid": comicid})
                return self.queue.put(self.valreturn)


    def Process_next(self, comicid, issueid, issuenumOG, ml=None, stat=None):
            if stat is None: stat = ' [1/1]'
            module = self.module
            annchk = "no"
            snatchedtorrent = False
            myDB = db.DBConnection()
            comicnzb = myDB.selectone("SELECT * from comics WHERE comicid=?", [comicid]).fetchone()
            issuenzb = myDB.selectone("SELECT * from issues WHERE issueid=? AND comicid=? AND ComicName NOT NULL", [issueid, comicid]).fetchone()
            if ml is not None and mylar.CONFIG.SNATCHEDTORRENT_NOTIFY:
                snatchnzb = myDB.selectone("SELECT * from snatched WHERE IssueID=? AND ComicID=? AND (provider=? OR provider=? OR provider=? OR provider=?) AND Status='Snatched'", [issueid, comicid, 'TPSE', 'DEM', 'WWT', '32P']).fetchone()
                if snatchnzb is None:
                    logger.fdebug('%s Was not snatched as a torrent. Using manual post-processing.' % module) 
                else:
                    logger.fdebug('%s Was downloaded from %s. Enabling torrent manual post-processing completion notification.' % (module, snatchnzb['Provider']))
            if issuenzb is None:
                issuenzb = myDB.selectone("SELECT * from annuals WHERE issueid=? and comicid=? AND NOT Deleted", [issueid, comicid]).fetchone()
                annchk = "yes"
            if annchk == "no":
                logger.info('%s %s Starting Post-Processing for %s issue: %s' % (module, stat, issuenzb['ComicName'], issuenzb['Issue_Number']))
            else:
                logger.info('%s %s Starting Post-Processing for %s issue: %s' % (module, stat, issuenzb['ReleaseComicName'], issuenzb['Issue_Number']))
            logger.fdebug('%s issueid: %s' % (module, issueid))
            logger.fdebug('%s issuenumOG: %s' % (module, issuenumOG))
            #issueno = str(issuenum).split('.')[0]
            #new CV API - removed all decimals...here we go AGAIN!
            issuenum = issuenzb['Issue_Number']
            
            prettycomiss = helpers.issue_number_parser(issuenum, issue_id=issueid, pretty_string = True).asString
            
            if annchk == "yes":
                self._log("Annual detected.")
            logger.fdebug('%s Pretty Comic Issue is : %s' % (module, prettycomiss))
            issueyear = issuenzb['IssueDate'][:4]
            self._log("Issue Year: %s" % issueyear)
            logger.fdebug('%s Issue Year : %s' % (module, issueyear))
            month = issuenzb['IssueDate'][5:7].replace('-', '').strip()
            month_name = helpers.fullmonth(month)
            if month_name is None:
                month_name = 'None'
            publisher = comicnzb['ComicPublisher']
            self._log("Publisher: %s" % publisher)
            logger.fdebug('%s Publisher: %s' % (module, publisher))
            agerating = comicnzb['AgeRating']
            #we need to un-unicode this to make sure we can write the filenames properly for spec.chars
            series = comicnzb['ComicName'] #.encode('ascii', 'ignore').strip()
            if annchk == 'yes':
                series = issuenzb['ReleaseComicName']
            self._log("Series: %s" % series)
            logger.fdebug('%s Series: %s' % (module, series))
            if comicnzb['AlternateFileName'] is None or comicnzb['AlternateFileName'] == 'None':
                seriesfilename = series
            else:
                seriesfilename = comicnzb['AlternateFileName'] #.encode('ascii', 'ignore').strip()
                logger.fdebug('%s Alternate File Naming has been enabled for this series. Will rename series to : %s' % (module, seriesfilename))
            seriesyear = comicnzb['ComicYear']
            self._log("Year: %s" % seriesyear)
            logger.fdebug('%s Year: %s' % (module, seriesyear))
            comlocation = comicnzb['ComicLocation']
            self._log("Comic Location: %s" % comlocation)
            logger.fdebug('%s Comic Location: %s' % (module, comlocation))
            comversion = comicnzb['ComicVersion']
            self._log("Comic Version: %s" % comversion)
            logger.fdebug('%s Comic Version: %s' % (module, comversion))
            if comversion is None:
                comversion = 'None'
            #if comversion is None, remove it so it doesn't populate with 'None'
            if comversion == 'None':
                chunk_f_f = re.sub(r'\$VolumeN', '', mylar.CONFIG.FILE_FORMAT)
                chunk_f = re.compile(r'\s+')
                chunk_file_format = chunk_f.sub(' ', chunk_f_f)
                self._log("No version # found for series - tag will not be available for renaming.")
                logger.fdebug('%s No version # found for series, removing from filename' % module)
                logger.fdebug('%s New format is now: %s' % (module, chunk_file_format))
            else:
                chunk_file_format = mylar.CONFIG.FILE_FORMAT

            if annchk == "no":
                chunk_f_f = re.sub(r'\$Annual', '', chunk_file_format)
                chunk_f = re.compile(r'\s+')
                chunk_file_format = chunk_f.sub(' ', chunk_f_f)
                logger.fdebug('%s Not an annual - removing from filename parameters' % module)
                logger.fdebug('%s New format: %s' % (module, chunk_file_format))

            else:
                logger.fdebug('%s Chunk_file_format is: %s' % (module, chunk_file_format))
                if '$Annual' not in chunk_file_format:
                #if it's an annual, but $Annual isn't specified in file_format, we need to
                #force it in there, by default in the format of $Annual $Issue
                    prettycomiss = "Annual %s" % prettycomiss
                    logger.fdebug('%s prettycomiss: %s' % (module, prettycomiss))


            ofilename = None

            #if it's a Manual Run, use the ml['ComicLocation'] for the exact filename.
            if ml is None:
                importissue = False
                for root, dirnames, filenames in os.walk(self.nzb_folder, followlinks=True):
                    for filename in filenames:
                        if filename.lower().endswith(self.extensions):
                            odir = root
                            logger.fdebug('%s odir (root): %s' % (module, odir))
                            ofilename = filename
                            logger.fdebug('%s ofilename: %s' % (module, ofilename))
                            path, ext = os.path.splitext(ofilename)
                try:
                    if odir is None:
                        logger.fdebug('%s No root folder set.' % module)
                        odir = self.nzb_folder
                except Exception:
                    logger.error('%s unable to set root folder. Forcing it due to some error above most likely.' % module)
                    if os.path.isfile(self.nzb_folder) and self.nzb_folder.lower().endswith(self.extensions):
                        import ntpath
                        odir, ofilename = ntpath.split(self.nzb_folder)
                        path, ext = os.path.splitext(ofilename)
                        importissue = True
                    else:
                        odir = self.nzb_folder

                if ofilename is None:
                    self._log("Unable to locate a valid cbr/cbz file. Aborting post-processing for this filename.")
                    logger.error('%s unable to locate a valid cbr/cbz file. Aborting post-processing for this filename.' % module)
                    self.failed_files +=1
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)
                logger.fdebug('%s odir: %s' % (module, odir))
                logger.fdebug('%s ofilename: %s' % (module, ofilename))


            # Don't file a cover-only release as the issue (see coveronly): with the series known, it is also
            # compared with the series' other issues, which catches a cover with a few extra pages.
            if mylar.CONFIG.IGNORE_COVERS is True:
                src = ml['ComicLocation'] if ml is not None else os.path.join(odir, ofilename)
                cover_reason = coveronly.cover_only_reason(src, comlocation)
                if cover_reason:
                    self._log("%s is not a whole issue - %s. Not post-processing it." % (os.path.basename(src), cover_reason))
                    logger.warn('%s %s is not a whole issue of %s #%s - %s.' % (module, src, series, issuenum, cover_reason))
                    self.failed_files += 1
                    if ml is not None:
                        # A file found by a folder scan: fail the download it came from, if it was snatched.
                        self.fail_corrupt_download(src, reason='is cover-only (%s)' % cover_reason)
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                    else:
                        self.valreturn.append({"self.log":    self.log,
                                               "mode":        'fail',
                                               "issueid":     issueid,
                                               "comicid":     comicid,
                                               "comicname":   comicnzb['ComicName'],
                                               "issuenumber": issuenzb['Issue_Number'],
                                               "annchk":      annchk})
                    return self.queue.put(self.valreturn)

            #if meta-tagging is not enabled, we need to declare the check as being fail
            #if meta-tagging is enabled, it gets changed just below to a default of pass
            pcheck = "fail"

            #make sure we know any sub-folder off of self.nzb_folder that is being used so when we do
            #tidy-up we can remove the empty directory too. odir is the original COMPLETE path at this point
            if ml is None:
                subpath = odir
                orig_filename = ofilename
                crcvalue = helpers.crc(os.path.join(odir, ofilename))
            else:
                subpath, orig_filename = os.path.split(ml['ComicLocation'])
                crcvalue = helpers.crc(ml['ComicLocation'])

            #Run Pre-script

            if mylar.CONFIG.ENABLE_PRE_SCRIPTS:
                nzbn = self.nzb_name #original nzb name
                nzbf = self.nzb_folder #original nzb folder
                #name, comicyear, comicid , issueid, issueyear, issue, publisher
                #create the dic and send it.
                seriesmetadata = {
                            'name':                 series,
                            'comicyear':            seriesyear,
                            'comicid':              comicid,
                            'issueid':              issueid,
                            'issueyear':            issueyear,
                            'issue':                issuenum,
                            'publisher':            publisher
                            }
                self._run_pre_scripts(nzbn, nzbf, seriesmetadata, orig_filename, subpath)


            #tag the meta.
            if any([mylar.CONFIG.ENABLE_META, mylar.CONFIG.CBR2CBZ_ONLY]):

                self._log("Metatagging enabled - proceeding...")
                logger.fdebug('%s Metatagging enabled - proceeding...' % module)
                pcheck = "pass"
                if mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME:
                    vol_label = seriesyear
                else:
                    vol_label = comversion

                try:
                    #check for reading order here.
                    order_the_read = myDB.select('SELECT StoryArc, ReadingOrder FROM storyarcs WHERE IssueID=? AND ComicID=?', [issueid, comicid])
                    readingorder = None
                    if order_the_read is not None:
                        readingorder = []
                        for rd in order_the_read:
                            readingorder.append((rd['StoryArc'], rd['ReadingOrder']))
                    logger.fdebug('readingorder: %s' % (readingorder))

                    from . import cmtagmylar
                    if ml is None:
                        pcheck = cmtagmylar.run(self.nzb_folder, issueid=issueid, comversion=vol_label, filename=os.path.join(odir, ofilename), readingorder=readingorder, agerating=agerating)
                    else:
                        pcheck = cmtagmylar.run(self.nzb_folder, issueid=issueid, comversion=vol_label, manual="yes", filename=ml['ComicLocation'], readingorder=readingorder, agerating=agerating)

                except ImportError:
                    logger.fdebug('%s metatagging could not be loaded. Check ComicTagger is installed (pip install -r requirements.txt).' % module)
                    logger.fdebug('%s continuing with PostProcessing, but I am not using metadata.' % module)
                    pcheck = "fail"

                if pcheck == "fail":
                    self._log("Unable to write metadata successfully - check mylar.log file. Attempting to continue without tagging...")
                    logger.fdebug('%s Unable to write metadata successfully - check mylar.log file. Attempting to continue without tagging...' %module)
                    self.failed_files +=1
                    #we need to set this to the cbz file since not doing it will result in nothing getting moved.
                    #not sure how to do this atm
                elif any([pcheck == "unrar error", pcheck == "corrupt"]):
                    if ml is not None:
                        self._log("This is a corrupt archive - whether CRC errors or it's incomplete. Marking as BAD, and not post-processing.")
                        logger.error('%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and not post-processing.' % module)
                        self.failed_files +=1
                        self.valreturn.append({"self.log": self.log,
                                               "mode": 'stop'})
                    else:
                        self._log("This is a corrupt archive - whether CRC errors or it's incomplete. Marking as BAD, and retrying a different copy.")
                        logger.error('%s This is a corrupt archive - whether CRC errors or it is incomplete. Marking as BAD, and retrying a different copy.' % module)
                        self.valreturn.append({"self.log":    self.log,
                                               "mode":        'fail',
                                               "issueid":     issueid,
                                               "comicid":     comicid,
                                               "comicname":   comicnzb['ComicName'],
                                               "issuenumber": issuenzb['Issue_Number'],
                                               "annchk":      annchk})
                    return self.queue.put(self.valreturn)
                elif pcheck.startswith('file not found'):
                    filename_in_error = pcheck.split('||')[1]
                    self._log("The file cannot be found in the location provided [%s]. Please verify it exists, and re-run if necessary. Aborting." % filename_in_error)
                    logger.error('%s The file cannot be found in the location provided [%s]. Please verify it exists, and re-run if necessary. Aborting' % (module, filename_in_error))
                    self.failed_files +=1
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)

                else:
                    #need to set the filename source as the new name of the file returned from comictagger.
                    odir = os.path.split(pcheck)[0]
                    ofilename = os.path.split(pcheck)[1]
                    ext = os.path.splitext(ofilename)[1]
                    self._log("Sucessfully wrote metadata to .cbz - Continuing..")
                    logger.info('%s Sucessfully wrote metadata to .cbz (%s) - Continuing..' % (module, ofilename))
            #Run Pre-script

            file_values = {'$Series':    seriesfilename,
                           '$Issue':     prettycomiss,
                           '$Year':      issueyear,
                           '$series':    series.lower(),
                           '$Publisher': publisher,
                           '$publisher': publisher.lower(),
                           '$VolumeY':   'V' + str(seriesyear),
                           '$VolumeN':   comversion,
                           '$monthname': month_name,
                           '$month':     month,
                           '$Annual':    'Annual'
                          }

            if ml:

                if pcheck == "fail":
                    odir, ofilename = os.path.split(ml['ComicLocation'])
                    orig_filename = ofilename
                elif pcheck:
                    #odir, ofilename already set. Carry it through.
                    pass
                else:
                    odir, orig_filename = os.path.split(ml['ComicLocation'])
                logger.fdebug('%s ofilename: %s' % (module, ofilename))
                if any([ofilename == odir, ofilename == odir[:-1], ofilename == '']):
                    self._log("There was a problem deciphering the filename/directory - please verify that the filename : [%s] exists in location [%s]. Aborting." % (ofilename, odir))
                    logger.error(module + ' There was a problem deciphering the filename/directory - please verify that the filename : [%s] exists in location [%s]. Aborting.' % (ofilename, odir))
                    self.failed_files +=1
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)
                logger.fdebug('%s odir: %s' % (module, odir))
                logger.fdebug('%s ofilename: %s' % (module, ofilename))
                ext = os.path.splitext(ofilename)[1]
                logger.fdebug('%s ext: %s' % (module, ext))

            if ofilename is None or ofilename == '':
                logger.error('%s Aborting PostProcessing - the filename does not exist in the location given. Make sure that %s exists and is the correct location.' % (module, self.nzb_folder))
                self.failed_files +=1
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop'})
                return self.queue.put(self.valreturn)

            self._log('Original Filename: %s [%s]' % (orig_filename, ext))
            logger.fdebug('%s Original Filename: %s [%s]' % (module, orig_filename, ext))

            if mylar.CONFIG.FILE_FORMAT == '' or not mylar.CONFIG.RENAME_FILES:
                self._log("Rename Files isn't enabled...keeping original filename.")
                logger.fdebug('%s Rename Files is not enabled - keeping original filename.' % module)
                #check if extension is in nzb_name - will screw up otherwise
                if ofilename.lower().endswith(self.extensions):
                    nfilename = ofilename[:-4]
                else:
                    nfilename = ofilename
            else:
                nfilename = helpers.replace_all(chunk_file_format, file_values)
                if mylar.CONFIG.REPLACE_SPACES:
                    #mylar.CONFIG.REPLACE_CHAR ...determines what to replace spaces with underscore or dot
                    nfilename = nfilename.replace(' ', mylar.CONFIG.REPLACE_CHAR)
            nfilename = re.sub(r'[\,\:\?\"\']', '', nfilename)
            nfilename = re.sub(r'[\/\*]', '-', nfilename)
            if ml is not None and ml['ForcedMatch'] is True:
                xyb = nfilename.find('[__')
                if xyb != -1:
                    yyb = nfilename.find('__]', xyb)
                    if yyb != -1:
                        rem_issueid = nfilename[xyb+3:yyb]
                        logger.fdebug('issueid: %s' % rem_issueid)
                        two_add = re.sub(r'\s+', '', nfilename[yyb+3:]).strip()
                        if any([two_add == '', two_add == ' ']):
                            nfilename = '%s' % nfilename[:xyb].strip()
                        else:
                            nfilename = '%s %s' % (nfilename[:xyb].strip(), two_add)
                        logger.fdebug('issueid information [%s] removed successfully: %s' % (rem_issueid, nfilename))

            self._log("New Filename: %s" % nfilename)
            logger.fdebug('%s New Filename: %s' % (module, nfilename))

            src = os.path.join(odir, ofilename)
            checkdirectory = filechecker.validateAndCreateDirectory(comlocation, True, module=module)
            if not checkdirectory:
                logger.warn('%s Error trying to validate/create directory. Aborting this process at this time.' % module)
                self.failed_files +=1
                self.valreturn.append({"self.log": self.log,
                                       "mode": 'stop'})
                return self.queue.put(self.valreturn)

            if mylar.CONFIG.LOWERCASE_FILENAMES:
                dst = os.path.join(comlocation, (nfilename + ext).lower())
            else:
                dst = os.path.join(comlocation, (nfilename + ext.lower()))
            self._log("Source: %s" % src)
            self._log("Destination: %s" %  dst)
            logger.fdebug('%s Source: %s' % (module, src))
            logger.fdebug('%s Destination: %s' % (module, dst))

            if ml is None:
                #downtype = for use with updater on history table to set status to 'Downloaded'
                downtype = 'True'
                #non-manual run moving/deleting...
                logger.fdebug('%s self.nzb_folder: %s' % (module, self.nzb_folder))
                logger.fdebug('%s odir: %s' % (module, odir))
                logger.fdebug('%s ofilename: %s' % (module,  ofilename))
                logger.fdebug('%s nfilename: %s' % (module, nfilename + ext))
                if mylar.CONFIG.RENAME_FILES:
                    if ofilename != (nfilename + ext):
                        logger.fdebug('%s Renaming %s ..to.. %s' % (module, os.path.join(odir, ofilename), os.path.join(odir, nfilename + ext)))
                    else:
                        logger.fdebug('%s Filename is identical as original, not renaming.' % module)

                src = os.path.join(odir, ofilename)
                try:
                    self._log("[%s] %s - to - %s" % (mylar.CONFIG.FILE_OPTS, src, dst))
                    checkspace = helpers.get_free_space(comlocation)
                    if checkspace is False:
                        if all([pcheck is not None, pcheck != 'fail']):  # meta was done
                            self.tidyup(odir, True, cacheonly=True)
                        raise OSError
                    fileoperation = helpers.file_ops(src, dst)
                    if not fileoperation:
                        raise OSError
                except Exception as e:
                    self._log("Failed to %s %s - check log for exact error." % (mylar.CONFIG.FILE_OPTS, src))
                    self._log("Post-Processing ABORTED.")
                    logger.error('%s Failed to %s %s: %s' % (module, mylar.CONFIG.FILE_OPTS, src, e))
                    logger.error('%s Post-Processing ABORTED' % module)
                    self.drop_meta_copy(odir)
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)

                #tidyup old path
                if any([mylar.CONFIG.FILE_OPTS == 'move', mylar.CONFIG.FILE_OPTS == 'copy']):
                    self.tidyup(odir, True, filename=os.path.basename(orig_filename))

            else:
                #downtype = for use with updater on history table to set status to 'Post-Processed'
                downtype = 'PP'
                #Manual Run, this is the portion.
                src = os.path.join(odir, ofilename)
                if mylar.CONFIG.RENAME_FILES:
                    if ofilename != (nfilename + ext):
                        logger.fdebug('%s Renaming %s ..to.. %s' % (module, os.path.join(odir, ofilename), os.path.join(odir, self.nzb_folder, str(nfilename + ext))))
                    else:
                        logger.fdebug('%s Filename is identical as original, not renaming.' % module)

                logger.fdebug('%s odir src : %s' % (module, src))
                logger.fdebug('%s[%s] %s ... to ... %s' % (module, mylar.CONFIG.FILE_OPTS, src, dst))
                try:
                    checkspace = helpers.get_free_space(comlocation)
                    if checkspace is False:
                        if all([pcheck != 'fail', pcheck is not None]):  # meta was done
                            self.tidyup(odir, True, cacheonly=True)
                        raise OSError
                    fileoperation = helpers.file_ops(src, dst)
                    if not fileoperation:
                        raise OSError
                except Exception as e:
                    logger.error('%s Failed to %s %s: %s' % (module, mylar.CONFIG.FILE_OPTS, src, e))
                    logger.error('%s Post-Processing ABORTED.' %module)
                    self.drop_meta_copy(odir)
                    self.failed_files +=1
                    self.valreturn.append({"self.log": self.log,
                                           "mode": 'stop'})
                    return self.queue.put(self.valreturn)
                logger.info('%s %s successful to : %s' % (module, mylar.CONFIG.FILE_OPTS, dst))

                if any([mylar.CONFIG.FILE_OPTS == 'move', mylar.CONFIG.FILE_OPTS == 'copy']):
                    self.tidyup(odir, True, subpath, filename=os.path.basename(orig_filename))

            #Hopefully set permissions on downloaded file
            if mylar.CONFIG.ENFORCE_PERMS:
                if mylar.OS_DETECT != 'windows':
                    filechecker.setperms(dst.rstrip())
                else:
                    try:
                        permission = int(mylar.CONFIG.CHMOD_FILE, 8)
                        os.umask(0)
                        os.chmod(dst.rstrip(), permission)
                    except OSError:
                        logger.error('%s Failed to change file permissions. Ensure that the user running Mylar has proper permissions to change permissions in : %s' % (module,  dst))
                        logger.fdebug('%s Continuing post-processing but unable to change file permissions in %s' % (module, dst))

            #let's reset the fileop to the original setting just in case it's a manual pp run
            if mylar.CONFIG.FILE_OPTS == 'copy':
                self.fileop = shutil.copy
            else:
                self.fileop = shutil.move

            #delete entry from nzblog table
            myDB.action('DELETE from nzblog WHERE issueid=?', [issueid])

            updater.totals(comicid, havefiles='+1',issueid=issueid,file=dst)

            #update snatched table to change status to Downloaded
            if annchk == "no":
                updater.foundsearch(comicid, issueid, down=downtype, module=module, crc=crcvalue)
                dispiss = '#%s' % issuenumOG
                updatetable = 'issues'
            else:
                updater.foundsearch(comicid, issueid, mode='want_ann', down=downtype, module=module, crc=crcvalue)
                if 'annual' in issuenzb['ReleaseComicName'].lower(): #series.lower():
                    series = issuenzb['ReleaseComicName']
                    dispiss = '#%s' % issuenumOG
                elif 'special' in issuenzb['ReleaseComicName'].lower():
                    series = issuenzb['ReleaseComicName']
                    dispiss = '#%s' % issuenumOG
                else:
                    dispiss = '#%s' % issuenumOG
                updatetable = 'annuals'
            logger.fdebug('[%s][annchk:%s] issue to update: %s' % (series, annchk, dispiss))

            #new method for updating status after pp
            if os.path.isfile(dst):
                ctrlVal = {"IssueID":     issueid}
                newVal = {"Status":       "Downloaded",
                          "Location":     os.path.basename(dst)}
                logger.fdebug('writing: %s -- %s' % (newVal, ctrlVal))
                myDB.upsert(updatetable, newVal, ctrlVal)

            # story-arc handling runs only for items that carry an IssueArcID (manual-list entries for arc issues)
            if isinstance(ml, dict) and 'IssueArcID' in ml:
                try:
                    logger.info('Watchlist Story Arc match detected.')
                    logger.info(ml)
                    arcsforever = myDB.select('SELECT * FROM storyarcs where ComicID=? AND IssueID=?', [ml['ComicID'], ml['IssueID']])
                    if not arcsforever:
                        # reverse lookup the issuearcid to get the issueid and check the table for multiple occurances across multiple arcs
                        id_arcsforever = myDB.selectone('SELECT IssueID FROM storyarcs WHERE IssueArcID=? AND ComicID=?', [ml['IssueArcID'], ml['ComicID']]).fetchone()
                        if not id_arcsforever:
                            logger.warn('Unable to locate IssueID within givin Story Arc. Ensure everything is up-to-date (refreshed) for the Arc.')
                        else:
                            arcsforever = myDB.select('SELECT * FROM storyarcs WHERE IssueID=?', [id_arcsforever[0]])

                    for arcinfo in arcsforever:
                        if mylar.CONFIG.COPY2ARCDIR is True:
                            if arcinfo['Publisher'] is None:
                                arcpub = arcinfo['IssuePublisher']
                            else:
                                arcpub = arcinfo['Publisher']

                            grdst = helpers.arcformat(arcinfo['StoryArc'], helpers.spantheyears(arcinfo['StoryArcID']), arcpub)
                            logger.info('grdst:' + grdst)
                            checkdirectory = filechecker.validateAndCreateDirectory(grdst, True, module=module)
                            if not checkdirectory:
                                logger.warn('%s Error trying to validate/create story-arc directory %s - skipping this item.' % (module, grdst))
                                self.failed_files += 1
                                continue

                            if mylar.CONFIG.READ2FILENAME:
                                logger.fdebug('%s readingorder#: %s' % (module, arcinfo['ReadingOrder']))
                                if int(arcinfo['ReadingOrder']) < 10: readord = "00" + str(arcinfo['ReadingOrder'])
                                elif int(arcinfo['ReadingOrder']) >= 10 and int(arcinfo['ReadingOrder']) <= 99: readord = "0" + str(arcinfo['ReadingOrder'])
                                else: readord = str(arcinfo['ReadingOrder'])
                                dfilename = str(readord) + "-" + os.path.split(dst)[1]
                            else:
                                dfilename = os.path.split(dst)[1]

                            grab_dst = os.path.join(grdst, dfilename)

                            logger.fdebug('%s Destination Path : %s' % (module, grab_dst))
                            grab_src = dst
                            logger.fdebug('%s Source Path : %s' % (module, grab_src))
                            logger.info('%s[%s] %s into directory: %s' % (module, mylar.CONFIG.ARC_FILEOPS.upper(), dst, grab_dst))

                            try:
                                #need to ensure that src is pointing to the series in order to do a soft/hard-link properly
                                checkspace = helpers.get_free_space(grdst)
                                if checkspace is False:
                                    raise OSError
                                fileoperation = helpers.file_ops(grab_src, grab_dst, arc=True)
                                if not fileoperation:
                                    raise OSError
                            except Exception as e:
                                logger.error('%s Failed to %s %s into story-arc folder: %s - skipping this arc.' % (module, mylar.CONFIG.ARC_FILEOPS, grab_src, e))
                                continue
                        else:
                            grab_dst = dst

                        #delete entry from nzblog table in case it was forced via the Story Arc Page
                        IssArcID = 'S' + str(arcinfo['IssueArcID'])
                        myDB.action('DELETE from nzblog WHERE IssueID=? AND SARC=?', [IssArcID,arcinfo['StoryArc']])

                        logger.fdebug('%s IssueArcID: %s' % (module, ml['IssueArcID']))
                        ctrlVal = {"IssueArcID":  arcinfo['IssueArcID']}
                        newVal = {"Status":       "Downloaded",
                                  "Location":     grab_dst}
                        logger.fdebug('writing: %s -- %s' % (newVal, ctrlVal))
                        myDB.upsert("storyarcs", newVal, ctrlVal)
                        logger.fdebug('%s [%s] Post-Processing completed for: %s' % (module, arcinfo['StoryArc'], grab_dst))

                except Exception as e:
                    logger.error('error encountered: %s' % e)

            if mylar.CONFIG.WEEKFOLDER or mylar.CONFIG.SEND2READ:
                #mylar.CONFIG.WEEKFOLDER = will *copy* the post-processed file to the weeklypull list folder for the given week.
                #mylar.CONFIG.SEND2READ = will add the post-processed file to the readinglits
                weeklypull.weekly_check(comicid, issuenum, file=(nfilename +ext), path=dst, module=module, issueid=issueid)

            # retrieve/create the corresponding comic objects
            if mylar.CONFIG.ENABLE_EXTRA_SCRIPTS:
                folderp = dst #folder location after move/rename
                nzbn = self.nzb_name #original nzb name
                filen = nfilename + ext #new filename
                #name, comicyear, comicid , issueid, issueyear, issue, publisher
                #create the dic and send it.
                seriesmeta = []
                seriesmetadata = {}
                seriesmeta.append({
                            'name':                 series,
                            'comicyear':            seriesyear,
                            'comicid':              comicid,
                            'issueid':              issueid,
                            'issueyear':            issueyear,
                            'issue':                issuenum,
                            'publisher':            publisher
                            })
                seriesmetadata['seriesmeta'] = seriesmeta
                self._run_extra_scripts(nzbn, self.nzb_folder, filen, folderp, seriesmetadata)

            #if ml is not None:
            #    #we only need to return self.log if it's a manual run and it's not a snatched torrent
            #    #manual run + not snatched torrent (or normal manual-run)
            #    logger.info(module + ' Post-Processing completed for: ' + series + ' ' + dispiss)
            #    self._log(u"Post Processing SUCCESSFUL! ")
            #    self.valreturn.append({"self.log": self.log,
            #                           "mode": 'stop',
            #                           "issueid": issueid,
            #                           "comicid": comicid})
            #    #if self.apicall is True:
            #    self.sendnotify(series, issueyear, dispiss, annchk, module)
            #    return self.queue.put(self.valreturn)

            # If using Pushover with image enabled, Telegram with image enabled, or Discord, extract the first image in the file for the notification
            if any([all([mylar.CONFIG.PUSHOVER_IMAGE, mylar.CONFIG.PUSHOVER_ENABLED]), all([mylar.CONFIG.TELEGRAM_IMAGE, mylar.CONFIG.TELEGRAM_ENABLED]), mylar.CONFIG.DISCORD_ENABLED, mylar.CONFIG.GOTIFY_ENABLED, mylar.CONFIG.MATTERMOST_ENABLED ]):
                try:
                    get_cover = getimage.extract_image(dst, single=True, imquality='notif')
                    imageFile = get_cover['ComicImage']
                except Exception as e:
                    logger.info('[WARNING] Could not extract image from download in order to send notification')
                    imageFile = None #issuenzb['ImageURL']
                    #logger.info('image location used is : %s' % imageFile)
            else:
                imageFile = None
            self.sendnotify(series, issueyear, dispiss, annchk, module, imageFile, issueid)

            logger.info('%s Post-Processing completed for: %s %s' % (module, series, dispiss))
            self._log("Post Processing SUCCESSFUL! ")

            self.valreturn.append({"self.log": self.log,
                                   "mode": 'stop',
                                   "issueid": issueid,
                                   "comicid": comicid})

            return self.queue.put(self.valreturn)


    def sendnotify(self, series, issueyear, issuenumOG, annchk, module, imageFile, issueid=None):

        if issuenumOG is not None:
            if '#' not in issuenumOG:
                issuenumOG = '#%s' % issuenumOG

        if issueyear is not None:
            if issuenumOG is not None:
                prline = '%s (%s) %s' % (series, issueyear, issuenumOG)
            else:
                prline = '%s (%s)' % (series, issueyear)
        else:
            if issuenumOG is not None:
                prline = '%s %s' % (series, issuenumOG)
            else:
                prline = '%s' % (series)
        prline2 = 'Mylar has downloaded and post-processed: ' + prline

        try:
            if mylar.CONFIG.PROWL_ENABLED:
                pushmessage = prline
                prowl = notifiers.PROWL()
                prowl.notify(pushmessage, "Download and Postprocessing completed", module=module)

            if mylar.CONFIG.PUSHOVER_ENABLED:
                pushover = notifiers.PUSHOVER()
                pushover.notify(prline, prline2, module=module, imageFile=imageFile)

            if mylar.CONFIG.BOXCAR_ENABLED:
                boxcar = notifiers.BOXCAR()
                boxcar.notify(prline=prline, prline2=prline2, module=module)

            if mylar.CONFIG.PUSHBULLET_ENABLED:
                pushbullet = notifiers.PUSHBULLET()
                pushbullet.notify(prline=prline, prline2=prline2, module=module)

            if mylar.CONFIG.TELEGRAM_ENABLED:
                telegram = notifiers.TELEGRAM()
                telegram.notify(prline2, imageFile)

            if mylar.CONFIG.SLACK_ENABLED:
                slack = notifiers.SLACK()
                slack.notify("Download and Postprocessing completed", prline2, module=module)

            if mylar.CONFIG.MATTERMOST_ENABLED:
                mattermost = notifiers.MATTERMOST()
                metadata = { 'series':series, 'issue': issuenumOG, 'year': issueyear }
                mattermost.notify("Downloading and Postprocessing completed", prline2, metadata=metadata, imageFile=imageFile, module=module)

            if mylar.CONFIG.DISCORD_ENABLED:
                discord = notifiers.DISCORD()
                discord.notify("Download and Postprocessing completed", prline2, module=module, imageFile=imageFile)

            if mylar.CONFIG.EMAIL_ENABLED and mylar.CONFIG.EMAIL_ONPOST:
                logger.info("Sending email notification")
                email = notifiers.EMAIL()
                email.notify(prline2, "Mylar notification - Processed", module=module)

            if mylar.CONFIG.GOTIFY_ENABLED:
                gotify = notifiers.GOTIFY()
                metadata = { 'series':series, 'issue': issuenumOG, 'year': issueyear, 'issueid': issueid }
                gotify.notify("Download and Postprocessing completed", prline2, module=module, imageFile=imageFile, metadata=metadata)
        except Exception as e:
            logger.warn('[NOTIFICATION] Unable to send notification: %s' % e)

        return

class FolderCheck():

    def __init__(self):
        import queue
        from . import PostProcessor, logger

        self.module = '[FOLDER-CHECK]'
        self.queue = queue.Queue()

    def run(self):
        if mylar.IMPORTLOCK:
            logger.info('There is an import currently running. In order to ensure successful import - deferring this until the import is finished.')
            return
        #monitor a selected folder for 'snatched' files that haven't been processed
        #junk the queue as it's not needed for folder monitoring, but needed for post-processing to run without error.
        if mylar.CONFIG.CHECK_FOLDER is None:
            logger.warn('%s Unable to initialise folder monitor properly - you need to specify a folder to monitor first' % self.module)
            mylar.SCHED.pause_job('monitor')
            mylar.MONITOR_STATUS = 'Paused'
            helpers.job_management(write=True)
        else:
            # Hold the post-processing lock for the whole check. Only checking it let a slow check overlap the
            # next scheduled one (or an API/DDL run): both then processed the same files at once and their
            # moves collided.
            if not _acquire_apilock():
                logger.info('%s Unable to initiate folder monitor as another process is currently using it or using post-processing.' % self.module)
                return {'status': 'IN PROGRESS'}
            try:
                helpers.job_management(write=True, job='Folder Monitor', current_run=helpers.utctimestamp(), status='Running')
                mylar.MONITOR_STATUS = 'Running'
                logger.info('%s Checking folder %s for newly snatched downloads' % (self.module, mylar.CONFIG.CHECK_FOLDER))
                PostProcess = PostProcessor('Manual Run', mylar.CONFIG.CHECK_FOLDER, queue=self.queue)
                PostProcess.Process()
                logger.info('%s Finished checking for newly snatched downloads' % self.module)
            finally:
                mylar.APILOCK = False
                helpers.job_management(write=True, job='Folder Monitor', last_run_completed=helpers.utctimestamp(), status='Waiting')
