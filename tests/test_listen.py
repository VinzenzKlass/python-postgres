import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

import psycopg
import pytest
from psycopg import sql

from python_postgres import Postgres
from python_postgres._listen import _BackoffState  # pyright: ignore[reportPrivateUsage]
from python_postgres._transactions import Transaction


class _FakeConnection:
    def __init__(
        self,
        notifies_factory: Callable[[], AsyncGenerator[psycopg.Notify]],
        *,
        on_execute: Callable[[sql.Composable], None] | None = None,
    ) -> None:
        self._notifies_factory = notifies_factory
        self._on_execute = on_execute
        self.executed: list[str] = []
        self.closed = False
        self.close_calls = 0

    async def execute(self, query: sql.Composable) -> None:
        rendered = query.as_string()
        self.executed.append(rendered)
        if self._on_execute is not None:
            self._on_execute(query)

    def notifies(self) -> AsyncGenerator[psycopg.Notify]:
        return self._notifies_factory()

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


def _make_pg() -> Postgres:
    return Postgres(host="localhost", port=5432, database="testdb", user="postgres")


def test_listen_validation() -> None:
    pg = _make_pg()

    async def run() -> None:
        with pytest.raises(ValueError, match="At least one channel"):
            async with pg.listen():
                pass

        with pytest.raises(ValueError, match="non-empty"):
            async with pg.listen("jobs", ""):
                pass

        with pytest.raises(ValueError, match="backoff_initial"):
            async with pg.listen("jobs", backoff_initial=0):
                pass

        with pytest.raises(ValueError, match="backoff_max"):
            async with pg.listen("jobs", backoff_initial=5.0, backoff_max=2.0):
                pass

        with pytest.raises(ValueError, match="backoff_reset_after"):
            async with pg.listen("jobs", backoff_reset_after=-1.0):
                pass

    asyncio.run(run())


def test_listen_multiple_channels_quoting_and_on_connect_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _make_pg()
    events: list[str] = []
    connect_calls: list[tuple[str, bool]] = []
    created: list[_FakeConnection] = []

    async def fake_notifies() -> AsyncGenerator[psycopg.Notify]:
        yield psycopg.Notify("MyChannel", "one", 101)
        yield psycopg.Notify('a"b', "two", 102)

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        connect_calls.append((conninfo, autocommit))
        con = _FakeConnection(
            fake_notifies, on_execute=lambda q: events.append(f"exec:{q.as_string()}")
        )
        created.append(con)
        return con

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def on_connect() -> None:
        events.append("on_connect")

    async def run() -> list[psycopg.Notify]:
        received: list[psycopg.Notify] = []
        async with pg.listen("MyChannel", 'a"b', "MyChannel", on_connect=on_connect) as notifies:
            # Dedicated connection outside the pool
            assert not pg.is_open
            assert events == ['exec:LISTEN "MyChannel"', 'exec:LISTEN "a""b"', "on_connect"]
            async for item in notifies:
                received.append(item)
                if len(received) == 2:
                    break
        return received

    received = asyncio.run(run())
    assert [n.payload for n in received] == ["one", "two"]
    assert len(connect_calls) == 1
    assert connect_calls[0][1] is True
    assert "dbname=testdb" in connect_calls[0][0]
    assert len(created) == 1
    assert created[0].closed is True


def test_listen_closes_connection_when_exiting_without_iterating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _make_pg()
    created: list[_FakeConnection] = []

    async def fake_notifies() -> AsyncGenerator[psycopg.Notify]:
        if False:
            yield psycopg.Notify("jobs", "", 1)

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        con = _FakeConnection(fake_notifies)
        created.append(con)
        return con

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def run() -> None:
        async with pg.listen("jobs"):
            assert len(created) == 1
            assert not created[0].closed

    asyncio.run(run())
    assert created[0].closed is True


