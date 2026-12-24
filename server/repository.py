"""Todas as queries do hub: agentes, projetos, acessos, threads, mensagens e busca de memoria.
Usado tanto pelo MCP server quanto pelo dashboard (ambos assincronos, via server/db.py)."""
from __future__ import annotations

from typing import Any

import json

from server.db import Database, search_terms

MSG_TYPES = (
    "problem",
    "analysis",
    "cross_repo_finding",
    "action",
    "resolution_check",
    "resolved",
    "thanks",
    "note",
    "cancelled",
)


class NotFoundError(Exception):
    pass


def _row(record: dict[str, Any] | None) -> dict[str, Any] | None:
    return dict(record) if record is not None else None


def _rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(r) for r in records]


# ----------------------------------------------------------------- perfis --

async def list_profiles(pool: Database) -> list[dict[str, Any]]:
    rows = await pool.fetch("SELECT * FROM profiles ORDER BY name COLLATE alphabetical")
    return _rows(rows)


async def get_profile(pool: Database, profile_id: int) -> dict[str, Any]:
    row = await pool.fetchrow("SELECT * FROM profiles WHERE id = ?1", profile_id)
    if row is None:
        raise NotFoundError(f"Perfil {profile_id} nao encontrado")
    return _row(row)


async def create_profile(pool: Database, name: str, traits: str = "") -> dict[str, Any]:
    row = await pool.fetchrow(
        "INSERT INTO profiles (name, traits) VALUES (?1, ?2) RETURNING *",
        name, traits,
    )
    return _row(row)


async def update_profile(pool: Database, profile_id: int, name: str, traits: str) -> dict[str, Any]:
    row = await pool.fetchrow(
        "UPDATE profiles SET name = ?1, traits = ?2, updated_at = now() WHERE id = ?3 RETURNING *",
        name, traits, profile_id,
    )
    if row is None:
        raise NotFoundError(f"Perfil {profile_id} nao encontrado")
    return _row(row)


async def delete_profile(pool: Database, profile_id: int) -> None:
    await pool.execute("DELETE FROM profiles WHERE id = ?1", profile_id)


# ---------------------------------------------------------------- agentes --

