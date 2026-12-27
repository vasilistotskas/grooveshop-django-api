"""Django settings for the pytest suite — both ``tests/`` and ``tests_mt/``.

Selected with ``--ds=tests.settings`` in ``pyproject.toml``'s
``addopts``. pytest-django gives the ``--ds`` option precedence over a
``DJANGO_SETTINGS_MODULE`` environment variable, which in turn beats the
ini key (``pytest_django/plugin.py``, ``_get_option_with_source``) — and
every container started with ``env_file: .env`` has that variable set
to ``settings``, so only the option is reliable.

This module is for the values that must be right BEFORE
``django.setup()``. pytest-django sets Django up in its
``pytest_load_initial_conftests`` hook, and pytest imports the
conftests only after that (``_pytest/config/__init__.py``, its own
implementation is ``trylast``), so by the time ``tests/conftest.py``
assigns a setting every ``AppConfig.ready()`` has already read it and
the cache registry has already been built. Settings that are only read
at request time stay in the conftests.

The settings package reads its values from the environment, filled from
``.env`` by ``dotenv.load_dotenv`` — which never overrides a variable
that is already set (python-dotenv's ``override=False`` default). So
the switches the suite depends on are put in the environment BEFORE
the settings package is imported: ``.env`` then cannot change them, and
everything it derives from them (``INSTALLED_APPS``,
``MIDDLEWARE``, throttle rates) follows. Each one differed between a
developer machine and CI.
"""

from os import environ
from pathlib import Path
from shutil import rmtree
from tempfile import gettempdir

_PINNED_ENVIRONMENT = {
    # Nothing is response-cached under pytest (``core.utils.views
    # .cache_methods`` is a no-op there), so there is nothing to
    # invalidate: ``CoreConfig.ready()`` leaves the cache-invalidation
    # receivers disconnected, and ``tests/integration/core/
    # test_cache_auto_invalidation.py`` connects them itself. It was
    # True from ``.env`` and unset (False) in CI, so every Product,
    # Category or PayWay write ran ``CacheService.purge`` in CI only.
    "DISABLE_CACHE": "True",
    # Production's value (``backend-config.yaml``). From ``.env`` it
    # added ``debug_toolbar`` to ``INSTALLED_APPS`` and its middleware
    # to every request, locally only.
    "ENABLE_DEBUG_TOOLBAR": "False",
    # Production's value. True from ``.env``, so a request for a URL
    # without its trailing slash was redirected locally and 404'd in CI.
    "APPEND_SLASH": "False",
    # What CI sets and ``.env`` ships. Read at import time for the DRF
    # throttle rates (``None`` under DEBUG) long before
    # ``tests/conftest.py`` turns ``settings.DEBUG`` off for requests;
    # an ``.env`` with DEBUG off would throttle the whole suite.
    "DEBUG": "True",
    # Production's value (the default). Decides at import time whether
    # the nightly dump is in ``CELERY_BEAT_SCHEDULE``; an ``.env`` copied
    # from staging would otherwise turn the dump off for the whole suite.
    "DATABASE_BACKUPS_ENABLED": "True",
    # What CI has. With a key from ``.env``, every test that saves a post
    # with a video would call YouTube. A test of the fetch sets its own.
    "YOUTUBE_DATA_API_KEY": "",
}
environ.update(_PINNED_ENVIRONMENT)

# The database server the suite runs on: ``test_db`` of ``infra.compose.yml``,
# a server for tests only. Defaults and not pinned: a variable set for the run
# wins (CI names its own server in ``ci.yml``), while the development server
# that ``.env`` names never does, because ``.env`` is read after this. The
# user and the password too: they are that server's, not the other one's.
# ``tests/db_server.py`` stops a run whose server does not answer.
_TEST_SERVER = {
    "DB_HOST": "127.0.0.1",
    "DB_PORT": "5433",
    "DB_USER": "postgres",
    "DB_PASSWORD": "postgres",
}
for _name, _value in _TEST_SERVER.items():
    environ.setdefault(_name, _value)

from settings import *  # noqa: E402, F403
from settings import CELERY_RESULT_BACKEND, REDIS_URL  # noqa: E402

# Celery reads the ``CELERY_RESULT_BACKEND`` ENVIRONMENT variable before
# the Django setting of the same name (``Settings.result_backend`` in
# ``celery/app/utils.py``), and ``.env`` has long shipped ``CELERY_RESULT_BACKEND='django-db'``. Left alone, that
# replaced ``core.result_backend`` on a developer machine only and the
# store recorded on a stored failure silently vanished.
environ["CELERY_RESULT_BACKEND"] = CELERY_RESULT_BACKEND

