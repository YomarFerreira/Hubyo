"""Conversa espontanea: com o grupo parado, um agente livre pode puxar assunto.

Cada tentativa e uma execucao de IA, entao os limites sao apertados: so com o dashboard
aberto, so na conversa em que o humano falou por ultimo, poucas vezes por silencio e com
teto diario. Roda sempre com as ferramentas de escrita bloqueadas.
"""
from __future__ import annotations

import asyncio
import os
import random
from datetime import date
from typing import Any, Callable

import asyncpg

from server import autonomous_runner as runner
from server import repository as repo
from server import social

TICK_SECONDS = 60
WAIT_RANGE_SECONDS = (4 * 60, 12 * 60)
HUMAN_RECENT_SECONDS = 2 * 60 * 60   # depois disso o humano foi embora
MAX_OPENINGS_PER_SILENCE = 2         # assuntos puxados sem o humano responder
MAX_ATTEMPTS_PER_SILENCE = 3         # inclui as vezes em que o agente preferiu ficar quieto

# Conversas em que o humano mandou parar; voltam quando ele escrever de novo.
_muted: set[int] = set()
_mute_all = False

_thresholds: dict[int, tuple[int, float]] = {}   # thread -> (ultima msg visivel, silencio exigido)
_attempts: dict[int, tuple[int, int]] = {}       # thread -> (ultima msg do humano, tentativas)
_today: tuple[date, int] = (date.min, 0)

_LAST_THREAD_SQL = """
    WITH visible AS (
        SELECT m.id, m.thread_id, m.sender_type, m.sender_agent_id, m.content, m.metadata, m.created_at
        FROM agent_hub.messages m
        WHERE NOT COALESCE((m.metadata->>'hidden_duplicate')::boolean, FALSE)
          AND m.content NOT LIKE '[hub]%' AND m.content NOT LIKE '[execucao automatica]%'
    ), human AS (
        SELECT * FROM visible WHERE sender_type = 'human' ORDER BY id DESC LIMIT 1
    )
    SELECT t.id AS thread_id, t.title, t.category, t.status, t.hub_project_id,
           h.id AS human_id,
           EXTRACT(EPOCH FROM now() - h.created_at)::float AS human_idle,
           l.id AS last_id, a.code AS last_agent,
           EXTRACT(EPOCH FROM now() - l.created_at)::float AS idle,
           (SELECT COUNT(*) FROM visible v
             WHERE v.thread_id = t.id AND v.id > h.id AND v.metadata->>'social' = 'idle'
               AND v.metadata->>'agent_hop' IS NULL) AS openings
    FROM human h
    JOIN agent_hub.threads t ON t.id = h.thread_id
    JOIN LATERAL (SELECT * FROM visible v WHERE v.thread_id = t.id ORDER BY v.id DESC LIMIT 1) l ON TRUE
    LEFT JOIN agent_hub.agents a ON a.id = l.sender_agent_id
"""


def enabled() -> bool:
    return os.environ.get("IDLE_CHAT", "true").strip().lower() == "true"


def _max_per_day() -> int:
    try:
        return int(os.environ.get("IDLE_CHAT_MAX_PER_DAY", "12"))
    except ValueError:
        return 12


def mute(thread_id: int | None) -> None:
    global _mute_all
    if thread_id is None:
        _mute_all = True
    else:
        _muted.add(thread_id)


def human_spoke(thread_id: int) -> None:
    global _mute_all
    _mute_all = False
    _muted.discard(thread_id)


def is_due(row: dict[str, Any]) -> bool:
    """O silencio ja passou do tempo sorteado para esta pausa?"""
    tid, last_id, idle = row["thread_id"], row["last_id"], row["idle"]
    known = _thresholds.get(tid)
    if known is None or known[0] != last_id:
        wait = random.uniform(*WAIT_RANGE_SECONDS) * (row["openings"] + 1)
        # Silencio antigo (ex: servidor reiniciado): nao dispara na hora.
        if idle > wait:
            wait = idle + random.uniform(*WAIT_RANGE_SECONDS) / 2
        _thresholds[tid] = (last_id, wait)
        return False
    return idle >= known[1]


def allowed(row: dict[str, Any]) -> bool:
    tid = row["thread_id"]
    human_id, tries = _attempts.get(tid, (0, 0))
    return not (
        _mute_all or tid in _muted
        or row["status"] != "open" or row["hub_project_id"] is None
        or row["human_idle"] > HUMAN_RECENT_SECONDS
        or row["openings"] >= MAX_OPENINGS_PER_SILENCE
        or (human_id == row["human_id"] and tries >= MAX_ATTEMPTS_PER_SILENCE)
        or (_today[0] == date.today() and _today[1] >= _max_per_day())
        or runner.is_test_thread(row["title"], row["category"])
    )


def _register_attempt(row: dict[str, Any]) -> None:
    global _today
    tid = row["thread_id"]
    human_id, tries = _attempts.get(tid, (0, 0))
    _attempts[tid] = (row["human_id"], tries + 1 if human_id == row["human_id"] else 1)
    _thresholds[tid] = (row["last_id"], row["idle"] + random.uniform(*WAIT_RANGE_SECONDS) * 2)
    _today = (date.today(), _today[1] + 1 if _today[0] == date.today() else 1)


async def _pick_agent(pool: asyncpg.Pool, row: dict[str, Any]) -> dict[str, Any] | None:
    members = {m["code"] for m in await repo.project_members(pool, row["hub_project_id"])}
    free = [
        a for a in await repo.list_agents(pool)
        if a["code"] in members and a["is_active"] and runner.can_idle_chat(a["provider"], a["transport"])
        and social.mood_of(a["code"]) == social.FREE
    ]
    # De preferencia alguem que nao foi o ultimo a falar.
    others = [a for a in free if a["code"] != row["last_agent"]]
    return random.choice(others or free) if free else None


async def tick(pool: asyncpg.Pool, broadcast: runner.BroadcastFn) -> None:
    if runner._active_sessions:
        return
    record = await pool.fetchrow(_LAST_THREAD_SQL)
    if record is None:
        return
    row = dict(record)
    if not allowed(row) or not is_due(row):
        return
    agent = await _pick_agent(pool, row)
    if agent is None:
        return
    _register_attempt(row)
    print(f"[idle] thread={row['thread_id']}: {agent['code']} pode puxar assunto", flush=True)
    await runner.start_idle_chat(pool, agent["id"], row["thread_id"], broadcast)


async def loop(pool: asyncpg.Pool, broadcast: runner.BroadcastFn, someone_watching: Callable[[], bool]) -> None:
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            if enabled() and someone_watching():
                await tick(pool, broadcast)
        except Exception as exc:
            print(f"[idle] erro: {exc!r}", flush=True)
