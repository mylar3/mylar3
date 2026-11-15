#  This file is part of Mylar.
#
#  Mylar is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mylar is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mylar.  If not, see <http://www.gnu.org/licenses/>.

import hashlib
import os
import re
import shutil
import threading
import time
import urllib.parse

import requests

import mylar
from mylar import db, helpers, logger

API_URL = 'https://pixeldrain.com/api'
LINK_TYPE = 'GC-Pixel'
TIMEOUT = (30, 60)
CHUNK_SIZE = 1024 * 1024
DOWNLOAD_ATTEMPTS = 3

# pixeldrain.com/u/<id> (file), pixeldrain.com/l/<id> (list), pixeldrain.com/api/file/<id>
_LINK_RE = re.compile(r'pixeldrain\.(?:com|net)/(?:(u|l)/|api/(file|list)/)([A-Za-z0-9_-]+)', re.I)

# availability values that mean pixeldrain wants a captcha because of download volume
_RATE_LIMIT_HINTS = ('rate_limit', 'download_limit', 'captcha')

_cooldown_lock = threading.Lock()
_cooldown_until = 0


def in_cooldown():
    """True while pixeldrain recently rate-limited us and other hosts should be preferred."""
    with _cooldown_lock:
        return time.time() < _cooldown_until


def start_cooldown(reason):
    global _cooldown_until
    minutes = mylar.CONFIG.PIXELDRAIN_COOLDOWN or 0
    if minutes <= 0:
        return
    with _cooldown_lock:
        _cooldown_until = time.time() + minutes * 60
    logger.warn('[PixelDrain] %s - preferring other hosts for the next %s minutes.' % (reason, minutes))


def parse_link(url):
    """Returns (kind, id) where kind is 'file' or 'list', or None if url isn't a pixeldrain link."""
    if not url:
        return None
    match = _LINK_RE.search(urllib.parse.unquote(url))
    if not match:
        return None
    kind = 'list' if (match.group(1) or match.group(2) or '').lower() in ('l', 'list') else 'file'
    return kind, match.group(3)


class PixelDrainError(Exception):
    def __init__(self, message, rate_limited=False, retryable=False):
        super().__init__(message)
        self.rate_limited = rate_limited
        self.retryable = retryable


