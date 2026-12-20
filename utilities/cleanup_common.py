"""Helpers shared by the library-cleanup utilities (requeue_bad_issues.py, sort_process_folder.py).

Nothing here imports Mylar, so the utilities run with a plain python3.
"""
import configparser
import csv
import os
import re
import shutil
import ssl
import urllib.parse
import urllib.request
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE_EXT = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.jxl', '.avif')


def read_config(config_path=None):
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(config_path or os.path.join(REPO, 'config.ini'))
    return cp


def config_value(cp, key, default=None):
    """The first value of key in any section, or default when it is missing, blank or 'None'."""
    for section in cp.sections():
        if cp.has_option(section, key):
            value = cp.get(section, key).strip()
            return default if value in ('', 'None') else value
    return default


def default_report(cp, db_path, name):
    folder = config_value(cp, 'log_dir') or os.path.join(os.path.dirname(os.path.abspath(db_path)), 'logs')
    return os.path.join(folder, name)


def open_report(path, header):
    """The CSV report opened for appending (folder created, header on a new file): (file, writer)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    new_report = not os.path.exists(path)
    fh = open(path, 'a', newline='')
    out = csv.writer(fh)
    if new_report:
        out.writerow(header)
    return fh, out


def default_review_root(cp):
    """process-review/ beside Mylar's check folder (never inside it, so Mylar won't pick the files up again)."""
    check = config_value(cp, 'check_folder')
    if check:
        return os.path.join(os.path.dirname(os.path.abspath(check.rstrip(os.sep))), 'process-review')
    return os.path.join(os.path.expanduser('~'), 'process-review')


def num_key(number):
    """Issue numbers compared the way people read them: '001' == '1', '#26.50' == '26.5', '1A' == '1a'."""
    s = str(number or '').strip().lstrip('#').lower()
    m = re.match(r'^(-?)0*(\d+)(?:\.(\d+))?\s*([a-z]*)$', s)
    if not m:
        return s
    frac = (m.group(3) or '').rstrip('0')
    return m.group(1) + m.group(2) + ('.' + frac if frac else '') + m.group(4)


def norm_name(name, keep_year=False):
    """Series names compared without case, punctuation, a leading 'The' or (unless keep_year) a trailing '(year)'."""
    s = str(name or '').lower().replace('&', ' and ')
    s = re.sub(r"['\u2019]", '', s)
    if not keep_year:
        s = re.sub(r'\(\d{4}\)\s*$', '', s.strip())
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    s = re.sub(r'^the\s+', '', s)
    return s.replace(' ', '')


def archive_kind(path):
    """'zip', 'rar', '7z', or None when the file is empty or not an archive."""
    try:
        with open(path, 'rb') as fh:
            head = fh.read(8)
    except OSError:
        return None
    if head.startswith(b'PK\x03\x04') or head.startswith(b'PK\x05\x06'):
        return 'zip'
    if head.startswith(b'Rar!\x1a\x07'):
        return 'rar'
    if head.startswith(b"7z\xbc\xaf'\x1c"):
        return '7z'
    return None


def page_count(path):
    """Images in a zip-based archive, or None when that can't be read without extra tools (cbr, cb7)."""
    if archive_kind(path) != 'zip':
        return None
    try:
        with zipfile.ZipFile(path) as zf:
            return sum(1 for n in zf.namelist() if n.lower().endswith(IMAGE_EXT) and '__macosx' not in n.lower())
    except (zipfile.BadZipFile, OSError):
        return None


def unique_dest(dest):
    """dest, or 'name (2).ext', 'name (3).ext'... when something is already there."""
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(dest)
    n = 2
    while os.path.exists('%s (%d)%s' % (stem, n, ext)):
        n += 1
    return '%s (%d)%s' % (stem, n, ext)


def move_file(src, dest):
    """Move (never delete) src to dest, creating folders; returns where it went."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    dest = unique_dest(dest)
    shutil.move(src, dest)
    return dest


def api_base(cp):
    host = config_value(cp, 'http_host', '127.0.0.1')
    if host in ('0.0.0.0', '::', ''):
        host = '127.0.0.1'
    port = config_value(cp, 'http_port', '8090')
    root = config_value(cp, 'http_root', '/')
    if not root.endswith('/'):
        root += '/'
    scheme = 'https' if str(config_value(cp, 'enable_https', 'False')).lower() in ('1', 'true') else 'http'
    return '%s://%s:%s%sapi' % (scheme, host, port, root)


def queue_issue(cp, issueid, timeout=30):
    """Ask the running Mylar to search for issueid now (API cmd=queueIssue: sets it Wanted, priority lane).

    Returns (ok, message)."""
    apikey = config_value(cp, 'api_key')
    if not apikey:
        return False, 'no api_key in config.ini'
    url = api_base(cp) + '?' + urllib.parse.urlencode({'apikey': apikey, 'cmd': 'queueIssue', 'id': issueid})
    ctx = ssl._create_unverified_context() if url.startswith('https') else None
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=ctx) as resp:
            body = resp.read().decode('utf-8', 'replace').strip()
    except OSError as e:
        return False, 'Mylar not reachable: %s' % e
    if body.strip('"') == 'OK':
        return True, 'queued'
    return False, body[:200]
