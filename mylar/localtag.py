"""Write ComicInfo.xml from what mylar.db already knows, without asking ComicVine.

Mylar's database holds the ComicVine data a basic tag needs: series, number, title,
cover date, publisher, imprint, the series' start year and type, and the issue ID.
Tagging from it costs no API calls, so post-processing can tag every file however
many arrive in an hour. What only a per-issue ComicVine lookup gives (credits,
characters, teams, locations) is not written.

An existing ComicInfo.xml (a retail tag, say) is merged into: its other fields stay,
the fields set here are replaced. Older issue-ID notes are dropped so the file carries
a single ID.

This module imports nothing from Mylar at load time, so utilities/tag_from_db.py can
load it on its own; issue_fields() is the only part that reads Mylar's database.
"""
import datetime
import os
import re
import stat
import xml.etree.ElementTree as ET
import zipfile

ID_RE = re.compile(r'\[(?:Issue ID |CVDB)(\d+)\]|/4000-(\d+)/')
PAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.avif', '.jxl')
# ComicInfo.xsd's element order; anything else keeps its place after these
ORDER = ['Title', 'Series', 'Number', 'Count', 'Volume', 'AlternateSeries', 'AlternateNumber', 'AlternateCount',
         'Summary', 'Notes', 'Year', 'Month', 'Day', 'Writer', 'Penciller', 'Inker', 'Colorist', 'Letterer',
         'CoverArtist', 'Editor', 'Translator', 'Publisher', 'Imprint', 'Genre', 'Tags', 'Web', 'PageCount',
         'LanguageISO', 'Format', 'BlackAndWhite', 'Manga', 'Characters', 'Teams', 'Locations', 'ScanInformation',
         'StoryArc', 'StoryArcNumber', 'SeriesGroup', 'AgeRating', 'Pages', 'CommunityRating', 'MainCharacterOrTeam',
         'Review', 'GTIN']
# Mylar's series types -> ComicInfo Format (a regular series gets none)
FORMATS = {'TPB': 'TPB', 'HC': 'Hardcover', 'GN': 'Graphic Novel', 'One-Shot': 'One-Shot'}
XSI = 'http://www.w3.org/2001/XMLSchema-instance'
XSD = 'http://www.w3.org/2001/XMLSchema'

ISSUE_SQL = ('SELECT i.IssueID, i.Issue_Number, i.IssueName, i.IssueDate, c.ComicName AS Series, c.ComicYear,'
             ' c.ComicPublisher, c.PublisherImprint, c.Type, c.Corrected_Type, c.AgeRating'
             ' FROM issues i JOIN comics c ON c.ComicID = i.ComicID WHERE i.IssueID = ?')
ANNUAL_SQL = ('SELECT a.IssueID, a.Issue_Number, a.IssueName, a.IssueDate,'
              ' COALESCE(NULLIF(a.ReleaseComicName, \'\'), a.ComicName, c.ComicName) AS Series, c.ComicYear,'
              ' c.ComicPublisher, c.PublisherImprint, c.Type, c.Corrected_Type, c.AgeRating'
              ' FROM annuals a JOIN comics c ON c.ComicID = a.ComicID WHERE a.IssueID = ?')


def _blank(value):
    return value is None or str(value).strip() in ('', 'None')


def fields_from_row(row, volume=None, agerating=None):
    """The ComicInfo fields for one issue row (issues or annuals joined to comics).

    volume is what Mylar's volume settings give (None: no Volume); agerating, when
    given, wins over the series' own rating.
    """
    f = {'IssueID': str(row['IssueID']), 'Series': row['Series'], 'Number': row['Issue_Number'],
         'Title': row['IssueName'], 'Publisher': row['ComicPublisher']}
    if not _blank(volume):
        f['Volume'] = volume
    # cover date; its day is a ComicVine placeholder (01), so no Day
    m = re.match(r'(\d{4})-(\d{2})', row['IssueDate'] or '')
    if m and m.group(1) != '0000':
        f['Year'] = int(m.group(1))
        if m.group(2) != '00':
            f['Month'] = int(m.group(2))
    keys = row.keys()
    if 'PublisherImprint' in keys and not _blank(row['PublisherImprint']):
        f['Imprint'] = row['PublisherImprint']
    kind = None
    for k in ('Corrected_Type', 'Type'):
        if k in keys and not _blank(row[k]):
            kind = row[k]
            break
    if kind in FORMATS:
        f['Format'] = FORMATS[kind]
    rating = agerating if not _blank(agerating) else (row['AgeRating'] if 'AgeRating' in keys else None)
    if not _blank(rating):
        f['AgeRating'] = rating
    return f


