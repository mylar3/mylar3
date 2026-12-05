"""Post-processing queue worker."""

import time
import traceback

import mylar
from .. import logger
from mylar import process

# warn (repeatedly) if one API/DDL post-processing run holds the lock for this long
LOCK_WARN_AFTER = 30 * 60


def postprocess_main(queue):
    lock_seen_since = None
    while True:
        if mylar.APILOCK is True:
            lock_seen_since = lock_seen_since or time.time()
            if time.time() - lock_seen_since >= LOCK_WARN_AFTER:
                logger.warn('[PP-QUEUE] A post-processing run has been in progress for over %s minutes - %s item(s) waiting.'
                            % (int((time.time() - lock_seen_since) // 60), queue.qsize()))
                lock_seen_since = time.time()
            time.sleep(5)
            continue
        lock_seen_since = None

        if queue.qsize() < 1:
            time.sleep(5)
            continue

        item = queue.get(True)
        if item == 'exit':
            logger.info('Cleaning up workers for shutdown')
            break
        logger.info('Now loading from post-processing queue: %s' % item)

        try:
            pprocess = process.Process(
                item['nzb_name'],
                item['nzb_folder'],
                item.get('failed', False),
                item.get('issueid'),
                item.get('comicid'),
                item.get('apicall', False),
                item.get('ddl', False),
                item.get('download_info'),
            )
            pprocess.post_process()
        except Exception as e:
            # one bad item must not stop post-processing for everything queued behind it
            logger.error('[PP-QUEUE] Post-processing of %s failed: %s' % (item.get('nzb_name') if isinstance(item, dict) else item, e))
            logger.error(traceback.format_exc())
        # no pause before the next item: an empty queue is already polled every 5 seconds above
