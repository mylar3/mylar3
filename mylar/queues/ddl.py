"""DDL queue worker functions."""

import datetime
import os
import re
import threading
import traceback
from queue import Empty

import requests

import mylar
from .. import logger, helpers
from mylar import db, getcomics
from mylar.downloaders import mediafire, mega, pixeldrain


MAX_WORKERS = 5
# how long a worker waits before looking again when every queued item's host is already busy
HOST_BUSY_WAIT = 5
# record id -> link types that already failed. Shared by the DDL workers and the JD2 monitor, which
# hand items to each other - with a list each, neither saw the other's failures and an item could
# bounce between two dead hosts forever.
LINK_TYPE_FAILURES = {}


def host_group(item):
    """Downloads that share a server. Only one download per server runs at a time - free hosts
    (and the GetComics servers in particular) rate-limit parallel downloads from one address."""
    link_type = item.get('link_type')
    if link_type in getcomics.MAIN_LINK_TYPES or link_type is None:
        return 'getcomics'
    if link_type in ('GC-Mega', 'DDL-Ext') or item.get('site') == 'DDL(External)':
        return 'mega'
    return {'GC-Media': 'mediafire', 'GC-Pixel': 'pixeldrain'}.get(link_type, link_type)


class HostSlots(object):
    """One running download per host group."""

    def __init__(self):
        self._lock = threading.Lock()
        self._busy = set()

    def acquire(self, group):
        with self._lock:
            if group in self._busy:
                return False
            self._busy.add(group)
            return True

    def release(self, group):
        with self._lock:
            self._busy.discard(group)


def worker_count():
    try:
        count = int(getattr(mylar.CONFIG, 'DDL_CONCURRENCY', 1) or 1)
    except (TypeError, ValueError):
        count = 1
    return max(1, min(count, MAX_WORKERS))


def ddl_downloader(queue):
    """Run DDL_CONCURRENCY workers on the queue (at most one per host at a time) until 'exit'."""
    stop = threading.Event()
    slots = HostSlots()
    count = worker_count()
    workers = [threading.Thread(target=ddl_worker, args=(queue, stop, slots, LINK_TYPE_FAILURES),
                                name='DDL-WORKER-%s' % (n + 1), daemon=True) for n in range(count)]
    for worker in workers:
        worker.start()
    logger.info('[DDL-QUEUE] Started %s download worker(s).' % count)
    for worker in workers:
        worker.join()
    logger.info('Cleaning up workers for shutdown')


def ddl_worker(queue, stop, slots, link_type_failure):
    myDB = db.DBConnection()
    while not stop.is_set():
        try:
            item = queue.get(True, 1)
        except Empty:
            continue

        if item == 'exit':
            stop.set()
            break
        if not isinstance(item, dict):
            logger.warn('[DDL-QUEUE] Ignoring unexpected queue item: %r' % (item,))
            continue

        group = host_group(item)
        if not slots.acquire(group):
            # that host is busy with another download - put this back and let a worker take it later
            queue.put(item)
            stop.wait(HOST_BUSY_WAIT)
            continue
        try:
            process_ddl_item(item, myDB, link_type_failure)
        except Exception as e:
            logger.error('[DDL-QUEUE] Unexpected error processing %s: %s' % (item.get('id'), e))
            logger.error(traceback.format_exc())
        finally:
            slots.release(group)


