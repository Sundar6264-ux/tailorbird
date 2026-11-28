"""Redis connection pool for enqueuing arq jobs from request handlers."""

from __future__ import annotations

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app import settings

class Secret:
    """A string that does not show up in logs.

    arq logs every job's arguments on both enqueue and run, via
    arq.utils.args_to_string, which calls repr() on each argument. The
    Anthropic API key is passed as a job argument, so roughly the first 46
    characters of a live key were being written into logs/worker.log on every
    run (arq truncates the line at about 60 characters), in a file that was
    also world readable.

    Wrapping it keeps the real value available to the worker while repr()
    yields a redacted placeholder. Plain attribute storage, so it pickles
    through Redis with arq's default serializer unchanged.
    """

    __slots__ = ("value",)

    def __init__(self, value: str | None):
        self.value = value

    def __repr__(self) -> str:  # what arq actually logs
        return "Secret(***)"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self.value)


def reveal(value) -> str | None:
    """Unwrap a Secret, or pass a plain value straight through.

    Tolerating both shapes matters for exactly one case: a job enqueued by the
    previous build and still sitting in Redis across the deploy carries a raw
    string, and must not break.
    """
    return value.value if isinstance(value, Secret) else value


_pool: ArqRedis | None = None


async def get_pool() -> ArqRedis:
    global _pool
    if _pool is None:
        _pool = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
