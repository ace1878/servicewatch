import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.repositories.monitors import MonitorRepository


@pytest.mark.parametrize("limit, offset", [(0, 0), (101, 0), (1, -1), (True, 0), (1, 0.5), ("5", 0)])
def test_invalid_pages_are_rejected_before_query(limit, offset) -> None:
    session = AsyncMock(spec=AsyncSession)
    repository = MonitorRepository(session)
    with pytest.raises(ValueError):
        asyncio.run(repository.list_monitors(limit=limit, offset=offset))
    with pytest.raises(ValueError):
        asyncio.run(repository.list_url_versions(1, limit=limit, offset=offset))
    session.scalars.assert_not_awaited()


def test_lock_query_and_default_page_limits() -> None:
    session = AsyncMock(spec=AsyncSession)
    repository = MonitorRepository(session)
    asyncio.run(repository.get_for_update(42))
    query = session.scalar.await_args.args[0]
    assert str(query.compile(dialect=postgresql.dialect())).endswith("FOR UPDATE")
    session.scalars.return_value = []
    asyncio.run(repository.list_monitors())
    asyncio.run(repository.list_url_versions(42))
    for call in session.scalars.await_args_list:
        sql = call.args[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        assert "LIMIT 50 OFFSET 0" in str(sql)
