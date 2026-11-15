# -*- coding: utf-8 -*-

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

import os
import os.path as osp
import urllib
import re
import shutil
import sys
import requests
import mylar
from mylar import db, helpers, logger, search, search_filer

LINK_TYPE = 'GC-Media'
MAX_HOPS = 5
TIMEOUT = (30, 60)
CHUNK_SIZE = 1024 * 1024


class MediaFire(object):

    def __init__(self):
        self.dl_location = os.path.join(mylar.CONFIG.DDL_LOCATION)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.5481.178 Safari/537.36"
        }
        self.session = requests.Session()
        self.session.headers.update(self.headers)
        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http':  mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY
            })

    def _failure(self, filename=None):
        return {"success": False, "filename": filename, "path": None, "link_type_failure": LINK_TYPE}

    def extractDownloadLink(self, contents):
        for line in contents.splitlines():
            m = re.search(r'href="((http|https)://download[^"]+)', line)
            if m:
                return m.groups()[0]

    def ddl_download(self, url, id, issueid):
        url_origin = url
        filepath = None
        try:
            # follow MediaFire's confirmation page(s) until the file itself is returned
            for _hop in range(MAX_HOPS):
                t = self.session.get(url, verify=True, stream=True, timeout=TIMEOUT)
                if t.status_code != 200:
                    t.close()
                    logger.warn('[MediaFire] HTTP %s returned for %s' % (t.status_code, url))
                    return self._failure()
                if 'Content-Disposition' in t.headers:
                    break
                url = self.extractDownloadLink(t.text)
                t.close()
                if url is None:
                    logger.warn('[MediaFire] Link no longer valid: %s' % url_origin)
                    return self._failure()
            else:
                logger.warn('[MediaFire] Too many redirects resolving %s' % url_origin)
                return self._failure()

            with t:
                filename = mylar.getcomics.download_filename(t, issueid)
                try:
                    filesize = int(t.headers['Content-Length'])
                except (KeyError, ValueError):
                    filesize = 0
                filepath = os.path.join(self.dl_location, filename)

                logger.fdebug('[MediaFire] Downloading %s [%s bytes] from %s to %s' % (filename, filesize, url_origin, filepath))
                myDB = db.DBConnection()
                ## write the filename to the db for tracking purposes...
                myDB.upsert(
                    'ddl_info',
                    {'filename': str(filename), 'remote_filesize': str(filesize), 'size': helpers.human_size(filesize),
                     'tmp_filename': filename},
                    {'id': id},
                )
                with open(filepath, 'wb') as f:
                    for chunk in t.iter_content(chunk_size=CHUNK_SIZE):
                        if chunk:
                            f.write(chunk)

            actual = os.path.getsize(filepath)
            if filesize and actual != filesize:
                raise IOError('incomplete download - received %s of %s bytes' % (actual, filesize))
            logger.fdebug('[MediaFire] download completed - downloaded %s / %s' % (actual, filesize))
        except Exception as e:
            logger.warn('[MediaFire][ERROR] %s' % e)
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    pass
            return self._failure()

        logger.fdebug('[MediaFire] ddl_linked - filename: %s' % filename)
        if os.path.splitext(filename)[1].lower() == '.zip':
            ggc = mylar.getcomics.GC()
            return ggc.zip_zip(id, str(filepath), filename)
        return {"success": True, "filename": filename, "path": str(filepath)}
