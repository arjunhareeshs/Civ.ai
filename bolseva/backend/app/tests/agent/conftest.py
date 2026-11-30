import pytest_asyncio

from .fakes import make_env


@pytest_asyncio.fixture
async def env(tmp_path):
    e = await make_env(tmp_path)
    yield e
    await e.close()
