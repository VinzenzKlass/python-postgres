from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, LiteralString, Optional, Type, TypeVar, overload

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from ._listen import listen_channels
from ._operations import exec_query, expand_values
from ._transactions import Transaction
from .types import AsyncConnectionPatch, Params, PydanticParams, Query

T = TypeVar("T", bound=(BaseModel | dict[str, Any]))


class Postgres:
    def __init__(
        self,
        user: Optional[str] = None,
        password: Optional[str] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        database: Optional[str] = None,
        pool_min_size: int = 10,
        pool_max_size: int = 50,
        patch: Optional[AsyncConnectionPatch] = None,
        name: str = "python-postgres",
        timeout: float = 30.0,
        max_waiting: int = 0,
        max_lifetime: float = 60 * 60.0,
        max_idle: float = 10 * 60.0,
        reconnect_timeout: float = 5 * 60.0,
        *,
        conninfo: str = "",
        **kwargs: str | int | None,
    ):
        """
        Initialize the Postgres class to connect to a PostgreSQL database. This will create a
        connection Pool with the given parameters. The connection pool is not opened until the first
        query is executed. This has little performance impact, since you can use the first
        connection while the others are opened in the background and prevents prematurely acquiring
        connections that are not needed.

        Connection parameters are assembled via `psycopg.conninfo.make_conninfo`, so `host` may be
        a hostname, IP address, or Unix socket directory (such as a Cloud SQL socket path like
        `/cloudsql/project:region:instance`). Alternatively, pass a PostgreSQL connection URI or
        libpq keyword/value string via `conninfo`, and any extra libpq parameters via `**kwargs`.

        :param user: The username to connect to the database.
        :param password: The password for the given user to connect to the database.
        :param host: The host or Unix socket directory of the database.
        :param port: The port of the database, default is 5432 when connecting without `conninfo`.
        :param database: The database name to connect to, default is `postgres` when connecting
                         without `conninfo`.
        :param pool_min_size: The minimum number of connections to keep in the pool.
        :param pool_max_size: The maximum number of connections to keep in the pool.
        :param patch: A list of functions to call on the connection after it is created. This is
               useful to set up the connection with custom settings, like enabling extensions.
        :param name: An optional name to give to the connection pool, to identify it in the logs.
                     Default to `python-postgres` to distinguish it from other pools that may be
                     active.
        :param timeout: The timeout in seconds to wait for a connection to be acquired from the
                        pool. Default is 30 seconds.
        :param max_waiting: The maximum number of waiting connections to allow. Default is 0, which
                            means no limit.
        :param max_lifetime: The maximum lifetime of a connection in seconds. Default is 60 minutes.
        :param max_idle: The maximum idle time of a connection in seconds. Default is 10 minutes.
        :param reconnect_timeout: The timeout in seconds to wait for a connection to be reconnected
                                    from the pool. Default is 5 minutes.
        :param conninfo: A PostgreSQL connection URI or libpq keyword/value connection string.
                         Explicit connection arguments override values in `conninfo`.
        :param kwargs: Additional libpq connection parameters (e.g. `sslmode`, `application_name`).
        """

        async def configure(con: psycopg.AsyncConnection) -> None:
            if patch:
                for func in patch:  # We cannot assume concurrency is safe.
                    await func(con)
            await con.set_autocommit(True)

        conn_params: dict[str, str | int | None] = {**kwargs}
        has_explicit_params = any(p is not None for p in (user, password, host))
        if user is not None:
            conn_params["user"] = user
        if password is not None:
            conn_params["password"] = password
        if host is not None:
            conn_params["host"] = host
        if port is not None:
            conn_params["port"] = port
        elif not conninfo and "port" not in conn_params and has_explicit_params:
            conn_params["port"] = 5432
        if database is not None:
            conn_params["dbname"] = database
        elif not conninfo and "dbname" not in conn_params and has_explicit_params:
            conn_params["dbname"] = "postgres"

        self._conninfo = make_conninfo(conninfo, **conn_params)
        self._pool = AsyncConnectionPool(
            self._conninfo,
            min_size=pool_min_size,
            max_size=pool_max_size,
            open=False,
            configure=configure,
            name=name,
            timeout=timeout,
            max_waiting=max_waiting,
            max_lifetime=max_lifetime,
            max_idle=max_idle,
            reconnect_timeout=reconnect_timeout,
        )
        self.__open = False

    @overload
    async def __call__(
        self, query: Query, params: Params = (), *, model: Type[T], **kwargs: Any
    ) -> list[T]: ...

    @overload
    async def __call__(
        self, query: Query, params: Params = (), **kwargs: Any
    ) -> list[tuple[Any, ...]]: ...

    async def __call__(
        self,
        query: Query,
        params: Params = (),
        binary: bool = True,
        model: Optional[Type[T]] = None,
        **kwargs: Any,
    ) -> list[T] | list[tuple[Any, ...]]:
        """
        Execute a query and return the results, or the number of affected rows. You can pass any
        query to this method. The Connections in the pool are in `autocommit` mode by default. This
        means that changes to the database are automatically committed and generally is more
        performant. It further allows for Operations that cannot be called in a Transaction like
        `VACUUM` or `CALL`. If you want to execute queries in a Transaction context, use the
        `transaction` method.

        :param query: The query to execute.
        :param params: The parameters to pass to the query.
        :param binary: Whether to use binary mode for the cursor. Default is True, which is more
               performant for most queries, but may not work with all queries. If you need to use
               text mode i.e. for type adapters, set this to False.
        :param model: The Pydantic model to parse the results into.
        :param kwargs: Keyword arguments passed to the Pydantic serialization method, such as
               `by_alias`, `exclude`, etc. This is usually the easiest way to make sure your model
               fits the table schema definition. **`exclude_none` is always set.**
        :return: The results of the query.
        """
        await self._ensure_open()
        row_factory = class_row(model) if model else None
        async with self._pool.connection() as con:
            async with con.cursor(binary=binary, row_factory=row_factory) as cur:  # pyright: ignore[reportArgumentType]
                await exec_query(self._pool, cur, query, params, **kwargs)  # pyright: ignore[reportArgumentType]
                return (await cur.fetchall()) if cur.rownumber is not None else []

    @overload
    async def one(
        self, query: Query, params: Params = (), *, model: Type[T], **kwargs: Any
    ) -> T | None: ...

    @overload
    async def one(
        self, query: Query, params: Params = (), **kwargs: Any
    ) -> tuple[Any, ...] | None: ...

    async def one(
        self,
        query: Query,
        params: Params = (),
        binary: bool = True,
        model: Optional[Type[T]] = None,
        **kwargs: Any,
    ) -> T | tuple[Any, ...] | None:
        """
        Execute a query and return the first result, or None if no results are found. Otherwise,
        this behaves identically to the `__call__` method.
        :param query: The query to execute.
        :param params: The parameters to pass to the query.
        :param model: The Pydantic model to parse the results into. If not provided, a new
                      model with all columns in the query will be used.
        :param binary: Whether to use binary mode for the cursor. Default is True, which is more
               performant for most queries, but may not work with all queries. If you need to use
               text mode i.e. for type adapters, set this to False.
        :param kwargs: Keyword arguments passed to the Pydantic serialization method, such as
               `by_alias`, `exclude`, etc. This is usually the easiest way to make sure your model
               fits the table schema definition. **`exclude_none` is always set.**
        :return: The first result of the query, or None if there isn't one.
        """
        await self._ensure_open()
        row_factory = class_row(model) if model else None
        async with self._pool.connection() as con:
            async with con.cursor(binary=binary, row_factory=row_factory) as cur:  # pyright: ignore[reportArgumentType]
                await exec_query(self._pool, cur, query, params, **kwargs)  # pyright: ignore[reportArgumentType]
                return await cur.fetchone()

    async def value(
        self, query: Query, params: Params = (), binary: bool = True, **kwargs: Any
    ) -> Any | None:
        """
        Similar to `one`, but returns only the first value of the first tuple in the resultset,
        or None if no results are found. This is useful for queries that return a single value,
        like `COUNT(*)` or `MAX(column)`.
        :param query: The query to execute.
        :param params: The parameters to pass to the query.
        :param binary: Whether to use binary mode for the cursor. Default is True, which is more
               performant for most queries, but may not work with all queries. If you need to use
               text mode i.e. for type adapters, set this to False.
        :param kwargs: Keyword arguments passed to the Pydantic serialization method, such as
               `by_alias`, `exclude`, etc. This is usually the easiest way to make sure your model
               fits the table schema definition. **`exclude_none` is always set.**
        :return: The first result of the query, or None if there isn't one.
        """
        await self._ensure_open()
        async with self._pool.connection() as con:
            async with con.cursor(binary=binary) as cur:
                await exec_query(self._pool, cur, query, params, **kwargs)
                res = await cur.fetchone()
                return res[0] if res else None

    async def insert(
        self,
        table_name: LiteralString,
        params: PydanticParams,
        prepare: bool = False,
        binary: bool = True,
        returning: list[LiteralString] | None = None,
        **kwargs: Any,
    ) -> list[tuple[Any, ...]] | tuple[Any, ...] | None:
        """
        Dynamically expand an insert query to correctly handle pydantic models with optional
        fields, applying default values rather than explicitly passing `None` to the query. This
        always produces one single Query. The column names to insert are determined by all the
        non-`None` fields across all given models.

        This will not be particularly efficient for large inserts and solves a specific problem. If
        you have uniform models and can construct one query to achieve the same, you should prefer
        that.

        :param table_name: The name of the table to insert into.
        :param params: The Pydantic model or list of models to insert.
        :param prepare: Whether to use prepared statements. Default is False, due to the dynamic
                        nature and possibly rather large size of the query.
        :param binary: Whether to use binary mode for the cursor. Default is True, which is more
               performant for most queries, but may not work with all queries. If you need to use
               text mode i.e. for type adapters, set this to False.
        :param returning: An optional list of Column Names to return after the insert.
        :param kwargs: Keyword arguments passed to the Pydantic serialization method, such as
               `by_alias`, `exclude`, etc. This is usually the easiest way to make sure your model
               fits the table schema definition. **`exclude_none` is always set.**
        :return: If `returning` is provided, returns the specified columns.
        """
        is_multiple = isinstance(params, list)
        if is_multiple and not params:
            return None
        await self._ensure_open()
        query, parsed = expand_values(table_name, params, returning, **kwargs)
        async with self._pool.connection() as con:
            async with con.cursor(binary=binary) as cur:
                await cur.execute(query, parsed, prepare=prepare)
                if not returning:
                    return None
                return await (cur.fetchall() if is_multiple else cur.fetchone())

    @asynccontextmanager
    async def transaction(self, binary: bool = True) -> AsyncIterator[Transaction]:
        """
        Create a transaction context manager to execute multiple queries in a single transaction.
        You can call the transaction the same way you would call the `Postgres` instance itself.

        :param binary: Whether to use binary mode for the cursor. Default is True, which is more
               performant for most queries, but may not work with all queries. If you need to use
               text mode i.e. for type adapters, set this to False.
        """
        await self._ensure_open()
        async with self._pool.connection() as con:
            async with con.transaction():
                async with con.cursor(binary=binary) as cur:
                    yield Transaction(self._pool, cur)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection]:
        """
        Acquire a psycopg AsyncConnection from the pool for direct use. **The connection will be in
        autocommit mode by default.**
        """
        await self._ensure_open()
        async with self._pool.connection() as con:
            yield con

    @asynccontextmanager
    async def listen(
        self,
        *channels: str,
        on_connect: Callable[[], Awaitable[None]] | None = None,
        backoff_initial: float = 1.0,
        backoff_max: float = 60.0,
        backoff_reset_after: float = 30.0,
    ) -> AsyncGenerator[AsyncIterator[psycopg.Notify]]:
        """
        Subscribe to one or more PostgreSQL `LISTEN/NOTIFY` channels on a dedicated autocommit
        connection outside the pool, with automatic reconnect and capped exponential backoff.

        Because the connection is opened directly from the client's `conninfo` rather than borrowed
        from the pool, it does not occupy a pool slot or hit `max_lifetime`. Exiting the context
        manager — including via early `break`, an exception, or `asyncio.CancelledError` — closes
        the connection deterministically.

        Transient connection errors (`psycopg.OperationalError`, `psycopg.InterfaceError`,
        `OSError`) on the initial connect or mid-stream are retried indefinitely with capped
        exponential backoff and jitter until the connection recovers or the task is cancelled.
        Backoff resets only after receiving a notification or remaining connected for at least
        `backoff_reset_after` seconds, so immediate drops during `notifies()` continue to back off.

        If `on_connect` is provided, it runs immediately after `LISTEN` succeeds on both the
        initial connection and every reconnect, enabling race-free "subscribe first, then sync"
        state loading. Transient `psycopg` connection errors or `OSError` raised inside
        `on_connect` trigger a reconnect retry; all other exceptions close the connection and
        propagate immediately.

        For faster detection of half-open TCP connections, pass libpq keepalive parameters when
        constructing `Postgres` (e.g. `keepalives=1`, `keepalives_idle=30`,
        `keepalives_interval=10`, `keepalives_count=3`).

        :param channels: One or more non-empty channel names to listen on. Safely quoted with
                         `psycopg.sql.Identifier` and deduplicated in order.
        :param on_connect: Optional async callback invoked immediately after `LISTEN` succeeds on
                           initial connect and after every reconnect.
        :param backoff_initial: Initial reconnect backoff delay in seconds. Must be positive.
                                Default is 1.0.
        :param backoff_max: Maximum reconnect backoff delay in seconds. Must be
                            `>= backoff_initial`. Default is 60.0.
        :param backoff_reset_after: Seconds a connection must remain active before resetting
                                    backoff on a subsequent disconnect. Must be non-negative.
                                    Default is 30.0.
        :raises ValueError: If no channels are given, any channel name is empty, or backoff
                            parameters are invalid.
        """
        async with listen_channels(
            self._conninfo,
            channels,
            on_connect=on_connect,
            backoff_initial=backoff_initial,
            backoff_max=backoff_max,
            backoff_reset_after=backoff_reset_after,
        ) as notifies:
            yield notifies

    async def notify(self, channel: str, payload: str = "") -> None:
        """
        Send a notification on a PostgreSQL `LISTEN/NOTIFY` channel using `pg_notify(%s, %s)`.

        Channel names are passed as parameters without case folding, matching the quoted
        identifiers subscribed by `listen`. To deliver a notification atomically on commit (and
        discard it on rollback), call `Transaction.notify` inside `async with pg.transaction()`.

        :param channel: The non-empty channel name to notify.
        :param payload: Optional notification payload string. Defaults to `""`.
        :raises ValueError: If `channel` is empty.
        """
        if not channel:
            raise ValueError("Channel name must be non-empty.")
        await self._ensure_open()
        async with self._pool.connection() as con:
            async with con.cursor() as cur:
                await exec_query(self._pool, cur, "SELECT pg_notify(%s, %s)", (channel, payload))

    @property
    def is_open(self) -> bool:
        """
        Check if the pool is open and available for new clients.
        :return: True if the pool is open, False otherwise.
        """
        return self.__open

    async def close(self) -> None:
        """
        Close the pool and make it unavailable to new clients.

        All the waiting and future clients will fail to acquire a connection with a PoolClosed
        exception. Currently used connections will not be closed until returned to the pool.

        Wait timeout seconds for threads to terminate their job, if positive. If the timeout
        expires the pool is closed anyway, although it may raise some warnings on exit.
        """
        if self.__open:
            await self._pool.close()
            self.__open = False

    async def _ensure_open(self) -> None:
        if not self.__open:
            await self._pool.open()
            self.__open = True
