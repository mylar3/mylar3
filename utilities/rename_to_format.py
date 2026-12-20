#!/usr/bin/env python3
"""Rename library files that don't follow Mylar's file naming format, and update the issues to match.

For every issue that has a file, the name it should have is worked out by
Mylar's own renamer (helpers.rename_param, the same code post-processing and
the "Rename files" action use), from the settings in config.ini. The file is
renamed in its folder and the issue's Location updated. Unlike the "Rename
files" action, no series rescan is run, so no other issue changes.

Also handled:
  * relink: the old name is gone but a file has the new name - only the issue is updated
  * duplicate: a copy tagged for this issue already has the new name and the old
    file is an untagged copy - reported, or with --remove-duplicates the old file
    is deleted and the issue pointed at the tagged copy
Skipped and reported, never overwritten:
  * no file under the old or the new name
  * another file, or another issue, already has the new name

Run with Mylar's Python (it needs Mylar's packages); Mylar may keep running.

    python3 utilities/rename_to_format.py          # dry run
    python3 utilities/rename_to_format.py --run

A copy of mylar.db is put in backup/ first, and each rename is appended to a CSV report.
"""
import argparse
import configparser
import csv
import datetime
import os
import re
import sqlite3
import sys
import tempfile
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(1, os.path.join(REPO, 'lib'))


def load_mylar(snapshot):
    """Mylar's config values and renamer, reading a snapshot of the database.

    Only the config values are loaded: Config.read() would also run configure(),
    whose start-up cache clean-up would delete files the running Mylar is using.
    """
    import mylar
    from mylar import config, helpers
    mylar.DATA_DIR = mylar.PROG_DIR = REPO
    mylar.DB_FILE = snapshot
    mylar.LOG_LEVEL = 0
    cfg = config.Config(os.path.join(REPO, 'config.ini'))
    cfg.config_vals()
    mylar.CONFIG = cfg
    return helpers.rename_param


def backup_folder(db_path):
    """backup/ next to mylar.db (Mylar's own backup folder), created if needed."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backup')
    os.makedirs(folder, exist_ok=True)
    return folder


def snapshot_db(db_path, dest):
    src, out = sqlite3.connect(db_path), sqlite3.connect(dest)
    with out:
        src.backup(out)
    src.close()
    out.close()
    return dest


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def new_name(rename_param, r):
    old = r['Location']
    args = dict(comicyear=r['ComicYear'], issueid=r['IssueID'])
    stem, ext = os.path.splitext(old)
    if ext.lower() not in ('.cbz', '.cbr', '.cb7'):
        # Mylar's renamer only knows comic archives (it fails on .pdf): name it as a .cbz, keep the extension
        return os.path.splitext(rename_param(r['ComicID'], r['ComicName'], r['Issue_Number'], stem + '.cbz', **args)['nfilename'])[0] + ext
    return rename_param(r['ComicID'], r['ComicName'], r['Issue_Number'], old, **args)['nfilename']


def comicinfo(path):
    """(page count, IssueID in ComicInfo.xml or None), or None if the file can't be read as a zip."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            pages = sum(1 for n in names if n.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif')))
            # the top-level ComicInfo.xml is the one readers use; scene releases may carry an old one in a subfolder
            infos = sorted((n for n in names if os.path.basename(n).lower() == 'comicinfo.xml'), key=lambda n: n.count('/'))
            xml = infos[0] if infos else None
            text = z.read(xml).decode('utf-8', 'ignore') if xml else ''
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    m = re.search(r'Issue ID (\d+)\]|/4000-(\d+)/', text)
    return pages, (m.group(1) or m.group(2)) if m else None


def tagged_copy_of(src, dst, issueid):
    """True if dst is the same issue as src, tagged for this issue, while src is not."""
    a, b = comicinfo(src), comicinfo(dst)
    return a is not None and b is not None and a[0] == b[0] and b[1] == issueid and a[1] != issueid


