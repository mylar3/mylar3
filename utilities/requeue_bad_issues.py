#!/usr/bin/env python3
"""Re-get library issues whose file is broken (cover-only, partial, or the wrong book).

Reads a CSV list (columns: group, series_folder, issue, action, note):
  series_folder  the series' folder name in the library, e.g. "Earth 2 (2012)"
  issue          the issue number, e.g. 001
  action         requeue  - want it again; the bad file stays until a replacement arrives
                 refile   - want it again, and move the library file to the review folder first
                            (use it for a file that is a whole TPB: with dupeconstraint=filesize a
                            real one-shot is smaller, so it would never replace the TPB)
                 skip     - list it only

Each row is looked up in mylar.db (no ComicVine calls) and its library file is opened to count pages.
A file that now looks complete (requeue: at least 65% of its siblings' median page count; refile: no more
than twice it) is left alone, because the list is older than the library: use --force to queue it anyway.

Dry run by default. With --run it asks the running Mylar to search for each issue now, using the API's
queueIssue (status Wanted, priority lane of the search queue), then moves refile files. It never deletes
anything. Mylar must be running for --run; nothing is moved for an issue Mylar did not accept.

  python3 utilities/requeue_bad_issues.py --list cleanup-requeue.csv
  python3 utilities/requeue_bad_issues.py --list cleanup-requeue.csv --run
"""
import argparse
import csv
import datetime
import os
import sqlite3
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cleanup_common as cc  # noqa: E402

REPORT_NAME = 'requeue-report.csv'
SIBLING_SAMPLE = 25


def load_list(path):
    rows = []
    with open(path, newline='', encoding='utf-8-sig') as fh:
        for r in csv.DictReader(fh):
            r = {k.strip().lower(): (v or '').strip() for k, v in r.items() if k}
            if not r.get('series_folder') or not r.get('issue'):
                continue
            r['action'] = (r.get('action') or 'requeue').lower()
            rows.append(r)
    return rows


def comic_index(conn):
    """norm(series folder name) -> [comic rows]."""
    index = {}
    for c in conn.execute('SELECT ComicID, ComicName, ComicYear, ComicLocation FROM comics'):
        loc = c['ComicLocation'] or ''
        if loc:
            index.setdefault(folder_key(os.path.basename(loc.rstrip('/'))), []).append(c)
    return index


def folder_key(series_folder):
    """'X-Force/Cable Messiah War (2009)' and 'X-Force-Cable Messiah War (2009)' give the same key."""
    return cc.norm_name(series_folder, keep_year=True)


def find_issue(conn, comicid, issue):
    want = cc.num_key(issue)
    for table in ('issues', 'annuals'):
        for r in conn.execute('SELECT IssueID, Issue_Number, Status, Location, ComicSize FROM %s WHERE ComicID=?'
                              % table, [comicid]):
            if cc.num_key(r['Issue_Number']) == want:
                return table, r
    return None, None


def sibling_median(folder, exclude, sample=SIBLING_SAMPLE):
    """Median page count of up to `sample` other CBZs, spread evenly over the whole folder.

    Spread, not nearest: a run of neighbouring issues can be bad in the same way (Action Comics 241-261 are
    all single-story extracts), and their median would make each of them look normal."""
    try:
        names = sorted(n for n in os.listdir(folder) if n.lower().endswith('.cbz') and n != exclude)
    except OSError:
        return None
    if not names:
        return None
    step = max(1, len(names) / float(sample))
    picked = sorted({names[int(i * step)] for i in range(min(sample, len(names)))})
    counts = [c for c in (cc.page_count(os.path.join(folder, n)) for n in picked) if c]
    return statistics.median(counts) if counts else None


