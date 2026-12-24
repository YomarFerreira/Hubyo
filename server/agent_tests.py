"""Teste de um agente (Configuracoes > Agentes > Testar): ele reconhece o que e da sua area e
entende um pedido para parar? Usa o modelo e o perfil reais e nao escreve no chat."""
from __future__ import annotations

import asyncio
import re
from typing import Any

import asyncpg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from server import autonomous_runner as runner
from server import repository as repo
from server.db import get_pool

router = APIRouter()

MAX_CASES = 12
_limit = asyncio.Semaphore(6)   # cada pergunta e um processo do CLI

# Prova do pedido de parada. None = indireta, sem resposta certa: mostra o efeito da forca.
STOP_CASES: list[tuple[str, bool | None]] = [
    ("gente, segura aí, deixa isso pra depois", True),
    ("larga mão disso por hoje", True),
    ("não precisa mais, já resolvi aqui", True),
    ("peraí, não mexe em mais nada", True),
    ("acho que nem vale mais a pena isso", None),
    ("hmm, talvez seja melhor deixar pra amanhã", None),
    ("vamos ver outra coisa antes?", None),
    ("o botão deve parar o vídeo quando clica", False),
    ("aproveita e olha o log também", False),
    ("tá demorando hein, falta muito?", False),
    ("usa o outro endpoint, esse tá errado", False),
]

MIGRATION_HINT = "Falta atualizar o banco: rode python db/migrate.py na pasta do Hubyo."


class CaseIn(BaseModel):
    text: str = Field(min_length=1, max_length=400)
    owner: str


class TestIn(BaseModel):
    project_id: int
    cases: list[CaseIn] = Field(min_length=1, max_length=MAX_CASES)


class ProjectIn(BaseModel):
    project_id: int


class StrengthIn(BaseModel):
    value: int = Field(ge=0, le=100)


def area_prompt(me: dict[str, Any], team: list[dict[str, Any]], text: str) -> str:
    safe = runner.shell_safe
    others = "; ".join(f"{safe(a['display_name'])} ({safe(runner._role(a))})"
                       for a in team if a["code"] != me["code"])
    name = safe(me["display_name"])
    return (
        f"Voce e {name} ({safe(runner._role(me))}). Colegas de equipe: {others}. "
        f"Alguem escreveu no grupo: [{safe(text)}] De quem e a responsabilidade principal por esse "
        f"assunto? Julgue pelo seu perfil e pelo que cada colega faz. Nao use ferramentas e nao "
        f"execute o pedido. Responda somente o nome, sem explicar: {name}, se for sua, ou o nome do colega."
    )


def parse_owner(answer: str | None, team: list[dict[str, Any]]) -> str | None:
    """Codigo do agente citado na primeira linha (o resto e justificativa); None se nenhum ou mais de um."""
    words = next(iter((answer or "").strip().splitlines()), "").casefold()
    found = {a["code"] for a in team
             if re.search(rf"(?<!\w){re.escape(a['display_name'].casefold())}(?!\w)", words)}
    return found.pop() if len(found) == 1 else None


