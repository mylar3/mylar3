import sqlite3
import threading

import pytest

import mylar
from mylar import db


@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    myDB = db.DBConnection()
    myDB.action('PRAGMA journal_mode = WAL')
    myDB.action('CREATE TABLE comics (ComicID TEXT UNIQUE, ComicName TEXT)')
    yield myDB
    db.close_thread_connections()


@pytest.mark.unit
def test_connection_reused_within_thread(tmp_db):
    assert db.DBConnection().connection is tmp_db.connection


@pytest.mark.unit
def test_connection_per_thread(tmp_db):
    other = []
    t = threading.Thread(target=lambda: other.append(db.DBConnection().connection))
    t.start(); t.join()
    assert other[0] is not tmp_db.connection


@pytest.mark.unit
def test_upsert_inserts_then_updates(tmp_db):
    tmp_db.upsert('comics', {'ComicName': 'Saga'}, {'ComicID': '1'})
    tmp_db.upsert('comics', {'ComicName': 'Saga (2012)'}, {'ComicID': '1'})
    rows = tmp_db.select('SELECT * FROM comics')
    assert [(r['ComicID'], r['ComicName']) for r in rows] == [('1', 'Saga (2012)')]


@pytest.mark.unit
def test_regexp(tmp_db):
    tmp_db.upsert('comics', {'ComicName': 'Batman 001'}, {'ComicID': '1'})
    tmp_db.upsert('comics', {'ComicName': 'Superman'}, {'ComicID': '2'})
    rows = tmp_db.select('SELECT ComicID FROM comics WHERE ComicName REGEXP ?', [r'\d{3}$'])
    assert [r['ComicID'] for r in rows] == ['1']


@pytest.mark.unit
def test_concurrent_upserts(tmp_db):
    errors = []

    def writer(n):
        try:
            for i in range(25):
                db.DBConnection().upsert('comics', {'ComicName': 'thread %s' % n}, {'ComicID': str(i)})
        except Exception as e:
            errors.append(e)
        finally:
            db.close_thread_connections()

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert tmp_db.select('SELECT COUNT(*) AS c FROM comics')[0]['c'] == 25


@pytest.mark.unit
def test_failed_write_does_not_leave_transaction_open(tmp_db):
    tmp_db.action('INSERT INTO comics (ComicID, ComicName) VALUES (?, ?)', ['1', 'Saga'])
    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.action('INSERT INTO comics (ComicID, ComicName) VALUES (?, ?)', ['1', 'Saga again'])
    # the reused per-thread connection must not keep holding the write lock
    assert not tmp_db.connection.in_transaction


@pytest.mark.unit
def test_upsert_skips_insert_when_update_never_ran(tmp_db, monkeypatch):
    tmp_db.upsert('comics', {'ComicName': 'Saga'}, {'ComicID': '1'})
    monkeypatch.setattr(tmp_db, 'action', lambda *a, **k: None)   # database stayed locked
    tmp_db.upsert('comics', {'ComicName': 'Saga (2012)'}, {'ComicID': '1'})
    monkeypatch.undo()
    rows = tmp_db.select('SELECT * FROM comics')
    assert [(r['ComicID'], r['ComicName']) for r in rows] == [('1', 'Saga')]
