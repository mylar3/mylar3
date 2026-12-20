#!/usr/bin/env python3
"""Sort Mylar's process folder: find the files you already have, and say what the rest are.

Each comic file under the check folder (config.ini check_folder) is matched against mylar.db by its
filename (series, issue number, year; the folder names supply a year the filename lacks). No ComicVine
calls. Every file gets one verdict:

  ALREADY_HAVE    the issue is Downloaded/Archived and its library file is there and at least as big
                  (with --run these are moved, never deleted, to <review>/already-in-library/,
                  keeping their folder names)
  UPGRADE         as ALREADY_HAVE, but this file is over 1.5x the library file: maybe a better copy
  HAVE_NO_FILE    Downloaded in mylar.db but the library file is gone: post-process it
  WANTED / SNATCHED / SKIPPED   the issue's status in mylar.db: post-process it if you want it
  AMBIGUOUS       the issue exists in more than one watched series and the year doesn't decide
  YEAR_MISMATCH   one watched series has the issue, but dated more than a year from the file's year
  NOT_IN_SERIES   a watched series matches the name but has no such issue
  NOT_WATCHED     no watched series has that name
  UNPARSED        no issue number found in the filename
  COVERS_ONLY     the filename says it holds covers only
  NOT_ARCHIVE     the file is empty or not a zip/rar/7z (added to the verdict, e.g. ALREADY_HAVE+NOT_ARCHIVE)

Dry run by default: prints every file by verdict and writes the CSV report.
With --run, moves the ALREADY_HAVE files and then removes folders the moves left empty.

  python3 utilities/sort_process_folder.py
  python3 utilities/sort_process_folder.py --run
"""
import argparse
import datetime
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleanup_common as cc  # noqa: E402

REPORT_NAME = 'process-folder-report.csv'
COMIC_EXT = ('.cbz', '.cbr', '.cb7', '.zip', '.rar', '.7z')
HAVE_STATUSES = ('downloaded', 'archived')
UPGRADE_RATIO = 1.5
ORDER = ['ALREADY_HAVE', 'UPGRADE', 'HAVE_NO_FILE', 'WANTED', 'SNATCHED', 'SKIPPED', 'AMBIGUOUS',
         'YEAR_MISMATCH', 'NOT_IN_SERIES', 'NOT_WATCHED', 'UNPARSED', 'COVERS_ONLY']

YEAR_RE = re.compile(r'\((\d{4})(?:\s*-\s*(\d{2,4}))?\)')
NUM_RE = re.compile(r'^#?(-?\d+(?:\.\d+)?[a-d]?)$', re.I)


def _years(text):
    """(lo, hi) from the first '(1990)' or '(1990-1994)' in text, or None."""
    m = YEAR_RE.search(text)
    if not m:
        m = re.search(r'\s-\s((?:19|20)\d{2})\s*$', text)      # 'Marvel Team-Up v1 Annual 02 - 1979'
        if not m:
            return None
        y = int(m.group(1))
        return y, y
    lo = int(m.group(1))
    hi = m.group(2)
    if hi:
        hi = int(hi) if len(hi) == 4 else int(str(lo)[:4 - len(hi)] + hi)
        return lo, max(lo, hi)
    return lo, lo


def parse_name(filename):
    """{'series', 'issue', 'annual', 'years', 'covers'} from a comic filename; issue None when not found."""
    stem = os.path.splitext(filename)[0]
    covers = bool(re.search(r'cover[s]?\s*only|covers?\)|variant covers', stem, re.I))
    years = _years(stem)
    s = re.sub(r'\([^)]*\)|\[[^\]]*\]|\{[^}]*\}', ' ', stem).replace('_', ' ')
    s = re.sub(r'\s-\s(?:19|20)\d{2}\s*$', ' ', s)
    tokens = s.split()
    idx = next((i for i, t in enumerate(tokens) if t.startswith('#') and NUM_RE.match(t)), None)
    if idx is None:
        idx = next((i for i in range(len(tokens) - 1, 0, -1) if NUM_RE.match(tokens[i])
                    and not re.match(r'^\d+p(?:g)?$', tokens[i], re.I)), None)
    if idx is None or idx == 0:
        return {'series': ' '.join(tokens), 'issue': None, 'annual': False, 'years': years, 'covers': covers}
    issue = tokens[idx].lstrip('#')
    name = tokens[:idx]
    annual = any(t.lower() == 'annual' for t in name)
    name = [t for t in name if t.lower() != 'annual']
    cleaned, skip = [], False
    for t in name:                                   # drop volume markers: v2, Vol. 3, Volume 1
        if skip:
            skip = False
            continue
        if re.match(r'^v\d+$', t, re.I):
            continue
        if t.lower().rstrip('.') in ('vol', 'volume'):
            skip = True
            continue
        cleaned.append(t)
    series = ' '.join(cleaned).strip(' -')
    return {'series': series, 'issue': issue, 'annual': annual, 'years': years, 'covers': covers}