def issue_fields(issueid, volume=None, agerating=None):
    """fields_from_row() for an IssueID in Mylar's database, or None if it isn't there."""
    from mylar import db
    myDB = db.DBConnection()
    for sql in (ISSUE_SQL, ANNUAL_SQL):
        row = myDB.selectone(sql, [str(issueid)]).fetchone()
        if row is not None:
            return fields_from_row(row, volume, agerating)
    return None


def top_comicinfo(names):
    """The ComicInfo.xml readers use: the one nearest the top of the archive."""
    infos = sorted((n for n in names if os.path.basename(n).lower() == 'comicinfo.xml'), key=lambda n: n.count('/'))
    return infos[0] if infos else None


def norm_number(n):
    n = re.sub(r'\s*\(of \d+\)\s*$', '', (n or '').strip(), flags=re.I).lstrip('#')   # retail "02 (of 06)"
    try:
        f = float(n)
        return str(int(f)) if f == int(f) else str(f)
    except ValueError:
        return n.lstrip('0').lower() or '0'


def build(raw, fields, notes_format='Issue ID', stamp='Tagged from mylar.db (ComicVine data)'):
    """The new ComicInfo.xml (bytes) from fields, keeping what an existing tag (raw bytes or None) has."""
    ET.register_namespace('xsi', XSI)
    ET.register_namespace('xsd', XSD)
    root = ET.fromstring(raw) if raw else ET.Element('ComicInfo')
    if not raw:
        root.set('xmlns:xsi', XSI)
        root.set('xmlns:xsd', XSD)

    def put(tag, value):
        if _blank(value):
            return
        el = root.find(tag)
        if el is None:
            el = ET.SubElement(root, tag)
        el.text = str(value)

    for tag in ('Series', 'Number', 'Volume', 'Title', 'Year', 'Month', 'Publisher', 'Imprint',
                'PageCount', 'Format', 'AgeRating'):
        put(tag, fields.get(tag))
    issueid = fields['IssueID']
    put('Web', 'https://comicvine.gamespot.com/issue/4000-%s/' % issueid)
    tagid = '[CVDB%s]' % issueid if notes_format == 'CVDB' else '[Issue ID %s]' % issueid
    line = '%s on %s. %s' % (stamp, datetime.date.today().isoformat(), tagid)
    # keep retail notes, drop earlier tagging notes that carry an issue ID
    old = [l for l in (root.findtext('Notes') or '').strip().splitlines() if l.strip() and not ID_RE.search(l)]
    put('Notes', '\n'.join(old + [line]))

    rank = {t: i for i, t in enumerate(ORDER)}
    kids = list(root)
    for el in kids:
        root.remove(el)
    for _, el in sorted(enumerate(kids), key=lambda ie: (rank.get(ie[1].tag, len(ORDER)), ie[0])):
        root.append(el)
    ET.indent(root, space='  ')
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def write(path, name, xml):
    """Rewrite the zip with ComicInfo.xml (name, or a new top-level one) replaced, check it, then swap it in.

    Pages, their order, compression, the archive comment (CBI tags) and the file's permissions are kept.
    """
    tmp = path + '.tagging'
    try:
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, 'w') as dst:
            dst.comment = src.comment
            before = [i.filename for i in src.infolist()]
            for info in src.infolist():
                data = xml if info.filename == name else src.read(info.filename)
                dst.writestr(info, data, compress_type=info.compress_type)
            if name is None:
                dst.writestr(zipfile.ZipInfo('ComicInfo.xml', datetime.datetime.now().timetuple()[:6]), xml,
                             compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(tmp) as z:
            after = [i.filename for i in z.infolist()]
            expected = before if name else before + ['ComicInfo.xml']
            if after != expected or z.testzip() is not None or z.read(name or 'ComicInfo.xml') != xml:
                raise OSError('the rewritten file did not check out')
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
        except OSError:
            pass                                    # some shares don't take a chmod: keep what the share gives
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def tag_file(path, fields, notes_format='Issue ID', keep_existing=False, stamp='Tagged by Mylar from mylar.db (ComicVine data)'):
    """Write a ComicInfo.xml from fields into the CBZ at path.

    Returns 'tagged', or 'existing_tags' when keep_existing is set and the file already
    has a ComicInfo.xml. Raises zipfile.BadZipFile / OSError / ET.ParseError on a bad file.
    """
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        name = top_comicinfo(names)
        raw = z.read(name) if name else None
    if raw is not None and keep_existing:
        return 'existing_tags'
    fields = dict(fields)
    fields.setdefault('PageCount', sum(1 for n in names if n.lower().endswith(PAGE_EXTENSIONS)
                                       and not os.path.basename(n).startswith('.')))
    write(path, name, build(raw, fields, notes_format, stamp))
    return 'tagged'
