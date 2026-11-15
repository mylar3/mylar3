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
from bs4 import BeautifulSoup, UnicodeDammit
import datetime
import re
import mylar
from mylar import logger, db
from mylar.helpers import ignored_publisher_check

def locg(pulldate=None,weeknumber=None,year=None):

        todaydate = datetime.datetime.today().replace(second=0,microsecond=0)
        if pulldate:
            logger.info('pulldate is : ' + str(pulldate))
            if pulldate is None or pulldate == '00000000':
                weeknumber = todaydate.strftime("%U")
            elif '-' in pulldate:
                #find the week number
                weektmp = datetime.date(*(int(s) for s in pulldate.split('-')))
                weeknumber = weektmp.strftime("%U")
                #we need to now make sure we default to the correct week
                weeknumber_new = todaydate.strftime("%U")
                if weeknumber_new > weeknumber:
                    weeknumber = weeknumber_new

        else:
            # %U runs 00-53 - week 53 exists in some years (eg. the last days of 2028)
            if str(weeknumber).isdigit() and int(weeknumber) <= 53:
                #already requesting week #
                weeknumber = weeknumber
            else:
                logger.warn('Invalid date requested. Aborting pull-list retrieval/update at this time.')
                return {'status': 'failure'}

        if year is None:
            year = todaydate.strftime("%Y")

        params = {'week': str(weeknumber),
                  'year': str(year)}

        url = '%s/newcomics.php' % mylar.CONFIG.RELEASE_PROVIDER_URL
        logger.info(url)

        try:
            r = requests.get(url, params=params, verify=True, timeout=(30, 90), headers={'User-Agent': mylar.USER_AGENT[:mylar.USER_AGENT.find('/')+7] + mylar.USER_AGENT[mylar.USER_AGENT.find('(')+1]})
        except requests.exceptions.RequestException as e:
            logger.warn('[PULL-LIST] Error encountered retrieving pull-list: %s' % (e,))
            mylar.BACKENDSTATUS_WS = 'down'
            return {'status': 'failure'}

        if str(r.status_code) == '619':
            logger.warn('[%s] No date supplied, or an invalid date was provided [%s]' % (r.status_code, pulldate))
            return {'status': 'failure'}
        elif str(r.status_code) == '522':
            logger.warn('[%s] The weekly info backend is currently offline. Data shown may be stale until it comes back online' % (r.status_code,))
            mylar.BACKENDSTATUS_WS = 'down'
            return {'status': 'failure'}
        elif str(r.status_code) == '999' or str(r.status_code) == '111':
            logger.warn('[%s] Unable to retrieve data from site - this is a site.specific issue [%s]' % (r.status_code, pulldate))
            mylar.BACKENDSTATUS_WS = 'down'
            return {'status': 'failure'}
        elif str(r.status_code) == '200':
            try:
                data = r.json()
            except ValueError:
                # eg. a maintenance / error page served with a 200
                logger.warn('[PULL-LIST] The pull-list provider returned something other than pull-list data for week %s, %s.' % (weeknumber, year))
                mylar.BACKENDSTATUS_WS = 'down'
                return {'status': 'failure'}
            if not isinstance(data, list):
                logger.warn('[PULL-LIST] Unexpected pull-list response for week %s, %s: %s' % (weeknumber, year, str(data)[:200]))
                return {'status': 'failure'}

            mylar.BACKENDSTATUS_WS = 'up'

            logger.info('[WEEKLY-PULL] There are %s issues for week %s, %s' % (len(data), weeknumber, year))
            pull = []

            skipped = 0
            for x in data:
                if not isinstance(x, dict) or not x.get('series') or x.get('issue') is None:
                    # one malformed entry shouldn't cost the whole week's list
                    skipped += 1
                    continue
                #ignore specific publishers on a global scale here.
                if ignored_publisher_check(x.get('publisher')):
                    continue

                pull.append({'series':     x['series'],
                             'alias':      x.get('alias'),
                             'issue':      str(x['issue']),
                             'publisher':  x.get('publisher'),
                             'shipdate':   x.get('shipdate'),
                             'coverdate':  x.get('coverdate'),
                             'comicid':    x.get('comicid'),
                             'issueid':    x.get('issueid'),
                             'weeknumber': x.get('weeknumber'),
                             'annuallink': x.get('link'),
                             'year':       x.get('year'),
                             'volume':     x.get('volume'),
                             'seriesyear': x.get('seriesyear'),
                             'format':     x.get('type')})
                shipdate = x.get('shipdate')
            if skipped:
                logger.warn('[PULL-LIST] Ignored %s malformed entries in the pull-list for week %s, %s.' % (skipped, weeknumber, year))

            myDB = db.DBConnection()

            myDB.action("CREATE TABLE IF NOT EXISTS weekly (SHIPDATE, PUBLISHER text, ISSUE text, COMIC VARCHAR(150), EXTRA text, STATUS text, ComicID text, IssueID text, CV_Last_Update text, DynamicName text, weeknumber text, year text, volume text, seriesyear text, annuallink text, format text, rowid INTEGER PRIMARY KEY)")

            #clear out the upcoming table here so they show the new values properly.
            #if pulldate == '00000000':
            # 2021-07-03 -> we should always clear out the table to ensure we don't have old data mixed with fresh.
            if len(pull) == 0:
                logger.warn('[PULL-LIST] Weekly pull for week %s, %s has no data. This is probably a back-end related error of some kind.' % (weeknumber, year))
                return {'status': 'failure'}

            # work out every row before the existing week is deleted, so a problem with one entry
            # can't leave the week empty
            cl_d = mylar.filechecker.FileChecker()
            prepared = []
            for x in pull:
                try:
                    cl_dyninfo = cl_d.dynamic_replace(x['series'])
                    x['dynamic_name'] = re.sub(r'[\|\s]','', cl_dyninfo['mod_seriesname'].lower()).strip()
                except Exception as e:
                    logger.warn('[PULL-LIST] Ignoring pull-list entry %s #%s: %s' % (x['series'], x['issue'], e))
                    continue
                prepared.append(x)
            pull = prepared

            logger.info('Re-creating pullist to ensure everything\'s fresh.')
            myDB.action('DELETE FROM weekly WHERE weeknumber=? AND year=?',[int(weeknumber), int(year)])

            for x in pull:
                comicid = None
                issueid = None
                comicname = x['series']
                if x['comicid'] is not None:
                    comicid = x['comicid']
                if x['issueid'] is not None:
                    issueid= x['issueid']
                #if x['alias'] is not None:
                #    comicname = x['alias']

                dynamic_name = x['dynamic_name']

                controlValueDict = {'DYNAMICNAME':   dynamic_name,
                                    'ISSUE':   re.sub('#', '', x['issue']).strip()}

                newValueDict = {'SHIPDATE':    x['shipdate'],
                                'PUBLISHER':   x['publisher'],
                                'STATUS':      'Skipped',
                                'COMIC':       comicname,
                                'COMICID':     comicid,
                                'ISSUEID':     issueid,
                                'WEEKNUMBER':  x['weeknumber'],
                                'ANNUALLINK':  x['annuallink'],
                                'YEAR':        x['year'],
                                'VOLUME':      x['volume'],
                                'SERIESYEAR':  x['seriesyear'],
                                'FORMAT':      x['format']}
                myDB.upsert("weekly", newValueDict, controlValueDict)

            logger.info('[PULL-LIST] Successfully populated pull-list into Mylar for week %s of %s' % (weeknumber, year))
            #set the last poll date/time here so that we don't start overwriting stuff too much...
            mylar.CONFIG.PULL_REFRESH = todaydate.strftime('%Y-%m-%d %H:%M:%S')
            mylar.CONFIG.writeconfig(values={'pull_refresh': mylar.CONFIG.PULL_REFRESH})

            return {'status':     'success',
                    'count':      len(data),
                    'weeknumber': weeknumber,
                    'year':       year}

        else:
            if str(r.status_code) == '666':
                logger.warn('[%s] The error returned is: %s' % (r.status_code, r.headers))
                return {'status': 'update_required'}
            else:
                logger.warn('[%s] The error returned is: %s' % (r.status_code, r.headers))
                return {'status': 'failure'}
