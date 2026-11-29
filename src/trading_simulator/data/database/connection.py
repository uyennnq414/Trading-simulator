import sqlite3
import time
import asyncio
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from collections.abc import Iterator
from pathlib import Path
from typing import TypeVar

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from trading_simulator.config.settings import ConfigError, get_settings


_T = TypeVar("_T")
_BUSY_RETRY_DELAYS = (0.1, 0.2, 0.4)
_FULL_TRANSACTION_RETRY = ContextVar("full_sqlite_transaction_retry", default=False)
# Set for read-only HTTP requests (GET/HEAD). Their transactions read a WAL snapshot with a plain (deferred)
# BEGIN instead of taking the write lock, so page loads never queue behind playback/matching writes.
# Explicit write units (run_idempotent_transaction & co.) still use BEGIN IMMEDIATE.
_READ_ONLY_REQUEST = ContextVar("read_only_http_request", default=False)


def mark_read_only_request(read_only: bool):
    """Return a token for reset_read_only_request(); used by the HTTP middleware."""
    return _READ_ONLY_REQUEST.set(read_only)


def reset_read_only_request(token) -> None:
    _READ_ONLY_REQUEST.reset(token)


def build_engine(database_url: str | None = None) -> Engine:
    url = database_url or get_settings().database_url
    parsed_url = make_url(url)
    if parsed_url.get_backend_name() != "sqlite":
        raise ConfigError("The demo database must use SQLite.")

    database_path = parsed_url.database
    if database_path not in (None, "", ":memory:") and not database_path.startswith("file:"):
        Path(database_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

    engine = create_engine(
        parsed_url,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        if database_path not in (None, "", ":memory:"):
            cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def serialize_sqlite_transactions(connection) -> None:
        if _READ_ONLY_REQUEST.get() and not _FULL_TRANSACTION_RETRY.get():
            connection.exec_driver_sql("BEGIN")
            return
        if _FULL_TRANSACTION_RETRY.get():
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            return
        retry_delays = (0.0, 0.1, 0.2, 0.4)
        for attempt, delay in enumerate(retry_delays):
            if delay:
                time.sleep(delay)
            try:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                error_code = getattr(exc, "sqlite_errorcode", None)
                base_code = error_code & 0xFF if error_code is not None else None
                if (
                    base_code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                    or attempt == len(retry_delays) - 1
                ):
                    raise
        raise RuntimeError("SQLite transaction begin retry loop exited unexpectedly.")

    return engine


engine = build_engine()
SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def run_idempotent_transaction(
    session: Session,
    operation: Callable[[Session], _T],
    *,
    rollback_projection: Callable[[], None] | None = None,
) -> _T:
    """Run a DB-only idempotent unit atomically; retry SQLite BUSY/LOCKED up to three times.

    The operation must be safe to execute again after rollback and must not perform network
    calls or externally visible side effects. Integrity and business errors pass through.
    """
    if session.in_transaction():
        raise ConfigError("Retryable transaction requires a clean SQLAlchemy session.")
    for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
        token = _FULL_TRANSACTION_RETRY.set(True)
        try:
            with session.begin():
                return operation(session)
        except BaseException as exc:
            session.rollback()
            if rollback_projection is not None:
                rollback_projection()
            if (
                not isinstance(exc, OperationalError)
                or not _is_retryable_sqlite_lock(exc)
                or attempt == len(_BUSY_RETRY_DELAYS)
            ):
                raise
            time.sleep(_BUSY_RETRY_DELAYS[attempt])
        finally:
            _FULL_TRANSACTION_RETRY.reset(token)
    raise RuntimeError("SQLite transaction retry loop exited unexpectedly.")


def retry_idempotent_transaction_body(session: Session, operation: Callable[[], _T]) -> _T:
    """Retry a complete idempotent operation whose body owns its begin/commit boundary."""
    if session.in_transaction():
        raise ConfigError("Retryable transaction requires a clean SQLAlchemy session.")
    for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
        token = _FULL_TRANSACTION_RETRY.set(True)
        try:
            return operation()
        except BaseException as exc:
            session.rollback()
            if (
                not isinstance(exc, OperationalError)
                or not _is_retryable_sqlite_lock(exc)
                or attempt == len(_BUSY_RETRY_DELAYS)
            ):
                raise
            time.sleep(_BUSY_RETRY_DELAYS[attempt])
        finally:
            _FULL_TRANSACTION_RETRY.reset(token)
    raise RuntimeError("SQLite transaction retry loop exited unexpectedly.")


async def run_async_idempotent_transaction(
    session: Session,
    operation: Callable[[], Awaitable[_T]],
    *,
    rollback_projection: Callable[[], Awaitable[None]] | None = None,
) -> _T:
    """Async counterpart for one retryable DB-only transaction, with rollback before retry."""
    if session.in_transaction():
        raise ConfigError("Retryable transaction requires a clean SQLAlchemy session.")
    for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
        token = _FULL_TRANSACTION_RETRY.set(True)
        try:
            with session.begin():
                return await operation()
        except BaseException as exc:
            session.rollback()
            if rollback_projection is not None:
                await rollback_projection()
            if (
                not isinstance(exc, OperationalError)
                or not _is_retryable_sqlite_lock(exc)
                or attempt == len(_BUSY_RETRY_DELAYS)
            ):
                raise
            await asyncio.sleep(_BUSY_RETRY_DELAYS[attempt])
        finally:
            _FULL_TRANSACTION_RETRY.reset(token)
    raise RuntimeError("SQLite transaction retry loop exited unexpectedly.")


async def retry_idempotent_operation(operation: Callable[[], Awaitable[_T]]) -> _T:
    """Retry a receipt-protected DB operation; its own sessions must rollback/close per attempt."""
    for attempt in range(len(_BUSY_RETRY_DELAYS) + 1):
        token = _FULL_TRANSACTION_RETRY.set(True)
        try:
            return await operation()
        except OperationalError as exc:
            if not _is_retryable_sqlite_lock(exc) or attempt == len(_BUSY_RETRY_DELAYS):
                raise
            await asyncio.sleep(_BUSY_RETRY_DELAYS[attempt])
        finally:
            _FULL_TRANSACTION_RETRY.reset(token)
    raise RuntimeError("SQLite operation retry loop exited unexpectedly.")


def _is_retryable_sqlite_lock(error: BaseException) -> bool:
    current: BaseException | None = error
    while current is not None:
        code = getattr(current, "sqlite_errorcode", None)
        if isinstance(code, int):
            base_code = code & 0xFF
            if base_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


def get_db() -> Iterator[Session]:
    session = SessionFactory()
    try:
        yield session
    finally:
        session.close()
