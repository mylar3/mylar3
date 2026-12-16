# -*- coding: utf-8 -*-
# This file is part of Mylar.
#
# Mylar is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Mylar is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Mylar.  If not, see <http://www.gnu.org/licenses/>.


import requests
import urllib.parse
import os
import sys
import traceback
import errno
import re
import time
import datetime
from bs4 import BeautifulSoup
import requests
import zipfile
import shutil
import json
import threading
import mylar
from operator import itemgetter
from mylar import db, logger, helpers, search_filer
from mylar.downloaders.jdownloader2 import JDownloader2
from mylar.downloaders import pixeldrain


MAIN_LINK_TYPES = ('GC-Main', 'GC-Mirror', 'GC_Mirror')
_MAIN_SITES = ('download now', 'mirror download', 'main server')

_main_cooldown_lock = threading.Lock()
_main_cooldown_until = 0


def is_main_site(site):
    """site is a tmp_sites entry such as 'HD-Digital:download now' or a bare link title."""
    return site.split(':', 1)[-1].lower() in _MAIN_SITES


def main_in_cooldown():
    """True while the GetComics main/mirror servers (fsN.comicfiles.ru) recently rate-limited us."""
    with _main_cooldown_lock:
        return time.time() < _main_cooldown_until


def start_main_cooldown(reason):
    global _main_cooldown_until
    minutes = mylar.CONFIG.DDL_MAIN_COOLDOWN or 0
    if minutes <= 0:
        return
    with _main_cooldown_lock:
        already = time.time() < _main_cooldown_until
        _main_cooldown_until = time.time() + minutes * 60
    if not already:
        logger.warn('[MAIN-SERVER] %s - preferring other hosts for the next %s minutes.' % (reason, minutes))


def drop_sites_if_alternatives(tmp_links, tmp_sites, site_position, is_site, label):
    """Remove links for a rate-limited host so another host is chosen - but only when another
    host exists (otherwise the rate-limited host is still worth a try)."""
    if not any(is_site(s) for s in tmp_sites) or all(is_site(s) for s in tmp_sites):
        return tmp_links, tmp_sites, site_position
    logger.info('[%s] Recently rate-limited - using another host for this download.' % label)
    keep = [n for n, s in enumerate(tmp_sites) if not is_site(s)]
    tmp_links = [tmp_links[n] for n in keep]
    tmp_sites = [tmp_sites[n] for n in keep]
    return tmp_links, tmp_sites, {s: n for n, s in enumerate(tmp_sites)}


def drop_pixeldrain_if_alternatives(tmp_links, tmp_sites, site_position):
    return drop_sites_if_alternatives(tmp_links, tmp_sites, site_position, lambda s: 'pixeldrain' in s, 'PixelDrain')


def drop_main_if_alternatives(tmp_links, tmp_sites, site_position):
    return drop_sites_if_alternatives(tmp_links, tmp_sites, site_position, is_main_site, 'MAIN-SERVER')


# fallback link choice per DDL_PRIORITY_ORDER entry, best first
FALLBACK_SITES = {
    'mega': ('SD-Digital:mega', 'normal:mega', 'normal:mega link'),
    'pixeldrain': ('SD-Digital:pixeldrain', 'normal:pixeldrain'),
    'mediafire': ('SD-Digital:mediafire', 'normal:mediafire'),
    'main': ('SD-Digital:download now', 'SD-Digital:mirror download', 'normal:download now', 'normal:mirror download'),
}
HOST_MATCH = {
    'mega': lambda s: 'mega' in s,
    'pixeldrain': lambda s: 'pixel' in s,
    'mediafire': lambda s: 'mediafire' in s,
    'main': is_main_site,
}


def first_site(site_position, keys, host_match):
    """First of keys present on the page, else any site of that host, else None."""
    for key in keys:
        if key in site_position:
            return key
    return next((s for s in site_position if host_match(s)), None)


def is_gc_url(url):
    """True for links on the GetComics site itself (which sits behind Cloudflare)."""
    host = (urllib.parse.urlsplit(url or '').hostname or '').lower()
    gc_host = (urllib.parse.urlsplit(mylar.GC_URL).hostname or '').lower()
    return bool(host) and any(host == h or host.endswith('.' + h) for h in (gc_host, 'getcomics.org', 'getcomics.info'))


def flaresolverr_endpoint(url=None):
    """FlareSolverr's API address. Its API lives at /v1 - a bare http://host:port (as people often
    enter it) only answers 405, so add /v1 when no path was given."""
    url = (url if url is not None else mylar.CONFIG.FLARESOLVERR_URL or '').strip()
    if url and urllib.parse.urlsplit(url).path in ('', '/'):
        url = url.rstrip('/') + '/v1'
    return url


def is_gc_file_host(url):
    """True for the GetComics download servers (fsN.comicfiles.ru), which also sit behind Cloudflare."""
    host = (urllib.parse.urlsplit(url or '').hostname or '').lower()
    return host == 'comicfiles.ru' or host.endswith('.comicfiles.ru')


# -- download robustness ------------------------------------------------------------------------
# A download is retried on the same host (resuming from what's already on disk) after a dropped
# connection, a read timeout or a 5xx answer. It only gives up - and moves on to the next host -
# after DOWNLOAD_ATTEMPTS tries in a row that made no progress.
DOWNLOAD_ATTEMPTS = 4
RETRY_BACKOFF = (5, 15, 30, 60)
# a 429 with a Retry-After up to this many seconds is waited out; anything longer moves to another host
RATE_LIMIT_MAX_WAIT = 120
RETRYABLE_STATUS = (500, 502, 503, 504, 520, 521, 522, 523, 524)
_sleep = time.sleep

# Cloudflare cookies FlareSolverr solved for hosts other than GetComics itself (eg. fs2.comicfiles.ru),
# shared by every download: host -> list of cookie dicts. cf_clearance is tied to the user agent too,
# which is the FlareSolverr one already applied from the GetComics cookies.
_host_cookie_lock = threading.Lock()
_host_cookies = {}


def _backoff(attempt):
    return RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]


def _retry_after(response):
    value = (response.headers.get('Retry-After') or '').strip()
    return int(value) if value.isdigit() else None


def cf_challenged(response):
    """True when Cloudflare answered with a challenge page instead of the real response."""
    if response.status_code not in (403, 429, 503):
        return False
    if (response.headers.get('cf-mitigated') or '').lower() == 'challenge':
        return True
    return 'cloudflare' in (response.headers.get('Server') or '').lower() and response.status_code != 429


class DDLError(Exception):
    def __init__(self, message, rate_limited=False, retryable=False, challenged=False, retry_after=None, url=None):
        super().__init__(message)
        self.url = url  # where it happened (after redirects)
        self.rate_limited = rate_limited
        self.retryable = retryable
        self.challenged = challenged
        self.retry_after = retry_after


def download_filename(response, issueid):
    """Name for a downloaded file: Content-Disposition when given, else the final URL - made safe
    for the filesystem and tagged with the issueid for post-processing."""
    name = None
    disposition = response.headers.get('Content-Disposition') or ''
    m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", disposition, re.I)
    if m:
        name = urllib.parse.unquote(m.group(1).strip().strip('"'))
    else:
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', disposition, re.I)
        if m:
            name = m.group(1).strip()
            try:
                # requests decodes headers as latin-1; servers usually send utf-8
                name = name.encode('latin-1').decode('utf-8')
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
    if not name:
        name = urllib.parse.unquote(urllib.parse.urlsplit(response.url).path)
    name = os.path.basename(name.replace('\\', '/')).strip()
    name = re.sub('GetComics.INFO', '', name, flags=re.I).strip()
    name = re.sub(r'[\x00-\x1f<>:"|?*]', '', name)
    file, ext = os.path.splitext(name)
    if not file:
        file = 'download'
    return '%s[__%s__]%s' % (file.strip(), issueid, ext)