def process_ddl_item(item, myDB, link_type_failure):
    if item['id'] not in mylar.DDL_QUEUED:
        mylar.DDL_QUEUED.append(item['id'])

    try:
        link_type_failure[item['id']].append(item['link_type_failure'])
    except Exception:
        pass

    logger.info('Now loading request from DDL queue: %s' % item['series'])

    ctrlval = {'id':      item['id']}
    val = {'status':       'Downloading',
           'jd2_job_id':   None,
           'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}
    myDB.upsert('ddl_info', val, ctrlval)

    ddzstat = run_downloader(item)

    if ddzstat['success']:
        filecondition = check_download_condition(ddzstat)
        if not filecondition['status']:
            logger.warn(f"CRC Check: {ddzstat['path']} failed condition check ({filecondition['quality']}).  Marking as failed.")
            ddzstat['success'] = False
            ddzstat['link_type_failure'] = item['link_type']

    if ddzstat['success'] is True:
        tdnow = datetime.datetime.now()
        nval = {'status':  'Completed',
                'updated_date': tdnow.strftime('%Y-%m-%d %H:%M')}
        myDB.upsert('ddl_info', nval, ctrlval)

        if mylar.CONFIG.POST_PROCESSING is True:
            try:
                if ddzstat['filename'] is None:
                    logger.info('%s successfully downloaded - now initiating post-processing for %s.' % (os.path.basename(ddzstat['path']), ddzstat['path']))
                    mylar.PP_QUEUE.put({'nzb_name':     os.path.basename(ddzstat['path']),
                                        'nzb_folder':   ddzstat['path'],
                                        'failed':       False,
                                        'issueid':      None,
                                        'comicid':      item['comicid'],
                                        'apicall':      True,
                                        'ddl':          True,
                                        'download_info': {'provider': 'DDL', 'id': item['id']}})
                else:
                    logger.info('%s successfully downloaded - now initiating post-processing for %s' % (ddzstat['filename'], ddzstat['path']))
                    mylar.PP_QUEUE.put({'nzb_name':     ddzstat['filename'],
                                        'nzb_folder':   ddzstat['path'],
                                        'failed':       False,
                                        'issueid':      item['issueid'],
                                        'comicid':      item['comicid'],
                                        'apicall':      True,
                                        'ddl':          True,
                                        'download_info': {'provider': 'DDL', 'id': item['id']}})
            except Exception as e:
                logger.error('process error: %s [%s]' %(e, ddzstat))
        else:
            logger.info('File successfully downloaded. Post Processing is not enabled - item retained here: %s' % (ddzstat['path'],))

        try:
            pck_cnt = 0
            if item['comicinfo'][0]['pack'] is True:
                logger.fdebug('[PACK DETECTION] Attempting to remove issueids from the pack dont-queue list')
                for x,y in dict(mylar.PACK_ISSUEIDS_DONT_QUEUE).items():
                    if y == item['id']:
                        pck_cnt +=1
                        del mylar.PACK_ISSUEIDS_DONT_QUEUE[x]
                logger.fdebug('Successfully removed %s issueids from pack queue list as download is completed.' % pck_cnt)
        except Exception:
            pass

        finish_item(item['id'], link_type_failure)
    elif item['site'] == 'DDL(GetComics)':
        logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['link_type'], ddzstat))
        failed = link_type_failure.setdefault(item['id'], [])
        failed_type = ddzstat.get('link_type_failure') or item['link_type']
        if failed_type not in failed:
            failed.append(failed_type)
        logger.fdebug('[%s] link_type_failure: %s' % (item['id'], failed))
        if ddzstat.get('rate_limited'):
            # the host is only busy - try another host, and when there is none wait and try this one again
            # (as JD2 would) instead of marking the issue as failed
            if retry_next_link(item, failed, mark_failed=False):
                return
            if defer_rate_limited(item, ddzstat):
                link_type_failure.pop(item['id'], None)
                return
        if not retry_next_link(item, failed):
            link_type_failure.pop(item['id'], None)
    else:
        logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['site'], ddzstat))
        myDB.action('DELETE FROM ddl_info where id=?', [item['id']])
        try:
            mylar.search.FailedMark(item['issueid'], item['comicid'], item['id'], ddzstat['filename'] or item.get('filename') or item['id'], item['site'])
        finally:
            finish_item(item['id'], link_type_failure)


def queue_builtin(item):
    """Hand an item to the built-in downloader. The row is marked Queued (so a restart before it runs
    still recovers it) and any JD2 job id it carried is cleared (so the JD2 monitor doesn't also track
    it as a JD2 job that has gone missing)."""
    item = {k: v for k, v in item.items() if k not in ('jd2_job_id', 'jd2_priority_links')}
    try:
        db.DBConnection().upsert('ddl_info', {'status': 'Queued', 'jd2_job_id': None,
                                              'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')},
                                 {'id': item['id']})
    except Exception as e:
        logger.warn('[DDL-QUEUE] Unable to mark %s as queued: %s' % (item.get('id'), e))
    mylar.DDL_QUEUE.put(item)


RATE_LIMIT_MAX_DEFERRALS = 6
DEFAULT_DEFER_MINUTES = 15
_timers = []


