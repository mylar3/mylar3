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



import traceback

import mylar

from mylar import logger, helpers, weeklypull

class Weekly():
    def __init__(self):
        pass

    def run(self):
        logger.info('[WEEKLY] Checking Weekly Pull-list for new releases/updates')
        helpers.job_management(write=True, job='Weekly Pullist', current_run=helpers.utctimestamp(), status='Running')
        mylar.WEEKLY_STATUS = 'Running'
        try:
            weeklypull.pullit()
        except Exception as e:
            logger.error('[WEEKLY] Updating the pull-list failed: %s' % e)
            logger.error(traceback.format_exc())
        try:
            # independent of the pull-list itself, so still run it if the above failed
            weeklypull.future_check()
        except Exception as e:
            logger.error('[WEEKLY] Checking future releases failed: %s' % e)
            logger.error(traceback.format_exc())
        finally:
            helpers.job_management(write=True, job='Weekly Pullist', last_run_completed=helpers.utctimestamp(), status='Waiting')
            #mylar.WEEKLY_STATUS = 'Waiting'

