"""Connection pool. Connections are in autocommit mode, so every transaction
in this codebase is an explicit `with conn.transaction():` block: you can see
exactly where it starts and ends."""
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            config.database_url(),
            min_size=1,
            max_size=config.pool_max(),
            kwargs={"autocommit": True, "row_factory": dict_row},
            open=True,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def connection():
    return get_pool().connection()
