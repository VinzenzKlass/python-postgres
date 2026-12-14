from typing import Any, TypeVar, overload

from psycopg import AsyncCursor
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from ._operations import exec_query
from .types import Params, Query

T = TypeVar("T", bound=BaseModel)


class Transaction:
    def __init__(self, pool: AsyncConnectionPool[Any], cur: AsyncCursor):
        self._cur = cur
        self._pool = pool

    @overload
    async def __call__(
        self, query: Query, params: Params = (), *, model: type[T], **kwargs: Any
    ) -> list[T]: ...

    @overload
    async def __call__(
        self, query: Query, params: Params = (), **kwargs: Any
    ) -> list[tuple[Any, ...]]: ...

    async def __call__(
        self, query: Query, params: Params = (), model: type[T] | None = None, **kwargs: Any
    ) -> list[T] | list[tuple[Any, ...]]:
        await exec_query(self._pool, self._cur, query, params, **kwargs)
        return (await self._cur.fetchall()) if self._cur.rownumber is not None else []

    async def notify(self, channel: str, payload: str = "") -> None:
        """
        Send a notification on a PostgreSQL `LISTEN/NOTIFY` channel using `pg_notify(%s, %s)`.

        PostgreSQL holds the notification until the surrounding transaction commits and discards it
        if the transaction rolls back, ensuring listeners only observe committed state.

        :param channel: The non-empty channel name to notify.
        :param payload: Optional notification payload string. Defaults to `""`.
        :raises ValueError: If `channel` is empty.
        """
        if not channel:
            raise ValueError("Channel name must be non-empty.")
        await exec_query(self._pool, self._cur, "SELECT pg_notify(%s, %s)", (channel, payload))