def defer_minutes(ddzstat):
    """How long to leave a rate-limited host alone: the server's Retry-After, else the main-server
    cooldown setting, else DEFAULT_DEFER_MINUTES."""
    try:
        cooldown = int(getattr(mylar.CONFIG, 'DDL_MAIN_COOLDOWN', 0) or 0)
    except (TypeError, ValueError):
        cooldown = 0
    retry_after = ddzstat.get('retry_after') or 0
    return max(-(-int(retry_after) // 60), cooldown or DEFAULT_DEFER_MINUTES)


def defer_rate_limited(item, ddzstat):
    """Put a rate-limited item back on the queue after a wait. Returns False once it has been
    deferred RATE_LIMIT_MAX_DEFERRALS times (it is then failed as usual)."""
    count = item.get('rate_limit_deferrals') or 0
    if count >= RATE_LIMIT_MAX_DEFERRALS:
        logger.warn('[DDL-RATE-LIMIT] %s is still rate-limited after %s retries - giving up on it.' % (item.get('series'), count))
        return False
    minutes = defer_minutes(ddzstat)
    retry = dict(item, rate_limit_deferrals=count + 1)
    # keep any partial file so the retry resumes it
    partial = os.path.join(mylar.CONFIG.DDL_LOCATION or '', ddzstat.get('filename') or '') if ddzstat.get('filename') else None
    retry['resume'] = os.path.getsize(partial) if partial and os.path.isfile(partial) and os.path.getsize(partial) > 0 else None
    # Queued in the database too, so a restart before the timer fires still picks it up
    db.DBConnection().upsert('ddl_info', {'status': 'Queued', 'jd2_job_id': None,
                                          'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}, {'id': item['id']})
    if item['id'] in mylar.DDL_QUEUED:
        mylar.DDL_QUEUED.remove(item['id'])
    timer = threading.Timer(minutes * 60, mylar.DDL_QUEUE.put, args=(retry,))
    timer.daemon = True
    timer.start()
    _timers[:] = [t for t in _timers if t.is_alive()] + [timer]
    logger.info('[DDL-RATE-LIMIT] %s is rate-limited via %s and has no other host - retrying in %s minutes (retry %s of %s).'
                % (item.get('series'), item.get('link_type'), minutes, count + 1, RATE_LIMIT_MAX_DEFERRALS))
    return True


def run_downloader(item):
    """Run the downloader for an item's host. Never raises - any error becomes a failed result
    so the item moves on to the next host instead of being left as 'Downloading'."""
    failure = {'success': False, 'filename': None, 'path': None, 'link_type_failure': item.get('link_type')}
    try:
        if item['site'] == 'DDL(GetComics)':
            try:
                remote_filesize = item['remote_filesize']
            except Exception:
                try:
                    remote_filesize = helpers.human2bytes(re.sub('/s', '', item['size'][:-1]).strip())
                except Exception:
                    remote_filesize = 0

            if item['link_type'] in ('GC-Main', 'GC-Mirror', 'GC_Mirror'):
                ddzstat = getcomics.GC().downloadit(item['id'], item['link'], item['mainlink'], item.get('resume'), item['issueid'], remote_filesize, item['link_type'])
            elif item['link_type'] == 'GC-Mega':
                ddzstat = mega.MegaNZ().ddl_download(item['link'], None, item['id'], item['issueid'], item['link_type'])
            elif item['link_type'] == 'GC-Media':
                ddzstat = mediafire.MediaFire().ddl_download(item['link'], item['id'], item['issueid'])
            elif item['link_type'] == 'GC-Pixel':
                ddzstat = pixeldrain.PixelDrain().ddl_download(item['link'], item['id'], item['issueid'])
            else:
                logger.warn('[DDL] No downloader for link type %s - trying the next available host.' % item['link_type'])
                return failure
        elif item['site'] == 'DDL(External)':
            ddzstat = mega.MegaNZ().ddl_download(item['link'], item['filename'], item['id'], item['issueid'], item['link_type'])
        else:
            logger.warn('[DDL] Unknown DDL site %s for %s' % (item['site'], item['id']))
            return failure
    except Exception as e:
        logger.error('[DDL] %s downloader failed for %s: %s' % (item.get('link_type') or item.get('site'), item.get('id'), e))
        logger.fdebug(traceback.format_exc())
        return failure

    if not isinstance(ddzstat, dict) or 'success' not in ddzstat:
        logger.warn('[DDL] Downloader returned an unexpected result for %s: %s' % (item.get('id'), ddzstat))
        return failure
    ddzstat.setdefault('filename', None)
    ddzstat.setdefault('path', None)
    if ddzstat['success'] and not ddzstat['path']:
        logger.warn('[DDL] Downloader reported success for %s without a path.' % item.get('id'))
        return failure
    return ddzstat


COMIC_EXTENSIONS = ('.cbz', '.cbr', '.cb7', '.pdf', '.zip', '.rar', '.7z', '.epub')


def check_download_condition(ddzstat):
    """Check a downloaded file - or every comic in a downloaded/extracted folder."""
    path = ddzstat['path']
    if not os.path.isdir(path):
        return helpers.check_file_condition(path)
    comics = [os.path.join(root, f) for root, _dirs, files in os.walk(path) for f in files if f.lower().endswith(COMIC_EXTENSIONS)]
    if not comics:
        return {'status': False, 'type': 'folder', 'quality': 'no comic files found in %s' % path}
    for comic in comics:
        condition = helpers.check_file_condition(comic)
        if not condition['status']:
            return {'status': False, 'type': condition['type'], 'quality': '%s: %s' % (os.path.basename(comic), condition['quality'])}
    return {'status': True, 'type': 'folder', 'quality': '%s file(s) in good condition.' % len(comics)}


def finish_item(record_id, link_type_failure):
    if record_id in mylar.DDL_QUEUED:
        mylar.DDL_QUEUED.remove(record_id)
    link_type_failure.pop(record_id, None)
    ddl_cleanup(record_id)


def ddl_cleanup(record_id):
    if getattr(mylar.CONFIG, 'KEEP_HTML_CACHE', False):
        logger.fdebug('[HTML-cleanup] KEEP_HTML_CACHE enabled; skipping removal for %s.', record_id)
        return

    tlnk = 'getcomics-%s.html' % record_id
    cache_path = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', tlnk)
    try:
        os.remove(cache_path)
    except FileNotFoundError:
        logger.fdebug('[HTML-cleanup] %s not found in html_cache. Nothing to remove.', tlnk)
    except Exception as e:
        logger.fdebug('[HTML-cleanup] Unable to remove %s from html_cache: %s. '
                      'Manual removal required or set `cleanup_cache=True` in the config.ini to '
                      'clean cache items on every startup. If this was a Retry - ignore this.',
                      tlnk, e)


def retry_next_link(item, failed_link_types, mark_failed=True):
    """Re-parse the GetComics page excluding hosts that already failed and queue the next one.

    Shared by the direct DDL queue and the JD2 monitor. Returns True if another host was
    queued; otherwise the item is marked as failed and False is returned. With mark_failed=False
    (eg. the current host is only rate-limiting) nothing is changed when there's no other host.
    """
    try:
        ggc = getcomics.GC(comicid=item.get('comicid'), issueid=item.get('issueid'), oneoff=item.get('oneoff') or False)
        result = ggc.parse_downloadresults(item['id'], item.get('mainlink'), item.get('comicinfo'), item.get('packinfo'), list(failed_link_types))
    except requests.exceptions.RequestException as e:
        if not mark_failed:
            logger.fdebug('[DDL-RETRY] Unable to reach GetComics to look for another host for %s: %s' % (item.get('id'), e))
            return False
        # GetComics itself is unreachable - that says nothing about the release, so don't fail it
        logger.warn('[DDL-RETRY] Unable to reach GetComics to find another host for %s (%s). Leaving it queued to retry'
                    ' later (restart Mylar or use Restart on the DDL queue page).' % (item.get('id'), e))
        db.DBConnection().upsert('ddl_info', {'status': 'Queued', 'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')},
                                 {'id': item['id']})
        if item['id'] in mylar.DDL_QUEUED:
            mylar.DDL_QUEUED.remove(item['id'])
        return False
    except Exception as e:
        logger.warn('[DDL-RETRY] Unable to look for another host for %s: %s' % (item.get('id'), e))
        result = {'success': False}
    if result and result.get('success'):
        logger.info('[DDL-RETRY] %s failed via %s - queued the next available host.' % (item.get('series'), ', '.join(failed_link_types)))
        return True
    if not mark_failed:
        return False
    mark_ddl_failed(item, failed_link_types)
    return False


def mark_ddl_failed(item, failed_link_types=None):
    """Every available host failed: record the failure so the issue isn't left as Snatched."""
    logger.info('[REDO] Exhausted all available links [%s] for issueid %s and was not able to download anything'
                % (', '.join(failed_link_types or []), item.get('issueid')))
    myDB = db.DBConnection()
    myDB.upsert('ddl_info', {'status': 'Failed', 'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}, {'id': item['id']})
    helpers.reverse_the_pack_snatch(item['id'], item.get('comicid'))
    if item.get('issueid'):
        oneoffinfo = None
        if item.get('oneoff'):
            try:
                oneoffinfo = {'ComicName': item.get('series'), 'IssueNumber': item['comicinfo'][0]['IssueNumber']}
            except Exception:
                oneoffinfo = {'ComicName': item.get('series'), 'IssueNumber': None}
        try:
            mylar.search.FailedMark(item['issueid'], item.get('comicid'), item['id'], item.get('filename') or item.get('series') or item['id'],
                                    item.get('site') or 'DDL(GetComics)', oneoffinfo=oneoffinfo)
        except Exception as e:
            logger.warn('[DDL] Unable to mark issue %s as failed: %s' % (item.get('issueid'), e))
    if item['id'] in mylar.DDL_QUEUED:
        mylar.DDL_QUEUED.remove(item['id'])
    ddl_cleanup(item['id'])


RECOVER_WITHIN = datetime.timedelta(days=7)


def recover_interrupted_downloads():
    """Called at startup: the DDL queue lives in memory, so anything queued or mid-download when
    Mylar stopped is lost. Recent items are requeued (resuming partial GetComics downloads where
    possible); older ones are left for the user to restart from the queue page."""
    myDB = db.DBConnection()
    try:
        rows = myDB.select("SELECT * FROM ddl_info WHERE status IN ('Queued', 'Downloading') AND (jd2_job_id IS NULL OR jd2_job_id = ''"
                           " OR link_type IN (%s))" % ', '.join("'%s'" % t for t in getcomics.MAIN_LINK_TYPES))
    except Exception as e:
        logger.warn('[DDL-RECOVERY] Unable to check for interrupted downloads: %s' % e)
        return 0

    requeued = 0
    now = datetime.datetime.now()
    for row in rows:
        row = dict(row)
        record_id = row.get('ID') or row.get('id')
        try:
            updated = datetime.datetime.strptime(row.get('updated_date') or '', '%Y-%m-%d %H:%M')
        except ValueError:
            updated = None
        recent = updated is not None and now - updated <= RECOVER_WITHIN
        if not mylar.CONFIG.DDL_AUTORESUME or not recent:
            if row.get('status') == 'Downloading':
                myDB.upsert('ddl_info', {'status': 'Queued'}, {'id': record_id})
            continue

        oneoff = myDB.selectone("SELECT ComicID FROM comics WHERE ComicID=? AND ComicName != 'None'", [row.get('comicid')]).fetchone() is None \
            and myDB.selectone("SELECT IssueID FROM storyarcs WHERE IssueID=?", [row.get('issueid')]).fetchone() is None
        resume = None
        if row.get('link_type') in (None, 'GC-Main', 'GC-Mirror') and row.get('filename') and mylar.CONFIG.DDL_LOCATION:
            partial = os.path.join(mylar.CONFIG.DDL_LOCATION, row['filename'])
            if os.path.isfile(partial) and os.path.getsize(partial) > 0:
                resume = os.path.getsize(partial)

        payload = {'link': row.get('link'), 'mainlink': row.get('mainlink'), 'series': row.get('series'), 'year': row.get('year'),
                   'size': row.get('size'), 'comicid': row.get('comicid'), 'issueid': row.get('issueid'), 'oneoff': oneoff,
                   'id': record_id, 'link_type': row.get('link_type'), 'filename': row.get('filename'), 'comicinfo': None,
                   'packinfo': None, 'site': row.get('site') or 'DDL(GetComics)', 'remote_filesize': row.get('remote_filesize') or 0,
                   'resume': resume}
        myDB.upsert('ddl_info', {'status': 'Queued'}, {'id': record_id})
        if getattr(mylar.CONFIG, 'JD2_ENABLE', False) and payload['site'] == 'DDL(GetComics)' and payload['link_type'] not in getcomics.MAIN_LINK_TYPES:
            payload['jd2_job_id'] = 0
            mylar.JD2_QUEUE.put(payload)
        else:
            queue_builtin(payload)
        requeued += 1
        logger.info('[DDL-RECOVERY] Requeued interrupted download %s (%s)%s' % (row.get('series'), record_id,
                    ' - resuming from %s bytes' % resume if resume else ''))
    return requeued
