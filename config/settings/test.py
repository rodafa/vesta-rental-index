"""
Test settings — local Postgres only, never Railway.

Loaded by pytest via pyproject.toml [tool.pytest.ini_options].
manage.py is unaffected (defaults to config.settings.dev).
"""
import os

import dj_database_url

from .dev import *  # noqa: F401, F403

# --- Test database: require explicit local Postgres ---

_test_db_url = os.environ.get("TEST_DATABASE_URL")
if not _test_db_url:
    raise RuntimeError(
        "TEST_DATABASE_URL is required for the test runner.\n"
        "Add to .env:  TEST_DATABASE_URL=postgresql://postgres:<password>@localhost:5432/vesta_test"
    )

DATABASES["default"] = dj_database_url.parse(_test_db_url, conn_max_age=0)  # noqa: F405

_host = DATABASES["default"].get("HOST") or ""  # noqa: F405
if _host not in ("localhost", "127.0.0.1"):
    raise RuntimeError(
        f"TEST_DATABASE_URL host must be localhost or 127.0.0.1, got: {_host!r}"
    )