def plan(db, rename_param):
    rows = db.execute('SELECT i.IssueID, i.ComicID, i.Issue_Number, i.Location, c.ComicName, c.ComicYear, c.ComicLocation'
                      ' FROM issues i JOIN comics c ON c.ComicID = i.ComicID'
                      " WHERE i.Location IS NOT NULL AND i.Location != ''"
                      ' ORDER BY c.ComicLocation, i.Location').fetchall()
    claimed = {(r['ComicLocation'], r['Location'].lower()): r['IssueID'] for r in rows}
    targets = {}
    for r in rows:
        folder, old = r['ComicLocation'], r['Location']
        src = os.path.join(folder, old)
        try:
            new = new_name(rename_param, r)
        except Exception as e:
            yield r, None, 'error', 'Mylar could not work out a name: %s' % e
            continue
        if new == old:
            continue
        dst = os.path.join(folder, new)
        owner = claimed.get((folder, new.lower()), r['IssueID'])
        if owner != r['IssueID'] or targets.get(dst.lower(), r['IssueID']) != r['IssueID']:
            yield r, new, 'clash', 'another issue uses that name'
            continue
        if not os.path.isfile(src):
            if os.path.isfile(dst):
                targets[dst.lower()] = r['IssueID']
                yield r, new, 'relink', 'already renamed on disk'
            else:
                yield r, new, 'missing', 'no file under the old or the new name'
            continue
        # a name that differs only in case is the same file on a case-insensitive volume
        if os.path.exists(dst) and not same_file(src, dst):
            if tagged_copy_of(src, dst, r['IssueID']):
                targets[dst.lower()] = r['IssueID']
                yield r, new, 'duplicate', 'a tagged copy already has the new name; the old file is an untagged duplicate'
            else:
                yield r, new, 'clash', 'another file already has that name'
            continue
        targets[dst.lower()] = r['IssueID']
        yield r, new, 'rename', ''


def rename(src, dst):
    if src.lower() == dst.lower():
        # case-only change: go through a temporary name so case-insensitive volumes pick it up
        tmp = src + '.renaming'
        os.rename(src, tmp)
        os.rename(tmp, dst)
    else:
        os.rename(src, dst)


def default_report(db_path, config_path=None):
    """rename-report.csv in Mylar's log_dir (from config.ini), or in logs/ next to mylar.db."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path or os.path.join(REPO, 'config.ini'))
    folder = None
    for section in cp.sections():
        if cp.has_option(section, 'log_dir'):
            folder = cp.get(section, 'log_dir').strip()
            break
    if folder in (None, '', 'None'):
        folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'logs')
    return os.path.join(folder, 'rename-report.csv')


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
    ap.add_argument('--run', action='store_true', help='rename the files (without it, only lists them)')
    ap.add_argument('--remove-duplicates', action='store_true',
                    help='where a tagged copy already has the new name, delete the untagged old file and use the copy')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--report', help="CSV report (default: rename-report.csv in Mylar's log_dir)")
    a = ap.parse_args()
    if not os.path.isfile(a.db) or os.path.getsize(a.db) == 0:
        ap.error('no mylar.db at %s - pass --db for your Mylar install' % a.db)
    a.report = a.report or default_report(a.db)

    with tempfile.TemporaryDirectory() as tmp:
        rename_param = load_mylar(snapshot_db(a.db, os.path.join(tmp, 'snapshot.db')))
        db = sqlite3.connect(a.db, timeout=60)
        db.row_factory = sqlite3.Row
        actions = list(plan(db, rename_param))

    if a.run:
        # opened before the backup, so a bad report path stops here
        fh, out = open_report(a.report, ['time', 'result', 'IssueID', 'folder', 'old name', 'new name', 'detail'])
        backup = os.path.join(backup_folder(a.db), 'mylar.db.before-rename-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        print('Database backed up to %s' % snapshot_db(a.db, backup))

    counts = {}
    for r, new, result, detail in actions:
        src, dst = os.path.join(r['ComicLocation'], r['Location']), os.path.join(r['ComicLocation'], new or '')
        if a.run and (result in ('rename', 'relink') or (result == 'duplicate' and a.remove_duplicates)):
            try:
                if result == 'rename':
                    rename(src, dst)
                elif result == 'duplicate':
                    os.remove(src)
                db.execute('UPDATE issues SET Location=?, ComicSize=? WHERE IssueID=?', [new, os.path.getsize(dst), r['IssueID']])
                db.commit()
                result = {'rename': 'renamed', 'relink': 'relinked', 'duplicate': 'deduped'}[result]
            except OSError as e:
                result, detail = 'failed', str(e)
        counts[result] = counts.get(result, 0) + 1
        print('%-8s %s/%s -> %s %s' % (result, os.path.basename(r['ComicLocation']), r['Location'], new, detail))
        if a.run:
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), result, r['IssueID'],
                          r['ComicLocation'], r['Location'], new or '', detail])
            fh.flush()

    print(', '.join('%s %d' % kv for kv in sorted(counts.items())) or 'Every file already follows the format.')
    print('Report: %s' % a.report if a.run else 'Dry run - nothing changed. Add --run to apply.')


if __name__ == '__main__':
    main()
