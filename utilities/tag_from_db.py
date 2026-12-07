#!/usr/bin/env python3
"""Tag the library's CBZs that carry no ComicVine issue ID, from what mylar.db already knows.

Tagging through Mylar costs a ComicVine API call per file. Mylar's database already
holds the ComicVine data a basic tag needs: series, number, volume year, title, cover
date, publisher and the issue ID. This script writes those into each file's
ComicInfo.xml without any API calls.

  * A file with no ComicInfo.xml gets a new one.
  * A file with a retail tag (Comixology, Amazon) keeps its summary, credits and other
    fields. Series, Number, Volume, Title, Year, Month, Publisher and Web are set from
    the database, and the issue ID is added to Notes.
  * Files already tagged with an issue ID are left alone.
  * A file whose tag gives a different issue number from the database is skipped and
    reported: it may be linked to the wrong issue.

Each file is rewritten next to the original and checked (same entries, valid zip)
before it replaces it. A file the NAS has locked is skipped and reported. The issue's
ComicSize is updated; nothing else in the database changes. Mylar may keep running.

    python3 utilities/tag_from_db.py                  # dry run: lists what would be done
    python3 utilities/tag_from_db.py --comic 154415 --run
    python3 utilities/tag_from_db.py --run

A copy of mylar.db is put in backup/ first, and each result is appended to a CSV report.
"""
import argparse
import configparser
import csv
import datetime
import errno
import importlib.util
import os
import re
import sqlite3
import sys
import zipfile
import zlib
import xml.etree.ElementTree as ET

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the tag writer Mylar's post-processor uses, loaded on its own (no need to import all of Mylar)
_spec = importlib.util.spec_from_file_location('mylar_localtag', os.path.join(REPO, 'mylar', 'localtag.py'))
localtag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(localtag)
ID_RE = localtag.ID_RE
top_comicinfo = localtag.top_comicinfo
norm_number = localtag.norm_number
write = localtag.write


def issues(db, comicid=None):
    sql = ('SELECT i.IssueID, i.Issue_Number, i.IssueName, i.IssueDate, i.Location, c.ComicID, c.ComicName,'
           ' c.ComicYear, c.ComicPublisher, c.ComicLocation'
           ' FROM issues i JOIN comics c ON c.ComicID = i.ComicID'
           " WHERE lower(i.Location) LIKE '%.cbz'")
    args = []
    if comicid:
        sql += ' AND c.ComicID IN (%s)' % ','.join('?' * len(comicid))
        args += comicid
    return db.execute(sql + ' ORDER BY c.ComicLocation, i.Location', args).fetchall()








def build(raw, r, notes_format='Issue ID'):
    """The new ComicInfo.xml for issue row r, keeping what an existing tag (raw bytes or None) has."""
    row = dict(r)
    row['Series'] = r['ComicName']
    return localtag.build(raw, localtag.fields_from_row(row, volume=r['ComicYear']), notes_format)


def inspect(path):
    """(names, ComicInfo name or None, its bytes or None, IssueID in it or None, Number in it or None)."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        name = top_comicinfo(names)
        raw = z.read(name) if name else None
    text = raw.decode('utf-8', 'ignore') if raw else ''
    m = ID_RE.search(text)
    num = re.search(r'<(?:Number|Issue)>(.*?)</(?:Number|Issue)>', text, re.S)
    return names, name, raw, (m.group(1) or m.group(2)) if m else None, num.group(1) if num else None


def plan(r):
    """(result, detail, ComicInfo name, its bytes) for one issue row."""
    path = os.path.join(r['ComicLocation'], r['Location'])
    if not os.path.isfile(path):
        return 'missing', 'no file', None, None
    try:
        names, name, raw, tagid, num = inspect(path)
    except (zipfile.BadZipFile, OSError, KeyError) as e:
        return 'bad-zip', str(e), None, None
    if tagid:
        return 'tagged', tagid, None, None
    if num is not None and norm_number(num) != norm_number(r['Issue_Number']):
        return 'number-mismatch', 'tag says #%s, issue is #%s' % (num.strip(), r['Issue_Number']), None, None
    if raw:
        try:
            ET.fromstring(raw)
        except ET.ParseError as e:
            return 'bad-xml', str(e), None, None
    return ('merge' if raw else 'new'), '', name, raw




def notes_format(config_path):
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path)
    for section in cp.sections():
        if cp.has_option(section, 'ct_notes_format'):
            return cp.get(section, 'ct_notes_format').strip()
    return 'Issue ID'


def backup_db(db_path):
    dest = os.path.join(REPO, 'backup', 'mylar.db.before-tag-from-db-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    src, out = sqlite3.connect(db_path), sqlite3.connect(dest)
    with out:
        src.backup(out)
    out.close()
    src.close()
    return dest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--run', action='store_true', help='tag the files (without it, only lists what would be done)')
    ap.add_argument('--comic', action='append', help='only this ComicID (may be repeated)')
    ap.add_argument('--limit', type=int, help='stop after tagging this many files')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--config', default=os.path.join(REPO, 'config.ini'))
    ap.add_argument('--report', default='/Applications/mylar3/logs/tag-from-db-report.csv')
    a = ap.parse_args()

    db = sqlite3.connect(a.db, timeout=60)
    db.row_factory = sqlite3.Row
    fmt = notes_format(a.config)
    if a.run:
        print('Database backed up to %s' % backup_db(a.db))
        new_report = not os.path.exists(a.report)
        fh = open(a.report, 'a', newline='')
        out = csv.writer(fh)
        if new_report:
            out.writerow(['time', 'result', 'IssueID', 'file', 'detail'])

    counts, done = {}, 0
    for r in issues(db, a.comic):
        if a.limit is not None and done >= a.limit:
            break
        path = os.path.join(r['ComicLocation'], r['Location'])
        result, detail, name, raw = plan(r)
        if result == 'tagged':
            continue
        if result in ('merge', 'new') and a.run:
            try:
                xml = build(raw, r, fmt)
                try:
                    write(path, name, xml)
                except OSError as e:
                    if e.errno != errno.EBADF:
                        raise
                    write(path, name, xml)      # the SMB share drops a handle now and then: one retry
                db.execute('UPDATE issues SET ComicSize = ? WHERE IssueID = ?', [os.path.getsize(path), r['IssueID']])
                db.commit()
                result = 'tagged-' + result
                done += 1
            except OSError as e:
                result, detail = ('busy' if e.errno == errno.EBUSY else 'failed'), str(e)
            except (zipfile.BadZipFile, zlib.error, EOFError) as e:
                result, detail = 'bad-zip', 'corrupt archive, left as it was: %s' % e
        elif result in ('merge', 'new'):
            done += 1
        counts[result] = counts.get(result, 0) + 1
        print('%-16s %s/%s %s' % (result, os.path.basename(r['ComicLocation']), r['Location'], detail))
        if a.run:
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), result, r['IssueID'], path, detail])
            fh.flush()

    print(', '.join('%s %d' % kv for kv in sorted(counts.items())) or 'Nothing to tag.')
    print('Report: %s' % a.report if a.run else 'Dry run - nothing changed. Add --run to apply.')


if __name__ == '__main__':
    sys.exit(main())
