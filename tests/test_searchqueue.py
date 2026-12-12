import threading

from mylar.searchqueue import SearchQueue


def drain(q):
    out = []
    while q.qsize():
        out.append(q.get_nowait())
    return out


def ids(items):
    return [i['issueid'] if isinstance(i, dict) else i for i in items]


def test_requested_searches_run_before_the_bulk_sweep():
    q = SearchQueue()
    for n in range(3):
        q.put_bulk({'issueid': 'b%s' % n})
    q.put({'issueid': 'r1'})
    q.put_bulk({'issueid': 'b3'})
    q.put({'issueid': 'r2'})
    assert q.lane_sizes() == (2, 4)
    assert ids(drain(q)) == ['r1', 'r2', 'b0', 'b1', 'b2', 'b3']


def test_bulk_marker_is_not_passed_on():
    q = SearchQueue()
    q.put_bulk({'issueid': 'b0', 'comicid': 'c'})
    assert q.get_nowait() == {'issueid': 'b0', 'comicid': 'c'}


def test_a_second_sweep_does_not_queue_issues_twice():
    q = SearchQueue()
    for _ in range(2):
        for n in range(3):
            q.put_bulk({'issueid': 'b%s' % n})
    assert q.qsize() == 3


def test_requesting_a_waiting_bulk_issue_moves_it_forward():
    q = SearchQueue()
    q.put_bulk({'issueid': 'b0'})
    q.put_bulk({'issueid': 'b1'})
    q.put({'issueid': 'b1', 'manual': True})
    assert ids(drain(q)) == ['b1', 'b0']


def test_requested_duplicates_are_dropped_and_bulk_does_not_demote():
    q = SearchQueue()
    q.put({'issueid': 'r1'})
    q.put({'issueid': 'r1'})
    q.put_bulk({'issueid': 'r1'})
    assert q.lane_sizes() == (1, 0)


def test_issue_can_be_queued_again_once_taken():
    q = SearchQueue()
    q.put({'issueid': 'r1'})
    q.get_nowait()
    q.put({'issueid': 'r1'})
    assert q.qsize() == 1


def test_items_without_an_issueid_go_first_in_line():
    q = SearchQueue()
    q.put_bulk({'issueid': 'b0'})
    q.put('exit')
    q.put({'issueid': None, 'comicid': 'c'})
    assert ids(drain(q)) == ['exit', None, 'b0']


def test_blocking_get_wakes_on_put():
    q = SearchQueue()
    got = []
    t = threading.Thread(target=lambda: got.append(q.get(timeout=5)))
    t.start()
    q.put_bulk({'issueid': 'b0'})
    t.join(5)
    assert ids(got) == ['b0']