def plan_row(conn, index, row, force=False):
    """One row of the list, looked up: a dict with verdict and details."""
    p = dict(row, issueid='', status='', path='', pages='', median='', verdict='', detail='')
    comics = index.get(folder_key(row['series_folder']), [])
    if len(comics) != 1:
        p['verdict'] = 'not-found' if not comics else 'ambiguous'
        p['detail'] = 'no series with that folder' if not comics else '%d series share that folder' % len(comics)
        return p
    comic = comics[0]
    table, issue = find_issue(conn, comic['ComicID'], row['issue'])
    if issue is None:
        p['verdict'], p['detail'] = 'not-found', 'no issue %s in %s' % (row['issue'], comic['ComicName'])
        return p
    p['issueid'], p['status'] = issue['IssueID'], issue['Status'] or ''
    if table == 'annuals':
        p['verdict'], p['detail'] = 'annual', "an annual: Mylar's queueIssue only takes issues; want it in the UI"
        return p
    if row['action'] == 'skip':
        p['verdict'] = 'skip'
        p['detail'] = row.get('note', '')
        return p

    folder = comic['ComicLocation']
    path = os.path.join(folder, issue['Location']) if issue['Location'] else ''
    if not path or not os.path.exists(path):
        p['verdict'] = 'queue'
        p['detail'] = 'no file in the library' + (' (already %s)' % p['status'] if p['status'] else '')
        return p
    p['path'] = path
    pages = cc.page_count(path)
    median = sibling_median(folder, os.path.basename(path))
    p['pages'] = '' if pages is None else pages
    p['median'] = '' if median is None else int(median)

    if row['action'] == 'refile':
        looks_ok = pages is not None and median and pages <= 2 * median
        p['verdict'] = 'refile' if (force or not looks_ok) else 'looks-complete'
    else:
        looks_ok = pages is not None and median and pages >= 0.65 * median
        p['verdict'] = 'queue' if (force or not looks_ok) else 'looks-complete'
    if pages is None:
        p['detail'] = 'pages unknown (not a zip)'
    else:
        p['detail'] = '%s pages, siblings %s' % (pages, p['median'] or '?')
    return p


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--list', required=True, help='CSV of issues to re-get')
    ap.add_argument('--run', action='store_true', help='queue them in the running Mylar (without it, only lists)')
    ap.add_argument('--force', action='store_true', help='queue rows whose file now looks complete too')
    ap.add_argument('--db', default=os.path.join(cc.REPO, 'mylar.db'))
    ap.add_argument('--config', default=os.path.join(cc.REPO, 'config.ini'))
    ap.add_argument('--review', help='where refile moves files (default: process-review/ beside the check folder)')
    ap.add_argument('--report', help='CSV report (default: requeue-report.csv in log_dir)')
    args = ap.parse_args(argv)

    if not os.path.isfile(args.db) or os.path.getsize(args.db) == 0:
        ap.error('mylar.db not found (or empty): %s - pass --db' % args.db)
    if not os.path.isfile(args.list):
        ap.error('list not found: %s' % args.list)
    cp = cc.read_config(args.config)
    review = os.path.join(args.review or cc.default_review_root(cp), 'wrong-book')
    report = args.report or cc.default_report(cp, args.db, REPORT_NAME)
    fh, out = cc.open_report(report, ['time', 'mode', 'group', 'series_folder', 'issue', 'issueid', 'status',
                                      'pages', 'siblings', 'verdict', 'result', 'detail'])

    conn = sqlite3.connect('file:%s?mode=ro' % args.db, uri=True)
    conn.row_factory = sqlite3.Row
    index = comic_index(conn)
    rows = load_list(args.list)
    mode = 'run' if args.run else 'dry-run'
    counts = {}
    print('%s: %d rows from %s' % (mode, len(rows), args.list))
    with fh:
        for row in rows:
            p = plan_row(conn, index, row, args.force)
            result = p['verdict']
            if args.run and p['verdict'] in ('queue', 'refile'):
                ok, msg = cc.queue_issue(cp, p['issueid'])
                if not ok:
                    result, p['detail'] = 'failed', msg
                elif p['verdict'] == 'refile' and p['path']:
                    try:
                        dest = cc.move_file(p['path'], os.path.join(review, row['series_folder'],
                                                                    os.path.basename(p['path'])))
                        result, p['detail'] = 'queued+moved', 'moved to %s' % dest
                    except OSError as e:
                        result, p['detail'] = 'queued, move failed', str(e)
                else:
                    result = 'queued'
                if not ok and 'not reachable' in msg:
                    print('  Mylar is not reachable, stopping: %s' % msg)
                    out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), mode, row.get('group', ''),
                                  row['series_folder'], row['issue'], p['issueid'], p['status'], p['pages'],
                                  p['median'], p['verdict'], result, p['detail']])
                    counts[result] = counts.get(result, 0) + 1
                    break
            counts[result] = counts.get(result, 0) + 1
            print('  %-15s %-3s %s #%s  [%s] %s' % (result, row.get('group', ''), row['series_folder'], row['issue'],
                                                  p['status'] or '-', p['detail']))
            out.writerow([datetime.datetime.now().isoformat(timespec='seconds'), mode, row.get('group', ''),
                          row['series_folder'], row['issue'], p['issueid'], p['status'], p['pages'], p['median'],
                          p['verdict'], result, p['detail']])
    conn.close()
    print('\n' + ', '.join('%s %d' % kv for kv in sorted(counts.items())))
    print('report: %s' % report)
    if not args.run and (counts.get('queue') or counts.get('refile')):
        print('dry run: nothing queued or moved. Add --run (with Mylar running) to do it.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
