"""MCP server (stdio) usado por cada sessao do Claude Code para colaborar com os outros
agentes: mensagens identificadas, memoria pesquisavel e leitura (somente leitura, pois nao
existe nenhuma tool de escrita aqui) dos projetos configurados no hub.

Identidade do agente: lida de um arquivo ".agent_hub.json" no diretorio do projeto onde o
Claude Code foi iniciado (fallback: variavel de ambiente AGENT_HUB_AGENT_CODE). Isso evita
que o proprio modelo possa "se passar" por outro agente ao chamar post_message.
"""
from __future__ import annotations

import json
import re
import os
import sys
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

# O script e executado a partir da pasta do projeto, entao a raiz do hub precisa
# entrar no sys.path para "from server import ..." funcionar.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.fastmcp import FastMCP

from server import repository as repo
from server.db import get_pool

IGNORED_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", "target", ".idea", ".vscode", ".pytest_cache",
}
MAX_FILE_BYTES = 200_000
MAX_LIST_ENTRIES = 500

mcp = FastMCP("agent-hub")


def _load_agent_code() -> str:
    cfg_file = Path.cwd() / ".agent_hub.json"
    if cfg_file.exists():
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        code = data.get("agent_code")
        if code:
            return code
    env_code = os.environ.get("AGENT_HUB_AGENT_CODE")
    if env_code:
        return env_code
    raise RuntimeError(
        "Nao foi possivel determinar o agent_code desta sessao: crie um '.agent_hub.json' "
        '(ex: {"agent_code": "IAPI"}) na raiz do projeto, ou defina AGENT_HUB_AGENT_CODE.'
    )


AGENT_CODE = _load_agent_code()


def _current_thread_id() -> int | None:
    """Thread em que o hub disparou esta execucao (injetada pelo runner)."""
    try:
        return int(os.environ.get("AGENT_HUB_THREAD_ID") or "") or None
    except ValueError:
        return None


async def _current_project(pool) -> int | None:
    """Projeto da conversa atual (as ferramentas ficam restritas a ele). None fora de uma conversa."""
    tid = _current_thread_id()
    return await repo.thread_hub_project(pool, tid) if tid else None


async def _check_same_project(pool, thread_id: int) -> None:
    current = await _current_project(pool)
    if current is None:
        return
    other = await repo.thread_hub_project(pool, thread_id)
    if other is not None and other != current:
        raise PermissionError(
            f"A thread {thread_id} e de outro projeto. Trabalhe so com as conversas do projeto atual."
        )


async def _resolve_project(pool, project_code: str) -> dict[str, Any]:
    accessible = await repo.get_accessible_projects(pool, AGENT_CODE, await _current_project(pool))
    for p in accessible:
        if p["code"] == project_code:
            return p
    raise PermissionError(
        f"Agente '{AGENT_CODE}' nao tem acesso configurado ao projeto '{project_code}'."
    )


def _safe_join(project_path: str, relative_path: str) -> Path:
    root = Path(project_path).resolve()
    target = (root / relative_path).resolve()
    if root != target and root not in target.parents:
        raise PermissionError(f"Caminho fora do projeto: {relative_path}")
    return target


# --------------------------------------------------------------------- tools --

@mcp.tool()
async def whoami() -> dict[str, Any]:
    """Identifica o agente desta sessao e lista os projetos que ele enxerga, com nivel de
    acesso e o 'owner_agent_code' de cada um (o agente responsavel, com acesso de
    escrita). Chame esta ferramenta ANTES de post_message para um outro projeto: use o
    owner_agent_code do projeto correspondente como target_agent_code — nunca adivinhe ou
    invente o codigo do outro agente, e nunca chame post_message sem target_agent_code
    quando a mensagem for endereçada a um agente especifico."""
    pool = await get_pool()
    agent = await repo.get_agent(pool, AGENT_CODE)
    projects = await repo.get_accessible_projects(pool, AGENT_CODE, await _current_project(pool))
    return {"agent": agent, "accessible_projects": projects}


