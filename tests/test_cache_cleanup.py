"""The cache cleanup deletes zip/cbr/cbz files and [__id__] folders from the cache folder, which is also
the default DDL download location. It must only run at startup - configure() is called again when the
settings page is saved or a manual post-process names a new folder, and cleaning then deletes
downloads that are still waiting to be processed."""
import os

import pytest

import mylar
from mylar import config


@pytest.fixture
def cache_config(tmp_path, monkeypatch):
    cache = tmp_path / 'cache'
    cache.mkdir()
    (cache / 'pack.zip').write_bytes(b'zip')
    (cache / 'issue.cbz').write_bytes(b'cbz')
    (cache / 'Some Pack [__123__]').mkdir()
    (cache / 'Some Pack [__123__]' / 'Some Pack 001.cbr').write_bytes(b'cbr')

    ini = tmp_path / 'config.ini'
    ini.write_text('[General]\ncache_dir = %s\ncleanup_cache = True\ncleanup_strays = True\n' % cache)

    monkeypatch.setattr(mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(mylar, 'PROG_DIR', os.getcwd())
    monkeypatch.setattr(mylar, 'queue_schedule', lambda *args, **kwargs: None)
    cfg = config.Config(str(ini))
    cfg.config_vals()
    monkeypatch.setattr(mylar, 'CONFIG', cfg)
    return cfg, cache


def test_reconfigure_keeps_waiting_downloads(cache_config):
    cfg, cache = cache_config
    cfg.configure(update=True)
    assert sorted(os.listdir(cache)) == ['Some Pack [__123__]', 'issue.cbz', 'pack.zip']
    assert (cache / 'Some Pack [__123__]' / 'Some Pack 001.cbr').exists()


def test_startup_still_cleans_the_cache(cache_config):
    cfg, cache = cache_config
    cfg.configure(startup=True)
    assert not (cache / 'pack.zip').exists()
    assert not (cache / 'issue.cbz').exists()
    assert not (cache / 'Some Pack [__123__]').exists()