async def list_agents(pool: Database) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT a.*, p.name AS profile_name
        FROM agents a
        LEFT JOIN profiles p ON p.id = a.profile_id
        ORDER BY a.code
        """
    )
    return _rows(rows)


async def get_agent(pool: Database, code: str) -> dict[str, Any]:
    row = await pool.fetchrow("SELECT * FROM agents WHERE code = ?1", code)
    if row is None:
        raise NotFoundError(f"Agente '{code}' nao cadastrado")
    return _row(row)


async def upsert_agent(
    pool: Database,
    code: str,
    display_name: str,
    description: str = "",
    color: str = "#6c8bff",
    profile_id: int | None = None,
    model: str | None = None,
    provider: str = "anthropic",
    cli_path: str | None = None,
    transport: str | None = None,
    use_connectors: bool | None = None,
    keep_open: bool | None = None,
) -> dict[str, Any]:
    row = await pool.fetchrow(
        """
        INSERT INTO agents (code, display_name, description, color, profile_id, model, provider, cli_path, transport, use_connectors, keep_open)
        VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, coalesce(?10, TRUE), coalesce(?11, TRUE))
        ON CONFLICT (code) DO UPDATE
            SET display_name = EXCLUDED.display_name,
                description = EXCLUDED.description,
                color = EXCLUDED.color,
                profile_id = EXCLUDED.profile_id,
                model = EXCLUDED.model,
                provider = EXCLUDED.provider,
                cli_path = EXCLUDED.cli_path,
                transport = EXCLUDED.transport,
                use_connectors = coalesce(?10, agents.use_connectors),
                keep_open = coalesce(?11, agents.keep_open),
                updated_at = now()
        RETURNING *
        """,
        code, display_name, description, color, profile_id, model or None,
        provider or "anthropic", cli_path or None, transport or None, use_connectors, keep_open,
    )
    return _row(row)


async def performance(pool: Database, days: int) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """SELECT a.code, a.display_name, count(*) AS runs, count(*) FILTER (WHERE m.warm) AS warm_runs,
                  median(m.reply_s) FILTER (WHERE m.warm) AS warm_reply_s,
                  median(m.reply_s) FILTER (WHERE NOT m.warm) AS cold_reply_s,
                  median(m.total_s) AS total_s,
                  sum(m.tools_s) / nullif(sum(m.total_s), 0) AS tools_share
           FROM run_metrics m JOIN agents a ON a.id = m.agent_id
           WHERE m.created_at > ago(?1 * 86400)
           GROUP BY a.code, a.display_name ORDER BY a.display_name COLLATE alphabetical""", days)
    return _rows(rows)


async def set_stop_strength(pool: Database, code: str, value: int) -> None:
    if not await pool.execute("UPDATE agents SET stop_strength = ?2 WHERE code = ?1", code, value):
        raise NotFoundError(f"Agente '{code}' nao cadastrado")


async def list_area_cases(pool: Database, hub_project_id: int) -> list[dict[str, Any]]:
    """Mensagens de teste do projeto e o agente responsavel por cada uma."""
    rows = await pool.fetch(
        """SELECT c.text, a.code AS owner FROM area_test_cases c JOIN agents a ON a.id = c.agent_id
           WHERE c.hub_project_id = ?1 ORDER BY c.id""",
        hub_project_id,
    )
    return _rows(rows)


async def save_area_cases(pool: Database, hub_project_id: int, cases: list[dict[str, Any]]) -> None:
    """Substitui as mensagens de teste do projeto."""
    async with pool.transaction() as conn:
        await conn.execute("DELETE FROM area_test_cases WHERE hub_project_id = ?1", hub_project_id)
        for c in cases:
            await conn.execute(
                "INSERT INTO area_test_cases (hub_project_id, agent_id, text) "
                "SELECT ?1, id, ?3 FROM agents WHERE code = ?2",
                hub_project_id, c["owner"], c["text"],
            )


async def delete_agent(pool: Database, code: str) -> None:
    await pool.execute("DELETE FROM agents WHERE code = ?1", code)


# ------------------------------------------------------------- perfil humano --

async def get_human_profile(pool: Database) -> dict[str, Any]:
    row = await pool.fetchrow("SELECT * FROM human_profile WHERE id = 1")
    return _row(row)


async def set_human_profile(pool: Database, display_name: str, color: str) -> dict[str, Any]:
    row = await pool.fetchrow(
        """
        UPDATE human_profile SET display_name = ?1, color = ?2 WHERE id = 1
        RETURNING *
        """,
        display_name, color,
    )
    return _row(row)


# ---------------------------------------------------------------- projetos --

async def list_projects(pool: Database) -> list[dict[str, Any]]:
    """Camadas (API, App...) com o nome do projeto do hub a que pertencem."""
    rows = await pool.fetch(
        """SELECT p.*, hp.name AS hub_project_name
           FROM projects p LEFT JOIN hub_projects hp ON hp.id = p.hub_project_id
           ORDER BY hp.name COLLATE alphabetical NULLS LAST, p.code"""
    )
    return _rows(rows)


# ------------------------------------------------------------ projetos do hub --
# "Projeto" (ex: Loja) agrupa camadas e conversas; a tabela projects guarda as camadas.

async def list_hub_projects(pool: Database) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """SELECT hp.id, hp.name, hp.description,
                  (SELECT COUNT(*) FROM projects p WHERE p.hub_project_id = hp.id) AS layers,
                  (SELECT COUNT(*) FROM threads t WHERE t.hub_project_id = hp.id) AS threads
           FROM hub_projects hp ORDER BY hp.name COLLATE alphabetical"""
    )
    return _rows(rows)


async def ensure_hub_project(pool: Database, name: str) -> int | None:
    """Id do projeto com esse nome, criando se nao existir. Nome vazio = sem projeto."""
    name = (name or "").strip()
    if not name:
        return None
    return await pool.fetchval(
        """INSERT INTO hub_projects (name) VALUES (?1)
           ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id""",
        name,
    )


async def get_hub_project(pool: Database, hub_project_id: int) -> dict[str, Any]:
    row = await pool.fetchrow("SELECT * FROM hub_projects WHERE id = ?1", hub_project_id)
    if row is None:
        raise NotFoundError(f"Projeto {hub_project_id} nao encontrado")
    return _row(row)


async def create_hub_project(pool: Database, name: str, description: str = "") -> dict[str, Any]:
    row = await pool.fetchrow(
        "INSERT INTO hub_projects (name, description) VALUES (?1, ?2) RETURNING *",
        name.strip(), description.strip(),
    )
    return _row(row)


async def update_hub_project(
    pool: Database, hub_project_id: int, name: str, description: str = ""
) -> dict[str, Any]:
    """Atualiza nome/descricao. Renomear muda o codigo das camadas (PROJETO-CAMADA) junto."""
    async with pool.transaction() as conn:
        row = await conn.fetchrow(
            "UPDATE hub_projects SET name = ?2, description = ?3 WHERE id = ?1 RETURNING *",
            hub_project_id, name.strip(), description.strip(),
        )
        if row is None:
            raise NotFoundError(f"Projeto {hub_project_id} nao encontrado")
        layers = await conn.fetch(
            "SELECT id, display_name FROM projects WHERE hub_project_id = ?1", hub_project_id
        )
        for layer in layers:
            await conn.execute(
                "UPDATE projects SET code = ?2 WHERE id = ?1",
                layer["id"], layer_code(name, layer["display_name"]),
            )
    return _row(row)


async def delete_hub_project(pool: Database, hub_project_id: int) -> None:
    await pool.execute("DELETE FROM hub_projects WHERE id = ?1", hub_project_id)


async def drop_empty_hub_projects(pool: Database) -> None:
    """Remove projetos sem camada e sem conversa."""
    await pool.execute(
        """DELETE FROM hub_projects hp
           WHERE NOT EXISTS (SELECT 1 FROM projects p WHERE p.hub_project_id = hp.id)
             AND NOT EXISTS (SELECT 1 FROM threads t WHERE t.hub_project_id = hp.id)"""
    )


async def project_members(pool: Database, hub_project_id: int) -> list[dict[str, Any]]:
    """Agentes com vinculo a alguma camada do projeto (quem participa das conversas dele)."""
    rows = await pool.fetch(
        """SELECT a.code, a.display_name, a.description, pr.name AS profile_name,
                  max(ap.access = 'rw') AS writes
           FROM agent_project_access ap
           JOIN agents a ON a.id = ap.agent_id
           JOIN projects p ON p.id = ap.project_id
           LEFT JOIN profiles pr ON pr.id = a.profile_id
           WHERE p.hub_project_id = ?1 AND a.is_active
           GROUP BY a.id
           ORDER BY a.display_name COLLATE alphabetical""",
        hub_project_id,
    )
    return _rows(rows)


async def thread_hub_project(pool: Database, thread_id: int) -> int | None:
    return await pool.fetchval("SELECT hub_project_id FROM threads WHERE id = ?1", thread_id)


async def get_project(pool: Database, code: str) -> dict[str, Any]:
    row = await pool.fetchrow("SELECT * FROM projects WHERE code = ?1", code)
    if row is None:
        raise NotFoundError(f"Projeto '{code}' nao cadastrado")
    return _row(row)


async def upsert_project(
    pool: Database, code: str, display_name: str, path: str, description: str = "",
    hub_project_id: int | None = None,
) -> dict[str, Any]:
    row = await pool.fetchrow(
        """
        INSERT INTO projects (code, display_name, path, description, hub_project_id)
        VALUES (?1, ?2, ?3, ?4, ?5)
        ON CONFLICT (code) DO UPDATE
            SET display_name = EXCLUDED.display_name,
                path = EXCLUDED.path,
                description = EXCLUDED.description,
                hub_project_id = COALESCE(EXCLUDED.hub_project_id, projects.hub_project_id)
        RETURNING *
        """,
        code, display_name, path, description, hub_project_id,
    )
    return _row(row)


def layer_code(project_name: str, layer_name: str) -> str:
    """Codigo da camada gerado de projeto + camada: 'Loja' + 'Backend' -> 'LOJA-BACKEND'.
    Se o nome da camada ja comeca com o projeto ('LOJA_API'), nao repete: 'LOJA-API'."""
    import re
    import unicodedata

    def norm(text: str) -> str:
        text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
        return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_")

    proj, layer = norm(project_name), norm(layer_name)
    if proj and layer.startswith(proj + "_"):
        layer = layer[len(proj) + 1:]
    return f"{proj}-{layer}" if proj and layer else (proj or layer)


async def rename_project_code(pool: Database, old: str, new: str) -> None:
    """Troca o codigo da camada. Vinculos de acesso usam o id, entao nada quebra."""
    await pool.execute("UPDATE projects SET code = ?2 WHERE code = ?1", old, new)


async def delete_project(pool: Database, code: str) -> None:
    await pool.execute("DELETE FROM projects WHERE code = ?1", code)


# ------------------------------------------------------------------ acesso --

async def set_access(pool: Database, agent_code: str, project_code: str, access: str) -> None:
    if access not in ("rw", "ro"):
        raise ValueError("access deve ser 'rw' ou 'ro'")
    agent = await get_agent(pool, agent_code)
    project = await get_project(pool, project_code)
    await pool.execute(
        """
        INSERT INTO agent_project_access (agent_id, project_id, access)
        VALUES (?1, ?2, ?3)
        ON CONFLICT (agent_id, project_id) DO UPDATE SET access = EXCLUDED.access
        """,
        agent["id"], project["id"], access,
    )


async def delete_access(pool: Database, agent_code: str, project_code: str) -> None:
    agent = await get_agent(pool, agent_code)
    project = await get_project(pool, project_code)
    await pool.execute(
        "DELETE FROM agent_project_access WHERE agent_id = ?1 AND project_id = ?2",
        agent["id"], project["id"],
    )


async def list_access(pool: Database) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT a.code AS agent_code, a.display_name AS agent_name,
               p.code AS project_code, p.display_name AS project_name,
               p.hub_project_id, hp.name AS hub_project_name,
               ap.access
        FROM agent_project_access ap
        JOIN agents a ON a.id = ap.agent_id
        JOIN projects p ON p.id = ap.project_id
        LEFT JOIN hub_projects hp ON hp.id = p.hub_project_id
        ORDER BY a.code, hp.name COLLATE alphabetical NULLS LAST, p.code
        """
    )
    return _rows(rows)


