import os

import pytest

DB_URL = os.environ.get("EASY_CLAUDE_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="set EASY_CLAUDE_TEST_DATABASE_URL to a scratch Postgres database")
