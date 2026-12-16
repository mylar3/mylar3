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

import re
import email.utils
import datetime
import time
from wsgiref.handlers import format_date_time

import mylar
from mylar import logger, filechecker, helpers, search


def _year(value):
    try:
        return int(str(value).strip()[:4])
    except (TypeError, ValueError):
        return None


def pack_years_fit(pack_years, issue_year, series_year=None):
    """Whether a pack's year (eg. '1999') or year range (eg. '1999-2001') fits the issue being searched for: the
    issue's year or the series' start year has to fall within it, give or take a year. A pack with no year, or
    a search with no years to compare, fits. Packs skip the usual year match - their year is a span - so without
    this a pack of an older volume with the same name (Black Widow #1-3 (1999)) was grabbed for a newer one
    (Black Widow (2016) #3), and none of its files could be post-processed."""
    years = [int(y) for y in re.findall(r'(?:19|20)\d{2}', str(pack_years or ''))]
    wanted = [y for y in (_year(issue_year), _year(series_year)) if y is not None]
    if not years or not wanted:
        return True
    first, last = min(years), max(years)
    return any(first - 1 <= y <= last + 1 for y in wanted)


def pack_numbers(issues):
    """The issue numbers a pack's range covers ('#1 - 90', '#1-4', '1 - 3') as a list, or None when the range
    can't be read."""
    found = [int(n) for n in re.findall(r'\d+', str(issues or ''))]
    if len(found) == 1:
        return found
    if len(found) == 2 and found[0] <= found[1] and found[1] - found[0] < 2000:
        return list(range(found[0], found[1] + 1))
    return None


# a pack is a different series when fewer than this share of its issue numbers exist in the series. Not
# higher: a long run is often split over several ComicVine series (Thunderbolts #1-174 is #0-81 of the 1997
# series and the rest of a later one), and annual numbering has gaps (Thor Annual (1966) has 12 of #1-24)
PACK_COVERAGE = 0.5


def pack_mismatch(pack_series, pack_issues, pack_years, comic_name, smode, series_year, series_numbers,
                  other_starts=()):
    """Why a GetComics pack that matched by name is the wrong one for the issue being searched for, or None if
    it may be right. Packs skip the usual year and issue matching, so each of these had a pack grabbed for the
    wrong series:
      - annuals held with their series (want_ann) are looked up in the series' own issues, so a pack would
        mark the wrong issues Snatched;
      - an annuals-only pack (Thor (Annual) #1-24) for a regular issue, or a regular pack for an annual;
      - a range the series mostly doesn't have: Wolverine Vol. 3 #1-90 for Wolverine (2010), which has
        #1-20, #300-317 and #1000 (GetComics' volume numbers don't line up with ComicVine's, so they can't
        tell the two apart);
      - a run from #1 that starts years away from the series: The Punisher Vol. 8 #1-16 (2011-2012) for
        Punisher (2009);
      - a run from #1 that starts in the year another series of the same name started: Nova #1-7 (2017) for
        Nova (2016), when Nova (2017) is in the library too.
    series_numbers are the series' whole issue numbers; empty when unknown, which skips the range check.
    other_starts are the start years of the other series in the db with the same name."""
    if smode == 'want_ann':
        return "annuals are kept with their series and a pack's issue numbers can't be told apart from the series'"
    pack_annual = 'annual' in str(pack_series or '').lower()
    want_annual = 'annual' in str(comic_name or '').lower()
    if pack_annual and not want_annual:
        return 'it is a pack of annuals and %s is not an annual' % comic_name
    if want_annual and not pack_annual:
        return 'it is not a pack of annuals and %s is' % comic_name

    numbers = pack_numbers(pack_issues)
    if numbers and series_numbers:
        have = set(series_numbers)
        covered = sum(1 for n in numbers if n in have)
        if covered < PACK_COVERAGE * len(numbers):
            return 'only %s of its %s issue numbers (%s) are in the series' % (covered, len(numbers), pack_issues)

    years = [int(y) for y in re.findall(r'(?:19|20)\d{2}', str(pack_years or ''))]
    start = _year(series_year)
    # GetComics' years for annuals packs are often wrong (Action Comics Vol. 1 Annual #1-13 (1991-2011) began in
    # 1987), so only a run of regular issues is held to its start year
    if numbers and min(numbers) <= 1 and years and start is not None and not pack_annual:
        first = min(years)
        if not (first - 1 <= start <= first + 1):
            return 'it starts at #%s in %s and the series started in %s' % (min(numbers), first, start)
        if start != first and first in [_year(y) for y in other_starts]:
            return 'it starts at #%s in %s, the year the other %s series started' % (min(numbers), first, comic_name)
    return None


def pack_size_mb(size):
    """A GetComics size ('472M', '17.5G', '850 KB') in MB, or None when it isn't known."""
    m = re.match(r'\s*([\d.]+)\s*([KMGT])', str(size or ''), flags=re.I)
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    mb = value * {'K': 1 / 1024, 'M': 1, 'G': 1024, 'T': 1024 * 1024}[m.group(2).upper()]
    return mb or None


def pack_too_big(size, wanted, mb_per_wanted):
    """Why a pack isn't worth grabbing for the issues it would fill, or None. 17.5 GB of Fantastic Four #1-416
    was grabbed for one wanted issue: a pack may take up to mb_per_wanted MB for each issue it fills (0: no limit;
    an unknown size passes)."""
    mb = pack_size_mb(size)
    if not mb_per_wanted or mb is None:
        return None
    wanted = max(int(wanted or 0), 1)
    if mb > mb_per_wanted * wanted:
        return '%.0f MB is more than %s MB for each of the %s issue%s it would fill' % (
            mb, mb_per_wanted, wanted, '' if wanted == 1 else 's')
    return None


def series_allows_packs(comicid):
    """False when the series' Allow Packs box is unticked (saved as 0); never set (NULL) allows them."""
    from mylar import db
    row = db.DBConnection().selectone('SELECT AllowPacks FROM comics WHERE ComicID=?', [comicid]).fetchone()
    return not (row is not None and str(row['AllowPacks']).strip() == '0')


