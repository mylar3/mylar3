#!/usr/bin/env python3
"""Tell Mylar about downloads that MacNZB could not complete.

Set this as MacNZB's post-processing script. MacNZB runs it once each job ends and passes the job's
details as environment variables (and as the arguments <directory> <name> <status>):

    MACNZB_STATUS     completed, failed or incomplete
    MACNZB_NAME       the job name, eg. "Deadpool 027 (2014) (Digital) (Nahga-Empire)"
    MACNZB_DIRECTORY  where the job's files are
    MACNZB_MESSAGE    why it failed (may be empty)
    MACNZB_NZB_NAME   the name of the .nzb file it was given - Mylar's own name for the download

Completed jobs are left to Mylar's folder monitor, which picks them up from the folder MacNZB moves them to -
unless the job holds no comic at all (eg. a post whose data parts are gone, leaving only a stray .r00 or
par2 files). MacNZB calls those completed (or incomplete), but the folder monitor has nothing to file, so the
issue would stay Snatched forever: they are reported as failed. For a failed (or incomplete) job it calls Mylar's
downloadFailed API. The first time a
download fails Mylar puts the same NZB back in the blackhole folder for MacNZB to try again; if it fails a
second time Mylar marks the download as failed so that result is never grabbed again and, with automatic
failed download handling on, searches for the issue again.

Configure it with autoProcessComics.cfg - in this folder or in the post-processing folder above it:

    [Mylar]
    host=localhost
    port=8090
    apikey=<Mylar's API key: Settings > Web Interface > API>
    web_root=
    ssl=0

Needs only the Python 3 standard library. Exits 0 when there was nothing to do or Mylar handled the report.
"""
import configparser
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 60
CONFIG_NAME = 'autoProcessComics.cfg'
# files Mylar can file - a multi-part RAR counts only when its first part (.rar) is there
COMIC_EXTENSIONS = ('.cbr', '.cbz', '.cb7', '.cbt', '.pdf', '.epub', '.rar', '.zip', '.7z')


def job_from_environment(environ=None, argv=None):
    environ = os.environ if environ is None else environ
    argv = sys.argv[1:] if argv is None else argv
    args = list(argv) + [None] * 3
    return {
        'directory': environ.get('MACNZB_DIRECTORY') or args[0] or '',
        'name': environ.get('MACNZB_NAME') or args[1] or '',
        'status': (environ.get('MACNZB_STATUS') or args[2] or '').strip().lower(),
        'message': environ.get('MACNZB_MESSAGE') or '',
        'nzb_file': environ.get('MACNZB_NZB_NAME') or '',
    }


def find_config(script_dir):
    for folder in (script_dir, os.path.dirname(script_dir)):
        path = os.path.join(folder, CONFIG_NAME)
        if os.path.isfile(path):
            return path
    return None


def load_config(path):
    config = configparser.ConfigParser()
    config.read(path)
    if not config.has_section('Mylar'):
        raise ValueError('%s has no [Mylar] section' % path)
    mylar = config['Mylar']
    apikey = (mylar.get('apikey') or '').strip()
    if not apikey:
        raise ValueError('No apikey in %s - copy it from Mylar (Settings > Web Interface > API)' % path)
    protocol = 'https' if mylar.get('ssl', '0').strip() in ('1', 'true', 'True') else 'http'
    web_root = (mylar.get('web_root') or '').strip().rstrip('/')
    if web_root and not web_root.startswith('/'):
        web_root = '/' + web_root
    url = '%s://%s:%s%s/api' % (protocol, mylar.get('host', 'localhost').strip(), mylar.get('port', '8090').strip(), web_root)
    return url, apikey


def has_comic(directory):
    """True if the folder holds a file Mylar can file, None if the folder can't be read (eg. it's gone)."""
    if not directory or not os.path.isdir(directory):
        return None
    for root, _dirs, files in os.walk(directory):
        for f in files:
            # an empty file (eg. a post whose articles are all gone) isn't a comic either
            if f.lower().endswith(COMIC_EXTENSIONS) and not f.startswith('._') and os.path.getsize(os.path.join(root, f)) > 0:
                return True
    return False


def report_failure(url, apikey, job, opener=urllib.request.urlopen):
    params = {'cmd': 'downloadFailed', 'apikey': apikey, 'nzb_name': job['name'],
              'nzb_folder': job['directory'], 'status': job['status'], 'message': job['message']}
    if job.get('nzb_file'):
        params['nzb_file'] = job['nzb_file']
    with opener(url + '?' + urllib.parse.urlencode(params), timeout=TIMEOUT) as response:
        return json.loads(response.read().decode('utf-8'))


def main(environ=None, argv=None, opener=urllib.request.urlopen):
    job = job_from_environment(environ, argv)
    if job['status'] in ('completed', 'incomplete') and has_comic(job['directory']) is False:
        # Mylar leaves completed (and incomplete) downloads to its folder monitor - which has nothing to file
        job['message'] = '%s, but the download holds no comic file' % job['status']
        job['status'] = 'failed'
        print('%s: %s - reporting it to Mylar as failed.' % (job['name'] or 'job', job['message']))
    if job['status'] not in ('failed', 'incomplete'):
        print('%s: %s - nothing to report to Mylar.' % (job['name'] or 'job', job['status'] or 'no status'))
        return 0
    if not job['name']:
        print('ERROR: no job name was passed (MACNZB_NAME).')
        return 1

    config_path = find_config(os.path.dirname(os.path.abspath(__file__)))
    if config_path is None:
        print('ERROR: %s not found - copy autoProcessComics.cfg.sample next to this script and fill it in.' % CONFIG_NAME)
        return 1
    try:
        url, apikey = load_config(config_path)
    except (ValueError, configparser.Error) as e:
        print('ERROR: %s' % e)
        return 1

    try:
        reply = report_failure(url, apikey, job, opener)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print('ERROR: unable to reach Mylar at %s: %s' % (url, e))
        return 1
    if not reply.get('success'):
        print('ERROR: Mylar refused the report: %s' % (reply.get('error') or {}).get('message', reply))
        return 1
    data = reply.get('data') or {}
    print('Mylar: %s%s' % (data.get('reason'), (' (IssueID %s)' % data['issueid']) if data.get('issueid') else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main())