FOLDER_YEAR_SPAN = 30


def folder_years(relpath):
    """The nearest folder year range in the path, or None.

    A lone folder year ('The Punisher - War Zone (1992)') is usually the year the run started, so it only sets
    a lower bound: the issues inside can be dated years later."""
    parts = relpath.split(os.sep)[:-1]
    for part in reversed(parts):
        y = _years(part)
        if y:
            return (y[0], y[0] + FOLDER_YEAR_SPAN) if y[0] == y[1] else y
    return None


def build_index(conn):
    """norm(series name) -> [comic rows], using ComicName, the folder name and AlternateSearch names."""
    index = {}
    for c in conn.execute('SELECT ComicID, ComicName, ComicYear, ComicLocation, AlternateSearch FROM comics'):
        names = {c['ComicName']}
        if c['ComicLocation']:
            names.add(os.path.basename(c['ComicLocation'].rstrip('/')))
        alt = c['AlternateSearch'] or ''
        if alt and alt != 'None':
            names.update(a for a in alt.split('##') if a.strip())
        for key in {cc.norm_name(n) for n in names if n}:
            if key:
                index.setdefault(key, []).append(c)
    return index


def _year_of(row):
    for col in ('IssueDate', 'ReleaseDate'):
        v = row[col] or ''
        if len(v) >= 4 and v[:4].isdigit() and v[:4] != '0000':
            return int(v[:4])
    return None


def match(conn, index, parsed, years):
    """(verdict, detail, issue row or None, comic row or None)."""
    if parsed['covers']:
        return 'COVERS_ONLY', 'filename says covers only', None, None
    if not parsed['issue']:
        return 'UNPARSED', 'no issue number in the filename', None, None
    comics = index.get(cc.norm_name(parsed['series']), [])
    if not comics:
        return 'NOT_WATCHED', 'no watched series named "%s"' % parsed['series'], None, None
    table = 'annuals' if parsed['annual'] else 'issues'
    want = cc.num_key(parsed['issue'])
    hits = []
    seen = set()
    for c in comics:
        if c['ComicID'] in seen:
            continue
        seen.add(c['ComicID'])
        for r in conn.execute('SELECT IssueID, Issue_Number, Status, Location, ComicSize, IssueDate, ReleaseDate '
                              'FROM %s WHERE ComicID=?' % table, [c['ComicID']]):
            if cc.num_key(r['Issue_Number']) == want:
                hits.append((c, r))
    label = '%s%s #%s' % (parsed['series'], ' Annual' if parsed['annual'] else '', parsed['issue'])
    if not hits:
        return 'NOT_IN_SERIES', '%s not in %s' % (label, ', '.join(
            '%s (%s)' % (c['ComicName'], c['ComicYear']) for c in comics[:8])), None, None
    if years:
        lo, hi = years
        fit = [(c, r) for c, r in hits if _year_of(r) is None or lo - 1 <= _year_of(r) <= hi + 1]
        if not fit:
            if len(hits) == 1:
                c, r = hits[0]
                return ('YEAR_MISMATCH', 'file says %s; #%s is dated %s in %s (%s)'
                        % (lo if lo == hi else '%s-%s' % (lo, hi), r['Issue_Number'], _year_of(r),
                           c['ComicName'], c['ComicYear']), None, None)
            return 'AMBIGUOUS', '%s: none of %d series dates it near the file year' % (label, len(hits)), None, None
        hits = fit
    if len(hits) > 1:
        return 'AMBIGUOUS', '%s exists in %s' % (label, ', '.join(
            '%s (%s)' % (c['ComicName'], c['ComicYear']) for c, _ in hits)), None, None
    c, r = hits[0]
    return 'MATCH', '%s (%s) #%s status=%s' % (c['ComicName'], c['ComicYear'], r['Issue_Number'], r['Status']), r, c


