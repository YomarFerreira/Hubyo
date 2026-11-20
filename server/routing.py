"""Decide quem responde a uma mensagem do humano — como num grupo de pessoas.

Ordem das regras (a primeira que decidir vence):

1. mention       — @Nome / @todos / "pessoal, ..." no inicio  → quem foi marcado
2. name          — chamou pelo nome sem @ ("Ana, olha isso") → esse agente
3. continuation  — voce estava conversando com alguem ha pouco → a mesma pessoa
4. topic         — assunto novo: agente cujo papel/projeto mais combina com o texto
5. fallback      — nada combinou: o coordenador (agente sem projeto de Escrita)

Nunca sorteia. Sem IA: so heuristica barata e deterministica.
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# Janela em que "quem falou por ultimo" ainda e considerado o interlocutor atual.
CONTINUATION_WINDOW = timedelta(minutes=30)

# Dominios: se o papel/descricao/projeto de Escrita do agente contem um gatilho,
# ele "entende" das palavras do dominio.
_DOMAINS: dict[str, tuple[set[str], set[str]]] = {
    "backend": (
        {"api", "dotnet", "backend", "csharp", "net", "servidor", "server"},
        {"api", "endpoint", "endpoints", "backend", "servidor", "server", "rota", "rotas",
         "controller", "banco", "sql", "query", "tabela", "tabelas", "migration", "payload",
         "json", "request", "response", "http", "500", "400", "401", "403", "404",
         "autenticacao", "token", "jwt", "dotnet", "csharp", "entity", "swagger", "log",
         "logs", "deploy", "webhook", "integracao", "postgres", "cache"},
    ),
    "mobile": (
        {"app", "react", "reactnative", "mobile", "flutter", "aplicativo"},
        {"app", "aplicativo", "tela", "telas", "botao", "botoes", "layout", "componente",
         "componentes", "mobile", "android", "ios", "celular", "expo", "react", "native",
         "navegacao", "push", "notificacao", "notificacoes", "build", "apk", "loja",
         "estilo", "css", "animacao", "teclado", "scroll", "modal", "icone"},
    ),
    "product": (
        {"product", "produto", "owner", "manager", "po", "negocio"},
        {"requisito", "requisitos", "prioridade", "prioridades", "historia", "historias",
         "escopo", "feature", "features", "funcionalidade", "funcionalidades", "roadmap",
         "usuario", "usuarios", "cliente", "clientes", "negocio", "regra", "regras",
         "sprint", "backlog", "produto", "ideia", "ideias", "mvp", "metrica", "metricas",
         "planejamento", "plano", "estrategia", "concorrente", "concorrentes", "lancamento",
         "jornada", "persona", "valor", "proposta"},
    ),
}

_STOPWORDS = {
    "que", "para", "com", "uma", "por", "dos", "das", "nos", "nas", "pelo", "pela",
    "mais", "como", "isso", "esse", "essa", "este", "esta", "aqui", "ali", "voce",
    "voces", "tem", "ter", "ser", "sao", "foi", "vai", "ver", "the", "and", "responsavel",
    "desenvolvedor", "desenvolvedora", "do", "da", "de",
}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9#]+", _norm(text))
    return [w for w in words if w not in _STOPWORDS and (len(w) >= 3 or w.isdigit() or w in {"po", "ui", "ux"})]


def _meta(msg: dict[str, Any]) -> dict[str, Any]:
    m = msg.get("metadata") or {}
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except Exception:
            m = {}
    return m if isinstance(m, dict) else {}


def _agent_keywords(agent: dict[str, Any], projects: list[dict[str, Any]]) -> dict[str, float]:
    """Palavra → peso. Projeto de Escrita pesa mais que descricao, que pesa mais que leitura."""
    kw: dict[str, float] = {}

    def add(words: list[str], w: float) -> None:
        for t in words:
            kw[t] = max(kw.get(t, 0.0), w)

    own = _tokens(f"{agent.get('description', '')} {agent.get('profile_name') or ''}")
    rw = [p for p in projects if p.get("access") == "rw"]
    ro = [p for p in projects if p.get("access") != "rw"]
    # Codigo "PROJETO-CAMADA": so a parte da camada indica o assunto.
    def layer(p: dict[str, Any]) -> str:
        return str(p.get("code", "")).split("-", 1)[-1]

    rw_tokens = [t for p in rw for t in _tokens(f"{layer(p)} {p.get('display_name', '')}")]

    add([t for p in ro for t in _tokens(layer(p))], 0.3)
    add(own, 1.5)
    add(rw_tokens, 2.0)

    identity = set(own) | set(rw_tokens)
    for triggers, words in _DOMAINS.values():
        if identity & triggers:
            add(list(words), 1.0)
    return kw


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
        targets = meta.get("all_targets") or []
        if len(targets) == 1 and targets[0] in agents_by_code:
            return [agents_by_code[targets[0]]]
        return []
    return []


def _by_topic(content: str, agents: list[dict], keywords: dict[str, dict[str, float]]) -> list[dict]:
    words = _tokens(content)
    if not words:
        return []
    scores = {a["code"]: sum(keywords[a["code"]].get(w, 0.0) for w in words) for a in agents}
    best = max(scores.values())
    if best < 1.0:
        return []
    leaders = [a for a in agents if scores[a["code"]] == best]
    return leaders if len(leaders) == 1 else []  # empate → deixa o fallback decidir


def _coordinator(agents: list[dict], projects_by_code: dict[str, list[dict]]) -> list[dict]:
    """Quem nao tem camada com Escrita costuma ser o coordenador."""
    no_rw = [a for a in agents if not any(p.get("access") == "rw" for p in projects_by_code.get(a["code"], []))]
    pool = no_rw or agents
    return [sorted(pool, key=lambda a: a["code"])[0]] if pool else []


def pick_recipients(
    content: str,
    agents: list[dict[str, Any]],
    projects_by_code: dict[str, list[dict[str, Any]]],
    history: list[dict[str, Any]],
    mentioned: Callable[[str, list[dict]], list[dict]],
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Retorna (destinatarios, regra_usada)."""
    if not agents:
        return [], "none"
    now = now or datetime.now(timezone.utc)

    targets = mentioned(content, agents)
    if targets:
        return targets, "mention"

    named = _called_by_name(content, agents)
    if named:
        return named, "name"

    by_code = {a["code"]: a for a in agents}
    cont = _continuation(history, by_code, now)
    if cont:
        return cont, "continuation"

    keywords = {a["code"]: _agent_keywords(a, projects_by_code.get(a["code"], [])) for a in agents}
    topic = _by_topic(content, agents, keywords)
    if topic:
        return topic, "topic"

    return _coordinator(agents, projects_by_code), "fallback"


def order_by_relevance(
    content: str, agents: list[dict[str, Any]], projects_by_code: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Ordem de fala numa rodada para varios: quem mais tem a ver com o assunto primeiro.
    Empate (ex: 'bom dia, pessoal') -> ordem aleatoria, como num grupo de verdade."""
    import random

    words = _tokens(content)
    scored = []
    for a in agents:
        kw = _agent_keywords(a, projects_by_code.get(a["code"], []))
        scored.append((sum(kw.get(w, 0.0) for w in words), random.random(), a))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [a for _, _, a in scored]