class GC(object):

    def cookie_receipt(self, main_url=None):
        #self.session_path = self.session_path if self.session_path is not None else os.path.join(mylar.CONFIG.SECURE_DIR, ".gc_cookies.dat")

        # if main_url is not None, it's being passed via the test on the config page.
        flare_test = False
        if main_url is None:
            if mylar.CONFIG.ENABLE_FLARESOLVERR:
                # (ie. http://192.168.2.2:8191/v1 )
                main_url = flaresolverr_endpoint()
            else:
                main_url = mylar.GC_URL
        else:
            flare_test = True
            main_url = flaresolverr_endpoint(main_url)

        test_success = False
        if not os.path.exists(self.session_path):

            if any([mylar.CONFIG.ENABLE_FLARESOLVERR, flare_test is True]):
                logger.fdebug('[GC_Cookie_Creator] GetComics Session cookie does not exist. Attempting to create.')
                #get the coookies here for use down-below
                get_cookies = self.session.post(
                              main_url,
                              json={'url': mylar.GC_URL, 'cmd': 'request.get'},
                              verify=False,
                              headers=self.flare_headers,
                              timeout=30,
                              )
                if get_cookies.status_code == 200:
                    try:
                        gc_json = get_cookies.json()
                        gc_cookie = gc_json['solution']['cookies']
                        user_agent = gc_json['solution'].get('userAgent')
                        with open(self.session_path, 'w') as f:
                            json.dump({'cookies': gc_cookie, 'userAgent': user_agent}, f)
                    except Exception as e:
                        logger.warn('[GC_Cookie_Saver] Unable to save cookie to file - will try to recreate later.')
                    else:
                        logger.fdebug('[GC_Cookie_Saver] Successfully saved cookie to file.')
                        self._apply_cookies(gc_cookie, user_agent)
                        test_success = True
            else:
                # if flaresolverr isn't used and the cookies file doesn't already exist
                #  - no need to store cookies since they're empty normally.
                #  - if GC starts to send it with the headers, then we can enable this
                pass
                #get_cookies = self.session.get(
                #              main_url,
                #              verify=True,
                #              headers=self.headers,
                #              timeout=30,
                #              )
                #if get_cookies.status_code == 200:
                #    try:
                #        gc_cookie = get_cookies.cookies.get_dict()
                #        with open(self.session_path, 'w') as f:
                #            json.dump(gc_cookie, f)
                #    except Exception as e:
                #        logger.warn('[GC_Cookie_Saver] Unable to save cookie to file - will try to recreate later. Error: %s' % e)
                #        if os.path.isfile(self.session_path):
                #            os.remove(self.session_path)
                #    else:
                #        if gc_cookie is not None:
                #            logger.fdebug('[GC_Cookie_Saver] Successfully saved cookie to file.')
                #            for c in gc_cookie:
                #               self.session.cookies.set(name=c['name'], value=c['value'])
                #        test_success = True

        else:
            logger.fdebug('[GC_Cookie_Loader] GetComics Session cookie found. Attempting to load...')
            try:
                with open(self.session_path, 'r') as f:
                    gc_load = json.load(f)
                # older builds saved only the cookie list
                if isinstance(gc_load, dict):
                    self._apply_cookies(gc_load.get('cookies') or [], gc_load.get('userAgent'))
                else:
                    self._apply_cookies(gc_load, None)
            except Exception as e:
                #logger.warn('[GC_Cookie_Loader] Unable to load cookie from file - will recreate. Error: %s' % e)
                if os.path.isfile(self.session_path):
                    os.remove(self.session_path)
            else:
                logger.fdebug('[GC_Cookie_Loader] Successfully loaded cookie from file.')
                test_success = True

        if flare_test is True:
            return test_success


    def _apply_cookies(self, cookies, user_agent):
        for c in cookies:
            # keep each cookie on its own site - GetComics and its download servers both use a cf_clearance
            if c.get('domain'):
                self.session.cookies.set(name=c['name'], value=c['value'], domain=c['domain'], path=c.get('path') or '/')
            else:
                self.session.cookies.set(name=c['name'], value=c['value'])
        if user_agent:
            # Cloudflare only honours cf_clearance alongside the user agent that solved the challenge
            self.headers['User-Agent'] = user_agent

    def refresh_cookies(self):
        """Throw away the saved (probably expired) Cloudflare cookies and ask FlareSolverr again."""
        if os.path.isfile(self.session_path):
            os.remove(self.session_path)
        self.session.cookies.clear()
        self.cookie_receipt()
        self._apply_host_cookies()

    def _apply_host_cookies(self):
        with _host_cookie_lock:
            cookies = [c for host_cookies in _host_cookies.values() for c in host_cookies]
        if cookies:
            self._apply_cookies(cookies, None)

    def solve_host(self, url):
        """Have FlareSolverr pass the Cloudflare challenge for url's host and keep the cookies for
        every later download from that host. Returns True when cookies were obtained."""
        if not (mylar.CONFIG.ENABLE_FLARESOLVERR and mylar.CONFIG.FLARESOLVERR_URL):
            return False
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or '').lower()
        if not host:
            return False
        # ask for the host's front page - pointing the browser at the file itself would download it
        root = '%s://%s/' % (parts.scheme or 'https', parts.netloc)
        logger.fdebug('[DDL] Cloudflare challenge from %s - asking FlareSolverr for cookies.' % host)
        try:
            resp = self.session.post(flaresolverr_endpoint(), headers=self.flare_headers, timeout=90,
                                     json={'url': root, 'cmd': 'request.get', 'maxTimeout': 60000})
            solution = resp.json().get('solution') or {}
        except Exception as e:
            logger.warn('[DDL] FlareSolverr could not solve the challenge for %s: %s' % (host, e))
            return False
        cookies = [c for c in solution.get('cookies') or [] if c.get('name')]
        if resp.status_code != 200 or not cookies:
            logger.warn('[DDL] FlareSolverr returned no cookies for %s (HTTP %s).' % (host, resp.status_code))
            return False
        for c in cookies:
            c.setdefault('domain', host)
        with _host_cookie_lock:
            _host_cookies[host] = cookies
        self._apply_cookies(cookies, solution.get('userAgent'))
        return True

    def _solve_challenge(self, link):
        if is_gc_url(link):
            if not (mylar.CONFIG.ENABLE_FLARESOLVERR and mylar.CONFIG.FLARESOLVERR_URL):
                return False
            self.refresh_cookies()
            return True
        return self.solve_host(link)

    def _flaresolverr_resolve(self, link):
        """Let FlareSolverr's browser follow the link and report where it ended up."""
        resp = self.session.post(
            flaresolverr_endpoint(),
            json={'url': link, 'cmd': 'request.get', 'maxTimeout': 60000},
            headers=self.flare_headers,
            timeout=90,
        )
        try:
            solution = resp.json().get('solution') or {}
        except ValueError:
            solution = {}
        final = solution.get('url')
        if resp.status_code != 200 or not final:
            raise DDLError('FlareSolverr could not resolve %s (HTTP %s)' % (link, resp.status_code))
        return final

    def resolve_link(self, link, max_hops=6):
        """Follow a GetComics (/dls/ etc.) redirect link with Mylar's Cloudflare cookies and return the
        first URL off the GetComics site - so an external downloader such as JD2, which doesn't have
        those cookies, is never sent to a Cloudflare protected page. If the file is served from
        GetComics itself, that URL is returned (is_gc_url() is then still True)."""
        self.cookie_receipt()
        refreshed = False
        url = link
        hops = 0
        while hops < max_hops:
            r = self.session.get(url, headers=self.headers, allow_redirects=False, stream=True, timeout=(30, 30))
            r.close()
            if cf_challenged(r):
                if mylar.CONFIG.ENABLE_FLARESOLVERR and mylar.CONFIG.FLARESOLVERR_URL:
                    if not refreshed:
                        logger.fdebug('[GC-RESOLVE] Cloudflare challenge on %s - refreshing FlareSolverr cookies.' % url)
                        refreshed = True
                        self.refresh_cookies()
                        continue
                    logger.fdebug('[GC-RESOLVE] Still challenged with fresh cookies - letting FlareSolverr follow %s' % url)
                    return self._flaresolverr_resolve(url)
                raise DDLError('Cloudflare challenge on %s (enable FlareSolverr in the DDL settings)' % url)
            location = r.headers.get('Location')
            if r.is_redirect and location:
                url = urllib.parse.urljoin(url, location)
                hops += 1
                if not is_gc_url(url):
                    return url
                continue
            if r.status_code in (200, 206):
                return url
            raise DDLError('HTTP %s returned for %s' % (r.status_code, url), rate_limited=r.status_code == 429)
        raise DDLError('too many redirects resolving %s' % link)

    def __init__(self, query=None, issueid=None, comicid=None, oneoff=False, session_path=None, provider_stat=None):

        self.valreturn = []

        self.flare_headers = {
            'Content-type': 'application/json'
        }

        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1',
            'Referer': mylar.GC_URL,
        }

        self.session = requests.Session()

        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http':  mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY
            })

        self.session_path = session_path if session_path is not None else os.path.join(mylar.CONFIG.SECURE_DIR, ".gc_cookies.dat")

        self.url = mylar.GC_URL

        self.query = query  #{'comicname', 'issue', year'}

        self.comicid = comicid

        self.issueid = issueid

        self.oneoff = oneoff

        self.search_format = ['"%s #%s (%s)"', '%s #%s (%s)', '%s #%s', '%s %s']

        self.pack_receipts = ['+ TPBs', '+TPBs', '+ TPB', '+TPB', 'TPB', '+ Deluxe Books', '+ Annuals', '+Annuals', ' & ']

        self.provider_stat = provider_stat

        # True only once search() has run every query to the end without an
        # error or a refused page, i.e. an empty result really means "not there".
        self.search_complete = False
        self._search_blocked = False

        self.jd2 = None
        if mylar.CONFIG.JD2_ENABLE and mylar.CONFIG.JD2_URL:
            try:
                self.jd2 = JDownloader2(base_url=mylar.CONFIG.JD2_URL)
                logger.fdebug('[JD2] Initialized JD2 helper in GetComics.')
            except Exception as err:
                logger.warn('[JD2] Unable to initialize helper: %s', err)
                self.jd2 = None

    def search(self,is_info=None):

        self.search_complete = False
        self._search_blocked = False
        self.cookie_receipt()

        try:
            reversed_order = True
            if is_info is not None:
                if is_info['chktpb'] == 0:
                    logger.debug('removing query from loop that accounts for no issue number')
                else:
                    self.search_format.insert(0, self.query['comicname'])
                    logger.debug('setting no issue number query to be first due to no issue number')

            if mylar.CONFIG.PACK_PRIORITY:
                #t_sf = self.search_format.pop(len(self.search_format)-1) #pop the last search query ('%s %s')
                #add it in 1st so that packs will get searched for (hopefully first)
                self.search_format.insert(0, '%s %s' % (self.query['comicname'], self.query['year']))

            for sf in self.search_format:
                verified_matches = []
                sf_issue = self.query['issue']
                if is_info['chktpb'] == 1 and self.query['comicname'] == sf:
                    comicname = re.sub(r'[\&\:\?\,\/\-]', '', self.query['comicname'])
                    comicname = re.sub("\\band\\b", '', comicname, flags=re.I)
                    comicname = re.sub("\\bthe\\b", '', comicname, flags=re.I)
                    queryline = re.sub(r'\s+', ' ', comicname)
                else:
                    if any([self.query['issue'] == 'None', self.query['issue'] is None]):
                        sf_issue = None
                    if sf.count('%s') == 3:
                        if sf == self.search_format[1]:
                            #don't modify the specific query that is around quotation marks.
                            if any([r'/' in self.query['comicname'], r':' in self.query['comicname']]):
                                self.query['comicname'] = re.sub(r'[/|:]', ' ', self.query['comicname'])
                                self.query['comicname'] = re.sub(r'\s+', ' ', self.query['comicname'])
                        if sf_issue is None:
                            splits = sf.split(' ')
                            splits.pop(1)
                            queryline = ' '.join(splits) % (self.query['comicname'], self.query['year'])
                        else:
                            queryline = sf % (self.query['comicname'], sf_issue, self.query['year'])
                    else:
                        #logger.fdebug('[%s] self.search_format: %s' % (len(self.search_format), sf))
                        if len(self.search_format) == 5 and sf == self.search_format[4]:
                            splits = sf.split(' ')
                            splits.pop(1)
                            queryline = ' '.join(splits) % (self.query['comicname'])
                        else:
                            sf_count = len([m.start() for m in re.finditer('(?=%s)', sf)])
                            if sf_count == 0:
                                # this is the injected search format above that's already replaced values
                                queryline = sf
                            elif sf_count == 2:
                                queryline = sf % (self.query['comicname'], sf_issue)
                            elif sf_count == 3:
                                queryline = sf % (self.query['comicname'], sf_issue, self.query['year'])
                            else:
                                queryline = sf % (self.query['comicname'])

                if not queryline:
                    continue

                logger.fdebug('[DDL-QUERY] Query set to: %s' % queryline)

                result_generator = self.perform_search_queries(queryline)
                sfs = search_filer.search_check()
                match = sfs.check_for_first_result(
                    result_generator, is_info, prefer_pack=mylar.CONFIG.PACK_PRIORITY
                )
                if match is not None:
                    verified_matches = [match]
                    logger.fdebug('verified_matches: %s' % (verified_matches,))
                    break
                logger.fdebug('sleep...%s%s' % (mylar.CONFIG.DDL_QUERY_DELAY, 's'))
                time.sleep(mylar.CONFIG.DDL_QUERY_DELAY)

        except requests.exceptions.Timeout as e:
            logger.warn(
                'Timeout occured fetching data from DDL: %s' % e
            )
            return 'no results'
        except requests.exceptions.ConnectionError as e:
            logger.warn(
                '[WARNING] Connection refused to DDL site, stopped by a small tank.'
                ' Error returned as : %s' % e
            )
            if any(
                [
                    errno.ETIMEDOUT,
                    errno.ECONNREFUSED,
                    errno.EHOSTDOWN,
                    errno.EHOSTUNREACH,
                ]
            ):
                helpers.disable_provider('DDL', 'Connection Refused.')
            return 'no results'
        except Exception as err:
            logger.warn(
                '[WARNING] Unable to scrape remote site, stopped by a small tank.'
                ' Error returned as : %s' % err
            )
            if 'Unable to identify Cloudflare IUAM' in str(err):
                helpers.disable_provider(
                    'DDL', 'Unable to identify Cloudflare IUAM Javascript on website'
                )

            # since we're capturing exceptions here, searches from the search module
            # won't get capture. So we need to do this so they get tracked.
            exc_type, exc_value, exc_tb = sys.exc_info()
            filename, line_num, func_name, err_text = traceback.extract_tb(
                exc_tb
            )[-1]
            tracebackline = traceback.format_exc()

            except_line = {
                'exc_type': exc_type,
                'exc_value': exc_value,
                'exc_tb': exc_tb,
                'filename': filename,
                'line_num': line_num,
                'func_name': func_name,
                'err': str(err),
                'err_text': err_text,
                'traceback': tracebackline,
                'comicname': None,
                'issuenumber': None,
                'seriesyear': None,
                'issueid': self.issueid,
                'comicid': self.comicid,
                'mode': None,
                'booktype': None,
            }

            helpers.log_that_exception(except_line)

            return 'no results'
        else:
            self.search_complete = not self._search_blocked
            if mylar.CONFIG.PACK_PRIORITY is True:
                #logger.fdebug('[PACK_PRIORITY:True] %s' % (sorted(verified_matches, key=itemgetter('pack'), reverse=True)))
                return sorted(verified_matches, key=itemgetter('pack'), reverse=True)
            else:
                #logger.fdebug('[PACK_PRIORITY:False] %s' % (sorted(verified_matches, key=itemgetter('pack'), reverse=False)))
                return sorted(verified_matches, key=itemgetter('pack'), reverse=False)

    def loadsite(self, id, link):

        title = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', 'getcomics-' + id)
        logger.fdebug('now loading info from local html to resolve via url: %s' % link)

        self.cookie_receipt()
        #logger.fdebug('session cookies: %s' % (self.session.cookies,))
        t = self.session.get(
            link,
            verify=True,
            headers=self.headers,
            stream=True,
           timeout=(30,30)
        )

        with open(title + '.html', 'wb') as f:
            for chunk in t.iter_content(chunk_size=1024):
                if chunk:  # filter out keep-alive new chunks
                    f.write(chunk)
                    f.flush()

    def perform_search_queries(self, queryline):
        next_url = self.url
        seen_urls = set()
        while next_url is not None:
            pause_the_search = mylar.CONFIG.DDL_QUERY_DELAY
            diff = mylar.search.check_time(self.provider_stat['lastrun']) # only limit the search queries - the other calls should be direct and not as intensive
            if diff < pause_the_search:
                logger.warn('[PROVIDER-SEARCH-DELAY][DDL] Waiting %s seconds before we fetch a search page again...' % (pause_the_search - int(diff)))
                time.sleep(pause_the_search - int(diff))
            else:
                logger.fdebug('[PROVIDER-SEARCH-DELAY][DDL] Last search page fetch took place %s seconds ago. We\'re clear...' % (int(diff)))

            gc_page = self.session.get(
                next_url + '/',
                params={'s': queryline},
                verify=True,
                headers=self.headers,
                timeout=(30,30)
            )

            # Either comms problems with the page, dead link, or a cloudflare issue
            if gc_page.status_code != 200:
                logger.warn(f"Search request not returned by GetComics (Code:{gc_page.status_code}).  This may be a CloudFlare block.")
                self._search_blocked = True
                break
            
            page_html = gc_page.text

            write_time = time.time()
            mylar.search.last_run_check(write={'DDL(GetComics)': {'id': 200, 'active': True, 'lastrun': write_time, 'type': 'DDL', 'hits': self.provider_stat['hits']+1}})
            self.provider_stat['lastrun'] = write_time
            page_results, next_url = self.parse_search_result(page_html, gc_page.status_code)

            #logger.fdebug('page_results: %s' % page_results)
            possible_choices = []
            for result in page_results:
                if 'Weekly' not in self.query.get('comicname', "") and 'Weekly' in result.get('title', ""):
                    continue
                if result["link"] in seen_urls:
                    continue
                seen_urls.add(result["link"])
                #if not mylar.CONFIG.PACK_PRIORITY:
                #    possible_choices.append(result)
                #else:
                yield result

            #if not mylar.CONFIG.PACK_PRIORITY and possible_choices:
            #    logger.info('[pack-last choices] possible choices to check before page-loading next page..: %s' % possible_choices)
            #    yield possible_choices

    def parse_search_result(self, page_html, status_code):
        resultlist = []
        soup = BeautifulSoup(page_html, 'html.parser')

        articles = soup.findAll("article")
        page_list = soup.find("ul", {"class": "page-numbers"})
        # A single-page result has "NO MORE ARTICLES" instead of numbers
        page_no = total_pages = "1"
        if page_list is not None:
            page_numbers = page_list.find_all("li")
            if len(page_numbers):
                total_pages = page_numbers[-1].text
            current_page_span = page_list.find("span", class_="current")
            if current_page_span is not None:
                page_no = current_page_span.text

        logger.fdebug(f'There are {len(articles)} results on page {page_no} (of {total_pages}) [Status Code: {status_code}]')

        for f in articles:
            id = f['id']
            lk = f.find('a')
            link = lk['href']
            titlefind = f.find("h1", {"class": "post-title"})
            title = titlefind.get_text(strip=True)
            title = re.sub('\u2013', '-', title).strip()

            pack_checker = self.check_for_pack(title, issue_in_pack=self.query['issue'])
            if pack_checker:
                issues = pack_checker['issues']
                gc_booktype = pack_checker['gc_booktype']
                pack = pack_checker['pack']
                series = pack_checker['series']
                title = pack_checker['title']
                filename = pack_checker['filename']
                year = pack_checker['year']
            else:
                if any(
                    [
                        'Marvel Week+' in title,
                        'INDIE Week+' in title,
                        'Image Week' in title,
                        'DC Week+' in title,
                    ]
                ):
                    continue
                else:
                    pack = False
                    issues = None
                    filename = series = title = None

            needle_style = "text-align: center;"
            option_find = f.find("p", {"style": needle_style})
            i = 0
            if option_find is None:
                # Some search results have the "option_find" HTML as escaped
                # text instead of actual HTML: try to salvage a option_find in
                # that case
                excerpt = f.find("p", class_="post-excerpt")
                if excerpt is not None and needle_style in excerpt.text:
                    option_find = BeautifulSoup(excerpt.text, "html.parser").find("p", {"style": needle_style})
                else:
                    continue
            while i <= 2 and option_find is not None:
                option_find = option_find.findNext(text=True)
                if 'Year' in option_find:
                    year = option_find.findNext(text=True)
                    year = re.sub(r'\|', '', year).strip()
                    if pack is True:
                        title = re.sub(r'\(' + year + r'\)', '', title).strip()
                else:
                    size = option_find.findNext(text=True)
                    if all(
                        [
                            re.sub(':', '', size).strip() != 'Size',
                            len(re.sub(r'[^0-9]', '', size).strip()) > 0,
                        ]
                    ):
                        if all(
                                  [
                                      '-' in size,
                                      re.sub(r'[^0-9]', '', size).strip() == '',
                                  ]
                        ):
                            size = None
                        if 'MB' in size:
                            size = re.sub('MB', 'M', size).strip()
                        if 'GB' in size:
                            size = re.sub('GB', 'G', size).strip()
                        if '//' in size:
                            nwsize = size.find('//')
                            size = re.sub(r'\[', '', size[:nwsize]).strip()
                        elif '/' in size:
                            nwsize = size.find('/')
                            size = re.sub(r'\[', '', size[:nwsize]).strip()
                        if '-' in size:
                            size = None
                    else:
                        size = '0M'
                i += 1
            dateline = f.find('time')
            datefull = dateline['datetime']
            datestamp = time.mktime(time.strptime(datefull, "%Y-%m-%d"))
            resultlist.append(
                {
                    "title": title,
                    "pubdate": datetime.datetime.fromtimestamp(
                        float(datestamp)
                    ).strftime('%a, %d %b %Y %H:%M:%S'),
                    "filename": filename,
                    "size": re.sub(' ', '', size).strip(),
                    "pack": pack,
                    "series": series,
                    "gc_booktype": gc_booktype,
                    "issues": issues,
                    "link": link,
                    "year": year,
                    "id": re.sub('post-', '', id).strip(),
                    "site": 'DDL(GetComics)',
                }
            )
            if pack:
                pck = 'yes'
                fname = filename
            else:
                pck = 'no'
                fname = title
            logger.fdebug('%s [%s] [PACK: %s]' % (fname, size, pck))

        older_posts_a = soup.find("a", class_="pagination-older")
        next_page = None
        if older_posts_a is not None:
            next_page = older_posts_a.get("href")

        return resultlist, next_page

    def parse_downloadresults(self, id, mainlink, comicinfo=None, packinfo=None, link_type_failure=None):
        try:
            booktype = comicinfo[0]['booktype']
        except Exception:
            booktype = None

        pack = pack_numbers = pack_issuelist = None
        logger.fdebug('packinfo: %s' % (packinfo,))

        if packinfo is not None:
            pack = packinfo['pack']
            pack_numbers = packinfo['pack_numbers']
            pack_issuelist = packinfo['pack_issuelist']
        else:
            try:
                pack = comicinfo[0]['pack']
            except Exception as e:
                pack = False

        myDB = db.DBConnection()
        series = None
        year = None
        size = None
        title = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', 'getcomics-' + id)

        if not os.path.exists(title):
            logger.fdebug('Unable to locate local cached html file - attempting to retrieve page results again..')
            self.loadsite(id, mainlink)

        soup = BeautifulSoup(open(title + '.html', encoding='utf-8'), 'html.parser')

        i = 0
        possible_more = None
        valid_links = {}
        multiple_links = None
        gather_links = []
        count_bees = 0
        looped_thru_once = True

        beeswax = soup.findAll("p", {"style": "text-align: center;"})
        logger.info('[DDL-GATHERER-OF-LINKAGE] Now compiling release information & available links...')
        while True:
            #logger.fdebug('count_bees: %s' % count_bees)
            try:
                f = beeswax[count_bees]
                option_find = beeswax[count_bees]
                linkage = f.find("div", {"class": "aio-pulse"})
            except Exception as e:
                if looped_thru_once is False:
                    valid_links[multiple_links].update({'links': gather_links})
                break

            #logger.fdebug('linkage: %s' % linkage)
            if not linkage:
                linkage_test = f.text.strip()
                if 'support and donation' in linkage_test:
                    if looped_thru_once is False:
                        valid_links[multiple_links].update({'links': gather_links})
                    #logger.fdebug('detected end of links - breaking out here...')
                    break

                if looped_thru_once and all(
                    [
                     'Language' in linkage_test,
                     'Year' in linkage_test,
                     'Size' in linkage_test,
                    ]
                ):
                    #logger.fdebug('detected headers of title - ignoring this portion...')
                    while True:
                        prev_option = option_find
                        option_find = option_find.findNext(text=True)
                        if (i == 0 and series is None):
                            series = option_find
                            #logger.fdebug('series: %s' % series)
                            if 'upscaled' in series.lower():
                                valid_links['HD-Upscaled'] = {'series': re.sub('(hd-upscaled)', '', series, re.IGNORECASE).strip()}
                                multiple_links = 'HD-Upscaled'
                            elif 'sd-digital' in series.lower():
                                valid_links['SD-Digital'] = {'series': re.sub('(sd-digital)', '', series, re.IGNORECASE).strip()}
                                multiple_links = 'SD-Digital'
                            elif 'hd-digital' in series.lower():
                                valid_links['HD-Digital'] = {'series': re.sub('(hd-digital)', '', series, re.IGNORECASE).strip()}
                                multiple_links = 'HD-Digital'
                            else:
                                # if no distinction btwn HD/SD and it's just one section...
                                valid_links['normal'] = {'series': series}
                                multiple_links = 'normal'
                            #logger.fdebug('valid_links : %s' % (valid_links))
                        elif 'Year' in option_find:
                            year = option_find.findNext(text=True)
                            year = re.sub(r'\|', '', year).strip()
                            if any(
                                    [
                                        multiple_links == 'HD-Upscaled',
                                        multiple_links == 'SD-Digital',
                                        multiple_links == 'HD-Digital'
                                    ]
                            ):
                                valid_links[multiple_links].update({'year': year})
                                #logger.fdebug('valid_links [%s] : %s' % (multiple_links, valid_links))
                        else:
                            if 'Size' in prev_option:
                                size = option_find  # .findNext(text=True)
                                possible_more = f.next_sibling
                                if any(
                                        [
                                            multiple_links == 'HD-Upscaled',
                                            multiple_links == 'SD-Digital',
                                            multiple_links == 'HD-Digital'
                                        ]
                                ):
                                    valid_links[multiple_links].update({'size': size})
                                    #logger.fdebug('valid_links [%s] : %s' % (multiple_links, valid_links))

                                looped_thru_once = False
                                break
                        i += 1

            else:
                lk = f.find('a')
                #logger.fdebug('lk: %s' % lk)
                #logger.fdebug('looped_thru_once: %s / lk[title]: %s' % (looped_thru_once, lk['title']))
                if looped_thru_once is False and lk['title'] == 'Read Online':
                    #logger.fdebug('read online section discovered...bypassing and ignoring...')
                    valid_links[multiple_links].update({'links': gather_links})
                    looped_thru_once = True
                    gather_links = []
                    i = 0
                    series = None
                else:
                    t_site = re.sub('link', '', lk['title'].lower()).strip()
                    ltf = False
                    if link_type_failure is not None:
                        if [
                            True
                            for tst in link_type_failure
                            if t_site[:4].lower() in tst.lower()
                            or all(["main" in tst.lower(), "download" in t_site.lower()])
                            or all(["mirror" in tst.lower(), "mirror" in t_site.lower()])
                        ]:
                            logger.fdebug('[REDO-FAILURE-DETECTION] detected previous invalid link for %s - ignoring this result'
                                        ' and seeing if anything else can be downloaded.' % t_site)
                            ltf = True

                    if not ltf:
                        if 'sh.st' not in lk['href']:
                            gather_links.append({
                                 "series": series,
                                 "site": t_site,
                                 "year": year,
                                 "issues": None,
                                 "size": size,
                                 "links": lk['href'],
                                 "pack": pack
                            })
                            #logger.fdebug('gather_links so far: %s' % gather_links)
            count_bees +=1

        #logger.fdebug('final valid_links: %s' % (valid_links))
        tmp_links = []
        tmp_sites = []
        site_position = {}
        cntr = 0
        link = None

        for k,y in valid_links.items():
           for a in y['links']:
               if k != 'normal':
                   # if it's HD-Upscaled / SD-Digital it needs to be handled differently than a straight DL link
                   if any([a['site'].lower() == 'download now', a['site'].lower() == 'mirror download']):
                       d_site = '%s:%s' % (k, a['site'].lower())
                       tmp_a = a
                       tmp_a['site_type'] = d_site
                       tmp_links.append(tmp_a)
                       tmp_sites.append(d_site)
                       site_position[d_site] = cntr
                       logger.fdebug('%s -- %s' % (d_site, a['series']))
                       cntr +=1
                   elif any(['mega' in a['site'].lower(), 'pixel' in a['site'].lower(), 'mediafire' in a['site'].lower()]):
                       if 'mega' in a['site'].lower():
                           d_site = '%s:%s' % (k, 'mega')
                       elif 'pixel' in a['site'].lower():
                           d_site = '%s:%s' % (k, 'pixeldrain')
                       else:
                           d_site = '%s:%s' % (k, 'mediafire')
                       tmp_a = a
                       tmp_a['site_type'] = d_site
                       tmp_links.append(tmp_a)
                       tmp_sites.append(d_site)
                       site_position[d_site] = cntr
                       logger.fdebug('%s -- %s' % (d_site, a['series']))
                       cntr +=1
               else:
                   if any(
                             [
                                 a['site'].lower() == 'download now',
                                 a['site'].lower() == 'mirror download',
                                 'mega' in a['site'].lower(),
                                 'pixel' in a['site'].lower(),
                                 'mediafire' in a['site'].lower()
                             ]
                       ):
                       t_site = a['site'].lower()
                       if 'mega' in a['site'].lower():
                           t_site = 'mega'
                       elif 'pixel' in a['site'].lower():
                           t_site = 'pixeldrain'
                       elif 'mediafire' in a['site'].lower():
                           t_site = 'mediafire'
                       d_site = '%s:%s' % (k, t_site)
                       tmp_a = a
                       tmp_a['site_type'] = d_site
                       tmp_links.append(tmp_a)
                       tmp_sites.append(d_site)
                       site_position[d_site] = cntr
                       logger.fdebug('%s -- %s' % (d_site, a['series']))
                       cntr +=1


        if pixeldrain.in_cooldown():
            tmp_links, tmp_sites, site_position = drop_pixeldrain_if_alternatives(tmp_links, tmp_sites, site_position)
        if main_in_cooldown():
            tmp_links, tmp_sites, site_position = drop_main_if_alternatives(tmp_links, tmp_sites, site_position)

        #logger.fdebug('tmp_links: %s' % (tmp_links))
        logger.fdebug('tmp_sites: %s' % (tmp_sites))
        logger.fdebug('site_position: %s' % (site_position))
        link_types = ('HD-Upscaled', 'SD-Digital', 'HD-Digital')
        link_matched = False
        if len(tmp_links) == 1:
            link = tmp_links[0]
            series = link['series']
            logger.info('only one available item that can be downloaded via %s - %s. Let\'s do this..' % (link['site'], series))
            link_matched = True
        elif len(tmp_links) > 1:
            logger.info('Multiple available download options (%s) - checking configuration to see which to grab...' % (" ,".join(tmp_sites)))
            site_check = [y for x in link_types for y in tmp_sites if x in y]
            for ddlp in mylar.CONFIG.DDL_PRIORITY_ORDER:
                force_title = False
                site_lp = ddlp
                logger.fdebug('priority ddl enabled - checking %s' % site_lp)
                if site_check: #any([('HD-Upscaled', 'SD-Digital', 'HD-Digital') in tmp_sites]):
                    if mylar.CONFIG.DDL_PREFER_UPSCALED:
                        if not link_matched and site_lp == 'mega':
                            sub_site_chk = [y for y in tmp_sites if 'mega' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:mega']]
                                    logger.info('[MEGA] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:mega']]
                                    logger.info('[MEGA] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'pixeldrain':
                            sub_site_chk = [y for y in tmp_sites if 'pixel' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:pixeldrain']]
                                    logger.info('[PixelDrain] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:pixeldrain']]
                                    logger.info('[PixelDrain] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'mediafire':
                            sub_site_chk = [y for y in tmp_sites if 'mediafire' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:mediafire']]
                                    logger.info('[mediafire] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:mediafire']]
                                    logger.info('[mediafire] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'main':
                            sub_site_chk = [y for y in tmp_sites if 'download now' in y]
                            if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position['HD-Upscaled:download now']]
                                logger.info('[MAIN-SERVER] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                link_matched = True
                            elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position['HD-Digital:download now']]
                                logger.info('[MAIN-SERVER] HD-Digital preference detected...attempting %s' % kk['series'])
                                link_matched = True

                    if not link_matched and site_lp in FALLBACK_SITES:
                        # no HD preference matched - take the SD / plain link for this host, or any
                        # link it has at all; skip the host when the page has none
                        found = first_site(site_position, FALLBACK_SITES[site_lp], HOST_MATCH[site_lp])
                        if found is not None:
                            kk = tmp_links[site_position[found]]
                            logger.info('[%s] %s preference detected...attempting %s' % (site_lp.upper(), found, kk['series']))
                            link_matched = True

                    if link_matched:
                        link = kk
                        series = link['series']
                        #logger.fdebug('link: %s' % link)
                else:
                   if not link_matched and site_lp == 'mega':
                       sub_site_chk = [y for y in tmp_sites if 'mega' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:mega']]
                               link_matched = True
                           except Exception as e:
                               link = tmp_links[site_position['normal:mega link']]
                               link_matched = True
                   elif not link_matched and site_lp == 'pixeldrain':
                       sub_site_chk = [y for y in tmp_sites if 'pixel' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:pixeldrain']]
                               link_matched = True
                           except Exception as e:
                               logger.info('[PIXELDRAIN] Unable to attain proper link...')
                               link_matched = False
                   elif not link_matched and site_lp == 'mediafire':
                       sub_site_chk = [y for y in tmp_sites if 'mediafire' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:mediafire']]
                               link_matched = True
                           except Exception as e:
                               logger.info('[mediafire] Unable to attain proper link...')
                               link_matched = False
                   elif not link_matched and site_lp == 'main':
                       if 'download now' in tmp_sites:
                           link = tmp_links[site_position['normal:download now']]
                       elif 'mirror download' in tmp_sites:
                           link = tmp_links[site_position['normal:mirror download']]
                       else:
                           link = tmp_links[0]
                           force_title = True
                       if 'sh.st' in link:
                           logger.fdebug('[Paywall-link detected] this is not a valid link')
                           link_matched = False
                       else:
                           if force_title:
                               series = link['series']
                           link_matched = True

        else:
            logger.info('No valid items available that I am able to download from. Not downloading...')
            return {'success': False, 'links_exhausted': link_type_failure}

        dl_selection = link['site']

        logger.fdebug(
            '[%s] Now downloading: %s [%s] / %s ... this can take a while'
            ' (go get some take-out)...' % (dl_selection, series, year, size)
        )

        links = []

        if link is None and possible_more.name == 'ul':
            try:
                bb = possible_more.findAll('li')
            except Exception:
                pass
            else:
                for x in bb:
                    linkline = x.find('a')
                    try:
                        tmp = linkline['href']
                    except Exception:
                        continue

                    site = linkline.findNext(text=True)
                    #logger.fdebug('servertype: %s' % (site))

                    if tmp:
                        if any(
                            [
                                'run.php' in linkline['href'],
                                'go.php' in linkline['href'],
                                'comicfiles.ru' in linkline['href'],
                                ('links.php' in linkline['href'] and site == 'Main Server'),
                            ]
                        ):
                            volume = x.findNext(text=True)
                            if '\u2013' in volume:
                                volume = re.sub(r'\u2013', '-', volume)
                            # volume label contains series, issue(s), year(s), and size
                            series_st = volume.find('(')
                            issues_st = volume.find('#')
                            series = volume[:series_st]
                            if any([issues_st == -1, series_st == -1]):
                                issues = None
                            else:
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st + 1 : series_st].strip()
                                ver_check = self.pack_check(issues, packinfo)
                                if ver_check is False:
                                    #logger.fdebug('ver_check is False - ignoring')
                                    continue

                            if issues is None and any([booktype == 'Print', booktype is None, booktype == 'Digital']):
                                continue
                            year_end = volume.find(')', series_st + 1)
                            year = re.sub(
                                r'[\(\)]', '', volume[series_st + 1 : year_end]
                            ).strip()
                            size_end = volume.find(')', year_end + 1)
                            size = re.sub(
                                r'[\(\)]', '', volume[year_end + 1 : size_end]
                            ).strip()
                            linked = linkline['href']
                            #site = linkline.findNext(text=True)
                            if site == 'Main Server':
                                links.append(
                                    {
                                        "series": series,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack
                                    }
                                )
        else:
            if booktype != 'TPB' and pack is False:
                logger.fdebug('Extra links detected, possibly different booktypes - but booktype set to %s' % booktype)
            else:
                check_extras = soup.findAll("h3")
                for sb in check_extras:
                    header = sb.findNext(text=True)
                    if header == 'TPBs' and booktype == 'TPB':
                        nxt = sb.next_sibling
                        if nxt.name == 'ul':
                            bb = nxt.findAll('li')
                            for x in bb:
                                volume = x.findNext(text=True)
                                if '\u2013' in volume:
                                    volume = re.sub(r'\u2013', '-', volume)
                                series_st = volume.find('(')
                                issues_st = volume.find('#')
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st:series_st].strip()
                                year_end = volume.find(')', series_st + 1)
                                year = re.sub(
                                    r'[\(\)\|]', '', volume[series_st + 1 : year_end]
                                ).strip()
                                size_end = volume.find(')', year_end + 1)
                                size = re.sub(
                                    r'[\(\)\|]', '', volume[year_end + 1 : size_end]
                                ).strip()
                                linkline = x.find('a')
                                linked = linkline['href']
                                site = linkline.findNext(text=True)
                                links.append(
                                    {
                                        "series": series,
                                        "volume": volume,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack
                                    }
                                )

        if all([link is None, len(links) == 0]):
            logger.warn(
                'Unable to retrieve any valid immediate download links.'
                ' They might not exist.'
            )
            return {'success': False, 'links_exhausted': link_type_failure}
        if all([link is not None, len(links) == 0]):
            logger.info(
                'Only one item discovered, changing queue length to accomodate: %s [%s]'
                % (link, type(link))
            )
            links = [link]
        elif len(links) > 0:
            if link is not None:
                links.append(link)
                logger.fdebug(
                    '[DDL-QUEUE] Making sure we download the original item in addition'
                    ' to the extra packs.'
                )
            if len(links) > 1:
                logger.fdebug(
                    '[DDL-QUEUER] This pack has been broken up into %s separate packs -'
                    ' queueing each in sequence for your enjoyment.' % len(links)
                )
        cnt = 1
        for x in links:
            if len(links) == 1:
                mod_id = id
            else:
                mod_id = id + '-' + str(cnt)

            lt_site = x['site'].lower()
            if any([lt_site == 'main server', lt_site == 'download now']):
                link_type = 'GC-Main'
            elif lt_site == 'mirror download':
                link_type = 'GC-Mirror'
            elif lt_site == 'mega':
                link_type = 'GC-Mega'
            elif lt_site == 'mediafire':
                link_type = 'GC-Media'
            elif lt_site == 'pixeldrain':
                link_type = 'GC-Pixel'
            else:
                logger.warn('[GC-Site-Unknown] Unknown site detected...%s' % lt_site)
                link_type = 'Unknown'

            if self.issueid is None:
                self.issueid = comicinfo[0]['IssueID']
            if self.comicid is None:
                self.comicid = comicinfo[0]['ComicID']
            if self.oneoff is None:
                self.oneoff = comicinfo[0]['oneoff']

            ctrlval = {'id': mod_id}
            vals = {
                'series': x['series'],
                'year': x['year'],
                'size': x['size'],
                'issues': x['issues'],
                'issueid': self.issueid,
                'comicid': self.comicid,
                'link': x['links'],
                'mainlink': mainlink,
                'site': 'DDL(GetComics)',
                'pack': x['pack'],
                'link_type': link_type,
                'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                'status': 'Queued',
            }
            myDB.upsert('ddl_info', vals, ctrlval)

            #tmp_filename = None
            #if any([link_type == 'Mega', link_type == 'Mega Link']):
                # this is needed so that we assign some tmp filename
                # (it will get renamed upon completion anyways)
                #tmp_filename = comicinfo[0]['nzbtitle']
                
            tmp_filename = '%s (%s)' % (x['series'], x['year'])    

            queue_payload = {
                'link': x['links'],
                'mainlink': mainlink,
                'series': x['series'],
                'year': x['year'],
                'size': x['size'],
                'comicid': self.comicid,
                'issueid': self.issueid,
                'oneoff': self.oneoff,
                'id': mod_id,
                'link_type': link_type,
                'filename': tmp_filename,
                'comicinfo': comicinfo,
                'packinfo': packinfo,
                'site': 'DDL(GetComics)',
                'remote_filesize': 0,
                'resume': None,
            }

            if self.jd2 is not None:
                # only the selected (highest priority) host is sent - if it fails, the JD2 monitor
                # re-runs this selection with that host excluded and submits the next one.
                jd2_queue_payload = dict(queue_payload)
                jd2_queue_payload['jd2_job_id'] = 0
                try:
                    mylar.JD2_QUEUE.put(jd2_queue_payload)
                    logger.info('[JD2] Enqueued %s for downloading.', tmp_filename)
                except Exception as err:
                    logger.warn('[JD2] Unable to enqueue %s for downloading: %s', tmp_filename, err)
            else:
                from mylar.queues.ddl import queue_builtin
                queue_builtin(queue_payload)
            cnt += 1

        return {'success': True, 'site': link_type}

    def _ddl_failure(self, filename, link_type):
        return {"success": False, "filename": filename, "path": None, "link_type": link_type, "link_type_failure": link_type}

    def _open_download(self, link, resume):
        headers = dict(self.headers)
        if resume:
            headers['Range'] = 'bytes=%d-' % resume
        t = self.session.get(link, verify=True, headers=headers, stream=True, timeout=(30, 60))
        if t.status_code not in (200, 206):
            t.close()
            if cf_challenged(t):
                # the challenge may come from where a GetComics link redirected to (eg. fsN.comicfiles.ru)
                where = t.url or link
                raise DDLError('Cloudflare challenge on %s' % (urllib.parse.urlsplit(where).hostname or where), challenged=True, url=where)
            raise DDLError('HTTP %s returned for %s' % (t.status_code, link), rate_limited=t.status_code == 429,
                           retryable=t.status_code in RETRYABLE_STATUS, retry_after=_retry_after(t))
        if 'text/html' in t.headers.get('Content-Type', '').lower():
            # an ad / click-through / captcha page rather than the file itself
            t.close()
            raise DDLError('received a web page instead of a file from %s' % t.url)
        return t

    def _open_with_retries(self, link, resume):
        """_open_download, riding out what JD2 would: a Cloudflare challenge (solved once through
        FlareSolverr), a short Retry-After on a 429, and connection errors / 5xx answers (with back-off)."""
        attempt = 0
        solved = set()   # hosts already handed to FlareSolverr (a GetComics link can be challenged on two)
        while True:
            try:
                return self._open_download(link, resume)
            except DDLError as e:
                if e.challenged:
                    where = e.url or link
                    host = (urllib.parse.urlsplit(where).hostname or '').lower()
                    if host not in solved and self._solve_challenge(where):
                        solved.add(host)
                        continue
                    if host in solved:
                        raise DDLError('%s (still challenged after FlareSolverr)' % e)
                    if mylar.CONFIG.ENABLE_FLARESOLVERR and mylar.CONFIG.FLARESOLVERR_URL:
                        raise DDLError('%s (FlareSolverr could not solve it)' % e)
                    raise DDLError('%s (enable FlareSolverr in the DDL settings)' % e)
                last_try = attempt >= DOWNLOAD_ATTEMPTS - 1
                if e.rate_limited and e.retry_after is not None and e.retry_after <= RATE_LIMIT_MAX_WAIT and not last_try:
                    wait = e.retry_after
                elif e.retryable and not last_try:
                    wait = _backoff(attempt)
                else:
                    raise
                reason = str(e)
            except requests.exceptions.RequestException as e:
                if attempt >= DOWNLOAD_ATTEMPTS - 1:
                    raise DDLError('unable to connect to %s: %s' % (urllib.parse.urlsplit(link).hostname or link, e))
                wait = _backoff(attempt)
                reason = str(e)
            attempt += 1
            logger.info('[DDL] %s - retrying in %ss (attempt %s of %s).' % (reason, wait, attempt + 1, DOWNLOAD_ATTEMPTS))
            _sleep(wait)

    def downloadit(self, id, link, mainlink, resume=None, issueid=None, remote_filesize=0, link_type=None):
        #logger.fdebug('[%s] %s -- mainlink: %s' % (id, link, mainlink))
        if 'sh.st' in link:
            logger.fdebug('[Paywall-link detected] This is not a valid link, this should be requeued to search to gather all available links')
            return self._ddl_failure(None, link_type)
        return self._downloadit(id, link, resume, issueid, remote_filesize, link_type)

    def _downloadit(self, id, link, resume, issueid, remote_filesize, link_type):
        myDB = db.DBConnection()
        filename = None
        dst_path = None
        self.cookie_receipt()
        self._apply_host_cookies()
        try:
            remote_filesize = int(remote_filesize or 0)
        except (TypeError, ValueError):
            remote_filesize = 0
        try:
            t = None
            # older GetComics links need the run.php-urls form to reach the file directly
            alt_link = re.sub('go.php-url=', 'run.php-urls', re.sub('run.php-url=', 'run.php-urls', link))
            for candidate in ([link, alt_link] if alt_link != link else [link]):
                try:
                    t = self._open_with_retries(candidate, resume)
                except DDLError as e:
                    if candidate == alt_link or alt_link == link:
                        raise
                    logger.fdebug('[DDL] %s - retrying via %s' % (e, alt_link))
                    continue
                length = t.headers.get('Content-Length')
                if (length and length.isdigit()) or remote_filesize or candidate == alt_link or alt_link == link:
                    break
                logger.fdebug('[DDL] No file size returned - retrying via %s' % alt_link)
                t.close()

            filename = download_filename(t, issueid)
            if resume and t.status_code == 206:
                partial = os.path.join(mylar.CONFIG.DDL_LOCATION or '', filename)
                if not os.path.isfile(partial) or os.path.getsize(partial) != resume:
                    logger.info('[DDL-RESUME] Partial file %s is missing or a different size - restarting download.' % filename)
                    t.close()
                    resume = None
                    t = self._open_with_retries(t.url, None)

            # t stays open for _stream_to_file, which closes it - close it here on any way out before that
            try:
                logger.fdebug('filename: %s' % filename)

                length = t.headers.get('Content-Length')
                resuming = bool(resume) and t.status_code == 206
                if resume and not resuming:
                    logger.info('[DDL-RESUME] Server does not support resuming - restarting download from the beginning.')
                if length and length.isdigit():
                    expected = int(length) + (resume if resuming else 0)
                elif remote_filesize:
                    expected = remote_filesize
                else:
                    raise DDLError(
                        'Unable to retrieve remote file size - this is usually due to the page being behind a'
                        ' different click-bait/ad page. Considering this particular download as invalid.'
                    )
                logger.fdebug('remote filesize: %s' % expected)

                # write the filename to the db for tracking purposes...
                myDB.upsert('ddl_info', {'filename': filename, 'remote_filesize': expected}, {'id': id})

                if mylar.CONFIG.DDL_LOCATION is not None and not os.path.isdir(mylar.CONFIG.DDL_LOCATION):
                    if not mylar.filechecker.validateAndCreateDirectory(mylar.CONFIG.DDL_LOCATION, True):
                        logger.warn('[ABORTING] Error trying to validate/create DDL download directory: %s.' % mylar.CONFIG.DDL_LOCATION)
                        t.close()
                        return self._ddl_failure(filename, link_type)

                dst_path = os.path.join(mylar.CONFIG.DDL_LOCATION, filename)
                if not resuming and os.path.exists(dst_path):
                    logger.fdebug('%s already exists - resume not enabled - let us hammer thine' % dst_path)
                    os.remove(dst_path)
            except Exception:
                t.close()
                raise

            file_url = t.url or link
            self._stream_to_file(t, dst_path, resuming, expected, file_url)

        except requests.exceptions.Timeout as e:
            logger.error('[ERROR] download has timed out due to inactivity...: %s' % e)
            return self._ddl_failure(filename, link_type)
        except DDLError as e:
            logger.warn('[DDL] %s' % e)
            failure = self._ddl_failure(filename, link_type)
            if e.rate_limited:
                if link_type in MAIN_LINK_TYPES:
                    start_main_cooldown('Rate limited (HTTP 429) by the GetComics download server')
                # tells the queue to wait and retry rather than fail the issue when there's no other host
                failure.update(rate_limited=True, retry_after=e.retry_after)
            return failure
        except Exception as e:
            logger.error('[ERROR] %s' % e)
            return self._ddl_failure(filename, link_type)

        return self.zip_zip(id, dst_path, filename)

    def _stream_to_file(self, t, dst_path, append, expected, file_url):
        """Write the response to dst_path. When the connection drops or stalls (60s without data) before
        `expected` bytes arrived, reconnect and resume from the bytes already on disk. Gives up after
        DOWNLOAD_ATTEMPTS reconnects in a row that brought no new data; the partial file is kept so a
        later resume (eg. after a restart) can still use it."""
        stalled = 0
        while True:
            before = os.path.getsize(dst_path) if append and os.path.exists(dst_path) else 0
            error = None
            try:
                with t, open(dst_path, 'ab' if append else 'wb') as f:
                    for chunk in t.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
            except requests.exceptions.RequestException as e:
                error = e
            have = os.path.getsize(dst_path)
            if have == expected:
                return
            if have > expected:
                raise DDLError('received %s bytes but expected %s' % (have, expected))
            stalled = 0 if have > before else stalled + 1
            if stalled >= DOWNLOAD_ATTEMPTS:
                raise DDLError('incomplete download - received %s of %s bytes' % (have, expected))
            wait = _backoff(stalled)
            logger.info('[DDL] Download interrupted at %s of %s bytes (%s) - resuming in %ss.'
                        % (have, expected, error or 'connection closed early', wait))
            _sleep(wait)
            t = self._open_with_retries(file_url, have)
            append = t.status_code == 206
            if not append:
                logger.info('[DDL-RESUME] Server does not support resuming - restarting download from the beginning.')

    def zip_zip(self, id, dst_path, filename):
        if not os.path.isfile(dst_path):
            return {"success": False, "filename": filename, "path": None}
        if not dst_path.lower().endswith('.zip'):
            return {"success": True, "filename": filename, "path": dst_path}

        new_path = os.path.join(os.path.dirname(dst_path), os.path.splitext(os.path.basename(filename))[0].strip())
        logger.info('Zip file detected. Unzipping into new modified path location: %s' % new_path)
        try:
            with zipfile.ZipFile(dst_path, 'r') as zip_f:
                bad = zip_f.testzip()
                if bad is not None:
                    raise zipfile.BadZipFile('CRC error in %s' % bad)
                zip_f.extractall(new_path)
        except Exception as e:
            logger.warn('[ERROR: %s] Unable to extract zip file: %s' % (e, new_path))
            shutil.rmtree(new_path, ignore_errors=True)
            return {"success": False, "filename": filename, "path": None}
        try:
            os.remove(dst_path)
        except Exception as e:
            logger.warn('[ERROR: %s] Unable to remove zip file from %s after extraction.' % (e, dst_path))
        return {"success": True, "filename": None, "path": new_path}

    def check_for_pack(self, title, issue_in_pack=None):
        # an odd title mustn't abort the whole search page: one that can't be parsed isn't treated as a pack
        try:
            return self._check_for_pack(title, issue_in_pack)
        except Exception as e:
            logger.warn('[GC-PACK] Unable to parse %r (%s) - treating it as a single release, not a pack.' % (title, e))
            return {'title': title, 'filename': title, 'series': title, 'year': None, 'pack': False,
                    'volume': None, 'annuals': False, 'gc_booktype': 'issue', 'issues': 'None'}

    def _check_for_pack(self, title, issue_in_pack=None):

        og_title = title

        volume_label = None
        annuals = False
        issues = None
        pack = False

        filename = series = title

        #logger.fdebug('pack: %s' % pack)
        tpb = False
        gc_booktype = None
        # see if it's a pack type

        volume_issues = None
        title_length = len(title)

        def at(i):
            # the character at i of the title as it is now, '' when i is outside it
            return title[i] if -len(title) <= i < len(title) else ''

        # find the year
        year_check = re.search(r'(\d{4}-\d{4})', title, flags=re.I)
        if not year_check:
            year_check = re.findall(r'(\d{4})', title, flags=re.I)
            if year_check:
                for yc in year_check:
                    if title[title.find(yc)-1] != '#':
                        if yc.startswith('19') or yc.startswith('20'):
                            year = yc
                            logger.fdebug('year: %s' % year)
                            break
            else:
                #logger.fdebug('no year found within name...')
                year = None
        else:
            year = year_check.group()
            #logger.fdebug('year range: %s' % year)

        if year is not None:
            title = re.sub(re.escape(year), '', title).strip()
            title = re.sub(r'\(\)', '', title).strip()

        issfind_st = title.find('#')
        #logger.fdebug('issfind_st: %s' % issfind_st)
        if issfind_st != -1:
            issfind_en = title.find('-', issfind_st)
        else:
           # if it's -1, odds are it's a range, so need to work back
            issfind_en = title.find('-')
            #logger.fdebug('issfind_en: %s' % issfind_en)
            #logger.fdebug('issfind_en-2: %s' % issfind_en -2)
            if at(issfind_en - 2).isdigit():
                issfind_st = issfind_en -2
                #logger.fdebug('issfind_st: %s' % issfind_st)
            #logger.fdebug('rfind: %s' % title.lower().rfind('vol'))
            if title.lower().rfind('vol') != -1:
                #logger.fdebug('yes')
                vol_find = title.lower().rfind('vol')
                logger.fdebug('vol_find: %s' % vol_find)
                if vol_find+2 == issfind_st:  #vol 1 - 5
                    issfind_st = vol_find+3
                if vol_find+3 == issfind_st:  #vol. 1 - 5
                    issfind_st = vol_find+4

        #logger.fdebug('issfind_en: %s' % issfind_en)
        if issfind_en != -1:
            if all([at(issfind_en + 1) == ' ', at(issfind_en + 2).isdigit()]):
                iss_en = title.find(' ', issfind_en + 2)
                #logger.info('iss_en: %s [%s]' % (iss_en, title[iss_en +2]))
                if iss_en == -1:
                    iss_en = len(title)
                if iss_en != -1:
                    #logger.info('issfind_st: %s' % issfind_st)
                    issues = title[issfind_st : iss_en]
                    if title.lower().rfind('vol') == issfind_st -5 or title.lower().rfind('vol') == issfind_st -4:
                        series = '%s %s' % (title[:title.lower().rfind('vol')].strip(), title[iss_en:].strip())
                        logger.info('new series: %s' % series)
                        volume_issues = issues
                        if len(title) - 6 > title.lower().rfind('tpb') > 1:
                            gc_booktype = 'TPB'
                        elif len(title) - 6 > title.lower().rfind('gn') > 1:
                            gc_booktype = 'GN'
                        elif len(title) - 6 > title.lower().rfind('hc') > 1:
                            gc_booktype = 'HC'
                        elif len(title) - 6 > title.lower().rfind('one-shot') > 1:
                            gc_booktype = 'One-Shot'
                        else:
                            gc_booktype = 'TPB/GN/HC/One-Shot'
                        tpb = True
                    #else:
                    # the series' volume comes before the issue range; a 'Vol.' after it belongs to extras
                    # (Alias #1 - 28 + TPB Vol. 2 - 3)
                    t1 = title.lower().rfind('volume', 0, issfind_st)
                    vcheck = 'volume'
                    if t1 == -1:
                        t1 = title.lower().rfind('vol.', 0, issfind_st)
                        vcheck = 'vol.'
                        if t1 == -1:
                            t1 = title.lower().rfind('vol', 0, issfind_st)
                            vcheck = 'vol'
                    if t1 != -1:
                        #logger.fdebug('vcheck: %s' % (len(vcheck)))
                        #logger.fdebug('title.find: %s' % title.lower().find(' ', t1))
                        vv = title.lower().find(' ', title.lower().find(' ', t1)+1)
                        #logger.fdebug('vv: %s' % vv)
                        if tpb:
                            volume_label = title[t1:t1+len(vcheck)].strip()
                        else:
                            volume_label = title[t1:vv].strip()
                        logger.fdebug('volume discovered: %s' % volume_label)

                    pack = True
                    logger.fdebug('issues: %s' % issues)
            elif issfind_en + 1 < len(title) and title[issfind_en + 1].isdigit():
                # a range without spaces (#1-4)
                iss_en = title.find(' ', issfind_en + 1)
                hashed = title[issfind_st] == '#'
                if iss_en == -1 and hashed:
                    iss_en = len(title)   # the range ends the title: X-Men 92 #1-4 (2016)
                if iss_en != -1:
                    # keep the '#' when there is one, as a spaced range does
                    issues = title[issfind_st if hashed else issfind_st + 1 : iss_en]
                    pack = True


        # to handle packs that are denoted without a # sign being present.
        # if there's a dash, check to see if both sides of the dash are numeric.
        logger.fdebug('pack: [%s] %s' % (type(pack),pack))
        if not pack and title.find('-') != -1:
            #logger.fdebug('title: %s' % title)
            #logger.fdebug('title[issfind_en+1]: %s' % title[issfind_en +1])
            #logger.fdebug('title[issfind_en+2]: %s' % title[issfind_en +2])
            #logger.fdebug('title[issfind_en-1]: %s' % title[issfind_en -1])
            if all(
                   [
                       at(issfind_en + 1) == ' ',
                       at(issfind_en + 2).isdigit(),
                   ]
            ) and all(
                   [
                       at(issfind_en - 1) == ' ',
                   ]
            ):
                spaces = [m.start() for m in re.finditer(' ', title)]
                dashfind = title.find('–')
                space_beforedash = title.find(' ', dashfind - 1)
                space_afterdash = title.find(' ', dashfind + 1)
                if not title[space_afterdash+1].isdigit():
                    pass
                else:
                    iss_end = title.find(' ', space_afterdash + 1)
                    if iss_end == -1:
                        iss_end = len(title)
                    set_sp = None
                    for sp in spaces:
                        if sp < space_beforedash:
                            prior_sp = sp
                        else:
                            set_sp = prior_sp
                            break
                    if title[set_sp:space_beforedash].strip().isdigit():
                        issues = title[set_sp:iss_end].strip()
                        pack = True
        # if it's a pack - remove the issue-range and the possible issue years
        # (cause it most likely will span) and pass thru as separate items
        if series is None:
            series = title
        if pack is True or pack is False:
            #f_iss = series.find('#')
            #if f_iss != -1:
            #    series = '%s%s'.strip() % (title[:f_iss-1], title[f_iss+1:])
            #series = re.sub(issues, '', series).strip()
            # kill any brackets in the issue line here.
            #issgggggggues = re.sub(r'[\(\)\[\]]', '', issues).strip()
            #if series.endswith('#'):
            #    series = series[:-1].strip()
            #title += ' #1'  # we add this dummy value back in so the parser won't choke as we have the issue range stored already

            #if year is not None:
            #    title += ' (%s)' % year
            logger.fdebug('pack_check: %s/ title: %s' % (pack, title))
            og_series = series
            if pack is False:
                f_iss = title.find('#')
                #logger.fdebug('f_iss: %s' % f_iss)
                if f_iss != -1:
                    series = '%s'.strip() % (title[:f_iss-1])
                    #logger.fdebug('changed_title: %s' % series)
            #logger.fdebug('title: %s' % title)
            issues = '%s' % issues   # later code expects a string (None -> 'None')
            title = re.sub(re.escape(issues), '', title).strip()
            # kill any brackets in the issue line here.
            #logger.fdebug('issues-before: %s' % issues)
            issues = re.sub(r'[\(\)\[\]]', '', issues).strip()
            #logger.fdebug('issues-after: %s' % issues)
            if series.endswith('#'):
                series = series[:-1].strip()

            og_series = series

            # '(Annual)' names an annuals-only pack: keep the word, the brackets go below
            title = re.sub(r'\((Annuals?)\)', r'\1', title, flags=re.I)

            crap = re.findall(r"\(.*?\)", title)
            for c in crap:
                title = title.replace(c, '').strip()
            if crap:
                title= re.sub(r'[\(\)\[\]]', '', title).strip()

            if pack is True:
                # annuals that come with the main issues, with or without their own range:
                # '+ Annual', '+ Annuals', '+ Annuals #1 - 9'
                with_annuals = re.search(r'\s*\+\s*Annuals?\b(?:\s*#?\s*\d+\s*-\s*\d+)?', title, flags=re.I)
                if with_annuals:
                    annuals = True
                    title = ('%s %s' % (title[:with_annuals.start()], title[with_annuals.end():])).strip()

            # a run of issues with trades thrown in (#1 - 33 + TPBs, #1 - 28 + TPB Vol. 2 - 3) is still a pack of
            # issues: the extras come off the name and don't make it a TPB
            issue_pack = pack is True and issues.startswith('#')
            if issue_pack:
                title = re.sub(r'\s*\+\s*(?:TPBs?|Deluxe Books)\b(?:\s*Vol(?:ume)?\.?\s*\d+(?:\s*-\s*\d+)?)?', ' ',
                               title, flags=re.I).strip()

            pr = [x for x in self.pack_receipts if x in title]
            nott = title
            for x in pr:
                #logger.fdebug('removing %s from %s' % (x, title))
                try:
                    if x == 'TPB' and not issue_pack:
                        if gc_booktype is None:
                            gc_booktype = 'TPB'
                        tpb = True
                    # may have to put HC/GN/One_shot in here as well...
                    if 'Annual' in x:
                        annuals = True
                    if ' &' in x:
                        # '& Special', '& Annuals' etc. are extras in the pack; any other '&' is part of the
                        # name (Superman & Bugs Bunny)
                        extra = title[title.rfind(x):]
                        if not re.match(r'\s*&\s*(Specials?|Annuals?|One[- ]Shots?|TPBs?|Extras?)\s*$', extra, flags=re.I):
                            continue
                        x = extra
                    nt = nott.replace(x, '').strip()
                    #logger.fdebug('[%s] new nott: %s' % (x, nott))
                except Exception as e:
                    #logger.warn('error: %s' % e)
                    pass
                else:
                    nott = nt

            #logger.fdebug('title: %s' % title)
            #logger.fdebug('final nott: %s' % nott)
            if nott != title:
                series = re.sub(r'\s+', ' ', nott).strip()
                series = re.sub(r'[\(\)\[\]]', '', series).strip()
                title = re.sub(r'\s+', ' ', nott).strip()
                title = re.sub(r'[\(\)\[\]]', '', title).strip()
            else:
                series = re.sub(r'\s+', ' ', nott).strip()

            if pack is True:
                if year is not None:
                    title += ' (%s)' % year
                else:
                    title = '%s #%s (%s)' % (title, self.query['issue'], self.query['year'])
            else:
                title = series = filename
                #if all([year is not None, year not in title]):
                #    title += ' (%s)' % year
            #logger.fdebug('final title: %s' % (title))

            if volume_label:
                series = re.sub(re.escape(volume_label), '', series, flags=re.I)
                series = re.sub(r'\s+', ' ', series).strip()
                volume_label = re.sub('[^0-9]', '', volume_label).strip()

            if pack is True and not issues.startswith('#'):
                # a run of collected books: Deadpool & Cable Ultimate Collection Book 1 - 3
                series = re.sub(r'\s+Books?$', '', series, flags=re.I)

            if tpb and gc_booktype is None:
                gc_booktype = 'TPB'
            else:
                if gc_booktype is None:
                    gc_booktype = 'issue'

            logger.fdebug('title: %s' % title)
            logger.fdebug('series: %s' % series)
            logger.fdebug('filename: %s' % filename)
            logger.fdebug('year: %s' % year)
            logger.fdebug('pack: %s' % pack)
            logger.fdebug('tpb/gn/hc: %s' % tpb)
            if all([pack, tpb]):
                logger.fdebug('volumes: %s' % volume_issues)
            else:
                if volume_label:
                    logger.fdebug('volume: %s' % volume_label)
                if annuals:
                    logger.fdebug('annuals: %s' % annuals)
                logger.fdebug('issues: %s' % issues)

            return {'title': title,
                    'filename': filename,
                    'series': series,
                    'year': year,
                    'pack': pack,
                    'volume': volume_label,
                    'annuals': annuals,
                    'gc_booktype': gc_booktype,
                    'issues': issues}
        else:
            return None

    def pack_check(self, issues, packinfo):
        try:
            pack_numbers = packinfo['pack_numbers']
            issue_range = packinfo['pack_issuelist']['issue_range']
            ist = re.sub('#', '', issues).strip()
            iss = ist.find('-')
            first_iss = issues[:iss].strip()
            last_iss = issues[iss+1:].strip()
            if all([int(first_iss) in issue_range, int(last_iss) in issue_range]):
                logger.fdebug('first issue(%s) and last issue (%s) of ddl link fall within pack range of %s' % (first_iss, last_iss, pack_numbers))
                return True
        except Exception as e:
            pass

        return False

    def issue_list(self, pack):
        # packlist = [x.strip() for x in pack.split(',)]
        packlist = pack.replace('+', ' ').replace(',', ' ').split()
        #logger.fdebug(packlist)
        plist = []
        pack_issues = []
        for pl in packlist:
            if '-' in pl:
                plist.append(
                    list(
                        range(int(pl[: pl.find('-')]), int(pl[pl.find('-') + 1 :]) + 1)
                    )
                )
            else:
                if 'TPBs' not in pl:
                    plist.append(int(pl))
                else:
                    plist.append('TPBs')

        for pi in plist:
            if type(pi) == list:
                for x in pi:
                    pack_issues.append(x)
            else:
                pack_issues.append(pi)

        pack_issues.sort()
        logger.fdebug("pack_issues: %s" % pack_issues)


# if __name__ == '__main__':
#    ab = GC(sys.argv[1]) #'justice league aquaman') #sys.argv[0])
#    #c = ab.search()
#    b = ab.loadsite('test', sys.argv[2])
#    c = ab.parse_downloadresults('test', '60MB')
#    #c = ab.issue_list(sys.argv[2])