def series_facts(comicid):
    """The whole issue numbers of a series in the db (eg. [1, 2, ... 20, 300, ... 1000]), and the start years of
    the other series with the same name."""
    from mylar import db
    myDB = db.DBConnection()
    numbers = []
    for row in myDB.select('SELECT Issue_Number FROM issues WHERE ComicID=?', [comicid]):
        number = str(row['Issue_Number'] or '').strip()
        if number.isdigit():
            numbers.append(int(number))
    others = [row['ComicYear'] for row in myDB.select(
        'SELECT o.ComicYear FROM comics c JOIN comics o ON o.ComicName = c.ComicName COLLATE NOCASE'
        ' AND o.ComicID != c.ComicID WHERE c.ComicID=?', [comicid])]
    return numbers, others


class search_check(object):

    def __init__(self):
        pass

    def _process_entry(self, entry, is_info):
        if is_info:
            ComicName = is_info['ComicName']
            nzbprov = is_info['nzbprov']
            RSS = is_info['RSS']
            UseFuzzy = is_info['UseFuzzy']
            StoreDate = is_info['StoreDate']
            IssueDate = is_info['IssueDate']
            digitaldate = is_info['digitaldate']
            booktype = is_info['booktype']
            ignore_booktype = is_info['ignore_booktype']
            SeriesYear = is_info['SeriesYear']
            ComicVersion = is_info['ComicVersion']
            IssDateFix = is_info['IssDateFix']
            ComicYear = comyear = is_info['ComicYear']
            IssueID = is_info['IssueID']
            ComicID = is_info['ComicID']
            IssueNumber = is_info['IssueNumber']
            manual = is_info['manual']
            newznab_host = is_info['newznab_host']
            torznab_host = is_info['torznab_host']
            oneoff = is_info['oneoff']
            tmpprov = is_info['tmpprov']
            SARC = is_info['SARC']
            IssueArcID = is_info['IssueArcID']
            cmloopit = is_info['cmloopit']
            findcomiciss = is_info['findcomiciss']
            intIss = is_info['intIss']
            chktpb = is_info['chktpb']
            provider_stat = is_info['provider_stat']

        try:
            pack = entry['pack']
        except Exception:
            pack = False

        alt_match = False
        #logger.fdebug('entry: %s' % (entry,))

        logger.fdebug("checking search result: %s" % entry['title'])
        # some nzbsites feel that comics don't deserve a nice regex to strip
        # the crap from the header, the end result is that we're dealing with
        # the actual raw header which causes incorrect matches below. This is a
        # temporary cut from the experimental search option (findcomicfeed) as
        # it does this part well usually.
        except_list = [
            'releases',
            'gold line',
            'distribution',
            '0-day',
            '0 day',
        ]
        splitTitle = entry['title'].split("\"")
        _digits = re.compile(r'\d')

        ComicTitle = entry['title']
        for subs in splitTitle:
            logger.fdebug('sub: %s' % subs)
            try:
                if (
                    len(subs) >= len(ComicName)
                    and not any(d in subs.lower() for d in except_list)
                    and bool(_digits.search(subs)) is True
                ):
                    if subs.lower().startswith('for'):
                        if ComicName.lower().startswith('for'):
                            pass
                        else:
                            # this is the crap we ignore. Continue
                            continue
                        logger.fdebug(
                            'Detected crap within header. Ignoring this portion'
                            ' of the result in order to see if it\'s a valid'
                            ' match.'
                        )
                    ComicTitle = subs
                    break
            except Exception:
                break

        ignored = []
        for x in mylar.CONFIG.IGNORE_SEARCH_WORDS:
            if x.lower() in ComicTitle.lower():
                ignored.append(x)

        if ignored:
            logger.fdebug('[IGNORE_SEARCH_WORDS] %s exists within the search result (%s). Ignoring this result.' % (ignored, ComicTitle))
            return None

        comsize_m = 0
        if nzbprov != "dognzb":
            # rss for experimental doesn't have the size constraints embedded.
            # So we do it here.
            if RSS == "yes":
                comsize_b = entry['length']
            else:
                # Experimental already has size constraints done.
                if nzbprov == 'experimental':
                    # we only want the size from the rss as
                    # the search/api has it already.
                    comsize_b = entry['length']
                else:
                    try:
                        if entry['site'] == 'DDL(GetComics)':
                            comsize_b = entry['size']
                            if comsize_b is not None:
                                cb2 = re.sub(r'[^0-9]', '', comsize_b).strip()
                                if cb2 == '':
                                    logger.warn(
                                        'Invalid filesize encountered. Ignoring'
                                    )
                                    comsize_b = None
                                else:
                                    comsize_b = helpers.human2bytes(entry['size'])
                        elif entry['site'] == 'DDL(External)':
                            comsize_b = '0' #External links ! filesize
                        elif entry['site'] == 'AirDCPP':
                            # Use size_bytes if available, otherwise use the formatted size string
                            if 'size_bytes' in entry and entry['size_bytes']:
                                comsize_b = entry['size_bytes']
                            else:
                                comsize_b = helpers.human2bytes(entry['size'])
                    except Exception:
                        tmpsz = entry.enclosures[0]
                        comsize_b = tmpsz['length']

            logger.fdebug('comsize_b: %s' % comsize_b)
            # file restriction limitation here
            # Experimental (has it embeded in search and rss checks)

            if comsize_b is None or comsize_b == '0':
                logger.fdebug(
                    'Size of file cannot be retrieved.'
                    ' Ignoring size-comparison and continuing.'
                )
                # comsize_b = 0
            else:
                if entry['title'][:17] != '0-Day Comics Pack':
                    comsize_m = helpers.human_size(comsize_b)
                    logger.fdebug('size given as: %s' % comsize_m)
                    # ----size constraints.
                    # if it's not within size constaints - dump it now.
                    if mylar.CONFIG.USE_MINSIZE:
                        conv_minsize = helpers.human2bytes(
                            mylar.CONFIG.MINSIZE + "M"
                        )
                        logger.fdebug(
                            'comparing Min threshold %s .. to .. nzb %s'
                            % (conv_minsize, comsize_b)
                        )
                        if int(conv_minsize) > int(comsize_b):
                            logger.fdebug(
                                'Failure to meet the Minimum size threshold'
                                ' - skipping'
                            )
                            return None
                    if mylar.CONFIG.USE_MAXSIZE:
                        conv_maxsize = helpers.human2bytes(
                            mylar.CONFIG.MAXSIZE + "M"
                        )
                        logger.fdebug(
                            'comparing Max threshold %s .. to .. nzb %s'
                            % (conv_maxsize, comsize_b)
                        )
                        if int(comsize_b) > int(conv_maxsize):
                            logger.fdebug(
                                'Failure to meet the Maximium size threshold'
                                ' - skipping'
                            )
                            return None

        if mylar.CONFIG.IGNORE_COVERS is True:
            cvrchk = re.sub(r'[\s\s+\_\.]', '', entry['title']).lower()
            if any(['coversonly' in cvrchk, 'coveronly' in cvrchk]):
                logger.fdebug('Cover(s) only detected. Ignoring result.')
                return None

        # ---- date constaints.
        # if the posting date is prior to the publication date,
        # dump it and save the time.
        # logger.fdebug('entry: %s' % entry)
        if nzbprov == 'experimental':
            pubdate = entry['pubdate']
        else:
            try:
                pubdate = entry['updated']
            except Exception:
                try:
                    pubdate = entry['pubdate']
                except Exception as e:
                    logger.fdebug(
                        'Invalid date found. Unable to continue'
                        ' - skipping result. Error returned: %s' % e
                    )
                    return None

        if UseFuzzy == "1" or nzbprov.lower() == 'airdcpp':
            logger.fdebug(
                'Year has been fuzzied for this series, or provider is AirDC++'
                ' ignoring store date comparison entirely.'
            )
            postdate_int = None
            issuedate_int = None
        else:
            # use store date instead of publication date for comparisons since
            # publication date is usually +2 months
            if StoreDate is None or StoreDate == '0000-00-00':
                if IssueDate is None or IssueDate == '0000-00-00':
                    logger.fdebug(
                        'Invalid store date & issue date detected - you'
                        ' probably should refresh the series or wait for CV'
                        ' to correct the data'
                    )
                    return None
                else:
                    stdate = IssueDate
                logger.fdebug('issue date used is : %s' % stdate)
            else:
                stdate = StoreDate
                logger.fdebug('store date used is : %s' % stdate)
            logger.fdebug('date used is : %s' % stdate)

            postdate_int = None
            if all(['DDL' in nzbprov, len(pubdate) == 10]):
                postdate_int = pubdate
                logger.fdebug(
                    '[%s] postdate_int (%s): %s'
                    % (nzbprov, type(postdate_int), postdate_int)
                )
            if any(
                [postdate_int is None, type(postdate_int) != int]
            ) or not RSS == 'no':
                # convert it to a tuple
                dateconv = email.utils.parsedate_tz(pubdate)

                try:
                    dateconv2 = datetime.datetime(*dateconv[:6])
                except TypeError as e:
                    logger.warn(
                        'Unable to convert timestamp from : %s [%s]'
                        % ((dateconv,), e)
                    )
                try:
                    # convert it to a numeric time, then subtract the
                    # timezone difference (+/- GMT)
                    if dateconv[-1] is not None:
                        postdate_int = (
                            time.mktime(dateconv[: len(dateconv) - 1])
                            - dateconv[-1]
                        )
                    else:
                        postdate_int = time.mktime(
                            dateconv[: len(dateconv) - 1]
                        )
                except Exception as e:
                    logger.warn(
                        'Unable to parse posting date from provider result set'
                        ' for : %s. Error returned: %s' % (entry['title'], e)
                    )
                    return None

            if all([digitaldate != '0000-00-00', digitaldate is not None]):
                i = 0
            else:
                digitaldate_int = '00000000'
                i = 1

            while i <= 1:
                if i == 0:
                    usedate = digitaldate
                else:
                    usedate = stdate
                logger.fdebug('usedate: %s' % usedate)
                # convert it to a Thu, 06 Feb 2014 00:00:00 format
                issue_converted = datetime.datetime.strptime(
                    usedate.rstrip(), '%Y-%m-%d'
                )
                issue_convert = issue_converted + datetime.timedelta(days=-1)
                # to get past different locale's os-dependent dates, let's
                # convert it to a generic datetime format
                try:
                    stamp = time.mktime(issue_convert.timetuple())
                    issconv = format_date_time(stamp)
                except OverflowError as e:
                    logger.fdebug(
                        'Error converting the timestamp into a generic format:'
                        ' %s' % e
                    )
                    issconv = issue_convert.strftime('%a, %d %b %Y %H:%M:%S')
                # convert it to a tuple
                econv = email.utils.parsedate_tz(issconv)
                econv2 = datetime.datetime(*econv[:6])
                # convert it to a numeric and drop the GMT/Timezone
                try:
                    usedate_int = time.mktime(econv[: len(econv) - 1])
                except OverflowError:
                    logger.fdebug(
                        'Unable to convert timestamp to integer format.'
                        ' Forcing things through.'
                    )
                    isyear = econv[1]
                    epochyr = '1970'
                    if int(isyear) <= int(epochyr):
                        tm = datetime.datetime(1970, 1, 1)
                        try:
                            usedate_int = int(time.mktime(tm.timetuple()))
                        except Exception as e:
                            logger.warn(
                                '[%s] Failed to convert tm of [%s]' % (e,tm)
                            )
                            logger.fdebug('issconv: %s' % issconv)
                            diff = issue_convert - tm
                            logger.fdebug('diff: %s' % diff)
                            usedate_int = diff.total_seconds()
                    else:
                        continue
                if i == 0:
                    digitaldate_int = usedate_int
                    digconv2 = econv2
                else:
                    issuedate_int = usedate_int
                    issconv2 = econv2
                i += 1

            try:
                # try new method to get around issues populating in a diff
                # timezone thereby putting them in a different day.
                # logger.info('digitaldate: %s' % digitaldate)
                # logger.info('dateconv2: %s' % dateconv2.date())
                # logger.info('digconv2: %s' % digconv2.date())
                if (
                    digitaldate != '0000-00-00'
                    and dateconv2.date() >= digconv2.date()
                ):
                    logger.fdebug(
                        '%s is after DIGITAL store date of %s'
                        % (pubdate, digitaldate)
                    )
                elif dateconv2.date() < issconv2.date():
                    logger.fdebug(
                        '[CONV] pubdate: %s  < storedate: %s'
                        % (dateconv2.date(), issconv2.date())
                    )
                    logger.fdebug(
                        '%s is before store date of %s. Ignoring search result'
                        ' as this is not the right issue.'
                        % (pubdate, stdate)
                    )
                    return None
                else:
                    logger.fdebug(
                        '[CONV] %s is after store date of %s'
                        % (pubdate, stdate)
                    )
            except Exception as e:
                # if the above fails, drop down to the integer compare method
                # as a failsafe.
                if digitaldate is not None and all(
                    [
                        digitaldate != '0000-00-00',
                        postdate_int >= digitaldate_int
                    ]
                ):
                    logger.fdebug(
                        '%s is after DIGITAL store date of %s'
                        % (pubdate, digitaldate)
                    )
                elif postdate_int < issuedate_int:
                    logger.fdebug(
                        '[INT]pubdate: %s  < storedate: %s'
                        % (postdate_int, issuedate_int)
                    )
                    logger.fdebug(
                        '%s is before store date of %s. Ignoring search result'
                        ' as this is not the right issue.'
                        % (pubdate, stdate)
                    )
                    return None
                else:
                    logger.fdebug(
                        '[INT] %s is after store date of %s' % (pubdate, stdate)
                    )
        # -- end size constaints.
        if '(digital first)' in ComicTitle.lower():
            dig_moving = re.sub(
                r'\(digital first\)', '', ComicTitle.lower()
            ).strip()
            dig_moving = re.sub(r'[\s+]', ' ', dig_moving)
            dig_mov_end = '%s (Digital First)' % dig_moving
            thisentry = dig_mov_end
        else:
            thisentry = ComicTitle

        logger.fdebug('Entry: %s' % thisentry)
        cleantitle = thisentry

        if 'mixed format' in cleantitle.lower():
            cleantitle = re.sub('mixed format', '', cleantitle).strip()
            logger.fdebug(
                'removed extra information after issue # that'
                ' is not necessary: %s' % cleantitle
            )
        # only send it to parser if it's not a DDL + pack (already parsed)
        if pack is True and 'DDL' in entry['site']:
            logger.fdebug('parsing pack...')
            ffc = filechecker.FileChecker()
            dnr = ffc.dynamic_replace(entry['series'])
            parsed_comic = {'booktype': entry['gc_booktype'],
                            'comicfilename': entry['filename'],
                            'series_name': entry['series'],
                            'series_name_decoded': entry['series'],
                            'issueid': None,
                            'dynamic_name': dnr['mod_seriesname'],
                            'issues': entry['issues'],
                            'series_volume': None,
                            'alt_series': None,
                            'alt_issue': None,
                            'issue_year': entry['year'],
                            'issue_number': None,
                            'scangroup': None,
                            'reading_order': None,
                            'sub': None,
                            'comiclocation': None,
                            'parse_status': 'success'}


        # send it to the parser here.
        else:
            p_comic = filechecker.FileChecker(file=ComicTitle, watchcomic=ComicName)
            parsed_comic = p_comic.listFiles()

        logger.fdebug('parsed_info: %s' % parsed_comic)
        logger.fdebug(
            'booktype: %s / parsed_booktype: %s [ignore_booktype: %s]'
            % (booktype, parsed_comic['booktype'], ignore_booktype)
        )
        if parsed_comic['parse_status'] == 'success' and (
            all([booktype is None, parsed_comic['booktype'] == 'issue'])
            or all([booktype == 'Print', parsed_comic['booktype'] == 'issue'])
            or all(
                [booktype == 'One-Shot', any(
                    [parsed_comic['booktype'] == 'issue',
                    'One-Shot' in parsed_comic['booktype']
                     ]
                )
                ]
            )
            or all(
                [booktype != parsed_comic['booktype'], ignore_booktype is True]
            )
            or re.sub('None', 'issue', str(booktype)) in parsed_comic['booktype']
        ):
            try:
                fcomic = filechecker.FileChecker(watchcomic=ComicName)
                filecomic = fcomic.matchIT(parsed_comic)
            except Exception as e:
                logger.error('[PARSE-ERROR]: %s' % e)
                return None
            else:
                logger.fdebug('match_check: %s' % filecomic)
                if filecomic['process_status'] == 'fail':
                    logger.fdebug(
                        '%s was not a match to %s (%s)'
                        % (cleantitle, ComicName, SeriesYear)
                    )
                    return None
                elif filecomic['process_status'] == 'alt_match':
                    # if it's an alternate series match, we'll retain each value
                    # until the search has compeletely run, compiling matches.
                    # If at any point it's a standard match (ie. non-alternate
                    # series) that will be accepted as the one match and
                    # ignore the alts. Once all the search options have been
                    # exhausted and no matches aside from alternate series then
                    # we go get the best result from that list
                    logger.fdebug(
                        '%s was a match due to alternate matching.  Continuing'
                        ' to search, but retaining this result just in case.'
                        % ComicTitle
                    )
                    alt_match = True
        elif booktype != parsed_comic['booktype'] and ignore_booktype is False:
            logger.fdebug(
                'Booktypes do not match. Looking for %s, this is a %s.'
                ' Ignoring this result.' % (booktype, parsed_comic['booktype'])
            )
            return None
        else:
            logger.fdebug(
                'Unable to parse name properly: %s. Ignoring this result'
                % parsed_comic
            )
            return None

        # adjust for covers only by removing them entirely...
        vers4year = "no"
        vers4vol = "no"
        versionfound = "no"

        if ComicVersion:
            ComVersChk = re.sub("[^0-9]", "", ComicVersion)
            if ComVersChk == '' or ComVersChk == '1':
                ComVersChk = 0
        else:
            ComVersChk = 0

        fndcomicversion = None

        if parsed_comic['series_volume'] is not None:
            versionfound = "yes"
            if len(parsed_comic['series_volume'][1:]) == 4 and (
                parsed_comic['series_volume'][1:].isdigit()
            ):  # v2013
                logger.fdebug(
                    "[Vxxxx] Version detected as %s"
                    % (parsed_comic['series_volume'])
                )
                vers4year = "yes"
                fndcomicversion = parsed_comic['series_volume']
            elif len(parsed_comic['series_volume'][1:]) == 1 and (
                parsed_comic['series_volume'][1:].isdigit()
            ):  # v2
                logger.fdebug(
                    "[Vx] Version detected as %s"
                    % parsed_comic['series_volume']
                )
                vers4vol = parsed_comic['series_volume']
                fndcomicversion = parsed_comic['series_volume']
            elif (
                parsed_comic['series_volume'][1:].isdigit()
                and len(parsed_comic['series_volume']) < 4
            ):
                logger.fdebug(
                    '[Vxxx] Version detected as %s'
                    % parsed_comic['series_volume']
                )
                vers4vol = parsed_comic['series_volume']
                fndcomicversion = parsed_comic['series_volume']
            elif (
                parsed_comic['series_volume'].isdigit()
                and len(parsed_comic['series_volume']) <= 4
            ):
                # this stuff is necessary for 32P volume manipulation
                if len(parsed_comic['series_volume']) == 4:
                    vers4year = "yes"
                    fndcomicversion = parsed_comic['series_volume']
                elif len(parsed_comic['series_volume']) == 1:
                    vers4vol = parsed_comic['series_volume']
                    fndcomicversion = parsed_comic['series_volume']
                elif len(parsed_comic['series_volume']) < 4:
                    vers4vol = parsed_comic['series_volume']
                    fndcomicversion = parsed_comic['series_volume']
                else:
                    logger.fdebug(
                        "error - unknown length for : %s"
                        % parsed_comic['series_volume']
                    )

        yearmatch = False
        #logger.fdebug('UseFuzzy: %s / ComVersChk: %s / IssDateFix: %s' % (UseFuzzy, ComVersChk, IssDateFix))
        if vers4vol != "no" or vers4year != "no":
            logger.fdebug(
                'Series Year not provided but Series Volume detected of %s.'
                ' Bypassing Year Match.'
                % fndcomicversion
            )
            yearmatch = True
        elif ComVersChk == 0 and parsed_comic['issue_year'] is None:
            logger.fdebug(
                'Series version detected as V1 (only series in existance with'
                ' that title). Bypassing Year/Volume check'
            )
            yearmatch = True
        elif (
            any(
                [
                    UseFuzzy == "0",
                    UseFuzzy == "2",
                    UseFuzzy is None,
                    IssDateFix != "no",
                ]
            )
            and parsed_comic['issue_year'] is not None
        ):
            if any(
                [
                    parsed_comic['issue_year'][:-2] == '19',
                    parsed_comic['issue_year'][:-2] == '20',
                ]
            ):
                if str(comyear) == parsed_comic['issue_year']:
                    logger.fdebug('%s - right years match baby!' % comyear)
                    yearmatch = True
                else:
                    logger.fdebug(
                        '%s - not right - years do not match' % comyear
                    )
                    yearmatch = False
                    if UseFuzzy == "2":
                        # Fuzzy the year +1 and -1
                        ComUp = int(ComicYear) + 1
                        ComDwn = int(ComicYear) - 1
                        if (
                            str(ComUp) in parsed_comic['issue_year']
                            or str(ComDwn) in parsed_comic['issue_year']
                        ):
                            logger.fdebug(
                                'Fuzzy Logicd the Year and matched to a year'
                                ' of %s' % parsed_comic['issue_year']
                            )
                            yearmatch = True
                        else:
                            logger.fdebug(
                                '%s Fuzzy logicd the Year and year still did'
                                ' not match.' % comyear
                            )
                    # let's do this here and save a few extra loops ;)
                    # fix for issue dates between Nov-Dec/Jan
                    if IssDateFix != "no" and UseFuzzy != "2":
                        if (
                            IssDateFix == "01"
                            or IssDateFix == "02"
                            or IssDateFix == "03"
                        ):
                            ComicYearFix = int(ComicYear) - 1
                            if str(ComicYearFix) in parsed_comic['issue_year']:
                                logger.fdebug(
                                    'Further analysis reveals this was'
                                    ' published inbetween Nov-Jan, decreasing'
                                    ' year to %s has resulted in a match!'
                                    % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug(
                                    '%s- not the right year.' % comyear
                                )
                        else:
                            ComicYearFix = int(ComicYear) + 1
                            if str(ComicYearFix) in parsed_comic['issue_year']:
                                logger.fdebug(
                                    'Further analysis reveals this was'
                                    ' published inbetween Nov-Jan, incrementing'
                                    ' year to %s has resulted in a match!'
                                    % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug(
                                    '%s - not the right year.' % comyear
                                )
        elif UseFuzzy == "1":
            yearmatch = True

        if yearmatch is False and pack is False:
            return None
        if pack is True and UseFuzzy != "1" and not pack_years_fit(parsed_comic['issue_year'], comyear, SeriesYear):
            logger.fdebug(
                'Pack years (%s) do not cover %s (series from %s) - a different volume.'
                ' Ignoring possible match.' % (parsed_comic['issue_year'], comyear, SeriesYear)
            )
            return None
        if pack is True and 'DDL' in nzbprov:
            if not mylar.CONFIG.DDL_ALLOW_PACKS:
                logger.info('[PACK] Skipping %s: GetComics packs are turned off (DDL_ALLOW_PACKS).'
                            % (entry.get('filename') or entry['title']))
                return None
            try:
                allowed = series_allows_packs(ComicID) if ComicID else True
            except Exception as e:
                logger.fdebug('[PACK] Unable to read Allow Packs for %s: %s' % (ComicID, e))
                allowed = True
            if not allowed:
                logger.info('[PACK] Skipping %s: packs are not allowed for %s (%s).'
                            % (entry.get('filename') or entry['title'], ComicName, SeriesYear))
                return None
            try:
                numbers, others = series_facts(ComicID) if ComicID else ([], [])
            except Exception as e:
                logger.fdebug('[PACK] Unable to read the issues of %s: %s' % (ComicID, e))
                numbers, others = [], []
            why = pack_mismatch(entry.get('series'), entry.get('issues'), parsed_comic['issue_year'], ComicName,
                                is_info.get('smode'), SeriesYear, numbers, others)
            if why:
                logger.info('[PACK] Skipping %s for %s (%s) #%s: %s.'
                            % (entry.get('filename') or entry['title'], ComicName, SeriesYear, IssueNumber, why))
                return None

        annualize = False
        if 'annual' in ComicName.lower():
            logger.fdebug(
                "IssueID of : %s This is an annual...let's adjust." % IssueID
            )
            annualize = True

        D_ComicVersion = 1
        F_ComicVersion = None

        if versionfound == "yes" or annualize is True:
            logger.fdebug("volume detection commencing - adjusting length.")
            logger.fdebug("watch comicversion is %s" % ComicVersion)
            logger.fdebug("version found: %s" % fndcomicversion)
            logger.fdebug("vers4year: %s" % vers4year)
            logger.fdebug("vers4vol: %s" % vers4vol)

            if vers4year != "no" or vers4vol != "no":
                # if the volume is None, assume it's a V1 to increase % hits
                if ComVersChk == 0:
                    D_ComicVersion = 1
                else:
                    D_ComicVersion = ComVersChk

            # if this is a one-off, SeriesYear will be None and cause errors.
            S_ComicVersion = 0
            if all([SeriesYear is not None, annualize is False]):
                S_ComicVersion = str(SeriesYear)

            if fndcomicversion:
                F_ComicVersion = re.sub("[^0-9]", "", fndcomicversion)
                # if found volume is a vol.0, up it to vol.1 (since there is no V0)
                if F_ComicVersion == '0':
                    if annualize is True:
                        F_ComicVersion = parsed_comic['issue_year']
                    else:
                        # need to convert dates to just be yyyy-mm-dd and do comparison,
                        # time operator in the below calc
                        F_ComicVersion = '1'
            else:
                F_ComicVersion = '1'

            logger.fdebug('FCVersion: %s' % F_ComicVersion)
            logger.fdebug('DCVersion: %s' % D_ComicVersion)
            logger.fdebug('SCVersion: %s' % S_ComicVersion)
            logger.fdebug('ComicYear: %s' % ComicYear)

            # here's the catch, sometimes annuals get posted as the Pub Year
            # instead of the Series they belong to (V2012 vs V2013)
            if all(
                    [
                        annualize is True,
                        parsed_comic['issue_number'] is not None,
                    ]
            ) and any(
                    [
                        int(ComicYear) == int(F_ComicVersion),
                        int(ComicYear) == int(parsed_comic['issue_number']),
                    ]
            ):
                logger.fdebug(
                    "We matched on versions for annuals %s (%s = %s = %s)"
                    % (ComicYear, fndcomicversion, F_ComicVersion, parsed_comic['issue_number'])
                )
            elif all(
                    [
                         booktype != 'TPB',
                         booktype != 'HC',
                         booktype != 'GN',
                         booktype != 'TPB/GN/HC/One-Shot',
                    ]
                ) and (
                    int(F_ComicVersion) == int(D_ComicVersion)
                    or int(F_ComicVersion) == int(S_ComicVersion)
            ):
                logger.fdebug("We matched on versions...%s" % fndcomicversion)
            else:
                if any(
                       [
                           booktype == 'TPB',
                           booktype == 'HC',
                           booktype == 'GN',
                           booktype == 'TPB/GN/HC/One-Shot',
                       ]
                    ) and any([
                       all(
                       [
                           int(F_ComicVersion) == int(findcomiciss)
                           and filecomic['justthedigits'] is None
                       ]
                    ), all(
                       [
                           int(F_ComicVersion) == int(findcomiciss)
                           and ComicYear == parsed_comic['issue_year']
                       ]
                    )
                ]):
                    logger.fdebug(
                        '%s detected - reassigning volume %s to match as the'
                        ' issue number based on Volume'
                        % (booktype, fndcomicversion)
                    )
                elif all(
                         [
                             booktype == 'TPB',
                             booktype == 'HC',
                             booktype == 'GN',
                             booktype == 'TPB/GN/HC/One-Shot',
                         ]
                    ) and all(
                    [
                        int(F_ComicVersion) == int(findcomiciss),
                        fndcomicversion is not None,
                        booktype in filecomic['booktype'],
                        filecomic['justthedigits'] is None,
                    ]
                ):
                    logger.fdebug(
                        '%s detected - reassigning volume %s to match as the issue number'
                        % (booktype, fndcomicversion)
                    )
                else:
                    logger.fdebug("Versions wrong. Ignoring possible match.")
                    return None

        downloadit = False

        if all(['DDL' in nzbprov, pack is True]):
            logger.fdebug(
                '[PACK-QUEUE] %s Pack detected for %s.'
                % (nzbprov, entry['filename'])
            )

            # find the pack range.
            pack_issuelist = None
            issueid_info = None
            try:
                if not entry['title'].startswith('0-Day Comics Pack'):
                    pack_issuelist = entry['issues']
                    issueid_info = helpers.issue_find_ids(
                        ComicName, ComicID, pack_issuelist, IssueNumber, entry['id']
                    )
                    if issueid_info['valid'] is True:
                        too_big = pack_too_big(entry.get('size'), issueid_info.get('wanted'),
                                               mylar.CONFIG.DDL_PACK_MB_PER_WANTED)
                        if too_big:
                            logger.info('[PACK] Skipping %s for %s #%s: %s (%s already in the library).'
                                        % (entry.get('filename') or entry['title'], ComicName, IssueNumber,
                                           too_big, issueid_info.get('owned', 0)))
                            return None
                        helpers.hold_pack_issues(issueid_info, entry['id'])
                        logger.info(
                            'Issue Number %s exists within pack (%s of its issues wanted). Continuing.'
                            % (IssueNumber, issueid_info.get('wanted'))
                        )
                    else:
                        logger.fdebug(
                            'Issue Number %s does NOT exist within this pack.'
                            ' Skipping' % IssueNumber
                        )
                        return None
            except Exception as e:
                logger.error(
                    'Unable to identify pack range for %s. Error returned: %s'
                    % (entry['title'], e)
                )
                return None
            # pack support.
            nowrite = False
            if 'DDL' in nzbprov:
                if 'getcomics' in entry['link']:
                    nzbid = entry['id']
            else:
                nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
            if all([manual is not True, alt_match is False]):
                downloadit = True
            else:
                for x in mylar.COMICINFO:
                    if (
                        all(
                            [
                                x['link'] == entry['link'],
                                x['tmpprov'] == tmpprov,
                            ]
                        )
                        or all(
                            [x['nzbid'] == nzbid, x['newznab'] == newznab_host]
                        )
                        or all(
                            [x['nzbid'] == nzbid, x['torznab'] == torznab_host]
                        )
                    ):
                        nowrite = True
                        break

            if nowrite is False:
                if any(
                    [
                        nzbprov == 'experimental',
                        'newznab' in nzbprov,
                    ]
                ):
                    tprov = nzbprov
                    kind = 'usenet'
                    if newznab_host is not None:
                        tprov = newznab_host[0]
                else:
                    tprov = nzbprov
                    kind = 'torrent'
                    if torznab_host is not None:
                        tprov = torznab_host[0]

                return {
                    "ComicName": ComicName,
                    "ComicID": ComicID,
                    "IssueID": IssueID,
                    "ComicVolume": ComicVersion,
                    "IssueNumber": IssueNumber,
                    "IssueDate": IssueDate,
                    "comyear": comyear,
                    "pack": True,
                    "pack_numbers": pack_issuelist,
                    "pack_issuelist": issueid_info,
                    "modcomicname": entry['title'],
                    "oneoff": oneoff,
                    "nzbprov": nzbprov,
                    "nzbtitle": entry['title'],
                    "nzbid": nzbid,
                    "provider": tprov,
                    "link": entry['link'],
                    "pubdate": pubdate,
                    "size": comsize_m,
                    "tmpprov": tmpprov,
                    "kind": kind,
                    "SARC": SARC,
                    "booktype": booktype,
                    "IssueArcID": IssueArcID,
                    "newznab": newznab_host,
                    "torznab": torznab_host,
                    "downloadit": downloadit,
                    "ComicTitle": ComicTitle,
                    "entry": entry,
                    "provider_stat": provider_stat,
                }
        else:
            if filecomic['process_status'] == 'match':
                if cmloopit != 4:
                    logger.fdebug(
                        "issue we are looking for is : %s" % findcomiciss
                    )
                    logger.fdebug(
                        "integer value of issue we are looking for : %s"
                        % intIss
                    )
                else:
                    if intIss is None and all(
                        [
                            booktype == 'One-Shot',
                            helpers.issue_number_parser(parsed_comic['issue_number']).asInt
                            == helpers.issue_number_to_int(1, None),
                        ]
                    ):
                        intIss = helpers.issue_number_to_int(1,None)
                    else:
                        if annualize is True:
                            if parsed_comic['issue_number'] is None:
                                # if issue_number is None, assume it's #1 of the annual
                                intIss = helpers.issue_number_to_int(1, None)
                            elif len(re.sub('[^0-9]', '', parsed_comic['issue_number']).strip()) == 4:
                                intIss = helpers.issue_number_to_int(1, None)
                            elif parsed_comic['issue_number'] is not None:
                                intIss = helpers.issue_number_parser(parsed_comic['issue_number']).asInt
                        else:
                            # TODO: Does this special case still exist / get referenced anywhere after further clean up?
                            intIss = 9999999999
                if filecomic['justthedigits'] is not None:
                    logger.fdebug(
                        "issue we found for is : %s"
                        % filecomic['justthedigits']
                    )
                    if annualize is True and len(re.sub('[^0-9]', '', filecomic['justthedigits']).strip()) == 4:
                        comintIss = helpers.issue_number_to_int(1, None)
                    else:
                        comintIss = helpers.issue_number_parser(filecomic['justthedigits']).asInt
                    logger.fdebug(
                        "integer value of issue we have found : %s" % comintIss
                    )
                else:
                    comintIss = helpers.issue_number_to_int(11111111, None)

                # do this so that we don't touch the actual value but just
                # use it for comparisons
                if filecomic['justthedigits'] is None:
                    pc_in = None
                else:
                    pc_in = helpers.issue_number_parser(filecomic['justthedigits']).asInt
                # issue comparison now as well
                if (
                    all([intIss is not None, comintIss is not None])
                    and int(intIss) == int(comintIss)
                    or (any(
                        [
                            filecomic['booktype'] == 'TPB',
                            filecomic['booktype'] == 'GN',
                            filecomic['booktype'] == 'HC',
                            filecomic['booktype'] == 'TPB/GN/HC/One-Shot',
                        ]
                        ) and all(
                            [
                                chktpb != 0,
                                pc_in is None,
                                helpers.issue_number_parser(F_ComicVersion).asInt == intIss,
                            ]
                    ))
                    or (any(
                        [
                            filecomic['booktype'] == 'TPB',
                            filecomic['booktype'] == 'GN',
                            filecomic['booktype'] == 'HC',
                            filecomic['booktype'] == 'TPB/GN/HC/One-Shot',
                        ]
                        )  and all(
                            [
                                chktpb == 2,
                                pc_in is None,
                                cmloopit == 1,
                            ]
                    ))
                    or all([cmloopit == 4, findcomiciss is None, pc_in is None])
                    or all([cmloopit == 4, findcomiciss is None, pc_in == 1])
                    or all([cmloopit == 4, findcomiciss == 1, pc_in is None])
                ):
                    nowrite = False
                    logger.fdebug('[nzbprov:%s] provider_stat: %s' % (nzbprov, provider_stat,))
                    if nzbprov == 'torznab' or provider_stat['type'] == 'torznab':
                        nzbid = search.generate_id(provider_stat, entry['id'], ComicName)
                    elif 'DDL' in nzbprov:
                        if 'GetComics' in nzbprov:
                            if RSS == "yes":
                                entry['id'] = entry['link']
                                entry['link'] = 'https://getcomics.info/?p=' + str(
                                    entry['id']
                                )
                                entry['filename'] = entry['title']
                            else:
                                nzbid = entry['id']
                            if '/cat/' in entry['link']:
                                entry['link'] = 'https://getcomics.info/?p=%s' % entry['id']
                        entry['title'] = entry['filename']
                        nzbid = entry['id']
                    else:
                        try:
                            logger.fdebug('title_id: %s' % (entry['id'],))
                            if 'details' in entry['id']:
                                nzbid = search.generate_id(provider_stat, entry['id'], ComicName)
                            else:
                                nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
                        except Exception as e:
                            nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
                    if all([manual is not True, alt_match is False]):
                        downloadit = True
                    else:
                        for x in mylar.COMICINFO:
                            if (
                                all(
                                    [
                                        x['link'] == entry['link'],
                                        x['tmpprov'] == tmpprov,
                                    ]
                                )
                                or all(
                                    [
                                        x['nzbid'] == nzbid,
                                        x['newznab'] == newznab_host,
                                    ]
                                )
                                or all(
                                    [
                                        x['nzbid'] == nzbid,
                                        x['torznab'] == torznab_host,
                                    ]
                                )
                            ):
                                nowrite = True
                                break

                    # modify the name for annualization to be displayed properly
                    if annualize is True:
                        modcomicname = '%s Annual' % ComicName
                    else:
                        modcomicname = ComicName

                    if IssueID is None:
                        cyear = ComicYear
                    else:
                        cyear = comyear

                    if nowrite is False:
                        if any(
                            [
                                nzbprov == 'experimental',
                                'newznab' in nzbprov,
                                provider_stat['type'] == 'newznab',
                            ]
                        ):
                            tprov = nzbprov
                            kind = 'usenet'
                            if newznab_host is not None:
                                tprov = newznab_host[0]
                        else:
                            kind = 'torrent'
                            tprov = nzbprov
                            if torznab_host is not None:
                                tprov = torznab_host[0]

                        return {
                            "ComicName": ComicName,
                            "ComicID": ComicID,
                            "IssueID": IssueID,
                            "ComicVolume": ComicVersion,
                            "IssueNumber": IssueNumber,
                            "IssueDate": IssueDate,
                            "comyear": cyear,
                            "pack": False,
                            "pack_numbers": None,
                            "pack_issuelist": None,
                            "modcomicname": modcomicname,
                            "oneoff": oneoff,
                            "nzbprov": nzbprov,
                            "provider": tprov,
                            "nzbtitle": entry['title'],
                            "nzbid": nzbid,
                            "link": entry['link'],
                            "pubdate": pubdate,
                            "size": comsize_m,
                            "tmpprov": tmpprov,
                            "kind": kind,
                            "booktype": booktype,
                            "SARC": SARC,
                            "IssueArcID": IssueArcID,
                            "newznab": newznab_host,
                            "torznab": torznab_host,
                            "downloadit": downloadit,
                            "ComicTitle": ComicTitle,
                            "entry": entry,
                            "provider_stat": provider_stat,
                            # Add this line to preserve the search_instance_id
                            "search_instance_id": entry.get('search_instance_id')
                        }
                else:
                    #log2file = log2file + "issues don't match.." + "\n"
                    downloadit = False
                    #foundc['status'] = False
        return None

    def checker(self, entries, is_info=None):
        mylar.COMICINFO = []
        hold_the_matches = []

        #logger.fdebug('entries: %s' % (entries,))
        for entry in entries:
            maybe_value = self._process_entry(entry, is_info)
            if maybe_value is not None:
                mylar.COMICINFO.append(maybe_value)
                hold_the_matches.append(maybe_value)

        #logger.fdebug('returning hold_the_matches: %s' % (hold_the_matches,))
        return hold_the_matches

    def check_for_first_result(self, entries, is_info, prefer_pack=False):
        candidate = None
        for entry in entries:
            maybe_value = self._process_entry(entry, is_info)
            #logger.fdebug('maybe_value: %s' % maybe_value)
            if maybe_value is not None:
                # If we have a value which matches our pack/not-pack
                # preference, return it: otherwise, store it for return if we
                # don't find a better candidate
                is_pack = maybe_value["pack"]
                if (prefer_pack and is_pack) or (not prefer_pack and not is_pack):
                    # (This reduces to prefer_pack == is_pack, but that's harder to grok)
                    return maybe_value
                candidate = maybe_value
        logger.fdebug('candidate: %s' % candidate)
        return candidate
