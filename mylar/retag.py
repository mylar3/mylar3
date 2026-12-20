"""Re-tag library files whose issue data a ComicVine refresh changed, from mylar.db.

A file's ComicInfo.xml is a snapshot of mylar.db when it was tagged. When a refresh brings
in a corrected title, number, cover date, series name or publisher, the tag goes stale.
snapshot() takes the tag fields of a series' issues and annuals before the refresh;
retag_changed() compares them with the refreshed data and re-tags only the files whose
fields changed. The refresh has already fetched the data, so this costs no ComicVine calls.

A file is re-tagged only when it is a CBZ whose ComicInfo.xml carries that same issue ID:
files tagged for another issue, or not tagged at all, are left alone. The new fields are
merged into the existing tag (pages, credits, summary stay), and the file's permissions
are kept. Nothing here raises: a problem is logged and the refresh carries on.
"""
import json
import os
import zipfile

import mylar
from mylar import db, localtag, logger

STAMP = 'Re-tagged by Mylar from mylar.db (ComicVine data changed)'

_COLUMNS = ('c.ComicName AS Series, c.ComicYear, c.ComicVersion, c.ComicPublisher, c.PublisherImprint, c.Type,'
            ' c.Corrected_Type, c.AgeRating, c.ComicLocation')
ISSUES_SQL = ('SELECT i.IssueID, i.Issue_Number, i.IssueName, i.IssueDate, i.Location, %s'
              ' FROM issues i JOIN comics c ON c.ComicID = i.ComicID WHERE i.ComicID = ?' % _COLUMNS)
ANNUALS_SQL = ('SELECT a.IssueID, a.Issue_Number, a.IssueName, a.IssueDate, a.Location,'
               ' COALESCE(NULLIF(a.ReleaseComicName, \'\'), a.ComicName, c.ComicName) AS Series, c.ComicYear,'
               ' c.ComicVersion, c.ComicPublisher, c.PublisherImprint, c.Type, c.Corrected_Type, c.AgeRating,'
               ' c.ComicLocation FROM annuals a JOIN comics c ON c.ComicID = a.ComicID WHERE a.ComicID = ?')


def enabled():
    cfg = mylar.CONFIG
    return bool(getattr(cfg, 'RETAG_ON_REFRESH', False) and getattr(cfg, 'ENABLE_META', False)
                and getattr(cfg, 'CT_TAG_CR', True))


def _volume(row):
    """The Volume post-processing writes for this series (Mylar's volume settings), or None."""
    from mylar import cmtagmylar
    label = row['ComicYear'] if mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME else row['ComicVersion']
    metadata = cmtagmylar.build_metadata(label, None, None, mylar.CONFIG)[0]
    return json.loads(metadata).get('volume') if metadata else None


def snapshot(comicid, myDB=None):
    """{IssueID: (tag fields, file path or None, table)} for a series' issues and annuals."""
    myDB = myDB or db.DBConnection()
    snap = {}
    for sql, table in ((ISSUES_SQL, 'issues'), (ANNUALS_SQL, 'annuals')):
        for row in myDB.select(sql, [str(comicid)]):
            fields = localtag.fields_from_row(row, volume=_volume(row))
            path = None
            if row['Location'] and row['ComicLocation']:
                path = os.path.join(row['ComicLocation'], row['Location'])
            snap[str(row['IssueID'])] = (fields, path, table)
    return snap


def safe_snapshot(comicid):
    """snapshot(), or None when re-tagging is off or the snapshot fails (never raises)."""
    if not enabled():
        return None
    try:
        return snapshot(comicid)
    except Exception as e:
        logger.warn('[RETAG] Unable to read the issue data of ComicID %s before refreshing: %s' % (comicid, e))
        return None


def tag_issue_id(path):
    """The issue IDs in the CBZ's ComicInfo.xml (a set; empty if untagged)."""
    with zipfile.ZipFile(path) as z:
        name = localtag.top_comicinfo(z.namelist())
        raw = z.read(name) if name else b''
    return {a or b for a, b in localtag.ID_RE.findall(raw.decode('utf-8', 'ignore'))}


def retag_file(issueid, path, fields):
    """Re-tag one file. Returns 'retagged', or why it was skipped."""
    if not path or not path.lower().endswith('.cbz') or not os.path.isfile(path):
        return 'no-cbz'
    ids = tag_issue_id(path)
    if not ids:
        return 'untagged'
    if ids != {str(issueid)}:
        return 'id-mismatch'
    localtag.tag_file(path, fields, notes_format=mylar.CONFIG.CT_NOTES_FORMAT, stamp=STAMP)
    return 'retagged'


def retag_changed(comicid, before, myDB=None):
    """Re-tag the files of comicid whose tag fields differ from before (snapshot()). Never raises.

    Returns {result: count}.
    """
    counts = {}
    if before is None:
        return counts
    try:
        myDB = myDB or db.DBConnection()
        after = snapshot(comicid, myDB)
    except Exception as e:
        logger.warn('[RETAG] Unable to read the refreshed issue data of ComicID %s: %s' % (comicid, e))
        return counts
    for issueid, (fields, path, table) in after.items():
        old = before.get(issueid)
        if old is None or old[0] == fields:
            continue
        changed = sorted(k for k in set(old[0]) | set(fields) if old[0].get(k) != fields.get(k))
        try:
            result = retag_file(issueid, path, fields)
            if result == 'retagged':
                myDB.upsert(table, {'ComicSize': os.path.getsize(path)}, {'IssueID': issueid})
                logger.info('[RETAG] %s changed on ComicVine - re-tagged %s' % (', '.join(changed), os.path.basename(path)))
            elif result == 'id-mismatch':
                logger.warn('[RETAG] %s carries another issue ID than %s - left alone' % (os.path.basename(path), issueid))
        except Exception as e:
            result = 'failed'
            logger.warn('[RETAG] Unable to re-tag %s: %s' % (path, e))
        counts[result] = counts.get(result, 0) + 1
    return counts
