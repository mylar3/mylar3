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

Drift (--drift): a tag is a snapshot of mylar.db when it was written, and Mylar refreshes
series data from ComicVine every few days, so a ComicVine correction can leave old tags
stale. --drift looks only at files whose ComicInfo.xml already carries an issue ID and
lists those whose Series, Number, Volume, Title, Year, Month or Publisher no longer
match mylar.db, with the fields that differ. With --run it re-tags just those files
(merged into the existing tag: pages, credits, summary and other fields stay). Values
are compared trimmed, numbers normalised (010 = 10), so cosmetic differences don't
count. A field mylar.db has no value for is not compared. A tag whose issue ID is not
the database's is reported as id-mismatch and never re-tagged.

    python3 utilities/tag_from_db.py --drift          # dry run: lists drifted files
    python3 utilities/tag_from_db.py --drift --run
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


def expected_fields(r):
    """localtag's fields for issue row r, with the series' start year as Volume (as above)."""
    row = dict(r)
    row['Series'] = r['ComicName']
    return localtag.fields_from_row(row, volume=r['ComicYear'])


def build(raw, r, notes_format='Issue ID'):
    """The new ComicInfo.xml for issue row r, keeping what an existing tag (raw bytes or None) has."""
    return localtag.build(raw, expected_fields(r), notes_format)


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


DRIFT_FIELDS = ('Series', 'Number', 'Volume', 'Title', 'Year', 'Month', 'Publisher')


def _norm(field, value):
    """value as compared for drift: trimmed with runs of whitespace collapsed; numbers normalised."""
    text = re.sub(r'\s+', ' ', str(value)).strip() if value is not None else ''
    if field == 'Number':
        return norm_number(text)
    if field in ('Volume', 'Year', 'Month') and text.isdigit():
        return str(int(text))
    return text


def drift_diffs(raw, r):
    """[(field, in the tag, in mylar.db)] for the fields where ComicInfo.xml (bytes) and issue row r differ.

    Fields mylar.db has no value for are skipped: re-tagging would not change them.
    """
    root = ET.fromstring(raw)
    want = expected_fields(r)
    diffs = []
    for field in DRIFT_FIELDS:
        if localtag._blank(want.get(field)):
            continue
        have = root.findtext(field)
        if _norm(field, have) != _norm(field, want[field]):
            diffs.append((field, (have or '').strip(), str(want[field]).strip()))
    return diffs


def plan_drift(r):
    """(result, detail, diffs) for one issue row in --drift mode.

    result is 'drift' (diffs lists them), 'in-sync', 'untagged' (no issue ID: the plain
    mode's job), 'id-mismatch', 'missing', 'bad-zip' or 'bad-xml'.
    """
    path = os.path.join(r['ComicLocation'], r['Location'])
    if not os.path.isfile(path):
        return 'missing', 'no file', []
    try:
        names, name, raw, tagid, num = inspect(path)
    except (zipfile.BadZipFile, OSError, KeyError) as e:
        return 'bad-zip', str(e), []
    if not tagid:
        return 'untagged', '', []
    ids = sorted({a or b for a, b in ID_RE.findall(raw.decode('utf-8', 'ignore'))})
    if ids != [str(r['IssueID'])]:
        return 'id-mismatch', 'tag has issue ID %s, mylar.db has %s' % ('/'.join(ids), r['IssueID']), []
    try:
        diffs = drift_diffs(raw, r)
    except ET.ParseError as e:
        return 'bad-xml', str(e), []
    if not diffs:
        return 'in-sync', '', []
    return 'drift', '; '.join('%s: %r -> %r' % d for d in diffs), diffs


def _write_retry(fn):
    """fn(), retried once if the SMB share drops the file handle (EBADF)."""
    try:
        return fn()
    except OSError as e:
        if e.errno != errno.EBADF:
            raise
        return fn()


DRIFT_STAMP = 'Re-tagged from mylar.db (ComicVine data changed)'


def _config_value(config_path, option):
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path)
    for section in cp.sections():
        if cp.has_option(section, option):
            value = cp.get(section, option).strip()
            return None if value in ('', 'None') else value
    return None


def notes_format(config_path):
    return _config_value(config_path, 'ct_notes_format') or 'Issue ID'


