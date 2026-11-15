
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

import requests
import os
import datetime
import time
from pathlib import Path
from mega import Mega
import mylar
from mylar import db, helpers, logger

class MegaNZ(object):

    def __init__(self, query=None):
        # if query is None, it's downloading not searching.
        self.query = query
        self.dl_location = os.path.join(mylar.CONFIG.DDL_LOCATION, 'mega')
        self.wrote_tmp = False

    def ddl_download(self, link, filename, id, issueid=None, site=None):
        self.id = id
        if self.dl_location is not None and not os.path.isdir(
            self.dl_location
        ):
            checkdirectory = mylar.filechecker.validateAndCreateDirectory(
                self.dl_location, True
            )
            if not checkdirectory:
                logger.warn(
                    '[ABORTING] Error trying to validate/create DDL download'
                    ' directory: %s.' % self.dl_location
                )
                return {"success": False, "filename": filename, "path": None}


        logger.info('trying link: %s' % (link,))
        logger.info('dl_location: %s / filename: %s' % (self.dl_location, filename))

        mega = Mega()
        filesize = None
        try:
            m = mega.login()
            # ddl -mega from gc filename isn't known until AFTER file begins downloading
            # try to get it using the pulic_url_info endpoint
            pui = m.get_public_url_info(link)
            if pui:
                filesize = pui['size']
                filename = os.path.basename(str(pui['name']).replace('\\', '/'))

                myDB = db.DBConnection()
                # write the filename to the db for tracking purposes...
                logger.info('[get-public-url-info resolved] Writing to db: %s [%s]' % (filename, filesize))
                myDB.upsert(
                    'ddl_info',
                    {'filename': str(filename), 'remote_filesize': str(filesize), 'size': helpers.human_size(str(filesize))},
                    {'id': self.id},
                )

            if filename is None:
                # so null filename now, and it'll be assigned in self.testing
                downloaded = m.download_url(link, self.dl_location, progress_hook=self.testing)
            else:
                downloaded = m.download_url(link, self.dl_location, filename, self.testing)
        except Exception as e:
            logger.warn('[MEGA][ERROR] %s' % e)
            if 'EBLOCKED' in str(e):
                logger.warn('Content has been removed - we should move on to the next one at this point.')
            return {"success": False, "filename": filename, "path": None, "link_type_failure": site}

        if downloaded is None:
            logger.warn('filename returned from download has a None value')
            return {"success": False, "filename": filename, "path": None, "link_type_failure": site}

        og_filepath = Path(downloaded)
        if filesize is not None:
            try:
                actual = og_filepath.stat().st_size
            except OSError:
                actual = -1
            if actual != int(filesize):
                logger.warn('[MEGA] Size mismatch for %s: got %s bytes, expected %s.' % (og_filepath.name, actual, filesize))
                try:
                    og_filepath.unlink()
                except OSError:
                    pass
                return {"success": False, "filename": filename, "path": None, "link_type_failure": site}

        file, ext = os.path.splitext(og_filepath.name)
        filename = '%s[__%s__]%s' % (file, issueid, ext)
        try:
            filepath = og_filepath.replace(og_filepath.with_name(filename))
        except Exception as e:
            logger.warn('unable to rename/replace %s with %s: %s' % (og_filepath, filename, e))
            filepath = og_filepath
            filename = og_filepath.name
        else:
            logger.info('ddl_linked - filename: %s' % filename)
        if ext.lower() == '.zip':
            ggc = mylar.getcomics.GC()
            return ggc.zip_zip(id, str(filepath), filename)
        return {"success": True, "filename": filename, "path": str(filepath)}

    def testing(self, data):
        mth = (data['current'] / data['total']) * 100 if data.get('total') else 100.0

        if data['tmp_filename'] is not None and self.wrote_tmp is False:
            myDB = db.DBConnection()
            # write the filename to the db for tracking purposes...
            logger.info('writing to db: %s [%s][%s]' % (data['name'], data['total'], data['tmp_filename']))
            myDB.upsert(
                'ddl_info',
                {'tmp_filename': str(data['tmp_filename'])},  # tmp_filename should be all that's needed to be updated at this point...
                #{'filename': str(data['name']), 'tmp_filename': str(data['tmp_filename']), 'remote_filesize': str(data['total'])},
                {'id': self.id},
            )
            self.wrote_tmp = True

        #logger.info('%s%s' % (mth, '%'))
        #logger.info('data: %s' % (data,))

        if mth >= 100.0:
            logger.info('status: %s' % (data['status']))
            logger.info('successfully downloaded %s [%s bytes]' % (data['name'], data['total']))

