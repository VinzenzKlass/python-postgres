PostgreSQL's `LISTEN` / `NOTIFY` mechanism lets services react to database events in real time without polling.
`Postgres.listen()` manages a dedicated autocommit connection outside the connection pool, safely quotes channel names,
handles automatic reconnection with backoff, and cleans up deterministically when you exit the context manager.

## Consuming Notifications

Use `async with pg.listen(...) as notifies:` to subscribe to one or more channels and iterate over incoming
`psycopg.Notify` objects:

```python
from python_postgres import Postgres

pg = Postgres("postgres", "password", "localhost", database="mydb")

async with pg.listen("jobs") as notifies:
    async for notify in notifies:
        print(notify.channel, notify.payload, notify.pid)
```

Because `pg.listen()` opens a dedicated autocommit connection using the client's assembled `conninfo`, it does not tie
up a pool slot or run into the pool's `max_lifetime`. Breaking out of the `async for` loop, raising an exception, or
cancelling the task (`asyncio.CancelledError`) immediately closes the underlying connection on exit of the `async with`
block.

## Sending Notifications

Use `pg.notify(channel, payload="")` to emit notifications with parameterized `pg_notify(%s, %s)`:

```python
await pg.notify("jobs", "job-42")
```

To guarantee that listeners only wake up after changes are committed (and never see notifications from rolled-back
writes), call `notify()` on a `Transaction`:

```python
async with pg.transaction() as tran:
    await tran("INSERT INTO jobs (id, status) VALUES (%s, %s);", ("job-42", "pending"))
    await tran.notify("jobs", "job-42")
```

!!! note "Channel Name Case Sensitivity"
    `listen()` quotes channel names with `psycopg.sql.Identifier` and `notify()` passes channel names as parameters to
    `pg_notify`, so mixed-case and special-character channel names match identically without PostgreSQL folding them to
    lowercase.

## Multi-Channel Sync with `on_connect`

When keeping an in-memory cache or local state in sync with PostgreSQL, subscribe first and then load the full state so
no updates are missed between the initial query and `LISTEN`. Pass an async `on_connect` callback to run that sync
automatically right after `LISTEN` succeeds — both on the initial connection and after every reconnect:

```python
async def sync_all() -> None:
    await sync_banned()
    await sync_allowed()

async with pg.listen("user_banned", "user_allowed", on_connect=sync_all) as notifies:
    async for notify in notifies:
        if notify.channel == "user_banned":
            await sync_banned()
        else:
            await sync_allowed()
```

All channels passed to `pg.listen(...)` share a single dedicated connection and are deduplicated in order.

!!! warning "Error Handling in `on_connect`"
    Transient connection errors (`psycopg.OperationalError`, `psycopg.InterfaceError`, `OSError`) raised inside
    `on_connect` close the connection and trigger a reconnect retry with backoff. All other exceptions (such as
    application bugs raising `ValueError` or `RuntimeError`) close the connection and propagate immediately.

## Reconnection, Backoff, and Keepalives

If the initial connection fails or the connection drops mid-stream with a transient error, `pg.listen()` reconnects
indefinitely with capped exponential backoff and jitter until the connection recovers or the task is cancelled:

```python
async with pg.listen(
    "jobs",
    backoff_initial=1.0,
    backoff_max=60.0,
    backoff_reset_after=30.0,
) as notifies:
    async for notify in notifies:
        await process_job(notify.payload)
```

Backoff resets to `backoff_initial` only after:

- receiving a notification, or
- remaining connected for at least `backoff_reset_after` seconds.

This ensures that a connection which succeeds briefly and immediately drops during `notifies()` still backs off rather
than spinning in a tight reconnect loop.

!!! tip "Detecting Half-Open TCP Connections"
    Operating system TCP keepalive defaults can take hours to notice a silently dropped network peer. Pass libpq
    keepalive parameters to `Postgres` so dead listener connections are detected and reconnected quickly:

    ```python
    pg = Postgres(
        "postgres",
        "password",
        "localhost",
        database="mydb",
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )
    ```
