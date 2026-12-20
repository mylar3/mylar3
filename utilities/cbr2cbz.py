#!/usr/bin/env python3
"""Convert the library's CBRs to tagged CBZs and point Mylar's issues at them.

Each issue whose file is a .cbr goes through Mylar's own manual meta-tagging
(the "tag issue" action in the web UI). That copies the file to cache/, has
ComicTagger convert it to a zip and tag it from ComicVine by its IssueID,
puts the .cbz in the series folder and removes the .cbr. This script then
updates the issue's Location and ComicSize to the new file. Nothing else is
changed: status, history and the series' file counts stay as they were, and
no rescan is run.

Mylar must be running, with web authentication off (the default here).
That costs a ComicVine API call or more per issue.

With --local, no ComicVine call is made and Mylar need not be running: the
archive is unpacked here (unrar for RAR, 7z for 7-Zip), repacked as a zip and
checked, the issue pointed at the .cbz and the .cbr removed. The .cbz is then
tagged from what mylar.db already knows, the way utilities/tag_from_db.py does.

    python3 utilities/cbr2cbz.py              # dry run: lists what would be done
    python3 utilities/cbr2cbz.py --run --limit 5
    python3 utilities/cbr2cbz.py --run
    python3 utilities/cbr2cbz.py --local --run

A copy of mylar.db is put in backup/ before anything is changed, and each result is
appended to a CSV report.
"""
import argparse
import configparser
import csv
import datetime
import errno
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE_SIGNATURES = (b'Rar!', b'PK', b'7z\xbc\xaf')
PAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp')


def cbr_issues(db, comicid=None):
    sql = ("SELECT i.IssueID, i.ComicID, i.ComicName, i.Issue_Number, i.Location, i.Status, c.ComicLocation"
           " FROM issues i JOIN comics c ON c.ComicID = i.ComicID"
           " WHERE lower(i.Location) LIKE '%.cbr'")
    args = []
    if comicid:
        sql += ' AND i.ComicID = ?'
        args.append(comicid)
    return db.execute(sql + ' ORDER BY c.ComicLocation, i.Location', args).fetchall()


def cbz_name(location):
    return os.path.splitext(location)[0] + '.cbz'


def has_comicinfo(path):
    try:
        with zipfile.ZipFile(path) as z:
            return any(os.path.basename(n).lower() == 'comicinfo.xml' for n in z.namelist())
    except (zipfile.BadZipFile, OSError):
        return False


def set_location(db, issueid, location, size):
    db.execute('UPDATE issues SET Location = ?, ComicSize = ? WHERE IssueID = ?', [location, size, issueid])
    db.commit()


def tag(mylar_url, issueid, comicid):
    # group=True stops Mylar rescanning the whole series after each issue
    qs = urllib.parse.urlencode({'issueid': issueid, 'comicid': comicid, 'group': 'True'})
    with urllib.request.urlopen('%s/manual_metatag?%s' % (mylar_url.rstrip('/'), qs), timeout=1800) as r:
        r.read()


