"""Regression snapshot for the filename parser.

Every filename in data/filename_corpus.txt is parsed and compared field-by-field against
data/filename_snapshot.json, so any behaviour change in FileChecker.parseit shows up as a
test failure. When a change is intentional, review the diff and regenerate with:

    MYLAR_UPDATE_SNAPSHOT=1 pytest tests/test_filechecker_snapshot.py

Correctness of individual results is covered by test_filechecker.py; this file only pins
current behaviour.
"""
import json
import os
from pathlib import Path

import pytest

import mylar
from mylar import filechecker

DATA = Path(__file__).parent / "data"
CORPUS = DATA / "filename_corpus.txt"
SNAPSHOT = DATA / "filename_snapshot.json"
FIELDS = ('parse_status', 'series_name', 'series_name_decoded', 'alt_series', 'alt_issue', 'dynamic_name',
          'series_volume', 'issue_year', 'issue_number', 'scangroup', 'booktype', 'reading_order')


def load_corpus():
    with open(CORPUS, encoding='utf-8') as f:
        return [line.rstrip('\n') for line in f if line.strip() and not line.startswith('#')]


def parse(filename):
    fc_obj = filechecker.FileChecker(file=filename, justparse=True, manual=True)
    parsed = fc_obj.parseit(path='/dummypath/', filename=filename)
    return {k: parsed.get(k) for k in FIELDS}


@pytest.fixture
def parser_config(monkeypatch):
    monkeypatch.setattr(mylar, "CONFIG", mylar.config.Config("./nothing"))
    monkeypatch.setattr(mylar.CONFIG, "IGNORE_SEARCH_WORDS", [], raising=False)
    monkeypatch.setattr(mylar.CONFIG, "CUSTOM_ISSUE_EXCEPTIONS", [], raising=False)


@pytest.mark.unit
def test_filename_parser_snapshot(parser_config):
    results = {name: parse(name) for name in load_corpus()}

    if os.environ.get('MYLAR_UPDATE_SNAPSHOT'):
        with open(SNAPSHOT, 'w', encoding='utf-8') as f:
            json.dump(results, f, indent=1, ensure_ascii=False, sort_keys=True)
            f.write('\n')
        pytest.skip('snapshot regenerated')

    with open(SNAPSHOT, encoding='utf-8') as f:
        expected = json.load(f)

    changed = {name: {k: (expected.get(name, {}).get(k), v) for k, v in result.items() if expected.get(name, {}).get(k) != v}
               for name, result in results.items()}
    changed = {name: diff for name, diff in changed.items() if diff}
    assert changed == {}, 'parser output changed (field: (expected, actual)):\n' + json.dumps(changed, indent=1, ensure_ascii=False)
    assert set(expected) == set(results), 'corpus and snapshot are out of sync - regenerate the snapshot'