async def get_accessible_projects(
    pool: Database, agent_code: str, hub_project_id: int | None = None
) -> list[dict[str, Any]]:
    """Inclui owner_agent_code: o codigo do agente com acesso 'rw' aquele projeto (quem e
    o responsavel por ele), para quem chamar whoami() saber para quem enderecar
    post_message sem precisar adivinhar."""
    rows = await pool.fetch(
        """
        SELECT p.code, p.display_name, p.path, p.description, ap.access,
               owner.code AS owner_agent_code, p.hub_project_id, hp.name AS hub_project_name
        FROM agent_project_access ap
        JOIN projects p ON p.id = ap.project_id
        LEFT JOIN hub_projects hp ON hp.id = p.hub_project_id
        JOIN agents a ON a.id = ap.agent_id
        LEFT JOIN agent_project_access owner_ap
               ON owner_ap.project_id = p.id AND owner_ap.access = 'rw'
        LEFT JOIN agents owner ON owner.id = owner_ap.agent_id
        WHERE a.code = ?1 AND (?2 IS NULL OR p.hub_project_id = ?2)
        ORDER BY ap.access, p.code
        """,
        agent_code, hub_project_id,
    )
    return _rows(rows)


# ----------------------------------------------------------------- threads --

async def create_thread(
    pool: Database,
    title: str,
    opened_by_agent_code: str | None = None,
    category: str = "Geral",
    hub_project_id: int | None = None,
) -> dict[str, Any]:
    agent_id = None
    if opened_by_agent_code:
        agent_id = (await get_agent(pool, opened_by_agent_code))["id"]
    row = await pool.fetchrow(
        "INSERT INTO threads (title, category, opened_by_agent_id, hub_project_id) "
        "VALUES (?1, ?2, ?3, ?4) RETURNING *",
        title, category, agent_id, hub_project_id,
    )
    return _row(row)


