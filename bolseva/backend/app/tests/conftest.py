import asyncio
import os

import pytest

# Tests must never spend real credits or touch the real database: force offline settings before
# any settings load. (TEST_DATABASE_URL opts the suite into a throwaway Postgres; see tests/db.py.)
os.environ["LLM_PROVIDER"] = "mock"
os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = ""


@pytest.fixture(scope="session", autouse=True)
def _drop_postgres_test_schemas():
    yield
    from app.tests.db import drop_test_schemas

    asyncio.run(drop_test_schemas())
