"""Queue info helpers."""

import threading
import time
import traceback
from collections import namedtuple
from queue import Empty

import mylar
from mylar import logger

QueueInfo = namedtuple("QueueInfo", ("name", "is_alive", "size"))


def queue_info():
    yield from (
        QueueInfo(queue_name, thread_obj.is_alive() if thread_obj is not None else None, queue.qsize())
        for (queue_name, thread_obj, queue) in [
            ("AUTO-COMPLETE-NZB", mylar.NZBPOOL, mylar.NZB_QUEUE),
            ("AUTO-SNATCHER", mylar.SNPOOL, mylar.SNATCHED_QUEUE),
            ("DDL-QUEUE", mylar.DDLPOOL, mylar.DDL_QUEUE),
            ("JD2-QUEUE", mylar.JD2POOL, mylar.JD2_QUEUE),
            ("POST-PROCESS-QUEUE", mylar.PPPOOL, mylar.PP_QUEUE),
            ("SEARCH-QUEUE", mylar.SEARCHPOOL, mylar.SEARCH_QUEUE),
        ]
    )


class OnDemandWorker(object):
    """Processes items from one or more queues in a thread that only exists while there is work.

    Whether the thread is running is tracked under a lock (rather than with Thread.is_alive()), so
    an item submitted at the moment the worker finds its queues empty always gets picked up -
    either by the finishing worker or by a newly started one. An exception while handling one
    item is logged and the worker carries on with the next.
    """

    def __init__(self, name, queues, handler, thread_attr=None, pause=0):
        self.name = name
        self.queues = queues            # checked in priority order
        self.handler = handler          # handler(item, queue)
        self.thread_attr = thread_attr  # mylar attribute that exposes the current thread
        self.pause = pause              # seconds to wait between items
        self._lock = threading.Lock()
        self._running = False

    def submit(self, items, queue=None):
        target = queue if queue is not None else self.queues[0]
        with self._lock:
            for item in items:
                target.put(item)
            if not self._running:
                self._running = True
                thread = threading.Thread(target=self._run, name=self.name)
                if self.thread_attr:
                    setattr(mylar, self.thread_attr, thread)
                thread.start()
                return True
        return False

    @property
    def running(self):
        return self._running

    def _next(self):
        with self._lock:
            for q in self.queues:
                try:
                    return q.get_nowait(), q
                except Empty:
                    continue
            self._running = False
            return None, None

    def _run(self):
        while True:
            item, q = self._next()
            if q is None:
                return
            if item == 'exit':
                with self._lock:
                    self._running = False
                return
            try:
                self.handler(item, q)
            except Exception as e:
                logger.error('[%s] Unable to process %s: %s' % (self.name, item, e))
                logger.error(traceback.format_exc())
            if self.pause:
                time.sleep(self.pause)
