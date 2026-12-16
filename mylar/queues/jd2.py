"""JD2 queue worker.

Items arrive on mylar.JD2_QUEUE either as new submissions from GetComics (jd2_job_id == 0) or,
on startup, as previously submitted jobs read back from ddl_info. Submitted jobs are kept in an
in-memory table and polled together every POLL_INTERVAL seconds. A job that fails (offline link,
extraction error, no progress for JD2_STALL_MINUTES) is removed from JD2 and handed to the same
retry logic as the direct DDL queue, which queues the next host or marks the issue as failed.
A job whose host is rate-limiting (HTTP 429) is moved to another host straight away when one
exists, and that host is avoided for new downloads for a while.
"""

import datetime
import os
import time
import traceback

import mylar
from .. import logger
from mylar import db, getcomics
from mylar.downloaders import pixeldrain
from mylar.downloaders.jdownloader2 import JDownloader2, downloaded_files, format_job_id, local_package_path, package_folder
from mylar.queues.ddl import LINK_TYPE_FAILURES, queue_builtin, retry_next_link

POLL_INTERVAL = 15
# how long a job may be absent from JD2 (eg. auto-removed after finishing) before deciding it failed
MISSING_GRACE = datetime.timedelta(minutes=10)
JD2_ONLY_KEYS = ('jd2_job_id', 'jd2_priority_links')
# a rate-limited host makes JD2 back off between attempts - allow that longer before giving up
RATE_LIMITED_STALL_FACTOR = 4


def _now():
    return datetime.datetime.now()


def _stamp():
    return _now().strftime('%Y-%m-%d %H:%M')


