"""Quais modelos de um provedor respondem agora (Configuracoes > Provedores de IA).

A lista do provedor nao basta: ela traz modelos sobrecarregados ou que a conta nao pode usar.
O resultado fica so em memoria, porque muda ao longo do dia.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any


from server import autonomous_runner as runner
from server.db import Database
from server.providers import ProviderRegistry, TransportType

OK, BUSY, NO = "ok", "busy", "no"
CONCURRENCY = 4
API_TIMEOUT, CLI_TIMEOUT = 20, 60
# Pela API cada consulta gasta poucos tokens; abrindo o CLI, milhares. Acima disto, so a pedido.
MAX_AUTO_CLI_MODELS = 3

# Cada verificacao gasta uma consulta da cota diaria de cada modelo; no plano gratuito ela e pequena.
AUTO_INTERVAL_SECONDS = 3600

_state: dict[str, dict[str, Any]] = {}
_tasks: dict[str, asyncio.Task] = {}


def _uses_api(provider: str) -> bool:
    return runner._quick_judge(provider)["transport"] == "api"


def runs_by_itself(provider: str, count: int) -> bool:
    last = _state.get(provider, {}).get("finished")
    if last is not None and time.monotonic() - last < AUTO_INTERVAL_SECONDS:
        return False
    return _uses_api(provider) or count <= MAX_AUTO_CLI_MODELS


def classify(exc: Exception) -> str:
    """BUSY: pode funcionar daqui a pouco. NO: a conta nao tem acesso ou o modelo nao existe."""
    if runner.needs_paid_plan(exc):
        return NO
    code = getattr(exc, "code", None)
    slow = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or isinstance(
        getattr(exc, "reason", None), TimeoutError)
    return BUSY if slow or code == 429 or (isinstance(code, int) and code >= 500) else NO


async def check_one(pool: Database, provider: str, model: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        if _uses_api(provider):
            adapter = ProviderRegistry.get(provider, TransportType.API)
            for attempt in (1, 2):
                try:
                    await asyncio.to_thread(adapter.execute, "Responda: ok", model, API_TIMEOUT, 64)
                    break
                except Exception as exc:
                    # O Google as vezes recusa uma chave valida e aceita em seguida.
                    if attempt == 2 or getattr(exc, "code", None) != 401:
                        raise
                    await asyncio.sleep(1)
        else:
            answer = await runner.ask_agent(
                pool, runner._quick_judge(provider, model),
                "Responda somente a letra A, sem explicar. Nao use ferramentas.", timeout=CLI_TIMEOUT)
            if runner.parse_letter(answer) is None:
                return {"status": NO, "problem": runner.distributor_problem(None, answer)}
    except Exception as exc:
        return {"status": classify(exc), "problem": runner.distributor_problem(exc)}
    return {"status": OK, "seconds": round(time.monotonic() - started, 1)}


async def _check_all(pool: Database, provider: str, models: list[str], state: dict[str, Any]) -> None:
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(model: str) -> None:
        async with gate:
            state["results"][model] = await check_one(pool, provider, model)

    try:
        await asyncio.gather(*map(one, models))
    finally:
        state["running"] = False
        state["finished"] = time.monotonic()
        state["at"] = datetime.now().strftime("%H:%M")


def start(pool: Database, provider: str, models: list[str]) -> dict[str, Any]:
    current = _state.get(provider)
    if current and current["running"]:
        return current
    state = {"running": bool(models), "total": len(models), "results": {}, "at": None}
    _state[provider] = state
    if models:
        _tasks[provider] = asyncio.create_task(_check_all(pool, provider, models, state))
    return state


def status(provider: str) -> dict[str, Any]:
    return _state.get(provider) or {"running": False, "total": 0, "results": {}, "at": None}


def forget(provider: str) -> None:
    """Chave trocada: o que valia para a anterior nao vale mais."""
    task = _tasks.pop(provider, None)
    if task:
        task.cancel()
    _state.pop(provider, None)