def backup_folder(db_path):
    """backup/ next to mylar.db (Mylar's own backup folder), created if needed."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backup')
    os.makedirs(folder, exist_ok=True)
    return folder


def backup_db(db_path):
    dest = os.path.join(backup_folder(db_path), 'mylar.db.before-cbr2cbz-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    src = sqlite3.connect(db_path)
    out = sqlite3.connect(dest)
    with out:
        src.backup(out)
    out.close()
    src.close()
    return dest


def convert(db, row, mylar_url):
    """Returns (result, detail). The .cbr is only ever removed by Mylar, after the .cbz is in place."""
    folder = row['ComicLocation']
    cbr = os.path.join(folder, row['Location'])
    new_location = cbz_name(row['Location'])
    cbz = os.path.join(folder, new_location)

    if not os.path.isfile(cbr):
        return 'missing', 'file not on disk: %s' % cbr
    if os.path.exists(cbz):
        return 'skipped', 'a .cbz of the same name already exists: %s' % cbz
    with open(cbr, 'rb') as fh:
        if not fh.read(8).startswith(ARCHIVE_SIGNATURES):
            return 'corrupt', 'not a rar, zip or 7z archive (e.g. zero-filled) - left alone'

    if zipfile.is_zipfile(cbr):
        # a zip with the wrong extension: Mylar would tag it but keep the .cbr name, so rename it first
        os.rename(cbr, cbz)
        set_location(db, row['IssueID'], new_location, os.path.getsize(cbz))
        renamed = True
    else:
        renamed = False

    try:
        tag(mylar_url, row['IssueID'], row['ComicID'])
    except Exception as e:
        if not renamed:
            return 'failed', 'Mylar request failed: %s' % e

    if not os.path.isfile(cbz):
        return 'failed', 'no .cbz was produced (corrupt archive or tagging error - see mylar.log); the .cbr is untouched'
    if not zipfile.is_zipfile(cbz):
        return 'failed', 'the .cbz is not a valid zip: %s' % cbz
    if os.path.exists(cbr):
        return 'failed', 'both the .cbr and the .cbz exist; the database still points at the .cbr'

    set_location(db, row['IssueID'], new_location, os.path.getsize(cbz))
    if not has_comicinfo(cbz):
        return 'untagged', 'converted, but has no ComicInfo.xml (tagging failed - see mylar.log)'
    return 'converted', 'renamed zip, then tagged' if renamed else 'converted and tagged'


def unpack(archive, dest):
    """Unpack a RAR (with unrar, which reads RAR5 - p7zip's 7z does not) or 7-Zip archive into dest.
    Returns None, or why it failed."""
    with open(archive, 'rb') as fh:
        is_rar = fh.read(4) == b'Rar!'
    cmd = ['unrar', 'x', '-o+', '-inul', archive, dest + os.sep] if is_rar else ['7z', 'x', '-y', '-o' + dest, archive]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return '%s is not installed' % cmd[0]
    if p.returncode != 0:
        lines = (p.stderr or p.stdout or '').strip().splitlines()
        return lines[-1][:150] if lines else '%s exited with %d' % (cmd[0], p.returncode)
    return None


def repack(src_dir, cbz):
    """Zip every file under src_dir into cbz (stored: the pages are already compressed). Returns the page count."""
    members = sorted(os.path.relpath(os.path.join(d, f), src_dir) for d, _, files in os.walk(src_dir)
                     for f in files if not f.startswith('.') and '__MACOSX' not in d)
    pages = sum(1 for m in members if m.lower().endswith(PAGE_EXTENSIONS))
    if not pages:
        return 0
    with zipfile.ZipFile(cbz, 'w', zipfile.ZIP_STORED) as z:
        for m in members:
            z.write(os.path.join(src_dir, m), m)
    return pages


def tag_from_db(db, issueid, comicid):
    """Tag the issue's .cbz from mylar.db with utilities/tag_from_db.py. Returns True if it was tagged."""
    spec = importlib.util.spec_from_file_location('tag_from_db', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tag_from_db.py'))
    tfd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tfd)
    row = next((r for r in tfd.issues(db, [comicid]) if r['IssueID'] == issueid), None)
    if row is None:
        return False
    result, _, name, raw = tfd.plan(row)
    if result not in ('new', 'merge'):
        return result == 'tagged'
    path = os.path.join(row['ComicLocation'], row['Location'])
    tfd.write(path, name, tfd.build(raw, row, tfd.notes_format(os.path.join(REPO, 'config.ini'))))
    db.execute('UPDATE issues SET ComicSize = ? WHERE IssueID = ?', [os.path.getsize(path), issueid])
    db.commit()
    return True


def convert_local(db, row, workdir=None):
    """Convert without Mylar or ComicVine. Returns (result, detail). The .cbr is removed only once
    the checked .cbz is in place and the issue points at it."""
    folder = row['ComicLocation']
    cbr = os.path.join(folder, row['Location'])
    new_location = cbz_name(row['Location'])
    cbz = os.path.join(folder, new_location)

    if not os.path.isfile(cbr):
        return 'missing', 'file not on disk: %s' % cbr
    if os.path.exists(cbz):
        return 'skipped', 'a .cbz of the same name already exists: %s' % cbz
    with open(cbr, 'rb') as fh:
        if not fh.read(8).startswith(ARCHIVE_SIGNATURES):
            return 'corrupt', 'not a rar, zip or 7z archive (e.g. zero-filled) - left alone'

    part = cbz + '.part'
    tmp = tempfile.mkdtemp(dir=workdir)
    try:
        if zipfile.is_zipfile(cbr):
            shutil.copyfile(cbr, part)     # a zip with the wrong extension
            how = 'renamed zip'
        else:
            why = unpack(cbr, tmp)
            if why:
                return 'corrupt', 'could not unpack: %s - left alone' % why
            if not repack(tmp, part):
                return 'corrupt', 'no pages inside - left alone'
            how = 'repacked'
        with zipfile.ZipFile(part) as z:
            if z.testzip() is not None or not any(n.lower().endswith(PAGE_EXTENSIONS) for n in z.namelist()):
                return 'failed', 'the new .cbz did not check out; the .cbr is untouched'
        os.rename(part, cbz)
        set_location(db, row['IssueID'], new_location, os.path.getsize(cbz))
        try:
            os.remove(cbr)
        except OSError as e:
            if e.errno != errno.EBUSY:
                raise
            os.rename(cbr, cbr + '.delete')     # the NAS keeps it open: delete it later
            how += ', old .cbr locked so renamed to .delete'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if os.path.exists(part):
            os.remove(part)

    try:
        tagged = tag_from_db(db, row['IssueID'], row['ComicID'])
    except Exception as e:
        return 'untagged', '%s, but tagging failed: %s' % (how, e)
    return ('converted', '%s and tagged from mylar.db' % how) if tagged else ('untagged', '%s, but not tagged' % how)


def stray_cbrs(library, known):
    for d, _, files in os.walk(library):
        for f in files:
            p = os.path.join(d, f)
            if f.lower().endswith('.cbr') and p not in known:
                yield p


def default_report(db_path, config_path=None):
    """cbr2cbz-report.csv in Mylar's log_dir (from config.ini), or in logs/ next to mylar.db."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path or os.path.join(REPO, 'config.ini'))
    folder = None
    for section in cp.sections():
        if cp.has_option(section, 'log_dir'):
            folder = cp.get(section, 'log_dir').strip()
            break
    if folder in (None, '', 'None'):
        folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'logs')
    return os.path.join(folder, 'cbr2cbz-report.csv')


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
    ap.add_argument('--run', action='store_true', help='convert the files (without it, only lists what would be done)')
    ap.add_argument('--limit', type=int, help='stop after this many conversions')
    ap.add_argument('--comic', help='only this ComicID')
    ap.add_argument('--local', action='store_true',
                    help='convert here and tag from mylar.db: no ComicVine calls, Mylar need not be running')
    ap.add_argument('--pause', type=float, default=5, help='seconds between issues, to spare the ComicVine API (default 5)')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--mylar-url', default='http://localhost:8090')
    ap.add_argument('--library', default='/Volumes/docker/komga/data', help='only used to list CBRs Mylar does not know about')
    ap.add_argument('--report', help="CSV report (default: cbr2cbz-report.csv in Mylar's log_dir)")
    a = ap.parse_args()
    if not os.path.isfile(a.db) or os.path.getsize(a.db) == 0:
        ap.error('no mylar.db at %s - pass --db for your Mylar install' % a.db)
    a.report = a.report or default_report(a.db)

    db = sqlite3.connect(a.db, timeout=60)
    db.row_factory = sqlite3.Row
    rows = cbr_issues(db, a.comic)
    present = [r for r in rows if os.path.isfile(os.path.join(r['ComicLocation'], r['Location']))]
    print('%d issues point at a .cbr; %d of those files exist.' % (len(rows), len(present)))

    if not a.run:
        for r in present[:a.limit] if a.limit else present:
            print('  would convert: %s' % os.path.join(r['ComicLocation'], r['Location']))
        if not a.comic:
            known = {os.path.join(r['ComicLocation'], r['Location']) for r in rows}
            strays = list(stray_cbrs(a.library, known))
            print('%d .cbr files in the library are not linked to any issue (left alone):' % len(strays))
            for p in strays:
                print('  ' + p)
        print('Dry run - nothing changed. Add --run to convert.')
        return

    if a.local:
        missing = [t for t in ('unrar', '7z') if shutil.which(t) is None]
        if missing:
            sys.exit('--local needs %s on the PATH' % ' and '.join(missing))
    else:
        try:
            urllib.request.urlopen(a.mylar_url, timeout=10).read()
        except Exception as e:
            sys.exit('Mylar is not reachable at %s: %s' % (a.mylar_url, e))
    # opened before the backup, so a bad report path stops here
    fh, out = open_report(a.report, ['time', 'result', 'IssueID', 'ComicID', 'series', 'issue', 'file', 'detail'])
    print('Database backed up to %s' % backup_db(a.db))

    counts = {}
    with fh:
        done = 0
        for r in rows:
            if a.limit and done >= a.limit:
                break
            result, detail = convert_local(db, r) if a.local else convert(db, r, a.mylar_url)
            counts[result] = counts.get(result, 0) + 1
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), result, r['IssueID'], r['ComicID'],
                          r['ComicName'], r['Issue_Number'], os.path.join(r['ComicLocation'], r['Location']), detail])
            fh.flush()
            print('%-9s %s #%s - %s' % (result, r['ComicName'], r['Issue_Number'], detail))
            if result not in ('missing', 'skipped', 'corrupt'):
                done += 1
                if not a.local:
                    time.sleep(a.pause)

    print('Done: ' + ', '.join('%s %d' % kv for kv in sorted(counts.items())))
    print('Report: %s' % a.report)


if __name__ == '__main__':
    main()
