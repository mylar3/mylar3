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
# Optional wrapper around cfscrape.
#
# cfscrape is unmaintained and does not import under urllib3 2.x, so it is no longer a hard
# requirement. When it is installed and importable it is used as before; otherwise a plain
# requests session with the same interface is returned (sites behind an active Cloudflare
# challenge will then fail just as they would with cfscrape's outdated solver).
######

import requests

try:
    import cfscrape as _cfscrape
except Exception:
    _cfscrape = None

AVAILABLE = _cfscrape is not None


class _Session(requests.Session):
    def __init__(self, *args, **kwargs):
        super().__init__()

    def get_tokens(self, url, user_agent=None, **kwargs):
        if user_agent:
            self.headers['User-Agent'] = user_agent
        resp = self.get(url, **kwargs)
        resp.raise_for_status()
        return self.cookies.get_dict(), self.headers['User-Agent']

    def get_cookie_string(self, url, user_agent=None, **kwargs):
        tokens, user_agent = self.get_tokens(url, user_agent=user_agent, **kwargs)
        return '; '.join('='.join(pair) for pair in tokens.items()), user_agent


def create_scraper(*args, **kwargs):
    if _cfscrape is not None:
        return _cfscrape.create_scraper(*args, **kwargs)
    return _Session()


def get_tokens(url, user_agent=None, **kwargs):
    return create_scraper().get_tokens(url, user_agent=user_agent, **kwargs)


def get_cookie_string(url, user_agent=None, **kwargs):
    return create_scraper().get_cookie_string(url, user_agent=user_agent, **kwargs)
