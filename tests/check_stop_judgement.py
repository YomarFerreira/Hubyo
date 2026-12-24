"""Mede, com os modelos reais dos agentes, se eles entendem um pedido de parada.
Gasta tokens e nao escreve no chat. Rodar da raiz: python tests/check_stop_judgement.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import web_app  # noqa: F401  (carrega o .env)
from server.agent_tests import STOP_CASES
from server import autonomous_runner as runner
from server import repository as repo
from server.db import close_pool, get_pool

CASES = [(text, expected) for text, expected in STOP_CASES if expected is not None]


async def main() -> int:
    pool = await get_pool()
    by_model = {(a["provider"], a["model"]): a for a in await repo.list_agents(pool) if a["is_active"]}
    limit = asyncio.Semaphore(6)

    async def check(agent, text, expected):
        async with limit:
            return agent["model"], text, expected, await runner.asks_to_stop(pool, agent, text)

    results = await asyncio.gather(*[
        check(a, text, expected) for a in by_model.values() for text, expected in CASES])
    wrong = [r for r in results if r[2] != r[3]]
    for model, text, expected, got in wrong:
        print(f"ERROU {model}: {text!r} esperado={expected} obtido={got}")
    print(f"{len(results) - len(wrong)}/{len(results)} certas em {len(by_model)} modelo(s)")
    await close_pool()
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