def classify(conn, index, root, relpath):
    """One file under the process folder: dict with verdict, detail, library path."""
    path = os.path.join(root, relpath)
    parsed = parse_name(os.path.basename(relpath))
    years = parsed['years'] or folder_years(relpath)
    verdict, detail, issue, comic = match(conn, index, parsed, years)
    lib = ''
    if verdict == 'MATCH':
        status = (issue['Status'] or '').lower()
        lib = os.path.join(comic['ComicLocation'] or '', issue['Location'] or '') if issue['Location'] else ''
        if status in HAVE_STATUSES:
            if not lib or not os.path.exists(lib):
                verdict = 'HAVE_NO_FILE'
            else:
                size, lib_size = os.path.getsize(path), os.path.getsize(lib)
                verdict = 'UPGRADE' if size > UPGRADE_RATIO * max(lib_size, 1) else 'ALREADY_HAVE'
                detail += ' file=%s (%.1f MB here, %.1f MB in library)' % (
                    os.path.basename(lib), size / 1e6, lib_size / 1e6)
        elif status in ('wanted', 'snatched'):
            verdict = status.upper()
        else:
            verdict = 'SKIPPED'
    if cc.archive_kind(path) is None:
        verdict += '+NOT_ARCHIVE'
    return {'file': relpath, 'verdict': verdict, 'detail': detail, 'library': lib}


def comic_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for f in sorted(filenames):
            if f.lower().endswith(COMIC_EXT) and not f.startswith('._'):
                yield os.path.relpath(os.path.join(dirpath, f), root)


def remove_empty_dirs(root, start):
    """rmdir start and its parents up to (not including) root while they are empty."""
    d = os.path.dirname(start)
    root = os.path.abspath(root)
    while os.path.abspath(d) != root and os.path.abspath(d).startswith(root + os.sep):
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--run', action='store_true', help='move ALREADY_HAVE files (without it, only lists)')
    ap.add_argument('--folder', help='folder to sort (default: check_folder from config.ini)')
    ap.add_argument('--db', default=os.path.join(cc.REPO, 'mylar.db'))
    ap.add_argument('--config', default=os.path.join(cc.REPO, 'config.ini'))
    ap.add_argument('--review', help='where files go (default: process-review/ beside the check folder)')
    ap.add_argument('--report', help='CSV report (default: process-folder-report.csv in log_dir)')
    args = ap.parse_args(argv)

    if not os.path.isfile(args.db) or os.path.getsize(args.db) == 0:
        ap.error('mylar.db not found (or empty): %s - pass --db' % args.db)
    cp = cc.read_config(args.config)
    root = args.folder or cc.config_value(cp, 'check_folder')
    if not root or not os.path.isdir(root):
        ap.error('process folder not found: %s - pass --folder' % root)
    root = os.path.abspath(root)
    review = os.path.abspath(os.path.join(args.review or cc.default_review_root(cp), 'already-in-library'))
    if review == root or review.startswith(root + os.sep):
        ap.error('the review folder must not be inside the process folder: %s' % review)
    report = args.report or cc.default_report(cp, args.db, REPORT_NAME)
    fh, out = cc.open_report(report, ['time', 'mode', 'verdict', 'result', 'file', 'detail', 'library'])

    conn = sqlite3.connect('file:%s?mode=ro' % args.db, uri=True)
    conn.row_factory = sqlite3.Row
    index = build_index(conn)
    mode = 'run' if args.run else 'dry-run'
    results = []
    with fh:
        for rel in comic_files(root):
            r = classify(conn, index, root, rel)
            r['result'] = ''
            if r['verdict'].split('+')[0] == 'ALREADY_HAVE':
                r['result'] = 'would move'
                if args.run:
                    try:
                        cc.move_file(os.path.join(root, rel), os.path.join(review, rel))
                        r['result'] = 'moved'
                        remove_empty_dirs(root, os.path.join(root, rel))
                    except OSError as e:
                        r['result'] = 'move failed: %s' % e
            results.append(r)
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), mode, r['verdict'], r['result'],
                          rel, r['detail'], r['library']])
    conn.close()

    def rank(v):
        base = v.split('+')[0]
        return (ORDER.index(base) if base in ORDER else len(ORDER), v)

    counts = {}
    for r in results:
        counts[r['verdict']] = counts.get(r['verdict'], 0) + 1
    for verdict in sorted(counts, key=rank):
        print('\n%s (%d)' % (verdict, counts[verdict]))
        for r in results:
            if r['verdict'] == verdict:
                print('  %s%s\n      %s' % ('[%s] ' % r['result'] if r['result'] else '', r['file'], r['detail']))
    print('\n%s: %d files in %s' % (mode, len(results), root))
    print(', '.join('%s %d' % (v, counts[v]) for v in sorted(counts, key=rank)))
    print('report: %s' % report)
    if not args.run and any(r['result'] == 'would move' for r in results):
        print('dry run: nothing moved. Add --run to move the ALREADY_HAVE files to %s' % review)
    return 0


if __name__ == '__main__':
    sys.exit(main())