async def get_thread(pool: Database, thread_id: int) -> dict[str, Any]:
    thread = await pool.fetchrow("SELECT * FROM threads WHERE id = ?1", thread_id)
    if thread is None:
        raise NotFoundError(f"Thread {thread_id} nao encontrada")
    paged = await get_thread_messages(pool, thread_id, limit=50)
    result = _row(thread)
    result["messages"] = paged["messages"]
    result["has_more"] = paged["has_more"]
    return result


async def get_thread_messages(
    pool: Database, thread_id: int, before_id: int | None = None, limit: int = 50
) -> dict[str, Any]:
    """Retorna mensagens de uma thread com paginacao por cursor (before_id).
    has_more=True indica que ainda existem mensagens mais antigas nao retornadas."""
    q_base = """
        SELECT m.*, sa.code AS sender_agent_code, sa.display_name AS sender_agent_name,
               ta.code AS target_agent_code, ta.display_name AS target_agent_name
        FROM messages m
        LEFT JOIN agents sa ON sa.id = m.sender_agent_id
        LEFT JOIN agents ta ON ta.id = m.target_agent_id
        WHERE m.thread_id = ?1
    """
    fetch_limit = limit + 1
    if before_id is not None:
        rows = await pool.fetch(
            q_base + " AND m.id < ?2 ORDER BY m.id DESC LIMIT ?3",
            thread_id, before_id, fetch_limit,
        )
    else:
        rows = await pool.fetch(
            q_base + " ORDER BY m.id DESC LIMIT ?2",
            thread_id, fetch_limit,
        )
    has_more = len(rows) > limit
    messages = list(reversed(_rows(rows[:limit])))
    return {"messages": messages, "has_more": has_more}