@mcp.tool()
async def list_project_files(project_code: str, subpath: str = "") -> dict[str, Any]:
    """Lista arquivos de um projeto configurado no hub (proprio ou de outro agente, se houver
    acesso). Use para explorar a estrutura antes de ler um arquivo especifico com read_project_file."""
    pool = await get_pool()
    project = await _resolve_project(pool, project_code)
    base = _safe_join(project["path"], subpath)
    if not base.exists():
        raise FileNotFoundError(f"Caminho nao existe: {base}")

    root = Path(project["path"]).resolve()
    entries: list[str] = []
    truncated = False
    # os.walk (nao rglob) para podar node_modules/.git/etc ANTES de entrar neles - rglob
    # visita a arvore inteira primeiro e so filtra depois, o que pode levar minutos num
    # projeto com node_modules grande (facilmente dezenas de milhares de arquivos).
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        for filename in filenames:
            entries.append(str((Path(dirpath) / filename).relative_to(root)))
            if len(entries) >= MAX_LIST_ENTRIES:
                truncated = True
                break
        if truncated:
            break
    return {"project": project_code, "access": project["access"], "files": sorted(entries), "truncated": truncated}


@mcp.tool()
async def read_project_file(project_code: str, relative_path: str) -> dict[str, Any]:
    """Le o conteudo de um arquivo de um projeto configurado no hub (proprio ou de outro
    agente, somente leitura). Use apos localizar o arquivo com list_project_files."""
    pool = await get_pool()
    project = await _resolve_project(pool, project_code)
    file_path = _safe_join(project["path"], relative_path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Arquivo nao encontrado: {relative_path}")
    size = file_path.stat().st_size
    if size > MAX_FILE_BYTES:
        return {
            "project": project_code, "path": relative_path, "truncated": True,
            "content": file_path.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_BYTES],
            "note": f"Arquivo tem {size} bytes, conteudo truncado em {MAX_FILE_BYTES} bytes.",
        }
    return {
        "project": project_code, "path": relative_path, "truncated": False,
        "content": file_path.read_text(encoding="utf-8", errors="replace"),
    }


