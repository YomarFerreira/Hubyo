"""Acesso ao Postgres: pool assincrono (asyncpg) para MCP server / dashboard,
e conexao sincrona (psycopg) para o hook, que precisa ser rapido e sem overhead de asyncio."""
import json
from contextlib import contextmanager
from typing import Iterator

import asyncpg
import psycopg
from psycopg import Connection

from server.config import Settings, load_settings

_pool: asyncpg.Pool | None = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    # jsonb como dict/list em vez de string.
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog", format="text"
    )


async def get_pool(settings: Settings | None = None) -> asyncpg.Pool:
    global _pool
    if _pool is None:
        settings = settings or load_settings()
        _pool = await asyncpg.create_pool(
            dsn=settings.dsn,
            min_size=1,
            max_size=5,
            server_settings={"search_path": "agent_hub"},
            init=_init_connection,
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@contextmanager
def sync_connection(settings: Settings | None = None) -> Iterator[Connection]:
    settings = settings or load_settings()
    conn = psycopg.connect(settings.psycopg_conninfo, autocommit=True)
    try:
        conn.execute("SET search_path TO agent_hub")
        yield conn
    finally:
        conn.close()
