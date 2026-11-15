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

######
# Cross-site request forgery guard for the web interface.
#
# Most of the web interface performs actions (delete series, mark issues, change
# config) over plain GET requests, so any other web page the user visits could
# trigger them by embedding a link or image. This tool rejects requests that a
# browser reports as coming from another site, while still allowing top-level
# navigation (bookmarks, dashboard links) to read-only landing pages.
#
# Requests without browser provenance headers (curl, scripts, older clients) are
# allowed through unchanged.
######

from urllib.parse import urlsplit

import cherrypy

from mylar import logger

# Read-only pages that are safe to open from a link on another site.
SAFE_NAVIGATION_PATHS = {
    '', 'home', 'index', 'upcoming', 'pullist', 'futurepull', 'manage', 'manageComics',
    'manageIssues', 'manageFailed', 'queueManage', 'storyarc_main', 'history', 'config',
    'logs', 'readlist', 'cblimport', 'comicDetails', 'searchit', 'auth/login',
}


def _host_of(url):
    try:
        return urlsplit(url).netloc.lower()
    except ValueError:
        return None


def _request_hosts(headers):
    hosts = set()
    for name in ('Host', 'X-Forwarded-Host'):
        value = headers.get(name)
        if value:
            # X-Forwarded-Host can be a comma separated chain
            hosts.update(h.strip().lower() for h in value.split(','))
    return hosts


def is_cross_site(headers):
    """Returns True when the browser indicates the request was initiated by another site."""
    fetch_site = headers.get('Sec-Fetch-Site')
    if fetch_site is not None:
        return fetch_site.lower() not in ('same-origin', 'none')

    # Fallback for browsers that don't send Fetch Metadata
    for name in ('Origin', 'Referer'):
        value = headers.get(name)
        if value and value != 'null':
            return _host_of(value) not in _request_hosts(headers)
        elif value == 'null':
            return True
    return False


def is_allowed(method, path, headers):
    if not is_cross_site(headers):
        return True
    if method in ('GET', 'HEAD') and path.strip('/') in SAFE_NAVIGATION_PATHS:
        mode = headers.get('Sec-Fetch-Mode')
        if mode is None or mode == 'navigate':
            return True
    return False


def check_csrf():
    request = cherrypy.request
    if not is_allowed(request.method, request.path_info, request.headers):
        logger.warn('[CSRF] Blocked cross-site request to %s (Sec-Fetch-Site: %s, Origin: %s, Referer: %s)' % (
            request.path_info, request.headers.get('Sec-Fetch-Site'), request.headers.get('Origin'), request.headers.get('Referer')))
        raise cherrypy.HTTPError(403, 'Cross-site request blocked. If this was intentional, open Mylar directly and retry.')


cherrypy.tools.csrf_guard = cherrypy.Tool('before_handler', check_csrf, priority=40)
