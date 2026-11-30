"""One gate for database write work that runs on the asyncio event loop.

SQLite allows one writer. Async route handlers (đặt/sửa/hủy lệnh, T+2, đổi phiên) and historical playback all run on
the same event loop and call SQLite synchronously. If one of them holds the write lock across an ``await`` while another
waits on the lock (busy_timeout blocks the whole loop), neither can progress until the timeout ends with
"database is locked". Passing that work through this gate, one unit at a time, removes the interleaving.
Synchronous routes run in worker threads, never hold the lock across an ``await`` and are not gated.
"""

import asyncio
import functools

from sqlalchemy.orm import Session

_gate: asyncio.Lock | None = None
_gate_loop: asyncio.AbstractEventLoop | None = None


def write_gate() -> asyncio.Lock:
    global _gate, _gate_loop
    loop = asyncio.get_running_loop()
    if _gate is None or _gate_loop is not loop:
        _gate, _gate_loop = asyncio.Lock(), loop
    return _gate


def serialized_writes(handler):
    """Decorator for async route handlers whose body writes to the database.

    Before leaving the gate, the request's SQLAlchemy session ends any transaction it still holds (a re-read at the
    end of a handler autobegins one, which takes the write lock for POST/PATCH/DELETE). The dependency closes that
    session only after the response, i.e. after the next request already entered the gate; it never commits, so
    ending the transaction here changes nothing but the moment the lock is released."""
    @functools.wraps(handler)
    async def wrapper(*args, **kwargs):
        async with write_gate():
            try:
                return await handler(*args, **kwargs)
            finally:
                for value in kwargs.values():
                    if isinstance(value, Session) and value.in_transaction():
                        value.rollback()
    return wrapper
