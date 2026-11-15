import types

import pytest

from mylar import Failed


class FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.upserts = []

    def selectone(self, sql, args):
        table = 'annuals' if 'from annuals' in sql else 'issues'
        return types.SimpleNamespace(fetchone=lambda: self.rows.get((table, args[0])))

    def upsert(self, table, vals, ctrl):
        self.upserts.append((table, vals, ctrl))


def mark(monkeypatch, rows, nzb_name='Saga 001', issueid='9'):
    fake = FakeDB(rows)
    monkeypatch.setattr(Failed.db, 'DBConnection', lambda: fake)
    Failed.FailedProcessor(issueid=issueid, comicid='1', id='rec1', nzb_name=nzb_name, prov='DDL(GetComics)').markFailed()
    return fake.upserts


@pytest.mark.unit
def test_unknown_issue_is_recorded_without_inserting_an_empty_issue_row(monkeypatch):
    upserts = mark(monkeypatch, {})
    assert [u[0] for u in upserts] == ['failed']
    assert upserts[0][1]['ComicName'] == 'Saga 001' and upserts[0][1]['Status'] == 'Failed'


@pytest.mark.unit
def test_known_issue_is_marked_failed(monkeypatch):
    upserts = mark(monkeypatch, {('issues', '9'): {'ComicName': 'Saga', 'Issue_Number': '1'}})
    assert upserts[0] == ('issues', {'Status': 'Failed'}, {'IssueID': '9'})
    assert upserts[1][1]['ComicName'] == 'Saga' and upserts[1][1]['Issue_Number'] == '1'


@pytest.mark.unit
def test_annual_is_marked_failed_in_annuals(monkeypatch):
    upserts = mark(monkeypatch, {('annuals', '9'): {'ComicName': 'Saga', 'Issue_Number': '1'}}, nzb_name='Saga Annual 001')
    assert upserts[0] == ('annuals', {'Status': 'Failed'}, {'IssueID': '9'})