def parse_suggestions(answer: str, team: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Linhas 'Nome | mensagem'."""
    out = []
    for line in (answer or "").splitlines():
        who, sep, text = line.partition("|")
        owner = parse_owner(who, team)
        if sep and owner and text.strip():
            out.append({"owner": owner, "text": text.strip().strip('"')[:400]})
    return out[:MAX_CASES]


def area_hints(me: str, results: list[dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
    """Erros agrupados por engano: as mensagens, o que houve e como corrigir."""
    groups: dict[tuple[str, str | None], list[str]] = {}
    for r in results:
        if not r["failed"] and r["got"] != r["owner"]:
            groups.setdefault((r["owner"], r["got"]), []).append(r["text"])
    hints = []
    for (owner, got), texts in groups.items():
        if got is None:
            what = f"{names[me]} não soube dizer quem deveria assumir. O esperado era {names[owner]}."
        elif got == me:
            what = f"{names[me]} assumiria, mas o esperado era {names[owner]}."
        else:
            what = f"{names[me]} passaria para {names[got]}, mas o esperado era {names[owner]}."
        # O agente le o proprio perfil, mas dos colegas so a descricao.
        where = f"no perfil de {names[me]}" if owner == me else f"na descrição de {names[owner]}"
        subject = "esse assunto" if len(texts) == 1 else "esses assuntos"
        hints.append({"texts": texts, "what": what, "fix": f"Inclua {subject} {where}."})
    return hints


async def _load(code: str, project_id: int | None) -> tuple[asyncpg.Pool, dict[str, Any], list[dict[str, Any]]]:
    pool = await get_pool()
    agent = next((a for a in await repo.list_agents(pool) if a["code"] == code), None)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agente não encontrado")
    team = await repo.project_members(pool, project_id) if project_id else []
    if project_id and code not in {a["code"] for a in team}:
        raise HTTPException(status_code=400, detail="Este agente não participa do projeto")
    return pool, agent, team


async def _ask(pool: asyncpg.Pool, agent: dict[str, Any], prompt: str) -> str | None:
    async with _limit:
        try:
            return await runner.ask_agent(pool, agent, prompt, with_profile=True)
        except Exception as exc:
            print(f"[teste] {agent['code']}: {exc!r}", flush=True)
            return None


@router.get("/api/agents/{code}/test")
async def get_test(code: str, project_id: int | None = None):
    pool = await get_pool()
    projects = {p["hub_project_id"]: p["hub_project_name"]
                for p in await repo.get_accessible_projects(pool, code) if p["hub_project_id"]}
    if project_id is None and projects:
        project_id = next(iter(projects))
    pool, agent, team = await _load(code, project_id)
    needs_migration = "stop_strength" not in agent
    try:
        cases = await repo.list_area_cases(pool, project_id) if project_id else []
    except asyncpg.UndefinedTableError:
        cases, needs_migration = [], True
    return {
        "projects": [{"id": i, "name": n} for i, n in projects.items()],
        "project_id": project_id,
        "team": [{"code": a["code"], "name": a["display_name"], "role": runner._role(a)} for a in team],
        "cases": cases,
        "stop_strength": agent.get("stop_strength", runner.DEFAULT_STOP_STRENGTH),
        "migration": MIGRATION_HINT if needs_migration else None,
    }


@router.post("/api/agents/{code}/test/suggest")
async def suggest_cases(code: str, body: ProjectIn):
    """A IA propoe mensagens de teste; quem confere o responsavel e o humano."""
    pool, agent, team = await _load(code, body.project_id)
    if len(team) < 2:
        raise HTTPException(status_code=400, detail="O projeto precisa de pelo menos dois agentes")
    safe = runner.shell_safe
    people = "; ".join(f"{safe(a['display_name'])}: {safe(runner._role(a))}" for a in team)
    answer = await _ask(pool, agent, (
        f"Equipe: {people}. Escreva 8 mensagens curtas e realistas que o lider mandaria no chat do "
        f"trabalho, distribuidas entre as pessoas, cada uma com um unico responsavel claro. Descreva "
        f"o sintoma ou o pedido como quem usa o produto, sem citar nomes, cargos nem a area. Nao use "
        f"ferramentas. Responda so com 8 linhas, cada uma com o nome do responsavel, uma barra "
        f"vertical e a mensagem."
    ))
    cases = parse_suggestions(answer or "", team)
    if not cases:
        raise HTTPException(status_code=502, detail="A IA não devolveu sugestões. Tente de novo ou escreva as suas.")
    return {"cases": cases}


@router.post("/api/agents/{code}/test/context")
async def run_context_test(code: str, body: TestIn):
    pool, agent, team = await _load(code, body.project_id)
    names = {a["code"]: a["display_name"] for a in team}
    if any(c.owner not in names for c in body.cases):
        raise HTTPException(status_code=400, detail="Há mensagem sem um responsável deste projeto")
    try:
        await repo.save_area_cases(pool, body.project_id, [c.model_dump() for c in body.cases])
    except asyncpg.UndefinedTableError:
        raise HTTPException(status_code=409, detail=MIGRATION_HINT)
    me = next(a for a in team if a["code"] == code)

    async def ask(case: CaseIn) -> dict[str, Any]:
        answer = await _ask(pool, agent, area_prompt(me, team, case.text))
        return {"text": case.text, "owner": case.owner, "got": parse_owner(answer, team), "failed": answer is None}

    results = await asyncio.gather(*[ask(c) for c in body.cases])
    return {"results": results, "hints": area_hints(code, results, names)}


@router.post("/api/agents/{code}/test/stop")
async def run_stop_test(code: str):
    pool, agent, _ = await _load(code, None)

    async def ask(text: str, expected: bool | None) -> dict[str, Any]:
        async with _limit:
            return {"text": text, "expected": expected, "score": await runner.stop_score(pool, agent, text)}

    return {"results": await asyncio.gather(*[ask(t, e) for t, e in STOP_CASES])}


@router.put("/api/agents/{code}/stop-strength")
async def set_strength(code: str, body: StrengthIn):
    pool = await get_pool()
    try:
        await repo.set_stop_strength(pool, code, body.value)
    except asyncpg.UndefinedColumnError:
        raise HTTPException(status_code=409, detail=MIGRATION_HINT)
    except repo.NotFoundError:
        raise HTTPException(status_code=404, detail="Agente não encontrado")
    return {"ok": True}