def default_report(config_path, db_path):
    """tag-from-db-report.csv in Mylar's log_dir, or in logs/ next to mylar.db."""
    folder = _config_value(config_path, 'log_dir') or os.path.join(os.path.dirname(os.path.abspath(db_path)), 'logs')
    return os.path.join(folder, 'tag-from-db-report.csv')


def backup_db(db_path):
    """Copy mylar.db into backup/ next to it (Mylar's own backup folder)."""
    folder = os.path.join(os.path.dirname(os.path.abspath(db_path)), 'backup')
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, 'mylar.db.before-tag-from-db-%s' % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    src, out = sqlite3.connect(db_path), sqlite3.connect(dest)
    with out:
        src.backup(out)
    out.close()
    src.close()
    return dest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--run', action='store_true', help='tag the files (without it, only lists what would be done)')
    ap.add_argument('--drift', action='store_true',
                    help='check files already tagged with an issue ID against mylar.db; with --run, re-tag those that differ')
    ap.add_argument('--comic', action='append', help='only this ComicID (may be repeated)')
    ap.add_argument('--limit', type=int, help='stop after tagging this many files')
    ap.add_argument('--db', default=os.path.join(REPO, 'mylar.db'))
    ap.add_argument('--config', default=os.path.join(REPO, 'config.ini'))
    ap.add_argument('--report', help="CSV report (default: tag-from-db-report.csv in Mylar's log_dir)")
    a = ap.parse_args()

    if not os.path.isfile(a.db) or os.path.getsize(a.db) == 0:
        ap.error('no mylar.db at %s - pass --db (and --config) for your Mylar install' % a.db)
    if not os.path.isfile(a.config):
        print('Warning: no config.ini at %s - using the "Issue ID" notes format' % a.config)
    db = sqlite3.connect(a.db, timeout=60)
    db.row_factory = sqlite3.Row
    fmt = notes_format(a.config)
    if a.run:
        a.report = a.report or default_report(a.config, a.db)
        os.makedirs(os.path.dirname(os.path.abspath(a.report)), exist_ok=True)
        new_report = not os.path.exists(a.report)
        fh = open(a.report, 'a', newline='')            # before the backup, so a bad path stops here
        out = csv.writer(fh)
        if new_report:
            out.writerow(['time', 'result', 'IssueID', 'file', 'detail'])
        print('Database backed up to %s' % backup_db(a.db))

    counts, done = {}, 0
    for r in issues(db, a.comic):
        if a.limit is not None and done >= a.limit:
            break
        path = os.path.join(r['ComicLocation'], r['Location'])
        if a.drift:
            result, detail, _ = plan_drift(r)
            if result in ('in-sync', 'untagged'):
                counts[result] = counts.get(result, 0) + 1
                continue
            act = result == 'drift'
        else:
            result, detail, name, raw = plan(r)
            if result == 'tagged':
                continue
            act = result in ('merge', 'new')
        if act and a.run:
            try:
                if a.drift:
                    _write_retry(lambda: localtag.tag_file(path, expected_fields(r), fmt, stamp=DRIFT_STAMP))
                else:
                    xml = build(raw, r, fmt)
                    _write_retry(lambda: write(path, name, xml))
                db.execute('UPDATE issues SET ComicSize = ? WHERE IssueID = ?', [os.path.getsize(path), r['IssueID']])
                db.commit()
                result = 'retagged' if a.drift else 'tagged-' + result
                done += 1
            except OSError as e:
                result, detail = ('busy' if e.errno == errno.EBUSY else 'failed'), str(e)
            except (zipfile.BadZipFile, zlib.error, EOFError) as e:
                result, detail = 'bad-zip', 'corrupt archive, left as it was: %s' % e
            except ET.ParseError as e:
                result, detail = 'bad-xml', str(e)
        elif act:
            done += 1
        counts[result] = counts.get(result, 0) + 1
        print('%-16s %s/%s %s' % (result, os.path.basename(r['ComicLocation']), r['Location'], detail))
        if a.run:
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), result, r['IssueID'], path, detail])
            fh.flush()

    print(', '.join('%s %d' % kv for kv in sorted(counts.items())) or 'Nothing to tag.')
    if a.drift and counts.get('id-mismatch'):
        print('id-mismatch files are never re-tagged here: check which issue each file really is.')
    print('Report: %s' % a.report if a.run else 'Dry run - nothing changed. Add --run to apply.')


if __name__ == '__main__':
    sys.exit(main())