class PixelDrain(object):

    def __init__(self):
        self.dl_location = mylar.CONFIG.DDL_LOCATION
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0',
            'Referer': 'https://pixeldrain.com',
        }
        self.session = requests.Session()
        self.session.headers.update(self.headers)

        if mylar.CONFIG.PIXELDRAIN_API_KEY:
            # pixeldrain authenticates API keys as the password of HTTP basic auth
            self.session.auth = ('', mylar.CONFIG.PIXELDRAIN_API_KEY)

        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http':  mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY
            })

    def _failure(self, filename=None):
        return {"success": False, "filename": filename, "path": None, "link_type_failure": LINK_TYPE}

    def ddl_download(self, link, id, issueid):
        self.id = id
        if self.dl_location is not None and not os.path.isdir(self.dl_location):
            checkdirectory = mylar.filechecker.validateAndCreateDirectory(self.dl_location, True)
            if not checkdirectory:
                logger.warn('[PixelDrain][ABORTING] Error trying to validate/create DDL download directory: %s.' % self.dl_location)
                return self._failure()

        try:
            target = self.resolve(link)
            if target is None:
                logger.warn('[PixelDrain] %s did not resolve to a pixeldrain file or list.' % link)
                return self._failure()
            kind, pd_id = target
            logger.fdebug('[PixelDrain] resolved %s to %s %s' % (link, kind, pd_id))

            if kind == 'list':
                return self.download_list(pd_id, issueid)

            info = self.file_info(pd_id)
            self.record(info['name'], info['size'])
            return self.download_file(info, issueid)
        except PixelDrainError as e:
            logger.warn('[PixelDrain] %s' % e)
            failure = self._failure()
            if e.rate_limited:
                start_cooldown(str(e))
                failure['rate_limited'] = True
            return failure
        except Exception as e:
            logger.warn('[PixelDrain][ERROR] Unexpected error downloading %s: %s' % (link, e))
            return self._failure()

    def resolve(self, link):
        target = parse_link(link)
        if target is not None:
            return target
        # GetComics usually hands out a redirect - follow it without downloading anything
        with self.session.get(link, stream=True, timeout=TIMEOUT, allow_redirects=True) as r:
            for url in [h.headers.get('Location') for h in r.history] + [r.url]:
                target = parse_link(url)
                if target is not None:
                    return target
        return None

    def _get_json(self, url):
        r = self.session.get(url, timeout=TIMEOUT)
        if r.status_code == 404:
            raise PixelDrainError('%s not found (removed or invalid link).' % url)
        if r.status_code == 429:
            raise PixelDrainError('Rate limited by pixeldrain.', rate_limited=True)
        if r.status_code != 200:
            raise PixelDrainError('Unexpected response %s from %s.' % (r.status_code, url), retryable=r.status_code >= 500)
        try:
            return r.json()
        except ValueError:
            raise PixelDrainError('Invalid JSON returned from %s.' % url)

    def file_info(self, file_id):
        info = self._get_json('%s/file/%s/info' % (API_URL, file_id))
        logger.fdebug('[PixelDrain] info response: %s' % info)
        availability = info.get('availability') or ''
        if availability:
            raise PixelDrainError('File %s is not available (%s).' % (file_id, availability),
                                  rate_limited=any(h in availability for h in _RATE_LIMIT_HINTS))
        if info.get('can_download') is False:
            raise PixelDrainError('File %s cannot be downloaded right now.' % file_id)
        return {'id': info.get('id') or file_id,
                'name': os.path.basename(info['name']),
                'size': int(info['size']),
                'hash_sha256': info.get('hash_sha256')}

    def record(self, filename, filesize):
        logger.info('[PixelDrain] Writing to db: %s [%s]' % (filename, filesize))
        db.DBConnection().upsert(
            'ddl_info',
            {'filename': str(filename), 'remote_filesize': str(filesize), 'size': helpers.human_size(filesize)},
            {'id': self.id},
        )

    def download_file(self, info, issueid, dest_dir=None, tag_issueid=True):
        file, ext = os.path.splitext(info['name'])
        filename = '%s[__%s__]%s' % (file, issueid, ext) if tag_issueid else info['name']
        filepath = os.path.join(dest_dir or self.dl_location, filename)

        if tag_issueid:
            db.DBConnection().upsert('ddl_info', {'tmp_filename': filename}, {'id': self.id})

        try:
            self.fetch(info, filepath)
        except PixelDrainError:
            self._remove(filepath)
            raise

        logger.info('[PixelDrain] ddl_linked - filename: %s' % filename)
        if ext.lower() == '.zip' and tag_issueid:
            ggc = mylar.getcomics.GC()
            return ggc.zip_zip(self.id, str(filepath), filename)
        return {"success": True, "filename": filename, "path": str(filepath)}

    def download_list(self, list_id, issueid):
        listing = self._get_json('%s/list/%s' % (API_URL, list_id))
        files = listing.get('files') or []
        if not files:
            raise PixelDrainError('List %s is empty.' % list_id)
        title = helpers.filesafe(listing.get('title') or list_id)
        folder = os.path.join(self.dl_location, '%s[__%s__]' % (title, issueid))
        os.makedirs(folder, exist_ok=True)
        total = sum(int(f.get('size') or 0) for f in files)
        self.record(title, total)
        logger.info('[PixelDrain] Downloading list %s (%s files) to %s' % (list_id, len(files), folder))
        try:
            for f in files:
                info = self.file_info(f['id'])
                self.download_file(info, issueid, dest_dir=folder, tag_issueid=False)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # filename None tells the DDL queue to post-process the whole folder
        return {"success": True, "filename": None, "path": folder}

    def fetch(self, info, filepath):
        """Download (resuming partial data where possible) and verify size / sha256."""
        url = '%s/file/%s' % (API_URL, info['id'])
        expected = info['size']
        last_error = None
        for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
            have = os.path.getsize(filepath) if os.path.exists(filepath) else 0
            if have > expected:
                self._remove(filepath)
                have = 0
            if have == expected and expected > 0:
                break
            headers = {'Range': 'bytes=%s-' % have} if have else {}
            try:
                with self.session.get(url, headers=headers, stream=True, timeout=TIMEOUT) as r:
                    self._check_download_response(r)
                    mode = 'ab' if (have and r.status_code == 206) else 'wb'
                    if mode == 'wb' and have:
                        logger.fdebug('[PixelDrain] server ignored resume request - restarting download.')
                    logger.fdebug('[PixelDrain] attempt %s: downloading %s (%s of %s bytes already present)' % (attempt, info['name'], have if mode == 'ab' else 0, expected))
                    with open(filepath, mode) as f:
                        for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                            if chunk:
                                f.write(chunk)
            except PixelDrainError as e:
                if not e.retryable:
                    raise
                last_error = e
            except (requests.exceptions.RequestException, OSError) as e:
                last_error = e
                logger.warn('[PixelDrain] Download interrupted (attempt %s/%s): %s' % (attempt, DOWNLOAD_ATTEMPTS, e))
            else:
                if os.path.getsize(filepath) == expected:
                    break
                last_error = 'incomplete download'
            time.sleep(min(30, 5 * attempt))
        else:
            raise PixelDrainError('Download of %s failed after %s attempts: %s' % (info['name'], DOWNLOAD_ATTEMPTS, last_error))

        actual = os.path.getsize(filepath)
        if actual != expected:
            raise PixelDrainError('Size mismatch for %s: got %s bytes, expected %s.' % (info['name'], actual, expected))
        if info.get('hash_sha256'):
            digest = hashlib.sha256()
            with open(filepath, 'rb') as f:
                for block in iter(lambda: f.read(CHUNK_SIZE), b''):
                    digest.update(block)
            if digest.hexdigest().lower() != info['hash_sha256'].lower():
                raise PixelDrainError('SHA-256 mismatch for %s - file is corrupt.' % info['name'])
            logger.fdebug('[PixelDrain] SHA-256 verified for %s' % info['name'])
        logger.fdebug('[PixelDrain] download completed - %s bytes' % actual)

    @staticmethod
    def _check_download_response(r):
        if r.status_code in (200, 206) and 'application/json' not in r.headers.get('Content-Type', ''):
            return
        message = ''
        try:
            body = r.json()
            message = body.get('value') or body.get('message') or ''
        except ValueError:
            pass
        rate_limited = r.status_code == 429 or any(h in message for h in _RATE_LIMIT_HINTS)
        raise PixelDrainError(('Download refused by pixeldrain (HTTP %s %s' % (r.status_code, message)).strip() + ').',
                              rate_limited=rate_limited, retryable=r.status_code >= 500)

    @staticmethod
    def _remove(filepath):
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
        except OSError as e:
            logger.warn('[PixelDrain] Unable to remove partial download %s: %s' % (filepath, e))
