"""The search queue: requested searches go before the bulk Wanted sweep, and nothing is queued twice.

Only the standard library is imported here, so mylar/__init__.py can create the queue at import time.
"""

import queue
from collections import OrderedDict, deque

BULK = '_bulk'


class SearchQueue(queue.Queue):
    """A thread-safe queue with two lanes.

    - put(item) adds to the priority lane: single-issue searches, retries of failed downloads,
      issues picked in the UI or API.
    - put_bulk(item) adds to the bulk lane, used by the scheduled sweep of every Wanted issue.

    get() always empties the priority lane first. An item whose 'issueid' is already waiting is not
    added again; if it is waiting in the bulk lane and arrives through put(), it moves to the
    priority lane. Items with no issueid (such as the 'exit' sentinel) always go in the priority
    lane.
    """

    def _init(self, maxsize):
        self._priority = deque()
        self._bulk = OrderedDict()   # issueid -> item
        self._waiting = set()        # issueids in the priority lane

    def _qsize(self):
        return len(self._priority) + len(self._bulk)

    @staticmethod
    def _issueid(item):
        if isinstance(item, dict):
            return item.get('issueid')
        return None

    def _put(self, item):
        bulk = False
        if isinstance(item, dict) and BULK in item:
            item = dict(item)
            bulk = bool(item.pop(BULK))
        issueid = self._issueid(item)

        if issueid is None:
            self._priority.append(item)
            return
        if issueid in self._waiting:
            return
        if bulk:
            if issueid not in self._bulk:
                self._bulk[issueid] = item
            return
        # a request for an issue already in the bulk lane moves it forward
        self._bulk.pop(issueid, None)
        self._waiting.add(issueid)
        self._priority.append(item)

    def _get(self):
        if self._priority:
            item = self._priority.popleft()
            self._waiting.discard(self._issueid(item))
            return item
        _, item = self._bulk.popitem(last=False)
        return item

    def put_bulk(self, item, block=True, timeout=None):
        self.put(dict(item, **{BULK: True}), block, timeout)

    def lane_sizes(self):
        with self.mutex:
            return len(self._priority), len(self._bulk)
