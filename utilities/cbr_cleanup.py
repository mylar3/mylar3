#!/usr/bin/env python3
"""Tidy the issues that still point at a .cbr after cbr2cbz.py.

  * The .cbr is gone but a .cbz of the issue is in the series folder: point
    the issue at the .cbz (same name, or the only unclaimed .cbz with that
    issue number) and mark it Downloaded (an Archived issue stays Archived).
  * The .cbr is corrupt (zero-filled, or fails an archive test): delete it,
    then treat the issue as having no file.
  * No file at all: clear its Location and mark it Wanted, so Mylar's
    scheduled search looks for it.

Issues whose .cbr is present and readable are left for cbr2cbz.py.

    python3 utilities/cbr_cleanup.py          # dry run
    python3 utilities/cbr_cleanup.py --run

A copy of mylar.db is put in backup/ first, and each change is appended to a CSV report.
"""
import argparse
import configparser
import csv
import datetime
import os
import re
import sqlite3
import subprocess

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE_SIGNATURES = (b'Rar!', b'PK', b'7z\xbc\xaf')


def archive_ok(path):
    """True if the archive can be read end to end; False if it is zero-filled or fails a test."""
    with open(path, 'rb') as fh:
        head = fh.read(8)
    if not head.startswith(ARCHIVE_SIGNATURES):
        return False
    cmd = ['unrar', 't', '-inul', path] if head.startswith(b'Rar!') else ['7z', 't', path]
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def find_cbz(db, row):
    """The .cbz for this issue in its series folder, if one exists that no other issue claims."""
    folder = row['ComicLocation']
    if not os.path.isdir(folder):
        return None
    same = os.path.splitext(row['Location'])[0] + '.cbz'
    candidates = [same] if os.path.isfile(os.path.join(folder, same)) else []
    if not candidates:
        num = re.escape((row['Issue_Number'] or '').lstrip('0') or '0')
        pat = re.compile(r'(?:^|[\s#])0*%s(?=[\s.(])' % num, re.I)
        candidates = [f for f in os.listdir(folder) if f.lower().endswith('.cbz') and pat.search(f)]
    free = [f for f in candidates
            if not db.execute('SELECT 1 FROM issues WHERE ComicID=? AND Location=? AND IssueID!=?',
                              [row['ComicID'], f, row['IssueID']]).fetchone()]
    return free[0] if len(free) == 1 else None


def plan(db):
    rows = db.execute("SELECT i.IssueID, i.ComicID, i.ComicName, i.Issue_Number, i.Location, i.Status, c.ComicLocation"
                      " FROM issues i JOIN comics c ON c.ComicID = i.ComicID"
                      " WHERE lower(i.Location) LIKE '%.cbr' ORDER BY c.ComicLocation, i.Location").fetchall()
    for r in rows:
        cbr = os.path.join(r['ComicLocation'], r['Location'])
        delete = None
        if os.path.isfile(cbr):
            if archive_ok(cbr):
                continue
            delete = cbr
        cbz = find_cbz(db, r)
        if cbz:
            status = r['Status'] if r['Status'] == 'Archived' else 'Downloaded'
            yield r, delete, 'link', cbz, status
        else:
            yield r, delete, 'want', None, 'Wanted'


def backup_folder(db_path):
    """backup/ next to mylar.db (Mylar's own backup folder), created if needed."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backup')
    os.makedirs(folder, exist_ok=True)
    return folder


def backup_db(db_path):
    dest = os.path.join(backup_folder(db_path), 'mylar.db.before-cbr-cleanup-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    src, out = sqlite3.connect(db_path), sqlite3.connect(dest)
    with out:
        src.backup(out)
    src.close()
    out.close()
    return dest


def default_report(db_path, config_path=None):
    """cbr-cleanup-report.csv in Mylar's log_dir (from config.ini), or in logs/ next to mylar.db."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path or os.path.join(REPO, 'config.ini'))
    folder = None
    for section in cp.sections():
        if cp.has_option(section, 'log_dir'):
            folder = cp.get(section, 'log_dir').strip()
            break
    if folder in (None, '', 'None'):
        folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'logs')
    return os.path.join(folder, 'cbr-cleanup-report.csv')


def open_report(path, header):
    """The CSV report opened for appending (folder created, header on a new file): (file, writer)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    new_report = not os.path.exists(path)
    fh = open(path, 'a', newline='')
    out = csv.writer(fh)
    if new_report:
        out.writerow(header)
    return fh, out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--run', action='store_true', help='make the changes (without it, only lists them)')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--report', help="CSV report (default: cbr-cleanup-report.csv in Mylar's log_dir)")
    a = ap.parse_args()
    if not os.path.isfile(a.db) or os.path.getsize(a.db) == 0:
        ap.error('no mylar.db at %s - pass --db for your Mylar install' % a.db)
    a.report = a.report or default_report(a.db)

    db = sqlite3.connect(a.db, timeout=60)
    db.row_factory = sqlite3.Row
    actions = list(plan(db))
    if a.run:
        # opened before the backup, so a bad report path stops here
        fh, out = open_report(a.report, ['time', 'action', 'IssueID', 'series', 'issue', 'old status', 'new status',
                                         'old file', 'new file', 'deleted'])
        print('Database backed up to %s' % backup_db(a.db))

    counts = {}
    for r, delete, action, cbz, status in actions:
        key = ('corrupt, ' if delete else '') + action
        counts[key] = counts.get(key, 0) + 1
        print('%-6s %-7s %s #%s  %s -> %s%s' % (action, 'DELETE' if delete else '', r['ComicName'], r['Issue_Number'],
                                                r['Status'], status, ('  [%s]' % cbz) if cbz else ''))
        if not a.run:
            continue
        if delete:
            os.remove(delete)
        if action == 'link':
            size = os.path.getsize(os.path.join(r['ComicLocation'], cbz))
            db.execute('UPDATE issues SET Location=?, ComicSize=?, Status=? WHERE IssueID=?', [cbz, size, status, r['IssueID']])
        else:
            db.execute('UPDATE issues SET Location=NULL, ComicSize=NULL, Status=? WHERE IssueID=?', [status, r['IssueID']])
        db.commit()
        out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), action, r['IssueID'], r['ComicName'],
                      r['Issue_Number'], r['Status'], status, r['Location'], cbz or '', delete or ''])
        fh.flush()

    print(', '.join('%s %d' % kv for kv in sorted(counts.items())) or 'Nothing to do.')
    print('Report: %s' % a.report if a.run else 'Dry run - nothing changed. Add --run to apply.')


if __name__ == '__main__':
    main()