async def list_threads(
    pool: Database, status: str | None = None, hub_project_id: int | None = None
) -> list[dict[str, Any]]:
    """hub_project_id: so as conversas daquele projeto (None = todas)."""
    rows = await pool.fetch(
        """SELECT * FROM threads
           WHERE (?1 IS NULL OR status = ?1)
             AND (?2 IS NULL OR hub_project_id = ?2)
           ORDER BY updated_at DESC""",
        status, hub_project_id,
    )
    return _rows(rows)


async def conversation_graph(pool: Database, hub_project_id: int | None = None) -> dict[str, Any]:
    """Dados do grafo lateral: conversas e quem falou em cada uma (com contagem).
    Ignora duplicatas ocultas e avisos internos do hub, que nao sao conversa."""
    threads = await pool.fetch(
        """
        SELECT t.id, t.title, t.category, t.status, t.updated_at,
               COUNT(m.id) FILTER (WHERE m.id IS NOT NULL) AS messages
        FROM threads t
        LEFT JOIN messages m ON m.thread_id = t.id
             AND NOT COALESCE(m.metadata->>'hidden_duplicate', FALSE)
             AND m.content NOT LIKE '[hub]%' AND m.content NOT LIKE '[execucao automatica]%'
        WHERE (?1 IS NULL OR t.hub_project_id = ?1)
        GROUP BY t.id
        ORDER BY t.updated_at DESC
        """,
        hub_project_id,
    )
    links = await pool.fetch(
        """
        SELECT m.thread_id, CASE WHEN m.sender_type = 'human' THEN '__human__' ELSE a.code END AS who,
               COUNT(*) AS messages
        FROM messages m
        JOIN threads t ON t.id = m.thread_id
        LEFT JOIN agents a ON a.id = m.sender_agent_id
        WHERE (?1 IS NULL OR t.hub_project_id = ?1)
          AND NOT COALESCE(m.metadata->>'hidden_duplicate', FALSE)
          AND m.content NOT LIKE '[hub]%' AND m.content NOT LIKE '[execucao automatica]%'
          AND (m.sender_type = 'human' OR a.code IS NOT NULL)
        GROUP BY m.thread_id, who
        """,
        hub_project_id,
    )
    return {"threads": _rows(threads), "links": _rows(links)}


async def set_thread_status(pool: Database, thread_id: int, status: str) -> None:
    await pool.execute(
        "UPDATE threads SET status = ?1, updated_at = now() WHERE id = ?2", status, thread_id
    )


async def delete_messages(pool: Database, thread_id: int, message_ids: list[int]) -> int:
    return await pool.execute(
        "DELETE FROM messages WHERE thread_id = ?1 AND id IN (SELECT value FROM json_each(?2))",
        thread_id, message_ids,
    )