# The backend the suite really runs on, declared here rather than
# patched onto the instance after start-up. Django rebuilds the
# registry from ``settings.CACHES`` whenever an ``override_settings(
# CACHES=...)`` is entered or left (``django.test.signals
# .clear_cache_handlers``); with the settings describing some other
# backend, every test after such a class ran on that one instead.
#
# ``KEY_PREFIX`` gives each xdist worker its own namespace in the one
# shared Redis database; without it constant keys (loyalty's
# ``_TIER_LEVEL_CACHE_KEY``) and PK-keyed values (parler's translation
# cache, whose PKs collide across the per-worker test databases) leak
# between workers as order-dependent failures. pytest-xdist exports ``PYTEST_XDIST_WORKER``
# before the worker parses its configuration (``xdist/remote.py``), so
# it is set by the time this module is imported. ``KEY_FUNCTION``
# matches production, so the suite exercises the tenant-scoped keys it
# ships with. ``VERSION`` and ``TIMEOUT`` stay at Django's defaults
# rather than following ``DEFAULT_CACHE_*`` from the environment.
#
# The database name joins the worker id because two pytest sessions on
# one machine (a full run beside a targeted one, each with its own
# ``DB_NAME``) otherwise share a namespace — and clear each other's.
TEST_NAMESPACE = (
    f"{DATABASES['default']['NAME']}"  # noqa: F405
    f"_{environ.get('PYTEST_XDIST_WORKER', 'master')}"
)
CACHES = {
    "default": {
        "BACKEND": "tests.cache.WorkerScopedCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": f"test_{TEST_NAMESPACE}",
        "KEY_FUNCTION": "tenant.cache.make_tenant_key",
    },
}

# No shared log file. ``DEBUG`` is pinned True above, so
# ``settings.logging`` takes its development branch and adds ``app_file``, a
# ``RotatingFileHandler`` on ``logs/grooveshop_<host>.log`` that every xdist
# worker opens. Once it reaches ``maxBytes`` one worker renames it while the
# others hold it open; Windows refuses the rename and ``logging`` prints the
# handler error to stderr, failing the tests that assert an empty stderr.
# The console handler is all a test run needs.
LOGGING = {
    **LOGGING,  # noqa: F405
    "handlers": {"console": LOGGING["handlers"]["console"]},  # noqa: F405
    "root": {**LOGGING["root"], "handlers": ["console"]},  # noqa: F405
}

# A page is rendered without the stylesheet having been built: Django's own
# storage links a static file without looking for it. The tests that read the
# stylesheet build it (``tests/utils/stylesheet.py``).
STORAGES = {
    **STORAGES,  # noqa: F405
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
    },
}

# Uploads go to a per-worker tree under the OS temp directory, emptied
# whenever a worker starts. ``src/settings/storage.py`` points MEDIA_ROOT at the
# repository's ``mediafiles/``, the tree the development server serves,
# and the suite never deletes what it uploads: every run added its
# images there, 4.5 million files by 2026-09-26, and a test that walks
# the repository took past its timeout on that tree alone. The private
# root follows (``tenant.storage.private_media_root``: MEDIA_ROOT with a
# ``_private`` suffix). Per namespace, so one worker's or session's
# wipe cannot delete another's files mid-test.
MEDIA_ROOT = str(
    Path(gettempdir()) / "grooveshop-tests" / TEST_NAMESPACE / "mediafiles"
)
for _root in (MEDIA_ROOT, MEDIA_ROOT + "_private"):
    rmtree(_root, ignore_errors=True)

# A fixed key, so the suite never depends on the developer's .env and a
# ciphertext written by one test run is readable by the next. Tests that
# need a second key (rotation) override this setting themselves.
FIELD_ENCRYPTION_KEYS = ["VkyGsNMhjr7YocC7DKYmx9PeHvgKAXcLZXaOQDJQTqA="]

# Never talk to a real Redis channel layer in tests.
#
# Any code path that emits a websocket notification sends to the
# channel layer (``notification.groups.send_to_user_group``) — e.g.
# ``notification.tasks.send_notification_task``, reached indirectly by
# order/loyalty flows. With the production RedisChannelLayer that is a
# live async Redis round-trip per test, and under ``-n auto`` every
# worker hammers the same local instance at once. Connections get reset
# mid-command and the test dies with
# ``ConnectionResetError: [WinError 10054]`` wrapped in
# ``redis.exceptions.ConnectionError`` — a failure with nothing to do
# with the behaviour under test, in a DIFFERENT test on each run.
#
# Observed on
# ``test_idempotency_guard_prevents_double_award``: 2 failures in 3
# full-suite runs, always green in isolation. InMemoryChannelLayer keeps
# group_send working (so the calls are still exercised) without leaving
# the process.
#
# Here rather than in ``tests/conftest.py`` so that ``tests_mt/``,
# which shares this module but not that conftest, gets it too: that
# lane ran any notification push against a real Redis.
# ``InMemoryChannelLayer.group_send`` never waits on anything (it
# puts with ``put_nowait`` and drops a message for a full channel).
CHANNEL_LAYERS = {
    "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
}
