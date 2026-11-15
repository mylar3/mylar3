import pytest
import requests

import mylar

@pytest.fixture(autouse=True)
def disable_network_calls(monkeypatch):
    def mock_request():
        raise RuntimeError("Requests monkeypatched out - needs implementing on a case by case basis")
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: mock_request())

@pytest.fixture(autouse=True)
def default_log_level(monkeypatch):
    # mylar.LOG_LEVEL is only populated at startup; the logger compares against it
    monkeypatch.setattr(mylar, "LOG_LEVEL", 0)
