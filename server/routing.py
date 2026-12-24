"""Descobre a quem o humano esta se dirigindo.

Direto (so essas pessoas respondem):
1. mention  — @Nome / @todos → quem foi marcado
2. name     — chamou pelo nome sem @ ("Ana, olha isso") → esse agente
   (a resposta a uma mensagem especifica e tratada em web_app.py)

Aberto (ninguem foi chamado): o texto nao e interpretado aqui. social.draw sorteia quem le e
cada agente decide se responde, passa a vez ou indica o colega responsavel pelo assunto.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# Janela em que "quem falou por ultimo" ainda e considerado o interlocutor atual.
CONTINUATION_WINDOW = timedelta(minutes=30)


def recent_speakers(history: list[dict[str, Any]]) -> set[str]:
    """Agentes que falaram desde a ultima mensagem do humano."""
    out: set[str] = set()
    for msg in reversed(history):
        if _meta(msg).get("hidden_duplicate"):
            continue
        if msg.get("sender_type") != "agent":
            break
        out.add(msg.get("sender_agent_code") or "")
    return out


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _meta(msg: dict[str, Any]) -> dict[str, Any]:
    m = msg.get("metadata") or {}
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:
            m = {}
    return m if isinstance(m, dict) else {}


def _called_by_name(content: str, agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """'Ana, ...' / 'e ai Bruno?' — nome inteiro como palavra (sem @).

    O nome no inicio (ate a 3a palavra) ou no fim da frase e o vocativo: 'Ana, confirma
    com o Bruno...' e para a Ana. Sem vocativo, qualquer nome citado conta."""
    text = _norm(content)
    words = re.findall(r"[\w@]+", text)
    found: list[tuple[dict, list[int]]] = []
    for a in agents:
        name = _norm(a.get("display_name", ""))
        if not name or not re.search(rf"(?<![\w@]){re.escape(name)}(?!\w)", text):
            continue
        name_words = name.split()
        positions = [i for i in range(len(words)) if words[i:i + len(name_words)] == name_words]
        found.append((a, positions))
    if not found:
        return []
    last = len(words) - 1
    vocative = [a for a, pos in found if any(p <= 2 or p == last for p in pos)]
    return vocative or [a for a, _ in found]


def _continuation(history: list[dict[str, Any]], agents_by_code: dict[str, dict], now: datetime) -> list[dict]:
    """Quem e o interlocutor atual? Olha a ultima mensagem visivel da thread:
    - se foi de um agente (recente) → ele;
    - se foi sua, enderecada a um unico agente que ainda nao respondeu → ele de novo."""
    for msg in reversed(history):
        meta = _meta(msg)
        if meta.get("hidden_duplicate") or msg.get("msg_type") == "cancelled":
            continue
        created = msg.get("created_at")
        if isinstance(created, datetime):
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if now - created > CONTINUATION_WINDOW:
                return []
        if msg.get("sender_type") == "agent":
            a = agents_by_code.get(msg.get("sender_agent_code") or "")
            return [a] if a else []
        targets = meta.get("all_targets") or [c for c in [meta.get("interlocutor")] if c]
        if len(targets) == 1 and targets[0] in agents_by_code:
            return [agents_by_code[targets[0]]]
        return []
    return []


def direct_recipients(
    content: str,
    agents: list[dict[str, Any]],
    mentioned: Callable[[str, list[dict]], list[dict]],
) -> tuple[list[dict[str, Any]], str]:
    """(destinatarios, regra). Lista vazia e "open" quando ninguem foi chamado."""
    targets = mentioned(content, agents)
    if targets:
        return targets, "mention"
    named = _called_by_name(content, agents)
    return (named, "name") if named else ([], "open")


def interlocutor(
    agents: list[dict[str, Any]], history: list[dict[str, Any]], now: datetime | None = None,
) -> dict[str, Any] | None:
    """Com quem o humano estava conversando ha pouco, se com alguem."""
    cont = _continuation(history, {a["code"]: a for a in agents}, now or datetime.now(timezone.utc))
    return cont[0] if cont else None