class JD2Monitor(object):

    def __init__(self, queue):
        self.queue = queue
        self.client = None
        self.myDB = db.DBConnection()
        self.active = {}          # job_id -> item
        self.progress = {}        # job_id -> (bytesLoaded, last change)
        self.first_seen = {}      # job_id -> when monitoring started
        self.missing_since = {}   # job_id -> when it was first not found
        self.link_type_failure = LINK_TYPE_FAILURES  # record id -> link types that already failed (shared with the DDL queue)
        self.rate_limit_checked = set()  # job ids already checked for another host after a 429

    def get_client(self):
        if self.client is None:
            try:
                self.client = JDownloader2()
            except Exception as err:
                logger.error('[JD2] Unable to initialise JDownloader2 client: %s' % err)
                return None
        return self.client

    def run(self):
        next_poll = 0
        while True:
            while not self.queue.empty():
                item = self.queue.get(True)
                if item == 'exit':
                    logger.info('[JD2-QUEUE] Cleaning up workers for shutdown')
                    return
                try:
                    self.handle(item)
                except Exception as err:
                    logger.error('[JD2-QUEUE] Unexpected error handling %s: %s' % (item, err))
                    logger.error(traceback.format_exc())
            if self.active and time.time() >= next_poll:
                try:
                    self.poll()
                except Exception as err:
                    logger.error('[JD2-QUEUE] Unexpected error polling JD2: %s' % err)
                    logger.error(traceback.format_exc())
                next_poll = time.time() + POLL_INTERVAL
            time.sleep(1)

    # -- incoming -----------------------------------------------------------------------------

    def handle(self, item):
        if item == 'startup':
            self.repopulate()
        elif item.get('jd2_job_id') == 0:
            self.submit(item)
        elif item.get('jd2_job_id'):
            self.track(item)
        else:
            logger.warn('[JD2-QUEUE] Missing JD2 job id for item: %s' % item)

    def submit(self, item):
        payload = {k: v for k, v in item.items() if k not in JD2_ONLY_KEYS}
        client = self.get_client()
        package_name = package_folder(item)
        if client is None:
            logger.warn('[JD2] JD2 unavailable; sending %s to the direct DDL queue.' % package_name)
            queue_builtin(payload)
            return
        link = item['link']
        if item.get('link_type') in getcomics.MAIN_LINK_TYPES or getcomics.is_gc_file_host(link):
            # the GetComics main/mirror servers (fsN.comicfiles.ru) are Cloudflare protected and JD2 has no
            # way through that - Mylar's own downloader does (FlareSolverr), so it takes these.
            logger.info('[JD2] %s is on the GetComics download servers (Cloudflare protected) - downloading it directly instead.' % package_name)
            queue_builtin(payload)
            return
        if getcomics.is_gc_url(link):
            # JD2 has none of Mylar's Cloudflare (FlareSolverr) cookies, so it would only ever see
            # "Cloudflare Site Protection" on GetComics - resolve the redirect here and hand JD2 the
            # real host instead.
            try:
                link = getcomics.GC().resolve_link(link)
            except Exception as err:
                return self.failed(None, item, 'unable to resolve GetComics link %s: %s' % (item['link'], err))
            if getcomics.is_gc_url(link) or getcomics.is_gc_file_host(link):
                logger.info('[JD2] %s is served from GetComics itself (Cloudflare protected) - downloading it directly instead.' % package_name)
                queue_builtin(payload)
                return
            logger.fdebug('[JD2] Resolved %s -> %s' % (item['link'], link))
        result = client.submit(link, package_name, item['id'], item)
        if not result.get('status') or not result.get('jobid'):
            logger.warn('[JD2] Submission failed for %s (%s); falling back to the direct DDL queue.' % (package_name, result.get('error')))
            queue_builtin(payload)
            return
        payload['jd2_job_id'] = result['jobid']
        logger.info('[JD2] JD2 job %s submitted for %s via %s' % (result['jobid'], package_name, item.get('link_type')))
        self.track(payload)

    def track(self, item):
        job_id = format_job_id(item['jd2_job_id'])
        if not job_id:
            logger.warn('[JD2-QUEUE] Ignoring unusable JD2 job id %r for %s' % (item['jd2_job_id'], item.get('id')))
            return
        self.active[job_id] = item
        self.first_seen.setdefault(job_id, _now())
        self.progress.setdefault(job_id, (0, _now()))

    def repopulate(self):
        try:
            rows = self.myDB.select(
                "SELECT * FROM ddl_info WHERE jd2_job_id IS NOT NULL AND jd2_job_id != '' AND status IN ('Queued', 'Downloading')"
                " AND (link_type IS NULL OR link_type NOT IN (%s))" % ', '.join("'%s'" % t for t in getcomics.MAIN_LINK_TYPES)
            )
        except Exception as err:
            logger.warn('[JD2-QUEUE] Unable to repopulate JD2 monitor queue: %s' % err)
            return
        logger.info('[JD2-QUEUE] Repopulating JD2 monitor queue with %s job(s)' % len(rows))
        for job in rows:
            job = dict(job)
            record_id = job.get('ID') or job.get('id')
            self.track({
                'link': job.get('link'),
                'mainlink': job.get('mainlink'),
                'series': job.get('series'),
                'year': job.get('year'),
                'size': job.get('size'),
                'comicid': job.get('comicid'),
                'issueid': job.get('issueid'),
                'oneoff': False,
                'id': record_id,
                'link_type': job.get('link_type'),
                'filename': job.get('tmp_filename') or job.get('filename'),
                # enough for the retry logic to re-parse the GetComics page if this host fails
                'comicinfo': [{'IssueID': job.get('issueid'), 'ComicID': job.get('comicid'), 'oneoff': False,
                               'pack': bool(job.get('pack')), 'booktype': None}],
                'packinfo': None,
                'site': job.get('site') or 'DDL(GetComics)',
                'remote_filesize': job.get('remote_filesize') or 0,
                'resume': None,
                'jd2_job_id': job.get('jd2_job_id'),
            })

    # -- polling ------------------------------------------------------------------------------

    def poll(self):
        client = self.get_client()
        if client is None:
            return
        try:
            states = client.job_states(list(self.active))
        except Exception as err:
            logger.warn('[JD2-QUEUE] Unable to query JD2 (%s jobs pending): %s' % (len(self.active), err))
            return
        for job_id, state in states.items():
            item = self.active.get(job_id)
            if item is None:
                continue
            try:
                self.update(job_id, item, state)
            except Exception as err:
                logger.error('[JD2-QUEUE] Error updating job %s: %s' % (job_id, err))
                logger.error(traceback.format_exc())

    def update(self, job_id, item, state):
        kind = state.get('state')
        logger.fdebug('[JD2-QUEUE] job %s (%s): %s' % (job_id, item.get('id'), state))

        if kind == 'missing':
            # JD2 may have auto-removed a finished download - check the disk before calling it failed
            if downloaded_files(local_package_path(item)):
                return self.completed(job_id, item, None)
            since = self.missing_since.setdefault(job_id, _now())
            if _now() - since >= MISSING_GRACE:
                return self.failed(job_id, item, 'job no longer present in JD2 and nothing was downloaded')
            return
        self.missing_since.pop(job_id, None)

        if kind == 'finished':
            return self.completed(job_id, item, state.get('name'))
        if kind == 'failed':
            return self.failed(job_id, item, state.get('detail'))
        if state.get('rate_limited') and self.rate_limited(job_id, item, state):
            return

        loaded = state.get('bytesLoaded') or 0
        last_loaded, last_change = self.progress.get(job_id, (0, _now()))
        if loaded > last_loaded:
            self.progress[job_id] = (loaded, _now())
            if last_loaded == 0:
                self.set_status(item, 'Downloading')
        else:
            stall_minutes = mylar.CONFIG.JD2_STALL_MINUTES or 30
            if job_id in self.rate_limit_checked:
                stall_minutes *= RATE_LIMITED_STALL_FACTOR
            if _now() - last_change >= datetime.timedelta(minutes=stall_minutes):
                return self.failed(job_id, item, 'no progress for %s minutes (%s)' % (stall_minutes, state.get('detail') or kind))

    def forget(self, job_id):
        for table in (self.active, self.progress, self.first_seen, self.missing_since):
            table.pop(job_id, None)
        self.rate_limit_checked.discard(job_id)

    def remove_empty_package_folder(self, item):
        """JD2 makes the package folder when the job starts and leaves it behind when the job fails."""
        folder = local_package_path(item)
        if not folder or not os.path.isdir(folder):
            return
        try:
            if not os.listdir(folder):
                os.rmdir(folder)
                logger.fdebug('[JD2-QUEUE] Removed the empty package folder %s.' % folder)
        except OSError as err:
            logger.fdebug('[JD2-QUEUE] Left the package folder %s: %s' % (folder, err))

    def remove_from_jd2(self, job_id, item):
        client = self.get_client()
        if client is None:
            return
        try:
            removed = client.remove_job(job_id)
        except Exception as err:
            logger.warn('[JD2-QUEUE] Unable to remove job %s (%s) from JD2 - remove it manually: %s' % (job_id, item.get('id'), err))
            return
        if removed:
            logger.fdebug('[JD2-QUEUE] Removed %s link(s) for job %s (%s) from JD2.' % (removed, job_id, item.get('id')))

    def rate_limited(self, job_id, item, state):
        """The job's host is rate-limiting. Avoid that host for new downloads and, when this release has
        another host, move the job there now. Returns True if the job was moved."""
        link_type = item.get('link_type')
        if link_type in getcomics.MAIN_LINK_TYPES:
            getcomics.start_main_cooldown('Rate limited by the GetComics download server (%s)' % state.get('detail'))
        elif link_type == pixeldrain.LINK_TYPE:
            pixeldrain.start_cooldown('Rate limited by pixeldrain (%s)' % state.get('detail'))
        if job_id in self.rate_limit_checked:
            return False
        self.rate_limit_checked.add(job_id)
        failed = list(self.link_type_failure.get(item['id'], []))
        if link_type and link_type not in failed:
            failed.append(link_type)
        retry_item = {k: v for k, v in item.items() if k not in JD2_ONLY_KEYS}
        if not retry_next_link(retry_item, failed, mark_failed=False):
            logger.info('[JD2-QUEUE] %s is rate-limited via %s and has no other host - leaving JD2 to retry it.' % (item['id'], link_type))
            return False
        self.link_type_failure[item['id']] = failed
        self.forget(job_id)
        self.remove_from_jd2(job_id, item)
        logger.info('[JD2-QUEUE] %s was rate-limited via %s - moved to another host.' % (item['id'], link_type))
        return True

    def set_status(self, item, status):
        self.myDB.upsert('ddl_info', {'status': status, 'updated_date': _stamp()}, {'id': item['id']})

    def completed(self, job_id, item, job_name):
        self.forget(job_id)
        self.link_type_failure.pop(item['id'], None)
        self.set_status(item, 'Completed')
        logger.info('[JD2-QUEUE] Download for %s completed; status marked as Completed.' % item['id'])
        folder = local_package_path(item)
        if not mylar.CONFIG.POST_PROCESSING:
            logger.info('[JD2-QUEUE] Post-processing disabled - files retained in %s.' % folder)
            return
        if not folder or not os.path.isdir(folder):
            logger.warn('[JD2-QUEUE] JD2 reported %s finished but %s is not accessible from Mylar - check the JD2 Local Path setting.'
                        % (item['id'], folder))
            return
        mylar.PP_QUEUE.put({
            'nzb_name': job_name or os.path.basename(folder),
            'nzb_folder': folder,
            'failed': False,
            'issueid': item.get('issueid'),
            'comicid': item.get('comicid'),
            'apicall': True,
            'ddl': True,
            'download_info': {'provider': 'JD2', 'id': item['id'], 'job_id': job_id},
        })
        logger.info('[JD2-QUEUE] Submitted %s for post-processing (folder: %s).' % (job_name or item['id'], folder))

    def failed(self, job_id, item, reason):
        if job_id is not None:
            self.forget(job_id)
            self.remove_from_jd2(job_id, item)
        self.remove_empty_package_folder(item)
        logger.warn('[JD2-QUEUE] Download %s via %s failed: %s' % (item['id'], item.get('link_type'), reason))
        failed = self.link_type_failure.setdefault(item['id'], [])
        if item.get('link_type') and item['link_type'] not in failed:
            failed.append(item['link_type'])
        retry_item = {k: v for k, v in item.items() if k not in JD2_ONLY_KEYS}
        if not retry_next_link(retry_item, failed):
            self.link_type_failure.pop(item['id'], None)


def jd2_queue_monitor(queue):
    JD2Monitor(queue).run()
