"""Conversa de uma thread no formato enxuto que os agentes leem (get_thread e prompt)."""
from __future__ import annotations

import json
from typing import Any


from server import repository as repo
from server.db import Database

_SYSTEM = ("[execucao automatica]", "[hub]")
AUTO_LOG = "[registro automático]"   # comeco do detalhe tecnico montado pelo hub
HUMAN = "__human__"


def _meta(m: dict) -> dict:
    meta = m.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            return {}
    return meta if isinstance(meta, dict) else {}


async def read(
    pool: Database, thread_id: int, limit: int = 25, *, since: int = 0, skip: set[int] = frozenset(),
) -> dict[str, Any]:
    """As ultimas `limit` mensagens, das mais antigas para as mais recentes. since: so as
    posteriores a este id; skip: ids a deixar de fora."""
    thread = await repo.get_thread(pool, thread_id)
    human = await repo.get_human_profile(pool)
    human_name = (human or {}).get("display_name") or "Humano"
    agents = {a["code"]: a["display_name"] for a in await repo.list_agents(pool)}

    # Busca folgada: duplicatas ocultas e notas internas sao descartadas abaixo.
    paged = await repo.get_thread_messages(pool, thread_id, limit=limit * 4)
    raw = paged["messages"]
    visible = [
        m for m in raw
        if not (isinstance(m.get("content"), str) and m["content"].startswith(_SYSTEM))
        and not _meta(m).get("hidden_duplicate")
        and m["id"] > since and m["id"] not in skip
    ]
    omitted = max(0, len(visible) - limit)
    visible = visible[-limit:]

    out = []
    for i, m in enumerate(visible):
        recent = i >= len(visible) - 6  # as ultimas 6 vem inteiras
        text = m.get("content") or ""
        cap = 6000 if recent else 500
        if len(text) > cap:
            text = text[:cap] + " [...]"
        if m.get("sender_type") == "human":
            sender = f"{human_name} (humano)"
            targets = _meta(m).get("all_targets") or []
            to = [agents.get(c, c) for c in targets]
        else:
            sender = m.get("sender_agent_name") or m.get("sender_agent_code") or "?"
            to = [m["target_agent_name"]] if m.get("target_agent_name") else []
        created = m.get("created_at")
        item = {
            "id": m.get("id"),
            "de": sender,
            "quando": created.astimezone().strftime("%d/%m %H:%M") if hasattr(created, "astimezone") else str(created),
            "texto": text,
        }
        if to:
            item["para"] = to
        if m.get("msg_type") and m["msg_type"] != "note":
            item["tipo"] = m["msg_type"]
        reply = _meta(m).get("reply_to")
        if isinstance(reply, dict):
            item["respondendo_a"] = {"id": reply.get("id"), "de": reply.get("de"), "trecho": reply.get("trecho")}
        # O que o colega apurou no codigo; o registro automatico do hub e so para o humano.
        detail = (m.get("technical_detail") or "").strip()
        if recent and detail and not detail.startswith((AUTO_LOG, "[mcp_")):
            item["detalhe_tecnico"] = detail[:2000] + (" [...]" if len(detail) > 2000 else "")
        reactions = _meta(m).get("reactions")
        if reactions:
            item["reacoes"] = {human_name if who == HUMAN else agents.get(who, who): emoji
                               for who, emoji in reactions.items()}
        out.append(item)

    return {
        "thread": {k: thread.get(k) for k in ("id", "title", "status", "category")},
        "ha_mensagens_mais_antigas": bool(omitted or paged["has_more"]),
        "mensagens": out,
    }