async def delete_thread(pool: Database, thread_id: int) -> None:
    # ON DELETE CASCADE em messages.thread_id ja cuida de apagar as mensagens junto.
    if not await pool.execute("DELETE FROM threads WHERE id = ?1", thread_id):
        raise NotFoundError(f"Thread {thread_id} nao encontrada")


# ---------------------------------------------------------------- messages --

async def post_message(
    pool: Database,
    thread_id: int,
    sender_type: str,
    msg_type: str,
    content: str,
    sender_agent_code: str | None = None,
    target_agent_code: str | None = None,
    notify_target: bool = True,
    technical_detail: str | None = None,
    metadata: dict | None = None,
) -> dict[str, Any]:
    if msg_type not in MSG_TYPES:
        raise ValueError(f"msg_type invalido: {msg_type}. Use um de {MSG_TYPES}")
    if notify_target and not target_agent_code:
        raise ValueError(
            "notify_target=True requer target_agent_code: sem destinatario a mensagem nao "
            "aparece na inbox de ninguem e fica perdida. Chame whoami() para descobrir o "
            "owner_agent_code do projeto correspondente, ou use notify_target=False para "
            "uma nota sem destinatario especifico."
        )
    sender_agent_id = (await get_agent(pool, sender_agent_code))["id"] if sender_agent_code else None
    target_agent_id = (await get_agent(pool, target_agent_code))["id"] if target_agent_code else None

    row = await pool.fetchrow(
        """
        INSERT INTO messages
            (thread_id, sender_type, sender_agent_id, target_agent_id,
             notify_target, msg_type, content, technical_detail, metadata)
        VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)
        RETURNING *
        """,
        thread_id, sender_type, sender_agent_id, target_agent_id,
        notify_target, msg_type, content, technical_detail, metadata or {},
    )
    if msg_type == "resolved":
        # Uma thread = um problema: "resolved" fecha a thread.
        await pool.execute(
            "UPDATE threads SET status = 'resolved', updated_at = now() WHERE id = ?1", thread_id
        )
    else:
        await pool.execute("UPDATE threads SET updated_at = now() WHERE id = ?1", thread_id)
    return _row(row)


async def react(pool: Database, message_id: int, who: str, emoji: str | None) -> dict[str, Any]:
    """Reacao de um agente (codigo) ou do humano (HUMAN): uma por pessoa; None tira."""
    row = await pool.fetchrow(
        "UPDATE messages SET metadata = json_patch(metadata, ?1) WHERE id = ?2 RETURNING id, thread_id, metadata",
        json.dumps({"reactions": {who: emoji}}), message_id,
    )
    if row is None:
        raise NotFoundError(f"Mensagem {message_id} nao encontrada")
    return {"id": row["id"], "thread_id": row["thread_id"], "reactions": row["metadata"].get("reactions") or {}}


async def update_message_content(pool: Database, msg_id: int, content: str) -> None:
    await pool.execute(
        "UPDATE messages SET content = ?1 WHERE id = ?2",
        content, msg_id,
    )


async def cancel_thread(
    pool: Database,
    thread_id: int,
    reason: str,
    by_agent_code: str,
    target_agent_code: str | None = None,
) -> dict[str, Any]:
    """Registra que a colaboracao nesta thread foi interrompida (ex: humano nao concordou
    com a analise ou pediu para parar) e fecha a thread, para nenhum dos dois agentes
    continuar atuando nela."""
    message = await post_message(
        pool,
        thread_id=thread_id,
        sender_type="agent",
        sender_agent_code=by_agent_code,
        target_agent_code=target_agent_code,
        msg_type="cancelled",
        content=reason,
        notify_target=True,
    )
    await set_thread_status(pool, thread_id, "closed")
    return message


async def get_inbox(pool: Database, agent_code: str) -> list[dict[str, Any]]:
    """Mensagens ainda nao entregues, endereçadas a este agente (usado pelo hook e por get_inbox tool)."""
    agent = await get_agent(pool, agent_code)
    rows = await pool.fetch(
        """
        SELECT m.*, sa.code AS sender_agent_code, t.title AS thread_title
        FROM messages m
        JOIN threads t ON t.id = m.thread_id
        LEFT JOIN agents sa ON sa.id = m.sender_agent_id
        WHERE m.target_agent_id = ?1 AND m.notify_target = TRUE AND m.delivered_at IS NULL
        ORDER BY m.id
        """,
        agent["id"],
    )
    return _rows(rows)


