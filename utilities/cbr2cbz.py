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

    python3 utilities/cbr2cbz.py              # dry run: lists what would be done
    python3 utilities/cbr2cbz.py --run --limit 5
    python3 utilities/cbr2cbz.py --run

A copy of mylar.db is put in backup/ before anything is changed, and each result is
appended to a CSV report.
"""
import argparse
import csv
import datetime
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE_SIGNATURES = (b'Rar!', b'PK', b'7z\xbc\xaf')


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


def backup_db(db_path):
    dest = os.path.join(REPO, 'backup', 'mylar.db.before-cbr2cbz-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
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


def stray_cbrs(library, known):
    for d, _, files in os.walk(library):
        for f in files:
            p = os.path.join(d, f)
            if f.lower().endswith('.cbr') and p not in known:
                yield p


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--run', action='store_true', help='convert the files (without it, only lists what would be done)')
    ap.add_argument('--limit', type=int, help='stop after this many conversions')
    ap.add_argument('--comic', help='only this ComicID')
    ap.add_argument('--pause', type=float, default=5, help='seconds between issues, to spare the ComicVine API (default 5)')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--mylar-url', default='http://localhost:8090')
    ap.add_argument('--library', default='/Volumes/docker/komga/data', help='only used to list CBRs Mylar does not know about')
    ap.add_argument('--report', default='/Applications/mylar3/logs/cbr2cbz-report.csv')
    a = ap.parse_args()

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

    try:
        urllib.request.urlopen(a.mylar_url, timeout=10).read()
    except Exception as e:
        sys.exit('Mylar is not reachable at %s: %s' % (a.mylar_url, e))
    print('Database backed up to %s' % backup_db(a.db))

    os.makedirs(os.path.dirname(a.report), exist_ok=True)
    new_report = not os.path.exists(a.report)
    counts = {}
    with open(a.report, 'a', newline='') as fh:
        out = csv.writer(fh)
        if new_report:
            out.writerow(['time', 'result', 'IssueID', 'ComicID', 'series', 'issue', 'file', 'detail'])
        done = 0
        for r in rows:
            if a.limit and done >= a.limit:
                break
            result, detail = convert(db, r, a.mylar_url)
            counts[result] = counts.get(result, 0) + 1
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), result, r['IssueID'], r['ComicID'],
                          r['ComicName'], r['Issue_Number'], os.path.join(r['ComicLocation'], r['Location']), detail])
            fh.flush()
            print('%-9s %s #%s - %s' % (result, r['ComicName'], r['Issue_Number'], detail))
            if result not in ('missing', 'skipped', 'corrupt'):
                done += 1
                time.sleep(a.pause)

    print('Done: ' + ', '.join('%s %d' % kv for kv in sorted(counts.items())))
    print('Report: %s' % a.report)


if __name__ == '__main__':
    main()
