import asyncio
import logging
import random
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg import sql

_logger = logging.getLogger("python_postgres")
_reconnect_errors = (psycopg.OperationalError, psycopg.InterfaceError, OSError)


@asynccontextmanager
async def listen_channels(
    conninfo: str,
    channels: tuple[str, ...],
    *,
    on_connect: Callable[[], Awaitable[None]] | None = None,
    backoff_initial: float = 1.0,
    backoff_max: float = 60.0,
    backoff_reset_after: float = 30.0,
) -> AsyncGenerator[AsyncIterator[psycopg.Notify]]:
    validated_channels = _validate_listen_args(
        channels, backoff_initial, backoff_max, backoff_reset_after
    )
    backoff = _BackoffState(backoff_initial, backoff_max, backoff_reset_after)
    con, connected_at = await _connect_with_backoff(
        conninfo, validated_channels, on_connect, backoff
    )
    state = _ConnectionState(con=con, connected_at=connected_at)

    async def _stream() -> AsyncGenerator[psycopg.Notify]:
        while True:
            assert state.con is not None
            try:
                async with aclosing(state.con.notifies()) as con_notifies:
                    async for notify in con_notifies:
                        backoff.reset()
                        yield notify
                raise psycopg.OperationalError("LISTEN connection closed unexpectedly.")
            except _reconnect_errors as exc:
                await _safe_close(state.con)
                state.con = None
                delay = backoff.next_delay(connected_at=state.connected_at, now=time.monotonic())
                _logger.warning("LISTEN connection lost (%s); reconnecting in %.2fs", exc, delay)
                await asyncio.sleep(delay)
                state.con, state.connected_at = await _connect_with_backoff(
                    conninfo, validated_channels, on_connect, backoff
                )

    stream = _stream()
    try:
        yield stream
    finally:
        try:
            await stream.aclose()
        finally:
            if state.con is not None:
                await _safe_close(state.con)
                state.con = None


@dataclass(slots=True)
class _ConnectionState:
    con: psycopg.AsyncConnection[Any] | None
    connected_at: float


@dataclass(slots=True)
class _BackoffState:
    initial: float
    maximum: float
    reset_after: float
    current: float = field(init=False)

    def __post_init__(self) -> None:
        self.current = self.initial

    def reset(self) -> None:
        self.current = self.initial

    def next_delay(self, *, connected_at: float | None, now: float) -> float:
        if connected_at is not None and (now - connected_at) >= self.reset_after:
            self.current = self.initial
        delay = random.uniform(self.current * 0.5, self.current)
        self.current = min(self.current * 2.0, self.maximum)
        return delay


def _validate_listen_args(
    channels: tuple[str, ...],
    backoff_initial: float,
    backoff_max: float,
    backoff_reset_after: float,
) -> tuple[str, ...]:
    if not channels:
        raise ValueError("At least one channel must be provided.")
    if any(not channel for channel in channels):
        raise ValueError("Channel names must be non-empty.")
    if backoff_initial <= 0:
        raise ValueError("backoff_initial must be positive.")
    if backoff_max < backoff_initial:
        raise ValueError("backoff_max must be >= backoff_initial.")
    if backoff_reset_after < 0:
        raise ValueError("backoff_reset_after must be non-negative.")
    return tuple(dict.fromkeys(channels))


async def _connect_with_backoff(
    conninfo: str,
    channels: tuple[str, ...],
    on_connect: Callable[[], Awaitable[None]] | None,
    backoff: _BackoffState,
) -> tuple[psycopg.AsyncConnection[Any], float]:
    while True:
        try:
            return await _connect_and_subscribe(conninfo, channels, on_connect)
        except _reconnect_errors as exc:
            delay = backoff.next_delay(connected_at=None, now=time.monotonic())
            _logger.warning("LISTEN connection failed (%s); reconnecting in %.2fs", exc, delay)
            await asyncio.sleep(delay)


async def _connect_and_subscribe(
    conninfo: str, channels: tuple[str, ...], on_connect: Callable[[], Awaitable[None]] | None
) -> tuple[psycopg.AsyncConnection[Any], float]:
    con = await psycopg.AsyncConnection.connect(conninfo, autocommit=True)
    try:
        for channel in channels:
            await con.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
        if on_connect is not None:
            await on_connect()
        connected_at = time.monotonic()
    except BaseException:
        await _safe_close(con)
        raise
    return con, connected_at


async def _safe_close(con: psycopg.AsyncConnection[Any]) -> None:
    if con.closed:
        return
    try:
        await con.close()
    except (psycopg.Error, OSError):
        pass