@mcp.tool()
async def post_message(
    content: Annotated[str, Field(max_length=3500)],
    msg_type: str,
    target_agent_code: str | None = None,
    thread_id: int | None = None,
    thread_title: str | None = None,
    thread_category: str | None = None,
    technical_detail: str | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Registra uma mensagem no hub, identificada automaticamente como vinda deste agente
    (AGENT_CODE da sessao). msg_type: problem | analysis | cross_repo_finding | action |
    resolution_check | resolved | thanks | note | cancelled. Use notify=False para
    agradecimentos/notas que nao precisam interromper o outro agente (nao aparece na
    inbox dele, mas fica na memoria/registro).

    Uma thread deve conter APENAS a resolucao de UM problema: ao enviar msg_type=
    "resolved", a thread e fechada automaticamente. Se for um problema NOVO (o humano
    nao confirmou que e continuacao de algo ja em andamento/resolvido), NAO reutilize um
    thread_id antigo - deixe thread_id=None para abrir uma thread nova, com thread_title
    (curto, o assunto do problema) e thread_category (uma categoria curta, ex: "Bug -
    Chat", "Bug - Avaliacao de Servico", "Feature", "Performance" - usada para agrupar
    threads na tela).

    `content` e a conversa (tom humano, ver protocolo). Quando enviar para outro agente
    (target_agent_code preenchido), comece o content com @NomeAgente para que a conversa
    pareça natural no chat — ex: "@NomeDoColega qual o payload do convite?" O agente sera
    notificado e vai responder na thread, como numa conversa de chat entre humanos.

    LIMITE DE TAMANHO: mantenha `content` com no maximo 800 palavras por chamada. Se
    precisar de mais, chame post_message varias vezes em sequencia — cada chamada com um
    trecho coerente (ex: "Parte 1/3: ...", "Parte 2/3: ..."). Nunca tente colocar tudo
    numa mensagem so: argumentos muito longos sao truncados pelo canal MCP antes de
    chegar ao servidor, cortando a mensagem no meio da frase sem aviso.

    `technical_detail` e onde vai o detalhe tecnico do que voce de fato fez/vai fazer -
    a mesma coisa que apareceria no seu proprio terminal: arquivos lidos/editados,
    quantas linhas mudaram, comandos rodados, trechos de diff. Preencha sempre que a
    mensagem envolver uma acao real de codigo (ex: msg_type="action" ou
    "cross_repo_finding" com evidencia de arquivo). Fica escondido por padrao no
    dashboard e aparece ao clicar na mensagem."""
    # O marcador [PASSO] nunca aparece no chat; se so havia ele, nada e publicado.
    had_pass = bool(re.search(r"\[\s*passo\s*\]", content, flags=re.IGNORECASE))
    content = re.sub(r"\[\s*passo\s*\]", "", content, flags=re.IGNORECASE).strip()
    if not content or content.upper() == "PASSO" or (had_pass and len(content) <= 80):
        return {"ok": True, "skipped": "passou a vez - nada publicado"}
    pool = await get_pool()
    if thread_id is None:
        # Herda o thread_id da execucao automatica, se houver.
        env_thread = os.environ.get("AGENT_HUB_THREAD_ID")
        if env_thread:
            try:
                thread_id = int(env_thread)
            except ValueError:
                pass
    if thread_id is not None:
        await _check_same_project(pool, thread_id)
    if thread_id is None:
        if not thread_title:
            thread_title = content[:80]
        thread = await repo.create_thread(
            pool, thread_title, opened_by_agent_code=AGENT_CODE,
            category=thread_category or "Geral",
        )
        thread_id = thread["id"]
    # Resposta a outro agente: agent_hop=1 impede um novo dispatch a partir dela.
    if target_agent_code:
        project = await repo.thread_hub_project(pool, thread_id)
        if project is not None and not await repo.get_accessible_projects(pool, target_agent_code, project):
            raise PermissionError(
                f"O agente '{target_agent_code}' nao participa do projeto desta conversa. "
                "Fale so com os colegas deste projeto (veja whoami)."
            )
    meta: dict = {}
    if os.environ.get("AGENT_HUB_IS_AGENT_REPLY") == "1":
        meta["agent_hop"] = 1
    message = await repo.post_message(
        pool,
        thread_id=thread_id,
        sender_type="agent",
        sender_agent_code=AGENT_CODE,
        target_agent_code=target_agent_code,
        msg_type=msg_type,
        content=content,
        technical_detail=technical_detail,
        notify_target=notify,
        metadata=meta or None,
    )
    return {"thread_id": thread_id, "message": message}


@mcp.tool()
async def get_inbox() -> list[dict[str, Any]]:
    """Retorna as mensagens ainda nao entregues endereçadas a este agente e marca como
    entregues (equivalente ao que o hook automatico faz a cada prompt do humano)."""
    pool = await get_pool()
    inbox = await repo.get_inbox(pool, AGENT_CODE)
    await repo.mark_delivered(pool, [m["id"] for m in inbox])
    return inbox


@mcp.tool()
async def mark_read(message_id: int) -> dict[str, str]:
    """Marca uma mensagem como lida/processada (apos analisar e agir sobre ela)."""
    pool = await get_pool()
    await repo.mark_read(pool, message_id)
    return {"status": "ok"}


@mcp.tool()
async def cancel_collaboration(
    thread_id: int, reason: str, target_agent_code: str | None = None
) -> dict[str, Any]:
    """Interrompe a colaboracao nesta thread e fecha ela. Use IMEDIATAMENTE quando o humano
    disser algo como 'nao concordo', 'pare', 'para tudo': registra o motivo (identificado
    como vindo deste agente) para o outro agente ficar sabendo, e nenhum dos dois deve
    tomar mais nenhuma acao nessa thread depois disso."""
    pool = await get_pool()
    return await repo.cancel_thread(
        pool, thread_id=thread_id, reason=reason, by_agent_code=AGENT_CODE,
        target_agent_code=target_agent_code,
    )


@mcp.tool()
async def get_thread(thread_id: int, limit: int = 25) -> dict[str, Any]:
    """Retorna a conversa de uma thread em formato enxuto (quem falou, para quem, texto),
    das mais antigas para as mais recentes. Use antes de responder para ter o contexto.
    `limit` = quantas mensagens recentes trazer (padrao 25). As mais antigas vem resumidas;
    se precisar de uma inteira, use search_memory ou peca um limit maior."""
    limit = max(1, int(limit or 25))
    pool = await get_pool()
    await _check_same_project(pool, thread_id)
    thread = await repo.get_thread(pool, thread_id)
    human = await repo.get_human_profile(pool)
    human_name = (human or {}).get("display_name") or "Humano"
    agents = {a["code"]: a["display_name"] for a in await repo.list_agents(pool)}

    # Busca folgada: duplicatas ocultas e notas internas sao descartadas abaixo.
    paged = await repo.get_thread_messages(pool, thread_id, limit=max(limit, 1) * 4)
    raw = paged["messages"]
    _SYSTEM = ("[execucao automatica]", "[hub]")

    def _meta(m: dict) -> dict:
        meta = m.get("metadata")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                return {}
        return meta if isinstance(meta, dict) else {}

    visible = [
        m for m in raw
        if not (isinstance(m.get("content"), str) and m["content"].startswith(_SYSTEM))
        and not _meta(m).get("hidden_duplicate")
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
        out.append(item)

    return {
        "thread": {k: thread.get(k) for k in ("id", "title", "status", "category")},
        "ha_mensagens_mais_antigas": bool(omitted or paged["has_more"]),
        "mensagens": out,
    }


@mcp.tool()
async def list_threads(status: str | None = None) -> list[dict[str, Any]]:
    """Lista threads de colaboracao, opcionalmente filtrando por status: open | resolved | closed."""
    pool = await get_pool()
    return await repo.list_threads(pool, status, await _current_project(pool))


@mcp.tool()
async def search_memory(query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Busca por palavras-chave na memoria (mensagens ja trocadas entre os agentes). Use quando
    o humano perguntar algo como 'ja atuamos em X', 'lembra que Y', 'busque pela memoria Z'."""
    pool = await get_pool()
    return await repo.search_memory(pool, query, limit, await _current_project(pool))


@mcp.tool()
async def register_agent(
    code: str, display_name: str, description: str = "", color: str = "#6c8bff"
) -> dict[str, Any]:
    """Cadastra ou atualiza um agente no hub (tambem disponivel pelo dashboard web).
    color e um hex (#rrggbb) usado para colorir as mensagens desse agente na tela."""
    pool = await get_pool()
    return await repo.upsert_agent(pool, code, display_name, description, color)


@mcp.tool()
async def register_project(code: str, display_name: str, path: str, description: str = "") -> dict[str, Any]:
    """Cadastra ou atualiza um projeto no hub (tambem disponivel pelo dashboard web)."""
    pool = await get_pool()
    return await repo.upsert_project(pool, code, display_name, path, description)


@mcp.tool()
async def set_project_access(agent_code: str, project_code: str, access: str) -> dict[str, str]:
    """Define o nivel de acesso ('rw' ou 'ro') de um agente a um projeto (tambem disponivel
    pelo dashboard web, na matriz de acesso)."""
    pool = await get_pool()
    await repo.set_access(pool, agent_code, project_code, access)
    return {"status": "ok"}


if __name__ == "__main__":
    mcp.run(transport="stdio")
