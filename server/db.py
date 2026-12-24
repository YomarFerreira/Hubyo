"""Banco local em um unico arquivo SQLite (ver Settings.db_path), sem servidor para instalar.

O dashboard, os MCP servers dos agentes e o hook abrem o mesmo arquivo, cada um no seu
processo: o modo WAL permite ler enquanto outro escreve, e quem escreve espera a sua vez."""
import asyncio
import json
import re
import sqlite3
import statistics
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Iterator

from server.config import ROOT, Settings, load_settings

SCHEMA_FILE = ROOT / "db" / "schema.sql"
SCHEMA_VERSION = 2            # ao mudar o schema, aumente e trate a versao antiga em _prepare
BUSY_TIMEOUT_SECONDS = 15

# O SQLite nao tem estes tipos: a conversao e pelo nome da coluna.
_DATES = {"created_at", "updated_at", "delivered_at", "read_at", "locked_at"}
_BOOLEANS = {"is_active", "notify_target", "use_connectors", "keep_open", "enabled", "warm", "writes"}
_JSON = {"metadata"}


def _stamp(moment: datetime) -> str:
    """Sempre UTC e com o mesmo tamanho, para a ordem do texto ser a ordem do tempo."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _now() -> str:
    return _stamp(datetime.now(timezone.utc))


def _ago(seconds: float) -> str:
    return _stamp(datetime.now(timezone.utc) - timedelta(seconds=seconds))


class _Median:
    def __init__(self) -> None:
        self.values: list[float] = []

    def step(self, value: float | None) -> None:
        if value is not None:
            self.values.append(value)

    def finalize(self) -> float | None:
        return statistics.median(self.values) if self.values else None


def _alphabetical(a: str, b: str) -> int:
    """Ordem alfabetica sem diferenciar maiusculas nem acentos."""
    def key(text: str) -> tuple[str, str]:
        plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
        return plain.casefold(), text
    ka, kb = key(a), key(b)
    return (ka > kb) - (ka < kb)


def _encode(value: Any) -> Any:
    if isinstance(value, datetime):
        return _stamp(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _decode(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in _BOOLEANS:
        return bool(value)
    if column in _DATES:
        return datetime.fromisoformat(value)
    if column in _JSON:
        return json.loads(value)
    return value


def _rows(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [c[0] for c in cursor.description or ()]
    return [{c: _decode(c, v) for c, v in zip(columns, row)} for row in cursor.fetchall()]


def _upgrade_from_1(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Confere de novo com a trava: outro processo pode ter atualizado enquanto este esperava.
        if conn.execute("PRAGMA user_version").fetchone()[0] == 1:
            conn.execute("ALTER TABLE agents ADD COLUMN keep_open INTEGER NOT NULL DEFAULT 1")
            conn.execute("PRAGMA user_version = 2")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _prepare(conn: sqlite3.Connection) -> None:
    """Cria as tabelas na primeira vez. Outro processo pode estar fazendo o mesmo agora."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("O banco foi criado por uma versao mais nova do Hubyo. Atualize o codigo.")
    if version == SCHEMA_VERSION:
        return
    if version == 1:
        _upgrade_from_1(conn)
        return
    conn.execute("PRAGMA journal_mode = WAL")
    schema = SCHEMA_FILE.read_text(encoding="utf-8")
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{schema}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None, check_same_thread=False)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.create_function("now", 0, _now)
        conn.create_function("ago", 1, _ago)
        conn.create_aggregate("median", 1, _Median)
        conn.create_collation("alphabetical", _alphabetical)
        _prepare(conn)
    except Exception:
        conn.close()
        raise
    return conn


class _Session:
    """Consultas com parametros ?1, ?2... Linhas vem como dict."""

    def __init__(self, db: "Database") -> None:
        self._db = db

    async def _run(self, sql: str, args: Iterable[Any]) -> tuple[list[dict[str, Any]], int]:
        def work() -> tuple[list[dict[str, Any]], int]:
            cursor = self._db.conn.execute(sql, [_encode(a) for a in args])
            return _rows(cursor), cursor.rowcount
        return await self._db.in_thread(work)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return (await self._run(sql, args))[0]

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def execute(self, sql: str, *args: Any) -> int:
        """Devolve quantas linhas foram alteradas."""
        return (await self._run(sql, args))[1]


class Database(_Session):
    """Uma conexao por processo, usada por uma unica thread para nao travar o asyncio."""

    def __init__(self, path: Path) -> None:
        super().__init__(self)
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hubyo-db")
        self._turn = asyncio.Lock()   # nada de fora entra no meio de uma transacao
        self.conn = connect(path)

    async def in_thread(self, work) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._thread, work)

    async def _run(self, sql: str, args: Iterable[Any]) -> tuple[list[dict[str, Any]], int]:
        async with self._turn:
            return await super()._run(sql, args)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Session]:
        """Tudo ou nada. Dentro do bloco use so a sessao recebida."""
        async with self._turn:
            session = _Session(self)
            await session.execute("BEGIN IMMEDIATE")
            try:
                yield session
                await session.execute("COMMIT")
            except BaseException:
                # shield: um cancelamento nao pode deixar a transacao aberta.
                await asyncio.shield(self.in_thread(self._rollback))
                raise

    def _rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    async def close(self) -> None:
        async with self._turn:
            await self.in_thread(self.conn.close)
        self._thread.shutdown(wait=False)


_pool: Database | None = None


async def get_pool(settings: Settings | None = None) -> Database:
    global _pool
    if _pool is None:
        _pool = Database((settings or load_settings()).db_path)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        db, _pool = _pool, None
        await db.close()


@contextmanager
def sync_connection(settings: Settings | None = None) -> Iterator[sqlite3.Connection]:
    """Para o hook, que e um script curto."""
    conn = connect((settings or load_settings()).db_path)
    try:
        yield conn
    finally:
        conn.close()


def search_terms(text: str) -> list[str]:
    """Termos da busca. O final das palavras longas fica livre, para 'corrigimos' achar
    'corrigido'; acentos e maiusculas o proprio indice ignora."""
    words = re.findall(r"\w+", text)
    words = [w for w in words if len(w) > 2] or words
    return [f'"{w[:max(4, len(w) - 3)] if len(w) > 4 else w}"*' for w in dict.fromkeys(words)]