def test_listen_reconnect_backoff_progression_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = _make_pg()
    sleeps: list[float] = []
    on_connect_count = 0
    attempt = 0
    now = [100.0]

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def _no_jitter(_lo: float, hi: float) -> float:
        return hi

    monkeypatch.setattr("python_postgres._listen.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("python_postgres._listen.time.monotonic", lambda: now[0])
    monkeypatch.setattr("python_postgres._listen.random.uniform", _no_jitter)

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        nonlocal attempt
        attempt += 1
        current_attempt = attempt

        if current_attempt == 1:
            # Immediate drop during notifies() without receiving any notification (< reset_after)
            async def n1() -> AsyncGenerator[psycopg.Notify]:
                now[0] += 1.0
                raise psycopg.OperationalError("drop 1")
                yield psycopg.Notify("jobs", "", 1)  # pragma: no cover

            return _FakeConnection(n1)

        if current_attempt == 2:
            # Second immediate drop without notification: backoff should double, NOT reset
            async def n2() -> AsyncGenerator[psycopg.Notify]:
                now[0] += 1.0
                raise psycopg.OperationalError("drop 2")
                yield psycopg.Notify("jobs", "", 1)  # pragma: no cover

            return _FakeConnection(n2)

        if current_attempt == 3:
            # Stays connected past backoff_reset_after (30s) with no notification, then drops
            async def n3() -> AsyncGenerator[psycopg.Notify]:
                now[0] += 35.0
                raise psycopg.OperationalError("drop 3 after long uptime")
                yield psycopg.Notify("jobs", "", 1)  # pragma: no cover

            return _FakeConnection(n3)

        if current_attempt == 4:
            # Receives a notification (resets backoff), then drops immediately
            async def n4() -> AsyncGenerator[psycopg.Notify]:
                yield psycopg.Notify("jobs", "ok-1", 1)
                now[0] += 1.0
                raise psycopg.OperationalError("drop 4 after notify")

            return _FakeConnection(n4)

        # Final healthy connection
        async def n5() -> AsyncGenerator[psycopg.Notify]:
            yield psycopg.Notify("jobs", "ok-2", 2)

        return _FakeConnection(n5)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def on_connect() -> None:
        nonlocal on_connect_count
        on_connect_count += 1

    async def run() -> list[str]:
        payloads: list[str] = []
        async with pg.listen(
            "jobs",
            on_connect=on_connect,
            backoff_initial=1.0,
            backoff_max=4.0,
            backoff_reset_after=30.0,
        ) as notifies:
            async for notify in notifies:
                payloads.append(notify.payload)
                if len(payloads) == 2:
                    break
        return payloads

    payloads = asyncio.run(run())
    assert payloads == ["ok-1", "ok-2"]
    assert on_connect_count == 5
    # drop 1: 1.0 (no reset), drop 2: 2.0 (doubled), drop 3: 1.0 (reset via uptime),
    # drop 4: 1.0 (reset via notification)
    assert sleeps == [1.0, 2.0, 1.0, 1.0]


def test_listen_unexpected_notifies_exit_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = _make_pg()
    attempt = 0

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("python_postgres._listen.asyncio.sleep", fake_sleep)

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        nonlocal attempt
        attempt += 1
        if attempt == 1:

            async def empty_stream() -> AsyncGenerator[psycopg.Notify]:
                if False:
                    yield psycopg.Notify("jobs", "", 1)

            return _FakeConnection(empty_stream)

        async def recovered_stream() -> AsyncGenerator[psycopg.Notify]:
            yield psycopg.Notify("jobs", "recovered", 1)

        return _FakeConnection(recovered_stream)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def run() -> str:
        async with pg.listen("jobs", backoff_initial=0.01) as notifies:
            async for notify in notifies:
                return notify.payload
        raise AssertionError("unreachable")

    assert asyncio.run(run()) == "recovered"
    assert attempt == 2


def test_listen_cancellation_closes_connection_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _make_pg()
    created: list[_FakeConnection] = []
    entered = asyncio.Event()

    async def blocking_notifies() -> AsyncGenerator[psycopg.Notify]:
        entered.set()
        await asyncio.Future[None]()
        yield psycopg.Notify("jobs", "", 1)  # pragma: no cover

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        con = _FakeConnection(blocking_notifies)
        created.append(con)
        return con

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def run() -> None:
        async def worker() -> None:
            async with pg.listen("jobs") as notifies:
                async for _ in notifies:
                    pass

        task = asyncio.create_task(worker())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(created) == 1
    assert created[0].closed is True


def test_listen_early_break_closes_inner_notifies_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _make_pg()
    inner_closed = False

    async def fake_notifies() -> AsyncGenerator[psycopg.Notify]:
        nonlocal inner_closed
        try:
            yield psycopg.Notify("jobs", "one", 1)
            yield psycopg.Notify("jobs", "two", 2)
        finally:
            inner_closed = True

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        return _FakeConnection(fake_notifies)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def run() -> None:
        async with pg.listen("jobs") as notifies:
            async for _ in notifies:
                break
        assert inner_closed is True

    asyncio.run(run())


def test_listen_closes_connection_when_stream_aclose_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = _make_pg()
    created: list[_FakeConnection] = []
    entered = asyncio.Event()

    async def blocking_notifies() -> AsyncGenerator[psycopg.Notify]:
        entered.set()
        await asyncio.Future[None]()
        yield psycopg.Notify("jobs", "", 1)  # pragma: no cover

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        con = _FakeConnection(blocking_notifies)
        created.append(con)
        return con

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def run() -> None:
        consumer: asyncio.Task[psycopg.Notify] | None = None
        try:
            with pytest.raises(RuntimeError, match="already running"):
                async with pg.listen("jobs") as notifies:

                    async def consume() -> psycopg.Notify:
                        return await anext(notifies)

                    consumer = asyncio.create_task(consume())
                    await entered.wait()
        finally:
            if consumer is not None:
                consumer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await consumer

    asyncio.run(run())
    assert len(created) == 1
    assert created[0].closed is True


def test_listen_on_connect_non_transient_error_propagates_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = _make_pg()
    created: list[_FakeConnection] = []

    async def fake_notifies() -> AsyncGenerator[psycopg.Notify]:
        if False:
            yield psycopg.Notify("jobs", "", 1)

    async def fake_connect(conninfo: str, *, autocommit: bool = False) -> _FakeConnection:
        con = _FakeConnection(fake_notifies)
        created.append(con)
        return con

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", staticmethod(fake_connect))

    async def failing_on_connect() -> None:
        raise RuntimeError("boom")

    async def run() -> None:
        with pytest.raises(RuntimeError, match="boom"):
            async with pg.listen("jobs", on_connect=failing_on_connect):
                pass

    asyncio.run(run())
    assert len(created) == 1
    assert created[0].closed is True


def test_backoff_state_jitter_and_cap() -> None:
    state = _BackoffState(initial=1.0, maximum=4.0, reset_after=30.0)
    d1 = state.next_delay(connected_at=None, now=10.0)
    assert 0.5 <= d1 <= 1.0
    d2 = state.next_delay(connected_at=None, now=11.0)
    assert 1.0 <= d2 <= 2.0
    d3 = state.next_delay(connected_at=None, now=12.0)
    assert 2.0 <= d3 <= 4.0
    d4 = state.next_delay(connected_at=None, now=13.0)
    assert 2.0 <= d4 <= 4.0  # capped at 4.0


def test_postgres_and_transaction_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    pg = _make_pg()
    executed: list[tuple[Any, Any]] = []

    class _FakeCursor:
        async def execute(self, query: Any, params: Any = None) -> None:
            executed.append((query, params))

    class _FakePoolConnection:
        @asynccontextmanager
        async def cursor(self) -> AsyncGenerator[_FakeCursor]:
            yield _FakeCursor()

    class _FakePool:
        opened = False

        async def open(self) -> None:
            self.opened = True

        @asynccontextmanager
        async def connection(self) -> AsyncGenerator[_FakePoolConnection]:
            yield _FakePoolConnection()

    fake_pool = _FakePool()
    monkeypatch.setattr(pg, "_pool", fake_pool)

    async def run() -> None:
        with pytest.raises(ValueError, match="non-empty"):
            await pg.notify("")

        await pg.notify("jobs")
        await pg.notify("jobs", "payload-1")

        tx = Transaction(fake_pool, _FakeCursor())  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-empty"):
            await tx.notify("")
        await tx.notify("events", "tx-payload")

    asyncio.run(run())
    assert fake_pool.opened is True
    assert executed == [
        ("SELECT pg_notify(%s, %s)", ("jobs", "")),
        ("SELECT pg_notify(%s, %s)", ("jobs", "payload-1")),
        ("SELECT pg_notify(%s, %s)", ("events", "tx-payload")),
    ]