async def mark_delivered(pool: Database, message_ids: list[int]) -> None:
    if not message_ids:
        return
    await pool.execute(
        "UPDATE messages SET delivered_at = now() WHERE id IN (SELECT value FROM json_each(?1))", message_ids
    )


async def mark_read(pool: Database, message_id: int) -> None:
    await pool.execute("UPDATE messages SET read_at = now() WHERE id = ?1", message_id)


async def get_message(pool: Database, message_id: int) -> dict[str, Any] | None:
    """Busca uma mensagem ja enriquecida com sender_agent_code/target_agent_code/
    thread_title, como o WebSocket precisa para o dashboard mostrar o nome do agente."""
    row = await pool.fetchrow(
        """
        SELECT m.*, sa.code AS sender_agent_code, sa.display_name AS sender_agent_name,
               ta.code AS target_agent_code, ta.display_name AS target_agent_name,
               t.title AS thread_title, t.hub_project_id
        FROM messages m
        JOIN threads t ON t.id = m.thread_id
        LEFT JOIN agents sa ON sa.id = m.sender_agent_id
        LEFT JOIN agents ta ON ta.id = m.target_agent_id
        WHERE m.id = ?1
        """,
        message_id,
    )
    return _row(row)


async def recent_messages(pool: Database, limit: int = 100) -> list[dict[str, Any]]:
    rows = await pool.fetch(
        """
        SELECT m.*, sa.code AS sender_agent_code, sa.display_name AS sender_agent_name,
               ta.code AS target_agent_code, ta.display_name AS target_agent_name,
               t.title AS thread_title
        FROM messages m
        JOIN threads t ON t.id = m.thread_id
        LEFT JOIN agents sa ON sa.id = m.sender_agent_id
        LEFT JOIN agents ta ON ta.id = m.target_agent_id
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT ?1
        """,
        limit,
    )
    return list(reversed(_rows(rows)))


async def list_provider_configs(pool: Database) -> list[dict[str, Any]]:
    rows = await pool.fetch("SELECT * FROM provider_configs ORDER BY provider")
    return [_row(r) for r in rows]


async def upsert_provider_config(
    pool: Database,
    provider: str,
    enabled: bool,
    cli_path: str | None = None,
) -> dict[str, Any]:
    row = await pool.fetchrow(
        """
        INSERT INTO provider_configs (provider, enabled, cli_path)
        VALUES (?1, ?2, ?3)
        ON CONFLICT (provider) DO UPDATE
            SET enabled    = EXCLUDED.enabled,
                cli_path   = EXCLUDED.cli_path,
                updated_at = now()
        RETURNING *
        """,
        provider, enabled, cli_path or None,
    )
    return _row(row)


async def search_memory(
    pool: Database, query: str, limit: int = 20, hub_project_id: int | None = None
) -> list[dict[str, Any]]:
    """Mensagens com todas as palavras; se nenhuma tiver todas, as mais parecidas."""
    terms = search_terms(query)
    for joiner in (" AND ", " OR ") if terms else ():
        rows = await pool.fetch(
            """
            SELECT m.*, sa.code AS sender_agent_code, sa.display_name AS sender_agent_name,
                   ta.code AS target_agent_code, ta.display_name AS target_agent_name,
                   t.title AS thread_title, t.status AS thread_status, s.rank
            FROM messages_search s
            JOIN messages m ON m.id = s.rowid
            JOIN threads t ON t.id = m.thread_id
            LEFT JOIN agents sa ON sa.id = m.sender_agent_id
            LEFT JOIN agents ta ON ta.id = m.target_agent_id
            WHERE messages_search MATCH ?1 AND (?3 IS NULL OR t.hub_project_id = ?3)
            ORDER BY s.rank, m.id DESC
            LIMIT ?2
            """,
            joiner.join(terms), limit, hub_project_id,
        )
        if rows:
            return _rows(rows)
    return []
