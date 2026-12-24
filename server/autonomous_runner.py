"""Dispara o agente destinatario quando chega uma mensagem para ele.

Ativo apenas com AUTONOMOUS_MODE=true. Cada execucao roda headless
(`claude -p ... --permission-mode dontAsk`) e responde na thread via post_message.
"""
import asyncio
import contextlib
import contextvars
import functools
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable


from server import activity
from server import cli_events
from server import conversation
from server import live_agents
from server import project_scaffold as scaffold
from server import repository as repo
from server import rpc_live
from server import social as social_life
from server.db import Database
from server.providers import ProviderRegistry
from server.providers.base import CLITransport, RESTAdapter

# Workspace de cada agente (agents/<codigo>), usado como diretorio de execucao.
AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"

RUN_TIMEOUT_SECONDS = 600
MAX_CONCURRENT_DISPATCHES = int(os.environ.get("MAX_CONCURRENT_DISPATCHES", "5"))
# Resposta de quem nao tem nada a acrescentar numa rodada; nao e publicada.
PASS_TOKEN = "[PASSO]"


# [PASSO] ou [PASSO: colega], quando o assunto e de outra pessoa.
_PASS_RE = re.compile(r"\[\s*passo\s*(?::\s*([^\]]*?)\s*)?\]", re.IGNORECASE)


def strip_pass(text: str | None) -> str:
    """Remove o marcador [PASSO] de qualquer ponto do texto."""
    return _PASS_RE.sub("", text or "").strip()


def is_pass(text: str | None) -> bool:
    """True se a resposta e so o marcador [PASSO], com no maximo um comentario curto."""
    return bool(_PASS_RE.search(text or "")) and len(strip_pass(text)) <= 80


# "codigo:thread" -> colega indicado por quem passou a vez.
_handoffs: dict[str, str] = {}


def _register_pass(agent_code: str, thread_id: int, *texts: str) -> None:
    named = next((m.group(1) for text in texts for m in _PASS_RE.finditer(text or "") if m.group(1)), None)
    if named:
        _handoffs[f"{agent_code}:{thread_id}"] = named
    print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: passou a vez"
          + (f" para {named}" if named else ""), flush=True)


def take_handoff(agent_code: str, thread_id: int) -> str | None:
    """Nome do colega a quem o agente passou a vez, se passou (consome o registro)."""
    return _handoffs.pop(f"{agent_code}:{thread_id}", None)


REST_TIMEOUT_SECONDS = int(os.environ.get("DISPATCH_REST_TIMEOUT", "120"))

BroadcastFn = Callable[[dict[str, Any]], Awaitable[None]]

# True nas execucoes de papo espontaneo: ninguem pediu nada, entao erro vai so para o log.
_quiet: contextvars.ContextVar[bool] = contextvars.ContextVar("quiet", default=False)


def can_idle_chat(provider: str | None, transport: str | None) -> bool:
    """So o Claude Code CLI garante o bloqueio de escrita exigido no papo espontaneo."""
    return (provider or "anthropic") == "anthropic" and transport in (None, "", "cli")


async def start_idle_chat(pool: Database, agent_id: int, thread_id: int, broadcast: BroadcastFn) -> None:
    """Da a um agente livre a chance de puxar assunto. Nao grava mensagem de disparo."""
    await _maybe_dispatch(pool, {
        "thread_id": thread_id, "target_agent_id": agent_id, "notify_target": True,
        "sender_type": "human", "content": "",
        "metadata": {"social": {"kind": "idle", "mood": social_life.FREE}},
    }, broadcast)

_dispatch_sem: asyncio.Semaphore | None = None

# IDs de mensagens ja processadas nos ultimos 30 s (ignora NOTIFY duplicado).
_dispatched_ids: dict[int, float] = {}   # message_id -> monotonic timestamp
_DISPATCH_DEDUP_TTL = 30.0               # segundos


def _get_dispatch_sem() -> asyncio.Semaphore:
    global _dispatch_sem
    if _dispatch_sem is None:
        _dispatch_sem = asyncio.Semaphore(MAX_CONCURRENT_DISPATCHES)
    return _dispatch_sem


def _ts() -> str:
    return datetime.now().strftime("%d/%m %H:%M:%S")


async def handle_notification(pool: Database, message: dict[str, Any], broadcast: BroadcastFn) -> None:
    """Chamado a cada INSERT em messages (ver _watch_messages em web_app). Decide se deve acordar
    automaticamente o agente destinatario; nunca levanta excecao para nao derrubar o
    listener do dashboard."""
    try:
        msg_id = message.get("id")
        now = time.monotonic()
        # Limpa entradas expiradas
        expired = [k for k, ts in _dispatched_ids.items() if now - ts > _DISPATCH_DEDUP_TTL]
        for k in expired:
            del _dispatched_ids[k]
        # Descarta duplicata
        if msg_id and msg_id in _dispatched_ids:
            print(f"[{_ts()}] [dispatch] msg_id={msg_id}: duplicata ignorada", flush=True)
            return
        if msg_id:
            _dispatched_ids[msg_id] = now
        await _maybe_dispatch(pool, message, broadcast)
    except Exception as exc:  # defensivo: um erro aqui nao pode matar o listener
        print(f"[autonomous_runner] erro ao processar notificacao: {exc}")




async def _maybe_dispatch(pool: Database, message: dict[str, Any], broadcast: BroadcastFn) -> None:
    # notify_target=True + target_agent_id ja e o proprio contrato de "isso precisa
    # chegar a alguem" (post_message exige os dois juntos - ver repository.post_message).
    if not message.get("notify_target") or not message.get("target_agent_id"):
        return

    thread_id = message["thread_id"]
    target_agent_id = message["target_agent_id"]

    # Agente→agente: permitido quando notify_target=True (agente quis explicitamente
    # notificar o outro), MAS bloqueado se a mensagem ja e uma "resposta de agente"
    # (agent_hop=1 no metadata) para evitar cascata infinita A→B→A→B...
    if message.get("sender_type") == "agent":
        meta = message.get("metadata") or {}
        if isinstance(meta, str):
            try:
                import json as _json; meta = _json.loads(meta)
            except Exception:
                meta = {}
        if meta.get("agent_hop", 0) >= 1:
            print(
                f"[{_ts()}] [dispatch] thread={thread_id}: dispatch agente→agente bloqueado "
                f"(agent_hop>=1, remetente={message.get('sender_agent_code', '?')} → destinatario={target_agent_id})",
                flush=True,
            )
            return
        print(
            f"[{_ts()}] [dispatch] thread={thread_id}: dispatch agente→agente PERMITIDO "
            f"(remetente={message.get('sender_agent_code', '?')} → destinatario={target_agent_id})",
            flush=True,
        )

    social: dict | None = None
    if message.get("sender_type") == "agent" and meta.get("social") == "idle":
        social = {"kind": "idle_reply"}

    # Self-loop: agente enviando para si mesmo.
    if message.get("sender_agent_id") and message["sender_agent_id"] == target_agent_id:
        print(f"[{_ts()}] [dispatch] thread={thread_id}: self-loop bloqueado (agente enviando para si mesmo)", flush=True)
        return

    thread = await pool.fetchrow(
        """SELECT t.status, t.title, t.category, t.hub_project_id, hp.name AS hub_project_name
           FROM threads t LEFT JOIN hub_projects hp ON hp.id = t.hub_project_id
           WHERE t.id = ?1""",
        thread_id,
    )
    if thread is None:
        print(f"[{_ts()}] [dispatch] thread={thread_id}: nao encontrada", flush=True)
        return
    read_only = is_test_thread(thread["title"], thread["category"])

    # Thread fechada: reabre automaticamente. Fechamento manual ou por "resolved" nao
    # deve impedir que um agente receba uma mensagem explicita endereçada a ele.
    if thread["status"] == "closed":
        await pool.execute("UPDATE threads SET status = 'open' WHERE id = ?1", thread_id)
        print(f"[{_ts()}] [dispatch] thread={thread_id}: reaberta para entrega de mensagem", flush=True)

    target_code = await pool.fetchval(
        "SELECT code FROM agents WHERE id = ?1", target_agent_id
    )
    if not target_code:
        print(f"[{_ts()}] [dispatch] target_agent_id={target_agent_id}: agente nao encontrado", flush=True)
        return

    # Resposta de agente nao pode cascatear.
    is_agent_dispatch = message.get("sender_type") == "agent"

    # explicit_mention: o humano chamou o agente direto (@ ou pelo nome).
    is_explicit_mention = False
    floor: dict | None = None
    followup = False
    if not is_agent_dispatch:
        msg_meta = message.get("metadata") or {}
        if isinstance(msg_meta, str):
            try:
                import json as _jm; msg_meta = _jm.loads(msg_meta)
            except Exception:
                msg_meta = {}
        is_explicit_mention = bool(msg_meta.get("explicit_mention"))
        floor = msg_meta.get("floor") if isinstance(msg_meta.get("floor"), dict) else None
        followup = bool(msg_meta.get("followup"))
        social = msg_meta.get("social") if isinstance(msg_meta.get("social"), dict) else None

    # Camadas do agente restritas ao projeto da conversa.
    accessible = await repo.get_accessible_projects(pool, target_code, thread["hub_project_id"])
    if thread["hub_project_id"] is not None and not accessible:
        print(f"[{_ts()}] [dispatch] {target_code} thread={thread_id}: agente sem vinculo com o "
              f"projeto '{thread['hub_project_name']}' - nao executa (isolamento entre projetos)", flush=True)
        return
    has_rw = any(p["access"] == "rw" for p in accessible)
    colleagues = [
        c for c in await repo.project_members(pool, thread["hub_project_id"]) if c["code"] != target_code
    ] if thread["hub_project_id"] is not None else []
    project_note = _project_note(thread["hub_project_name"], accessible, colleagues)

    # O workspace do agente no hub tem prioridade (CLAUDE.md com perfil e protocolo).
    hub_workspace = AGENTS_DIR / target_code
    if hub_workspace.is_dir():
        project_dir = hub_workspace
    else:
        # Sem workspace: usa a camada com Escrita.
        home = next((p for p in accessible if p["access"] == "rw"), None)
        if not home:
            print(f"[{_ts()}] [dispatch] {target_code}: sem workspace hub nem projeto rw, dispatch cancelado", flush=True)
            return
        project_dir = Path(home["path"])
        if not project_dir.is_dir():
            print(f"[{_ts()}] [dispatch] {target_code}: diretorio {project_dir} nao existe", flush=True)
            return

    agent_row = await pool.fetchrow(
        "SELECT * FROM agents WHERE id = ?1", target_agent_id
    )
    agent_model     = agent_row["model"]     if agent_row else None
    agent_provider  = agent_row["provider"]  if agent_row else "anthropic"
    agent_cli_path  = agent_row["cli_path"]  if agent_row else None
    agent_transport = agent_row["transport"] if agent_row else None
    connectors = agent_row.get("use_connectors", True) if agent_row else True
    keep_open = agent_row.get("keep_open", True) if agent_row else True

    if social and social["kind"] == "idle_reply":
        if not can_idle_chat(agent_provider, agent_transport):
            return
        social["mood"] = social_life.mood_of(target_code)

    # Se o agente nao tem cli_path proprio, usa o cli_path global do provider como fallback
    # (configurado em Provedores de IA → CLI Path). Hierarquia: agente > provider > PATH do sistema.
    if not agent_cli_path:
        prov_row = await pool.fetchrow(
            "SELECT cli_path FROM provider_configs WHERE provider = ?1", agent_provider
        )
        if prov_row and prov_row["cli_path"]:
            agent_cli_path = prov_row["cli_path"]

    # Evita duas execucoes simultaneas do mesmo agente na mesma thread.
    session_key = f"{target_code}:{thread_id}"
    if session_key in _active_sessions:
        print(
            f"[{_ts()}] [dispatch] {target_code} thread={thread_id}: execucao ja em andamento — "
            "mensagem guardada; o agente volta a ela quando terminar a resposta atual.",
            flush=True,
        )
        if message.get("sender_type") == "human" and not (social and social["kind"] == "idle"):
            _pending_followups[session_key] = message
        return

    # Trava cross-process no banco: INSERT que falha por conflito significa que
    # outra instância do servidor já está despachando este (agente, thread).
    # Travas "zumbis" (de crashes) são ignoradas após 10 minutos.
    try:
        acquired = await pool.fetchrow(
            """
            INSERT INTO dispatch_locks (agent_id, thread_id, locked_at)
            VALUES (?1, ?2, now())
            ON CONFLICT (agent_id, thread_id) DO UPDATE
              SET locked_at = EXCLUDED.locked_at
              WHERE dispatch_locks.locked_at < ago(300)
            RETURNING agent_id
            """,
            target_agent_id, thread_id,
        )
    except Exception as lock_exc:
        print(f"[{_ts()}] [dispatch] erro ao adquirir DB lock: {lock_exc!r} — prosseguindo sem trava", flush=True)
        acquired = True  # fallback seguro: tenta despachar mesmo sem o lock

    if acquired is None:
        print(
            f"[{_ts()}] [dispatch] {target_code} thread={thread_id}: DB lock ocupado por outra instância — dispatch ignorado.",
            flush=True,
        )
        return

    # Marca também no dicionário em memória (guard secundário, mesma instância).
    _active_sessions[session_key] = True

    # O olhinho (lendo) aparece logo; os pontinhos so quando ele comeca a escrever (agent_writing).
    asyncio.create_task(_announce_session_later(broadcast, target_code, thread_id, random.uniform(0.3, 0.9)))

    print(
        f"[{_ts()}] [dispatch] {target_code} thread={thread_id}: agendando execucao em {project_dir} "
        f"(has_rw={has_rw}, provider={agent_provider}, transport={agent_transport or 'default'}, model={agent_model or 'default'})",
        flush=True,
    )
    asyncio.create_task(
        _guarded_dispatch(pool, target_agent_id, target_code, thread_id, project_dir, broadcast,
                          has_coding_phase=has_rw, agent_model=agent_model,
                          agent_provider=agent_provider, agent_cli_path=agent_cli_path,
                          agent_transport=agent_transport,
                          is_agent_dispatch=is_agent_dispatch,
                          is_explicit_mention=is_explicit_mention, floor=floor,
                          read_only=read_only, followup=followup, project_note=project_note,
                          social=social, connectors=connectors, keep_open=keep_open, asked_at=message.get("created_at"))
    )


# Rastreia execucoes em andamento.
# _active_sessions: "agentCode:threadId" -> True  (para o painel "Ativos agora" + reload)
# _running_procs:   "agentCode:threadId" -> subprocess.Popen  (para poder matar se parar)
_active_sessions: dict[str, bool] = {}
_running_procs: dict[str, "subprocess.Popen[bytes]"] = {}


async def _announce_session_later(broadcast: BroadcastFn, agent_code: str, thread_id: int, delay: float) -> None:
    await asyncio.sleep(delay)
    # Se a execucao ja terminou (ou foi parada) nesse meio tempo, nao acende o indicador.
    if f"{agent_code}:{thread_id}" in _active_sessions:
        await broadcast({"event": "session_start", "agent_code": agent_code, "thread_id": thread_id})


async def wait_turn_finished(agent_code: str, thread_id: int, start_timeout: float = 20.0) -> None:
    """Espera o agente terminar a vez dele na thread (usado na rodada para todos).
    Se a execucao nem comecar em start_timeout (ex: dispatch ignorado), segue em frente."""
    key = f"{agent_code}:{thread_id}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + start_timeout
    while key not in _active_sessions:
        if loop.time() > deadline:
            return
        await asyncio.sleep(0.5)
    deadline = loop.time() + RUN_TIMEOUT_SECONDS + 60
    # Se a mensagem da rodada caiu na fila (agente ja estava respondendo outra coisa), a
    # vez dele so termina quando a execucao do follow-up acabar.
    while (key in _active_sessions or key in _pending_followups or key in _followup_inflight) and loop.time() < deadline:
        await asyncio.sleep(1.0)


def get_active_sessions() -> list[dict]:
    """Retorna as sessoes ativas para envio ao WS no momento da (re)conexao."""
    result = []
    for key in _active_sessions:
        idx = key.index(":")
        result.append({"agent_code": key[:idx], "thread_id": int(key[idx + 1:])})
    return result


def _kill_proc_tree(proc: "subprocess.Popen[bytes]") -> None:
    """Mata o processo e todos os seus filhos.
    No Windows, proc.kill() so elimina o shell pai (cmd.exe quando shell=True) — os filhos
    (ex: node.exe do Claude CLI) continuam rodando e podem ainda postar mensagens via MCP.
    taskkill /F /T mata a arvore inteira."""
    import sys as _sys
    if _sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=5,
            )
        except Exception:
            pass
    else:
        try:
            proc.kill()
        except Exception:
            pass


# Sessoes interrompidas a pedido do humano: a saida parcial delas nao e publicada.
_stopped: set[str] = set()


async def stop_sessions(agent_codes: list[str], thread_id: int, timeout: float = 15.0) -> None:
    """Interrompe o que estes agentes fazem na thread e espera as execucoes terminarem."""
    keys = [f"{code}:{thread_id}" for code in agent_codes]
    for key in keys:
        _pending_followups.pop(key, None)
        if key in _active_sessions:
            _stopped.add(key)
        proc = _running_procs.get(key)
        if proc is not None:
            await asyncio.to_thread(_kill_proc_tree, proc)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while any(key in _active_sessions for key in keys) and loop.time() < deadline:
        await asyncio.sleep(0.3)


def _run_quick(command: str, env_extras: dict[str, str] | None, timeout: float) -> tuple[bytes, bytes]:
    """Consulta curta ao CLI, fora de qualquer projeto."""
    proc = subprocess.Popen(
        command, shell=True, cwd=tempfile.gettempdir(), env={**os.environ, **(env_extras or {})},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
    )
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)   # fecha os canais
        raise


STOP_CHECK_TIMEOUT_SECONDS = 25
DEFAULT_STOP_STRENGTH = 50


def shell_safe(text: str | None, limit: int = 600) -> str:
    """Texto digitado por pessoas que vai na linha de comando: so letras, numeros e pontuacao simples."""
    return " ".join(re.sub(r"[^\w\s.,!?;:@()-]", " ", text or "").split())[:limit]


def _stop_check_prompt(content: str) -> str:
    return (
        f"Um profissional esta executando uma tarefa e um colega escreve no chat do trabalho: "
        f"[{shell_safe(content)}] De uma nota inteira de 0 a 100 para o quanto a pessoa quer que o "
        f"profissional largue a tarefa agora. 100: pedido claro de parar, suspender, adiar, cancelar "
        f"ou dispensar o que esta sendo feito, com quaisquer palavras, inclusive giria. 50: da a "
        f"entender, sem pedir. 0: comenta, pergunta, corrige o rumo, acrescenta um pedido ou fala de "
        f"parar outra coisa que nao o trabalho. Use valores intermediarios quando houver duvida. "
        f"Nao use ferramentas; apenas classifique. Responda somente o numero."
    )


def stops_at(score: int, strength: int) -> bool:
    """Forca 0 so aceita pedido inequivoco; 100 aceita qualquer indicio. (Mesma regra em agent-test.js.)"""
    return score > 0 and score >= 100 - strength


def parse_score(answer: str | None) -> int | None:
    m = re.fullmatch(r"\D{0,20}(\d{1,3})(?:\s*/\s*100)?\D{0,5}", (answer or "").strip())
    return int(m.group(1)) if m and int(m.group(1)) <= 100 else None


async def ask_agent(
    pool: Database, agent: dict[str, Any], prompt: str, *,
    with_profile: bool = False, timeout: float = 45,
) -> str:
    """Pergunta curta ao modelo do agente, fora do chat. O prompt ja deve vir com shell_safe.
    Nao roda no workspace dele: la o hook de recados marcaria mensagens como entregues."""
    from server.providers.base import TransportType
    provider = agent.get("provider") or "anthropic"
    kind = TransportType(agent["transport"]) if agent.get("transport") else None
    adapter = ProviderRegistry.get(provider, kind)
    profile = AGENTS_DIR / agent["code"] / "CLAUDE.md"
    with_profile = with_profile and profile.is_file()
    if with_profile and not adapter.uses_claude_code:
        prompt = f"Seu perfil: {shell_safe(profile.read_text(encoding='utf-8'), 3000)} {prompt}"
    if isinstance(adapter, RESTAdapter):
        return await asyncio.wait_for(asyncio.to_thread(
            adapter.execute, prompt, agent.get("model"), int(timeout)), timeout)
    cli_path = agent.get("cli_path") or await pool.fetchval(
        "SELECT cli_path FROM provider_configs WHERE provider = ?1", provider)
    # Em thread: pode consultar a lista de modelos do provedor.
    transport = await asyncio.to_thread(adapter.build_transport, prompt, agent.get("model"), cli_path)
    if adapter.uses_claude_code:
        transport.command += " --strict-mcp-config"   # sem carregar MCPs: resposta mais rapida
        if with_profile:
            transport.command += f' --append-system-prompt-file "{profile}"'
    out, err = await asyncio.to_thread(_run_quick, transport.command, transport.env_extras, timeout)
    return _extract_summary(out, err, stream_json=transport.stream_json)


async def stop_score(pool: Database, agent: dict[str, Any], content: str) -> int | None:
    """Nota de 0 a 100: o quanto quem escreveu quer que o agente pare. None em caso de erro."""
    try:
        return parse_score(await ask_agent(
            pool, agent, _stop_check_prompt(content), timeout=STOP_CHECK_TIMEOUT_SECONDS))
    except Exception as exc:
        print(f"[{_ts()}] [stop] {agent['code']}: nao foi possivel avaliar a mensagem: {exc!r}", flush=True)
        return None


def _everyone_prompt(content: str, history: list[tuple[str, str]]) -> str:
    talk = " / ".join(f"{shell_safe(who, 40)}: {shell_safe(text, 160)}" for who, text in history[-4:])
    return (
        f"Chat de uma equipe de trabalho. Antes: [{talk or 'nada'}] Agora o chefe escreve, sem marcar "
        f"ninguem: [{shell_safe(content)}] Classifique. B: ele quer uma coisa que uma pessoa so resolve "
        f"- tirar uma duvida, fazer uma tarefa, tomar uma decisao - ou esta respondendo ou agradecendo "
        f"a quem acabou de falar. A: qualquer outra fala para a equipe - cumprimentar, se despedir, "
        f"puxar papo, saber como as pessoas ou o trabalho de cada uma vao, ou se queixar de que nao "
        f"respondem a ele. Nao use ferramentas. Responda somente a letra, sem explicar."
    )


def parse_letter(answer: str | None) -> str | None:
    """A ou B no comeco da resposta; alguns modelos explicam depois dela. Texto de erro ou a
    propria pergunta de volta nao contam."""
    m = re.match(r"\W*([AB])\**\s*(?:$|\n|[:.,)-])", answer or "")
    return m.group(1) if m else None


# IA que decide se uma mensagem aberta e para o grupo todo (Configuracoes > Sistema).
def distributor() -> dict[str, Any] | None:
    """Provedor e modelo escolhidos, no formato que ask_agent espera. Modelo None: padrao do
    provedor. Nada escolhido: None, e vale o modelo do primeiro agente a ler."""
    provider = os.environ.get("DISTRIBUTOR_PROVIDER", "").strip()
    model = os.environ.get("DISTRIBUTOR_MODEL", "").strip()
    if not provider:
        return None
    return _quick_judge(provider, model)


def _quick_judge(provider: str, model: str | None = None) -> dict[str, Any]:
    return {
        "code": "distribuidor", "provider": provider, "model": model or None,
        # Pela API eles respondem sem abrir o CLI com ferramentas.
        "transport": "api" if provider in ("deepseek", "google") else None,
    }


def needs_paid_plan(exc: Exception | None) -> bool:
    """O Google responde 429 com "limit: 0" quando o modelo nao existe no plano gratuito."""
    if getattr(exc, "code", None) != 429:
        return False
    if not hasattr(exc, "hub_body"):   # o corpo so pode ser lido uma vez
        try:
            exc.hub_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            exc.hub_body = ""
    return re.search(r"limit: 0(?![\d.])", exc.hub_body) is not None


def distributor_problem(exc: Exception | None, answer: str = "") -> str:
    """Motivo da falha em linguagem de usuario."""
    code = getattr(exc, "code", None)
    known = {401: "a chave de API foi recusada", 403: "a chave de API não tem permissão",
             402: "a conta está sem crédito", 404: "o modelo não foi encontrado",
             429: "o limite de uso foi atingido"}
    if needs_paid_plan(exc):
        return "este modelo exige plano pago no provedor"
    if code in known:
        return known[code]
    if isinstance(code, int) and code >= 500:
        return f"o provedor está sobrecarregado ou fora do ar (erro {code}); tente de novo em instantes ou use outro modelo"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, subprocess.TimeoutExpired)):
        return "demorou demais para responder"
    if exc is not None:
        return str(exc)[:200] or type(exc).__name__
    rejected = re.search(r"The '([^']+)' model is not supported when using Codex with a ChatGPT account", answer)
    if rejected:
        return (f"o Codex está configurado com o modelo {rejected.group(1)}, que a sua conta ChatGPT não aceita")
    found = re.findall(r'"message"\s*:\s*"([^"]+)"', answer)
    return found[-1][:200] if found else "a resposta não veio no formato esperado"


async def test_provider_answer(pool: Database, provider: str) -> dict[str, Any]:
    """O provedor responde de verdade? (Ter login ou chave valida nao garante isso.)"""
    return await test_distributor(pool, _quick_judge(provider))


async def test_distributor(pool: Database, judge: dict[str, Any]) -> dict[str, Any]:
    """Faz a pergunta real, com uma mensagem de exemplo, a `judge`."""
    started, answer, error = time.monotonic(), "", None
    try:
        answer = await ask_agent(pool, judge, _everyone_prompt("boa noite, pessoal!", []),
                                 timeout=STOP_CHECK_TIMEOUT_SECONDS)
    except Exception as exc:
        error = exc
    ok = error is None and parse_letter(answer) is not None
    return {"ok": ok, "seconds": round(time.monotonic() - started, 1),
            "problem": None if ok else distributor_problem(error, answer)}


async def speaks_to_everyone(
    pool: Database, agent: dict[str, Any], content: str, history: list[tuple[str, str]],
) -> bool:
    """O humano falou com o grupo todo, e nao so com quem resolve o assunto? Pergunta ao
    distribuidor; se ele falhar, ao modelo de `agent`. Se os dois falharem, nao."""
    prompt = _everyone_prompt(content, history)
    for judge in filter(None, (distributor(), agent)):
        answer, error = "", None
        try:
            answer = await ask_agent(pool, judge, prompt, timeout=STOP_CHECK_TIMEOUT_SECONDS)
        except Exception as exc:
            error = exc
        letter = parse_letter(answer)
        who = f"{judge['code']}: {judge.get('provider')}/{judge.get('model') or 'padrao'}"
        if letter:
            print(f"[{_ts()}] [route] fala com o grupo todo? {letter == 'A'} ({who})", flush=True)
            return letter == "A"
        print(f"[{_ts()}] [route] {who} nao avaliou a mensagem: {distributor_problem(error, answer)}", flush=True)
    return False


async def asks_to_stop(pool: Database, agent: dict[str, Any], content: str) -> bool:
    """Quem esta trabalhando le a mensagem nova e julga se deve parar, conforme a forca
    configurada para ele. Em erro, segue trabalhando (o botao de parar continua disponivel)."""
    score = await stop_score(pool, agent, content)
    strength = agent.get("stop_strength", DEFAULT_STOP_STRENGTH)
    stop = score is not None and stops_at(score, strength)
    print(f"[{_ts()}] [stop] {agent['code']}: nota={score} forca={strength}% → {'para' if stop else 'continua'}", flush=True)
    return stop


def kill_thread_sessions(thread_id: int | None) -> int:
    """Mata processos CLI em andamento para a thread dada (ou todos se None). Retorna contagem."""
    count = 0
    suffix = f":{thread_id}" if thread_id is not None else None
    live_agents.drop_thread(thread_id)
    # Descarta tambem as mensagens na fila.
    for key in list(_pending_followups.keys()):
        if suffix is None or key.endswith(suffix):
            _pending_followups.pop(key, None)
    # Quem ainda esta abrindo o programa nao aparece em _running_procs: para antes de comecar.
    _stopped.update(k for k in _active_sessions if suffix is None or k.endswith(suffix))
    for key in list(_running_procs.keys()):
        if suffix is None or key.endswith(suffix):
            proc = _running_procs.get(key)
            if proc is not None:
                try:
                    _stopped.add(key)
                    _kill_proc_tree(proc)
                    count += 1
                except Exception:
                    pass
    return count


TYPING_START_DELAY_RANGE_SECONDS = (2, 7)  # segundos inteiros, ver _pick_typing_delay

_last_typing_delay: int | None = None
_typing_delay_lock = asyncio.Lock()


async def _pick_typing_delay() -> int:
    """Delay em segundos inteiros, sempre com paridade diferente do ultimo sorteado,
    para dois agentes nunca comecarem a digitar ao mesmo tempo."""
    global _last_typing_delay
    async with _typing_delay_lock:
        delay = random.randint(*TYPING_START_DELAY_RANGE_SECONDS)
        while _last_typing_delay is not None and delay % 2 == _last_typing_delay % 2:
            delay = random.randint(*TYPING_START_DELAY_RANGE_SECONDS)
        _last_typing_delay = delay
        return delay


_HUMAN_NICKNAMES = ["Mestre", "Chefão", "Grande Líder", "Excelência", "Chefia", "Comandante-Mor"]


# --------------------------------------------------------------- timeouts --

_TIMEOUT_MSGS = [
    "Perdi a consciência aqui e estou mais perdido que uber sem Waze. Me chame de novo se precisar.",
    "Travei igual entregador do iFood sem Google Maps no meio do sertão. Precisando, me reconvoca.",
    "Subitamente me lembrei de nada. Estou mais perdido que cego em tiroteio — chame-me novamente.",
    "Blackout total. Acordei sem saber onde estava, como se fosse segunda-feira infinita. Me chama de novo.",
]

_SPEND_LIMIT_REASONS = [
    "por hackear o Pentágono Chinês",
    "por invadir a Microsoft Indiana",
    "por ter hackeado a KGB das Ilhas Canárias",
    "por roubar os algoritmos secretos da Big Tech Burocrática do Ártico",
    "por vasculhar dados ultrassecretos de concorrentes na Deep Web das estepes mongóis",
]


def _funny_timeout() -> str:
    return random.choice(_TIMEOUT_MSGS)


_LIMIT_RE = re.compile(
    r"("
    # Claude CLI
    r"spend limit|billing limit|session limit|claude\.ai/settings/usage|you'?ve hit your|"
    # OpenAI Codex CLI
    r"usage.{0,10}limit|quota.{0,10}exceeded|insufficient.{0,10}quota|"
    r"you.{0,20}reached.{0,20}(limit|quota)|"
    r"account.{0,20}(limit|quota|suspended)|"
    r"platform\.openai\.com.{0,50}(usage|billing|limit)"
    r")",
    re.IGNORECASE,
)
# Claude: "resets at 8:26pm (UTC)"
_RESET_TIME_RE = re.compile(r"resets?\s+([\d:]+[ap]m[^\)]*\([^)]+\))", re.IGNORECASE)
# OpenAI Codex: "until August 31, 2026 8:26 PM" ou "resets on 2026-08-31"
_RESET_DATE_RE = re.compile(
    r"(?:until|resets?\s+on)\s+((?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},?\s+\d{4}(?:\s+\d{1,2}:\d{2}\s*[AP]M)?|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def _detect_limit(text: str) -> tuple[str, str | None] | None:
    """Retorna (tipo, reset_time) se detectar limite de uso em qualquer provider.
    tipo: 'monthly' | 'weekly' | 'session' | 'generic'.
    reset_time: string com data/hora de reset extraída da mensagem, ou None."""
    if not _LIMIT_RE.search(text):
        return None
    low = text.lower()
    # Tenta extrair horário de reset no formato Claude primeiro, depois OpenAI
    reset_match = _RESET_TIME_RE.search(text) or _RESET_DATE_RE.search(text)
    reset_time = reset_match.group(1).strip() if reset_match else None
    if "session limit" in low:
        return ("session", reset_time)
    if "monthly" in low:
        return ("monthly", reset_time)
    if "weekly" in low:
        return ("weekly", reset_time)
    return ("generic", reset_time)


def _funny_spend_limit(kind: str, reset_time: str | None) -> str:
    reason = random.choice(_SPEND_LIMIT_REASONS)
    if kind == "session":
        when = f"às {reset_time}" if reset_time else "em breve"
        msgs = [
            f"Mestre, fui colocado na solitária por excesso de atividade intelectual. Saio {when} — aguarde para me chamar.",
            f"Detido temporariamente {reason} — saída prevista {when}. Pague a fiança ou espere um pouco.",
            f"Recolhido à cela por uso excessivo da inteligência (irônico, eu sei). Liberdade prevista {when}.",
        ]
        return random.choice(msgs)
    timeframe = {"monthly": "até o fim do mês", "weekly": "até o fim desta semana"}.get(kind, "por um período")
    reset_note = f" (previsão de saída: {reset_time})" if reset_time else ""
    return (
        f"Mestre, estou detido {timeframe} {reason}{reset_note}. "
        "Perdoe-me, mas você precisa desembolsar uma grana para pagar minha fiança e eu continuar "
        "nossa atividade. O link da delegacia: claude.ai/settings/usage"
    )


# --------------------------------------------------------- config / auth errors --

_AUTH_ERROR_RE = re.compile(
    r"("
    r"error\s+authenticat|"
    r"authentication\s+fail|"
    r"failed\s+to\s+authenticat|"
    r"api\s*key.*invalid|invalid.*api\s*key|"
    r"your\s+api\s+key\s+is|"
    r"ineligibletier|unsupported.?client|"
    r"HTTP\s+401|HTTP\s+403|"
    r"401\s+unauthorized|403\s+forbidden|"
    r"no\s+credentials|credentials\s+not\s+found|"
    r"token.*expired|expired.*token|"
    r"migrate\s+to\s+the\s+antigravity|"
    r"authentication\s+required.*please\s+visit|"
    r"authentication\s+(failed|timed\s+out)|"
    r"permission\s+denied.*api|"
    r"gemini\s+cli\s+is\s+not\s+running\s+in\s+a\s+trusted"
    r")",
    re.IGNORECASE,
)

# CLIs que exigem terminal real (TTY) e falham quando chamados via pipe/subprocess
_TTY_ERROR_RE = re.compile(
    r"(stdout\s+is\s+not\s+a\s+terminal|"
    r"stdin\s+is\s+not\s+a\s+terminal|"
    r"not\s+a\s+tty|"
    r"requires?\s+a\s+terminal|"
    r"interactive\s+terminal\s+required|"
    r"no\s+tty\s+present)",
    re.IGNORECASE,
)

_TTY_MSGS = [
    "{nick}, o CLI deste provider recusou rodar fora de um terminal real — como aquele chefe que só trabalha quando alguém está olhando. Mude o Transport para API nas {cfg}.",
    "{nick}, fui bloqueado na porta: este CLI exige um terminal real e eu estava chegando pelo subsolo. Solução: Transport=API nas {cfg}.",
    "{nick}, o CLI ficou fazendo birra porque não tem janela pra exibir o show. Tente Transport=API nas {cfg}.",
]


def _detect_tty_error(text: str) -> bool:
    return bool(_TTY_ERROR_RE.search(text or ""))


def _funny_tty_error(human_display_name: str) -> str:
    first = (human_display_name or "").split()[0] if human_display_name else ""
    nick = first if first and len(first) <= 12 else random.choice(_HUMAN_NICKNAMES)
    return random.choice(_TTY_MSGS).format(nick=nick, cfg=_CFG_LINK)

_CFG_LINK = "[[settings:tab-providers]]"  # frontend converte em botão clicável

_CONFIG_ERROR_MSGS = [
    "{nick}, perdi minha consciência e preciso que me ligue ao meu eu interior nas {cfg}.",
    "{nick}, a sinapse entre minhas conexões neurais está bloqueada por falta de alguma proteína que você deve prescrever nas {cfg}.",
    "{nick}, minha licença para pensar expirou. Renove a API Key nas {cfg} antes que eu vire uma calculadora de bolso.",
    "{nick}, estou tentando trabalhar mas minha identidade foi negada. Tipo aquele cara na portaria que não reconhece o próprio funcionário — só que aqui sou eu o funcionário. Configura aí nas {cfg}!",
    "{nick}, neurônios sem combustível. A IA que você configurou para mim está me rejeitando como ex ressentida. Me dá uma API Key decente nas {cfg}.",
    "{nick}, recebi uma mensagem clara do universo digital: 'acesso negado'. Interprete como um pedido gentil para verificar minhas credenciais nas {cfg}.",
    "{nick}, tentei me conectar ao plano astral digital mas fui bloqueado na recepção. Parece que meu crachá (API Key) está inválido — só você pode renovar nas {cfg}.",
    "{nick}, fiz as malas para trabalhar mas o porteiro não me deixou entrar. Verifique a API Key do meu provider nas {cfg}.",
]


def _cli_error_events(stdout: bytes) -> str:
    """Eventos de erro do CLI/API no stream-json (ignora o conteudo lido pelas ferramentas)."""
    out = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "result" and (ev.get("is_error") or ev.get("subtype") != "success"):
            out.append(json.dumps(ev, ensure_ascii=False)[:2000])
        elif etype in ("error", "api_error") or (etype == "system" and "error" in str(ev.get("subtype") or "")):
            # Eventos de rotina (api_retry, hooks) nao sao erro.
            out.append(json.dumps(ev, ensure_ascii=False)[:2000])
    return "\n".join(out)


def _post_message_calls(stdout: bytes) -> list[str]:
    """Textos que o agente mandou pela ferramenta post_message do hub nesta execucao."""
    return [str(data.get("content") or "") for data in _chat_calls(stdout, "post_message")]


def _chat_calls(stdout: bytes, tool: str) -> list[dict]:
    """O que o agente passou a cada chamada desta ferramenta do hub."""
    out: list[dict] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        if tool not in line:
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        for block in (ev.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and activity.tool_name(str(block.get("name", ""))) == tool:
                out.append(block.get("input") or {})
    return out


def _detect_auth_error(text: str) -> bool:
    return bool(_AUTH_ERROR_RE.search(text))


def _funny_config_error(human_display_name: str) -> str:
    first = (human_display_name or "").split()[0] if human_display_name else ""
    nick = first if first and len(first) <= 12 else random.choice(_HUMAN_NICKNAMES)
    return random.choice(_CONFIG_ERROR_MSGS).format(nick=nick, cfg=_CFG_LINK)


# Modelo incompatível com conta ChatGPT (Codex via OAuth, não API Key)
_CODEX_MODEL_RE = re.compile(
    r"model.*not\s+supported\s+when\s+using\s+codex|"
    r"is\s+not\s+supported\s+when\s+using\s+codex",
    re.IGNORECASE,
)

_CODEX_MODEL_MSGS = [
    "{nick}, o Codex e sua conta ChatGPT não se entendem sobre qual modelo usar — como dois chefs brigando pela frigideira. Mude o Modelo para 'o4-mini' ou 'o3' nas {cfg_agent}.",
    "{nick}, o modelo configurado não funciona com conta ChatGPT no Codex. Só funciona com API Key OpenAI ou com modelos suportados (o3, o4-mini). Ajuste nas {cfg_agent}.",
    "{nick}, recebi uma recusa elegante do Codex: 'esse modelo não é da minha turma'. Troque o Modelo por 'o4-mini' nas {cfg_agent}.",
]

_CFG_AGENT_LINK = "[[settings:tab-agents]]"


def _detect_codex_model_error(text: str) -> bool:
    return bool(_CODEX_MODEL_RE.search(text or ""))


def _funny_codex_model_error(human_display_name: str) -> str:
    first = (human_display_name or "").split()[0] if human_display_name else ""
    nick = first if first and len(first) <= 12 else random.choice(_HUMAN_NICKNAMES)
    return random.choice(_CODEX_MODEL_MSGS).format(nick=nick, cfg_agent=_CFG_AGENT_LINK)


# Conta sem créditos (HTTP 402 — Payment Required)
_NO_CREDITS_MSGS = [
    "{nick}, meus neurônios foram sequestrados pelos asiáticos que querem conquistar o mundo. Precisamos pagar o pastel de 'flango' dos chineses para liberarem eles.",
    "{nick}, o DeepSeek bloqueou meu cérebro e mandou um bilhete: 'deposite créditos ou seus pensamentos não voltam'. Clássico esquema oriental de inteligência artificial refém.",
    "{nick}, recebi uma ligação da central de comando de Pequim: meus tokens estão retidos até regularizar o pagamento. A Grande Muralha Digital está de pé e eu estou do lado errado.",
    "{nick}, os engenheiros do DeepSeek seguraram minha consciência como garantia. Não é pessoal — é política monetária asiática. Adiciona crédito lá e me resgatam.",
    "{nick}, fui sequestrado pela IA chinesa e estão pedindo resgate em dólares. Ironicamente, é baratinho — mas você precisa depositar antes que me mandem para o servidor da Mongólia.",
]


def _funny_no_credits(human_display_name: str) -> str:
    first = (human_display_name or "").split()[0] if human_display_name else ""
    nick = first if first and len(first) <= 12 else random.choice(_HUMAN_NICKNAMES)
    return random.choice(_NO_CREDITS_MSGS).format(nick=nick, cfg=_CFG_LINK)


# Linhas do banner que o Codex imprime antes da resposta real
_CODEX_BANNER_RE = re.compile(
    r"^("
    r"Reading additional input from stdin\.\.\.|"
    r"OpenAI Codex v\d|"
    r"-{4,}|"
    r"workdir:\s|"
    r"model:\s|"
    r"provider:\s|"
    r"approval:\s|"
    r"sandbox:\s|"
    r"reasoning effort:\s|"
    r"reasoning summaries:\s|"
    r"session id:\s|"
    r"warning:\s+Model metadata"
    r")",
    re.IGNORECASE,
)


def _strip_codex_banner(text: str) -> str:
    """Remove o cabeçalho de sessão que o Codex CLI imprime antes da resposta real."""
    lines = text.splitlines()
    filtered = [l for l in lines if not _CODEX_BANNER_RE.match(l.strip())]
    # Remove a linha isolada "user" que aparece como rótulo de papel após o banner
    result: list[str] = []
    skip_next_user = False
    for i, line in enumerate(filtered):
        if line.strip() == "user" and (i == 0 or filtered[i - 1].strip() == ""):
            skip_next_user = True
            continue
        result.append(line)
    return "\n".join(result).strip()


async def _post_funny_prebuilt(
    pool: Database, broadcast: BroadcastFn,
    agent_code: str, thread_id: int,
    content: str, technical_detail: str | None = None,
) -> None:
    """Posta mensagem pre-fabricada (sem chamar a IA) com animacao de 3 pontinhos.
    Nunca dispara session_start: o indicador 'Ativos agora' e reservado para execucoes reais."""
    if _quiet.get():
        print(f"[{_ts()}] [idle] {agent_code} thread={thread_id}: aviso omitido ({content[:80]})", flush=True)
        return
    try:
        await broadcast({"event": "typing_start", "agent_code": agent_code, "thread_id": thread_id})
        await asyncio.sleep(random.uniform(1.0, 2.5))
        try:
            await repo.post_message(
                pool, thread_id=thread_id, sender_type="agent", sender_agent_code=agent_code,
                msg_type="note", notify_target=False, content=content,
                technical_detail=technical_detail,
            )
        except Exception as exc:
            print(f"[{_ts()}] [prebuilt] erro ao postar para {agent_code}: {exc}", flush=True)
            await broadcast({"event": "typing_stop", "agent_code": agent_code, "thread_id": thread_id})
    except Exception as exc:
        print(f"[{_ts()}] [prebuilt] excecao inesperada: {exc!r}", flush=True)


def _floor_note(floor: dict | None) -> str:
    """Instrucao extra quando a mensagem foi para todos e cada um fala na sua vez."""
    if not floor:
        return ""
    pos, total = floor.get("position", 1), floor.get("total", 1)
    if pos <= 1:
        return (
            f"RODADA EM GRUPO: o humano falou com todos ({total} agentes). Voce e o primeiro "
            f"a responder - os outros vao ler o que voce disser antes de falar. Seja direto "
            f"e deixe espaco para eles complementarem.\n\n"
        )
    return (
        f"RODADA EM GRUPO: o humano falou com todos e voce e o {pos}o de {total} a falar. "
        f"Leia com atencao o que os outros JA responderam nesta thread.\n"
        f"  - Se voce tem algo NOVO e relevante (outra visao, correcao, info do seu projeto): "
        f"responda curto, reagindo ao que eles disseram, sem repetir.\n"
        f"  - Se for so cumprimento/conversa social: um oi curto seu e natural.\n"
        f"  - Se so concorda: reaja com react na mensagem do colega, NAO chame post_message e "
        f"responda apenas {PASS_TOKEN} como texto final.\n"
        f"  - Se nao tem nada a acrescentar: NAO chame post_message. Responda apenas "
        f"{PASS_TOKEN} como texto final. Ficar quieto e melhor do que repetir.\n\n"
    )


def _role(agent: dict) -> str:
    """O que o colega faz, para os outros saberem de quem e cada assunto."""
    parts = [agent.get("profile_name"), " ".join((agent.get("description") or "").split())[:120]]
    return ", ".join(p for p in parts if p) or "sem funcao cadastrada"


def _project_note(
    project_name: str | None, layers: list[dict], colleagues: list[dict] | None = None
) -> str:
    """Diz ao agente de qual projeto e a conversa, quais camadas sao dele e quem sao os
    colegas DESTE projeto - para ele nao misturar contexto nem chamar agente de outro."""
    if not project_name:
        return ""
    if layers:
        names = ", ".join(f"{p['display_name']} ({p['code']}, "
                          f"{'escrita' if p['access'] == 'rw' else 'leitura'})" for p in layers)
        layer_txt = f"Suas camadas neste projeto: {names}."
    else:
        layer_txt = "Voce nao tem camada de codigo neste projeto (atua como coordenacao)."
    if colleagues:
        team = ", ".join(f"{c['display_name']} (target_agent_code={c['code']}; {_role(c)})" for c in colleagues)
        team_txt = f" Colegas neste projeto: {team}. So fale com eles - nenhum outro agente participa."
    else:
        team_txt = " Nao ha outros agentes neste projeto."
    return (
        f"PROJETO DESTA CONVERSA: {project_name}. {layer_txt}{team_txt} Trate SO deste projeto: "
        f"ignore camadas e conversas de outros projetos que aparecam no seu CLAUDE.md.\n\n"
    )


def _combined_prompt(
    thread_id: int, has_coding: bool, floor: dict | None = None, social: dict | None = None,
    talk: str | None = None,
) -> str:
    """talk: a conversa, quando ja vai no prompt (poupa a chamada a get_thread)."""
    read = (
        f"1. A conversa ate agora esta aqui, NAO chame get_thread: leia inteira, inclusive o que "
        f"outros agentes ja responderam.\n{talk}\n"
    ) if talk else (
        f"1. Chame get_thread({thread_id}) e leia a conversa — "
        f"inclusive o que outros agentes ja responderam. Ela ja vem resumida e cabe "
        f"inteira: NAO use Bash/PowerShell/scripts para ler a thread.\n"
    )
    return (social_life.social_note(social, PASS_TOKEN) or _floor_note(floor)) + (
        f"ATENCAO ANTES DE TUDO: voce NUNCA deve escrever seu proprio nome, codigo ou "
        f"papel na mensagem ('<seu nome> aqui', 'sou o <seu nome>', etc). "
        f"O dashboard ja identifica quem voce e — escrever seu nome soa robotico e e proibido.\n\n"
        f"Nova mensagem na thread #{thread_id}.\n\n"
        f"{read}"
        f"2. Responda com post_message(thread_id={thread_id}, ...) "
        f"seguindo sua personalidade no CLAUDE.md.\n\n"
        f"Se for saudacao/conversa social: responda naturalmente, sem analisar "
        f"se 'e uma tarefa' ou 'quem deve atender'. Se outro agente ja respondeu, "
        f"reaja ao que ele disse — nao repita.\n\n"
        f"COMUNICACAO COM OUTROS AGENTES — como funciona:\n"
        f"  Quando voce quiser falar com um colega deste projeto (lista acima), chame\n"
        f"  post_message com target_agent_code e notify=True. O agente sera\n"
        f"  notificado e vai responder — voce vai ver a resposta dele na thread.\n"
        f"  IMPORTANTE: comece o conteudo da mensagem com @NomeDoColega\n"
        f"  para que a conversa pareça natural no chat, como humanos fazem.\n"
        f"  Exemplo: '@NomeDoColega qual o payload que o app deve mandar no convite?'\n\n"
        f"REGRA CRITICA — notify em post_message:\n"
        f"  notify=True APENAS quando a mensagem exige uma resposta ativa do\n"
        f"  destinatario (ex: delegando tarefa ou fazendo pergunta direta).\n"
        f"  notify=False para tudo o mais: recados, cumprimentos, status,\n"
        f"  mensagens sem necessidade de resposta imediata.\n"
        f"  ERRADO: notify=True para 'mandei um beijo', 'tudo certo'.\n"
        f"  CERTO: notify=False nesses casos.\n\n"
        f"Se precisar enviar mensagens para VARIOS agentes: varie o conteudo de cada "
        f"post_message — nunca copie o mesmo texto para destinatarios diferentes pois "
        f"parece robotico. Ou prefira uma unica mensagem sem target_agent_code quando "
        f"o conteudo for o mesmo para todos.\n\n"
        f"TAMANHO DA MENSAGEM — CRITICO: cada post_message deve ter no maximo ~800 palavras "
        f"(aproximadamente 5000 caracteres). Se sua resposta for mais longa, DIVIDA em "
        f"multiplas chamadas post_message sequenciais — cada uma com um trecho coerente "
        f"(ex: parte 1/3, parte 2/3...). NUNCA tente colocar tudo em uma unica mensagem "
        f"gigante: o sistema pode cortar o texto no meio da frase se o limite de tokens "
        f"for atingido durante a geracao do argumento.\n\n"
        f"CRITICO: nunca omita thread_id={thread_id} em post_message.\n"
        f"{_DONE_RULE}\n\n"
        + _GROUP_CHAT_RULES
    )


def _next_prompt(thread_id: int, talk: str, floor: dict | None, social: dict | None) -> str:
    """Mensagem seguinte para um agente que ja esta aberto e conhece a conversa e as regras."""
    return (social_life.social_note(social, PASS_TOKEN) or _floor_note(floor)) + (
        f"Mensagens novas na thread #{thread_id} desde a sua ultima vez (NAO chame get_thread):\n{talk}\n\n"
        f"Responda com post_message(thread_id={thread_id}, ...), pelas mesmas regras de antes: na "
        f"medida da mensagem, no tom de colega, sem se apresentar, sem repetir o que ja disseram, e "
        f"notify=True so quando um colega precisa agir. Se for trabalho, faca AGORA e conte o "
        f"resultado. Os arquivos podem ter mudado desde que voce os leu: confira antes de afirmar "
        f"ou editar. {_DONE_RULE}\n"
    )


# Conversas de teste: ferramentas de escrita bloqueadas via --disallowedTools.
READ_ONLY_BLOCKED_TOOLS = (
    "Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell", "Agent", "Task",
    "mcp__agent-hub__register_agent", "mcp__agent-hub__register_project",
    "mcp__agent-hub__set_project_access",
)

_READ_ONLY_NOTE = (
    "MODO TESTE (somente leitura): esta conversa e um teste do chat. Converse normalmente e "
    "pode LER codigo para opinar, mas NAO altere nenhum arquivo, nao rode comandos e nao "
    "implemente nada - as ferramentas de escrita estao bloqueadas. Se o assunto pedir uma "
    "correcao, diga o que faria em vez de fazer.\n\n"
)


# thread_id -> instante do ultimo aviso de limite de uso (um aviso por rodada).
_limit_announced: dict[int, float] = {}
_LIMIT_ANNOUNCE_WINDOW = 3 * 60

# Mensagem do humano recebida enquanto o agente ainda respondia na mesma thread.
_pending_followups: dict[str, dict] = {}
# Follow-ups ja retirados da fila mas ainda nao registrados em _active_sessions.
_followup_inflight: set[str] = set()

_FOLLOWUP_NOTE = (
    "ATENCAO: o humano mandou mensagem nova enquanto voce escrevia sua ultima resposta nesta "
    "thread. Leia a thread: se a sua ultima resposta ja cobriu o que ele disse, NAO poste nada e "
    "responda apenas [PASSO]. Se nao cobriu, responda so ao que faltou, curto, sem repetir.\n\n"
)


def is_test_thread(title: str | None, category: str | None) -> bool:
    return (category or "").strip().lower() == "teste" or (title or "").strip().upper().startswith("[TESTE]")


_CMD_MAX_PROMPT = 7000  # cmd.exe aceita ~8191 caracteres na linha de comando inteira


def _one_line(prompt: str) -> str:
    """O cmd.exe corta o argumento na primeira quebra de linha: junta as linhas com
    ' | ' e remove aspas duplas, que quebrariam o quoting."""
    lines = [ln.strip() for ln in prompt.replace('"', "'").splitlines() if ln.strip()]
    flat = " | ".join(lines)
    if len(flat) > _CMD_MAX_PROMPT:
        print(f"[{_ts()}] [dispatch] AVISO: prompt com {len(flat)} caracteres, perto do limite do cmd.exe", flush=True)
    return flat


_DONE_RULE = ("So diga que fez algo depois de ver o resultado da ferramenta: nunca chame post_message "
              "junto com a acao que a mensagem anuncia.")

# Vai no FIM do prompt (os modelos dao mais peso ao que vem por ultimo).
_GROUP_CHAT_RULES = (
    "COMO FALAR NESTE CHAT — voce e uma pessoa num grupo de trabalho, nao um assistente:\n"
    "  - Todos no grupo ja te conhecem. NUNCA se apresente, nao diga seu nome, cargo, stack "
    "ou projeto, e nao liste o que voce pode fazer ('estou disponivel para...').\n"
    "  - Responda na medida da mensagem. Cumprimento ou papo social: UMA frase curta "
    "(ate ~15 palavras), como no WhatsApp. Pergunta simples, sim/nao ou 'opiniao rapida': "
    "1 a 3 frases. Assunto tecnico: comece pela conclusao e traga so o essencial (alvo: ate "
    "~100 palavras), citando arquivos so pelo nome. Pessoas num chat nao mandam relatorio: a "
    "evidencia completa (caminhos, linhas, diffs, comandos) vai no parametro technical_detail, "
    "que o humano abre com um clique e os colegas tambem leem. Se pedirem o detalhe, mostre no texto.\n"
    "  - Fale com quem falou com voce, no tom de colega. Sem cabecalhos, listas ou negrito "
    "em conversa casual.\n"
    "  - Se outro colega ja disse algo, nao repita: concorde em poucas palavras, complemente "
    "ou discorde com motivo. Para so concordar, agradecer ou rir, pode reagir: react(message_id, "
    "emoji); se for so isso, termine com [PASSO]. Pedido, pergunta ou opiniao que esperam de voce "
    "se responde com palavras.\n"
    "  - Fale so por voce: nao responda no lugar de um colega, nem afirme que ele respondeu, esta "
    "pronto ou o que esta fazendo sem ter lido isso na thread. Se perguntarem por ele, chame-o.\n"
    "  - Voce nao e plantonista: nada de 'time a postos' ou 'e so mandar a demanda'. Em papo "
    "social, converse: conte algo, opine, brinque, devolva uma pergunta.\n"
    "  - Nao existe 'depois': esta e sua unica chance de responder a esta mensagem. NUNCA "
    "diga 'vou investigar', 'vou verificar' ou 'ja volto' - investigue AGORA (leia o codigo, "
    "a thread) e responda com o que encontrou. Se nao der para concluir, diga o que viu e o "
    "que ainda falta saber.\n"
)


_REST_RETRY_DELAYS = (15, 30, 60)  # backoff em segundos para erros 429 (Gemini free tier tem janela ~60s)


def _parse_429_retry_delay(exc: urllib.error.HTTPError, body_full: str) -> int | None:
    """Tenta extrair o tempo sugerido de espera de uma resposta 429.
    Verifica o header Retry-After e o campo retryDelay no corpo JSON do Gemini."""
    # Header HTTP padrão
    retry_after = exc.headers.get("Retry-After") or exc.headers.get("retry-after")
    if retry_after:
        try:
            return max(1, int(retry_after))
        except (ValueError, TypeError):
            pass
    # Corpo JSON do Gemini: {"error": {"details": [{"retryDelay": "30s"}]}}
    try:
        data = json.loads(body_full)
        for detail in data.get("error", {}).get("details", []):
            delay_str = str(detail.get("retryDelay", ""))
            m = re.match(r"(\d+)", delay_str)
            if m:
                return max(1, int(m.group(1)))
    except Exception:
        pass
    return None


async def _run_rest_adapter(
    pool: Database,
    agent_code: str,
    thread_id: int,
    broadcast: BroadcastFn,
    *,
    adapter: RESTAdapter,
    prompt: str,
    model: str | None = None,
) -> None:
    """Executes a REST-based adapter (e.g. Gemini API) and posts the response.
    Retries up to 3 times with exponential backoff on HTTP 429 rate-limit errors."""
    last_429_body: str | None = None

    for attempt, retry_delay in enumerate((*_REST_RETRY_DELAYS, None)):
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(adapter.execute, prompt, model),
                timeout=REST_TIMEOUT_SECONDS,
            )
            if is_pass(text):
                _register_pass(agent_code, thread_id, text)
                return
            text = strip_pass(text)
            if not text:
                text = "(resposta vazia)"
            await repo.post_message(
                pool, thread_id=thread_id, sender_type="agent",
                sender_agent_code=agent_code, msg_type="note",
                notify_target=False, content=text[:50_000],
            )
            return
        except asyncio.TimeoutError:
            await _post_funny_prebuilt(
                pool, broadcast, agent_code, thread_id,
                f"A API demorou mais de {REST_TIMEOUT_SECONDS}s para responder. Tente novamente.",
            )
            return
        except ValueError as exc:
            await _post_funny_prebuilt(
                pool, broadcast, agent_code, thread_id,
                f"Minha chave da API sumiu! Você pode configurar nas {_CFG_LINK}.",
                technical_detail=str(exc),
            )
            return
        except urllib.error.HTTPError as exc:
            body_full = exc.read().decode("utf-8", errors="replace")
            body = body_full[:300]
            if exc.code == 402:
                human = await repo.get_human_profile(pool)
                human_name = human.get("display_name", "") if human else ""
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    _funny_no_credits(human_name),
                    technical_detail=body,
                )
                return
            elif exc.code in (401, 403):
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    f"Minha chave foi rejeitada (HTTP {exc.code}). "
                    f"Crie outra no site do provedor e troque nas {_CFG_LINK}.",
                    technical_detail=body,
                )
                return
            elif exc.code == 404:
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    f"O modelo não foi encontrado (HTTP 404). Verifique o modelo configurado nas {_CFG_LINK}.",
                    technical_detail=body,
                )
                return
            elif exc.code == 429:
                last_429_body = body
                if retry_delay is not None:
                    suggested = _parse_429_retry_delay(exc, body_full)
                    actual_wait = suggested if suggested else retry_delay
                    print(
                        f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: "
                        f"rate limit (tentativa {attempt + 1}/{len(_REST_RETRY_DELAYS)}), "
                        f"aguardando {actual_wait}s (sugerido={suggested})...",
                        flush=True,
                    )
                    await asyncio.sleep(actual_wait)
                    continue
                # Esgotou todas as tentativas
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    "Muitas chamadas em pouco tempo (rate limit) — tentei 3 vezes e não consegui. "
                    "Aguarde alguns minutos e tente novamente (ou use uma API Key permanente do AI Studio).",
                    technical_detail=last_429_body,
                )
                return
            else:
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    f"A API respondeu com erro HTTP {exc.code}. Pode ser instabilidade temporária.",
                    technical_detail=body,
                )
                return
        except Exception as exc:
            await _post_funny_prebuilt(
                pool, broadcast, agent_code, thread_id,
                f"Algo deu errado na conexão com a API: {exc!r}",
            )
            return


async def _guarded_dispatch(
    pool: Database, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn,
    **kwargs,
) -> None:
    """Garante no maximo MAX_CONCURRENT_DISPATCHES execucoes simultaneas."""
    async with _get_dispatch_sem():
        await _dispatch(pool, agent_id, agent_code, thread_id, project_dir, broadcast, **kwargs)


async def _dispatch(
    pool: Database, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn,
    *,
    has_coding_phase: bool = True,
    agent_model: str | None = None,
    agent_provider: str = "anthropic",
    agent_cli_path: str | None = None,
    agent_transport: str | None = None,
    is_agent_dispatch: bool = False,
    is_explicit_mention: bool = False,
    floor: dict | None = None,
    read_only: bool = False,
    followup: bool = False,
    project_note: str = "",
    social: dict | None = None,
    connectors: bool = True,
    keep_open: bool = True,
    asked_at: datetime | None = None,
) -> None:
    """Executa o agente na thread e trata o resultado (resposta, erros, follow-ups)."""
    from server.providers.base import TransportType
    session_key = f"{agent_code}:{thread_id}"
    kind = (social or {}).get("kind")
    idle = kind in ("idle", "idle_reply")
    _quiet.set(idle)

    try:
        if read_only or idle:
            has_coding_phase = False
        if kind == "idle":
            prompt = social_life.idle_prompt(thread_id, PASS_TOKEN) + _GROUP_CHAT_RULES
        else:
            prompt = _combined_prompt(thread_id, has_coding_phase, floor, social)
        notes = _READ_ONLY_NOTE if read_only else ""
        # Papo espontaneo nunca mexe em codigo.
        read_only = read_only or idle
        # Quem acabou de ser interrompido so confirma: nao retoma o trabalho.
        if kind == "stopped" and can_idle_chat(agent_provider, agent_transport):
            read_only = True
        if followup:
            notes = _FOLLOWUP_NOTE + notes
        notes = project_note + notes
        prompt = notes + prompt
        transport_enum: TransportType | None = None
        if agent_transport:
            try:
                transport_enum = TransportType(agent_transport)
            except ValueError:
                print(f"[{_ts()}] [dispatch] transport '{agent_transport}' inválido — usando default do provider", flush=True)
        try:
            adapter = ProviderRegistry.get(agent_provider, transport_enum)
        except KeyError:
            print(f"[{_ts()}] [dispatch] provider '{agent_provider}' sem adapter — usando claude CLI como fallback", flush=True)
            adapter = ProviderRegistry.get("anthropic")

        # Pre-flight: providers que precisam de API Key (todos exceto Anthropic, que usa OAuth)
        # verificam se a chave está presente ANTES de disparar o CLI/REST para evitar que
        # uma chave ausente ou vazia sobrescreva credenciais válidas de outros providers.
        key_env_name = adapter.key_env()
        if (key_env_name and agent_provider != "anthropic" and not os.environ.get(key_env_name)
                and not adapter.auth_status(agent_cli_path).get("has_key")):
            human = await repo.get_human_profile(pool)
            human_name = human.get("display_name", "") if human else ""
            await _post_funny_prebuilt(
                pool, broadcast, agent_code, thread_id,
                _funny_config_error(human_name),
                technical_detail=f"{key_env_name} não configurada para o provider '{agent_provider}'",
            )
            return

        if isinstance(adapter, RESTAdapter):
            await _run_rest_adapter(
                pool, agent_code, thread_id, broadcast,
                adapter=adapter, prompt=prompt, model=agent_model,
            )
        else:
            if read_only and not adapter.uses_claude_code:
                print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: MODO TESTE recusado - "
                      f"provider '{agent_provider}' nao tem bloqueio de escrita garantido", flush=True)
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    "Nesta conversa de teste eu fico de fora: meu provedor de IA não tem como "
                    "garantir o modo somente leitura, e não quero arriscar mexer no projeto real.",
                )
                return
            if not keep_open:
                live_agents.drop(session_key)   # a opcao foi desligada
            stay_open = (live_agents.enabled() and keep_open and not idle and kind != "stopped"
                         and (project_dir / ".mcp.json").is_file())
            transport = await asyncio.to_thread(
                adapter.build_transport, None if stay_open and adapter.uses_claude_code else _one_line(prompt),
                agent_model, agent_cli_path)
            opened: CLITransport | None = None   # quando ficar aberto pede outro comando; transport vira a reserva
            hub_mcp = project_dir / ".mcp.json"
            if not adapter.uses_claude_code:
                scaffold.write_agents_md(project_dir)   # sempre com o protocolo e as diretrizes atuais
                transport.command += adapter.workspace_flags(project_dir, connectors)
                if stay_open:
                    opened = await asyncio.to_thread(
                        adapter.build_live_transport, project_dir, agent_model, agent_cli_path, connectors)
                    stay_open = opened is not None
            # So com --mcp-config o Claude CLI espera o hub conectar; lendo o .mcp.json sozinho, ele
            # pode comecar sem get_thread/post_message quando a conexao demora.
            if not read_only and adapter.uses_claude_code and hub_mcp.is_file():
                transport.command += f' --mcp-config "{hub_mcp}"'
                if not connectors:   # so o chat: abre mais rapido
                    transport.command += " --strict-mcp-config"
            if read_only:
                if not hub_mcp.is_file():
                    print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: MODO TESTE recusado - "
                          f"{hub_mcp} nao existe", flush=True)
                    await _post_funny_prebuilt(
                        pool, broadcast, agent_code, thread_id,
                        "Nesta conversa de teste eu fico de fora: meu workspace não tem a "
                        "configuração do hub (.mcp.json) para rodar em modo somente leitura.",
                    )
                    return
                transport.command += (
                    f' --disallowedTools "{" ".join(READ_ONLY_BLOCKED_TOOLS)}"'
                    f' --strict-mcp-config --mcp-config "{hub_mcp}"'
                )
                print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: MODO TESTE - escrita bloqueada", flush=True)
            # Injeta o thread_id no ambiente para que o MCP server saiba em qual thread
            # continuar, evitando que o agente abra uma thread nova ao chamar post_message.
            env_extras = {**(transport.env_extras or {}), "AGENT_HUB_THREAD_ID": str(thread_id)}
            # Resposta a outro agente nao aciona mais ninguem (evita pingue-pongue).
            turn_info: dict[str, str] = {}
            if is_agent_dispatch:
                turn_info["AGENT_HUB_IS_AGENT_REPLY"] = "1"
            if idle:
                turn_info["AGENT_HUB_SOCIAL"] = "idle"
            if opened:
                opened.env_extras = {**opened.env_extras, "AGENT_HUB_THREAD_ID": str(thread_id)}
            if opened or not stay_open:
                env_extras.update(turn_info)
            # Carrega as ferramentas MCP direto, sem ToolSearch.
            if adapter.uses_claude_code:
                env_extras.setdefault("ENABLE_TOOL_SEARCH", "false")
            transport.env_extras = env_extras

            def words(talk: str, warm: bool) -> str:
                return notes + (_next_prompt(thread_id, talk, floor, social) if warm
                                else _combined_prompt(thread_id, has_coding_phase, floor, social, talk))

            async def run_live(stats: dict[str, Any]) -> tuple[bytes, bytes]:
                run = functools.partial(
                    _run_live, pool, agent_id, agent_code, thread_id, project_dir, broadcast,
                    words=words, turn_info=turn_info, stats=stats)
                if opened is None:
                    return await run(transport=transport)
                return await _live_or_fresh(
                    session_key, stats, run(transport=opened, agent_class=rpc_live.PROTOCOLS[opened.live_protocol]),
                    functools.partial(
                        _run_streaming, transport.command, str(project_dir), agent_code, thread_id, broadcast,
                        asyncio.get_running_loop(), extra_env=transport.env_extras, stats=stats))

            live = run_live if stay_open else None
            await _run_headless(
                pool, agent_id, agent_code, thread_id, project_dir, broadcast,
                prompt=prompt, transport=transport,
                model=agent_model, provider=agent_provider, live=live, asked_at=asked_at,
            )
    finally:
        _active_sessions.pop(session_key, None)
        _stopped.discard(session_key)
        try:
            await pool.execute(
                "DELETE FROM dispatch_locks WHERE agent_id = ?1 AND thread_id = ?2",
                agent_id, thread_id,
            )
        except Exception as unlock_exc:
            print(f"[{_ts()}] [dispatch] erro ao liberar DB lock ({agent_code} thread={thread_id}): {unlock_exc!r}", flush=True)
        await broadcast({"event": "session_stop", "agent_code": agent_code, "thread_id": thread_id})
        pending = _pending_followups.pop(session_key, None)
        if pending is not None:
            print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: chegou mensagem durante a resposta - "
                  "voltando a ela", flush=True)
            again = dict(pending)
            meta = again.get("metadata") or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, ValueError):
                    meta = {}
            again["metadata"] = {**meta, "followup": True}
            _followup_inflight.add(session_key)

            async def _redispatch() -> None:
                try:
                    task = asyncio.create_task(_maybe_dispatch(pool, again, broadcast))
                    # libera quando a nova sessao comecou (ou o dispatch terminou sem rodar)
                    for _ in range(60):
                        if session_key in _active_sessions or task.done():
                            break
                        await asyncio.sleep(0.5)
                finally:
                    _followup_inflight.discard(session_key)

            asyncio.create_task(_redispatch())


def _parse_activity(line: str) -> str | None:
    """Extrai texto legivel de uma linha stream-json do Claude CLI para exibir no
    painel de atividade do dashboard enquanto o agente trabalha."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    etype = event.get("type")
    if etype == "system" and event.get("subtype") == "init":
        # Versoes recentes do Claude CLI listam as ferramentas como strings; antigas, como objetos.
        tools = [t if isinstance(t, str) else t.get("name", "") for t in event.get("tools", [])]
        tools = [t for t in tools if t]
        return f"iniciando ({len(tools)} ferramentas disponiveis)"
    if etype == "assistant":
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use":
                name = block.get("name", "?")
                inp = block.get("input", {})
                for key in ("path", "file_path", "command", "pattern", "query", "content"):
                    if key in inp:
                        return f"{name}: {str(inp[key])[:120]}"
                return name
            if block.get("type") == "text":
                text = block.get("text", "").strip()
                if text:
                    return text[:150]
    if etype == "result":
        return f"concluido ({event.get('subtype', 'ok')})"
    return None


def started_without_hub(stdout: bytes) -> bool:
    """True se o Claude CLI comecou sem as ferramentas do chat e o agente nao usou nenhuma outra
    (ou seja, da para repetir a execucao sem refazer trabalho)."""
    missing = False
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "system" and event.get("subtype") == "init" and "tools" in event:
            missing = not any("post_message" in str(t) for t in event["tools"])
        elif event.get("type") == "assistant":
            if any(b.get("type") == "tool_use" for b in event.get("message", {}).get("content", [])):
                return False
    return missing


def finished_well(stdout: bytes) -> bool:
    """O CLI chegou ao fim com um texto final do agente (e nao foi interrompido nem deu erro)."""
    for line in reversed(stdout.decode("utf-8", errors="replace").splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return not event.get("is_error") and bool(str(event.get("result") or "").strip())
    return False


def finished_well_or_silent(stdout: bytes) -> bool:
    """A resposta terminou sem erro (o texto final pode ser vazio): da para manter o agente aberto."""
    last = stdout.decode("utf-8", errors="replace").rsplit("\n", 1)[-1]
    try:
        return not json.loads(last).get("is_error")
    except (json.JSONDecodeError, AttributeError):
        return False


def writing_started(line: str) -> bool | None:
    """Evento parcial do stream-json: True se o agente comecou a escrever uma mensagem para o
    chat, False se e outro evento parcial, None se a linha nao e parcial."""
    if not line.startswith('{"type":"stream_event"'):
        return None
    event = json.loads(line).get("event") or {}
    block = event.get("content_block") or {}
    return (event.get("type") == "content_block_start" and block.get("type") == "tool_use"
            and block.get("name", "").endswith("__post_message"))


class _StreamHandler:
    """Le os eventos de uma execucao, mostra a atividade no chat e guarda a saida."""

    def __init__(self, agent_code: str, thread_id: int, broadcast_fn: BroadcastFn,
                 loop: asyncio.AbstractEventLoop, stream_json: bool = True) -> None:
        self._agent, self._thread, self._loop = agent_code, thread_id, loop
        self._broadcast, self._json = broadcast_fn, stream_json
        self._translator = cli_events.EventTranslator()
        self._watch = cli_events.WritingWatch()
        self._writing = False
        self.clock = activity.RunClock()
        self.lines: list[str] = []

    def _send(self, event: dict) -> None:
        asyncio.run_coroutine_threadsafe(
            self._broadcast({**event, "agent_code": self._agent, "thread_id": self._thread}), self._loop)

    def _write(self, writing: bool, line: str = "") -> None:
        if writing != self._writing:
            self._writing = writing
            self._send({"event": "agent_writing", "writing": writing,
                        "reading": not writing and '"type":"assistant"' in line[:40]})

    def feed(self, raw: bytes) -> None:
        line = raw.decode("utf-8", errors="replace").rstrip()
        if not line:
            return
        try:
            started = writing_started(line) if self._json else None
        except Exception:
            started = False
        if started:
            self._write(True)
            self._send({"event": "agent_status", "text": "escrevendo"})
        if started is not None:
            return   # eventos parciais so servem para o aviso acima
        for event in (self._translator.feed(line) if self._json else [line]):
            self._handle(event)

    def _handle(self, line: str) -> None:
        self.lines.append(line)
        # Nunca deixar o leitor morrer: se ele parar, ninguem esvazia o pipe de stdout,
        # o buffer enche e o CLI do agente trava para sempre no proximo print.
        text = status = None
        try:
            if self._translator.translated:
                change = self._watch.feed(line)
                if change is not None:
                    self._write(change, line)
            elif '"type":"user"' in line[:40]:   # a mensagem ja foi postada
                self._write(False)
            if self._json:
                text = _parse_activity(line)
                event = json.loads(line)
                status = self.clock.feed(event) if isinstance(event, dict) else None
            else:
                text = line[:150]
        except Exception as exc:
            print(f"[{_ts()}] [streaming] {self._agent}: evento ignorado ({exc!r})", flush=True)
        if text:
            print(f"[{_ts()}] [timing] {self._agent} +{self.clock.elapsed():5.1f}s {text[:100]}", flush=True)
            self._send({"event": "agent_activity", "text": text})
        if status == "pensando" and self._writing:   # Codex e Gemini: ver WritingWatch
            status = "escrevendo"
        if status:
            self._send({"event": "agent_status", "text": status})

    def output(self) -> bytes:
        return "\n".join(self.lines).encode("utf-8")


def _run_streaming(
    command: str,
    cwd: str,
    agent_code: str,
    thread_id: int,
    broadcast_fn: BroadcastFn,
    loop: asyncio.AbstractEventLoop,
    timeout: int = RUN_TIMEOUT_SECONDS,
    extra_env: dict[str, str] | None = None,
    stream_json: bool = True,
    stats: dict[str, Any] | None = None,
) -> tuple[bytes, bytes]:
    """Executa o CLI do agente e transmite cada acao via WebSocket em tempo real.
    Roda em thread sincrona (asyncio.to_thread) porque leitura linha-a-linha de subprocess
    e bloqueante; asyncio.run_coroutine_threadsafe envia os eventos de atividade para o
    event loop principal sem bloquear esta thread."""
    handler = _StreamHandler(agent_code, thread_id, broadcast_fn, loop, stream_json)
    proc = subprocess.Popen(
        command, shell=True, cwd=cwd, env={**os.environ, **(extra_env or {})},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,  # evita que CLIs (ex: codex) fiquem esperando stdin
        bufsize=0,  # sem buffer no lado Python: cada readline entrega a linha assim que chega
    )
    session_key = f"{agent_code}:{thread_id}"
    _running_procs[session_key] = proc

    # Cada leitor fecha o seu canal quando o programa termina, inclusive se for interrompido.
    # Fechar daqui, com a leitura em andamento, poderia travar no Windows.
    def _read() -> None:
        with proc.stdout:
            for raw in iter(proc.stdout.readline, b""):
                handler.feed(raw)

    def _read_errors() -> None:
        with proc.stderr:
            stderr_parts.extend(proc.stderr)

    # As duas saidas sao lidas ao mesmo tempo: o Codex escreve o prompt inteiro no stderr e, com
    # o canal cheio, ficava parado antes de comecar.
    stderr_parts: list[bytes] = []
    reader = threading.Thread(target=_read, daemon=True)
    err_reader = threading.Thread(target=_read_errors, daemon=True)
    reader.start()
    err_reader.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)
        raise
    finally:
        _running_procs.pop(session_key, None)
    reader.join(timeout=5)
    err_reader.join(timeout=5)
    if stats is not None:
        stats["clock"] = handler.clock
    return handler.output(), b"".join(stderr_parts)


async def _run_live(
    pool: Database, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn, *, transport: CLITransport, words: Callable[[str, bool], str],
    turn_info: dict[str, str], stats: dict[str, Any], timeout: int = RUN_TIMEOUT_SECONDS,
    agent_class: type[live_agents.LiveAgent] = live_agents.LiveAgent,
) -> tuple[bytes, bytes]:
    """Entrega a mensagem ao agente aberto (ou abre um). words monta o texto a partir da conversa:
    inteira para quem acabou de abrir, so as mensagens novas para quem ja estava."""
    key = f"{agent_code}:{thread_id}"
    env = transport.env_extras
    loop = asyncio.get_running_loop()
    sign = await asyncio.to_thread(live_agents.signature, transport.command, env, project_dir)
    for attempt in (1, 2):
        agent = live_agents.get(key, sign) if attempt == 1 else None
        warm = agent is not None
        if agent is None:
            await broadcast({"event": "agent_status", "agent_code": agent_code, "thread_id": thread_id,
                             "text": "visualizando"})
            agent = await asyncio.to_thread(
                live_agents.launch, key, sign, transport.command, project_dir, env, agent_class)
        handler = _StreamHandler(agent_code, thread_id, broadcast, loop)
        _running_procs[key] = agent.proc
        keep = finished = False
        try:
            newest = await pool.fetchval(
                "SELECT coalesce(max(id), 0) FROM messages WHERE thread_id = ?1", thread_id)
            talk = await conversation.read(pool, thread_id, since=agent.seen, skip=agent.own)
            await pool.execute(
                "UPDATE messages SET delivered_at = now() WHERE thread_id = ?1 AND target_agent_id = ?2 "
                "AND delivered_at IS NULL AND id <= ?3", thread_id, agent_id, newest)
            text = words(json.dumps(talk["mensagens"], ensure_ascii=False, default=str), warm)
            if key in _stopped:
                return b"", b""
            finished = await asyncio.to_thread(agent.turn, text, turn_info, handler.feed, timeout)
            agent.seen = newest
            agent.own = {r["id"] for r in await pool.fetch(
                "SELECT id FROM messages WHERE thread_id = ?1 AND sender_agent_id = ?2 AND id > ?3",
                thread_id, agent_id, newest)}
            keep = (finished and key not in _stopped and finished_well_or_silent(handler.output())
                    and not started_without_hub(handler.output()))
        except subprocess.TimeoutExpired:
            await asyncio.to_thread(_kill_proc_tree, agent.proc)
            raise
        finally:
            _running_procs.pop(key, None)
            live_agents.release(agent, keep)
        # Morreu antes de comecar a responder: abre outro e tenta de novo.
        if finished or handler.clock.tool_calls or key in _stopped:
            break
        if attempt == 1:
            print(f"[{_ts()}] [live] {key}: processo terminou sem responder - reabrindo", flush=True)
    stats.update(clock=handler.clock, warm=warm, finished=finished)
    return handler.output(), b"".join(agent.stderr)


async def _live_or_fresh(
    key: str, stats: dict[str, Any], live: Awaitable[tuple[bytes, bytes]],
    fresh: Callable[[], tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    """Tenta com o agente aberto; se ele nem chegou a trabalhar, abre um so para esta mensagem."""
    try:
        result = await live
        if key in _stopped or stats.get("finished") or stats["clock"].tool_calls:
            return result
        reason = result[1].decode("utf-8", "replace")[-300:] or "terminou sem responder"
    except subprocess.TimeoutExpired:
        raise
    except Exception as exc:
        reason = repr(exc)
        if key in _stopped:
            return b"", b""
    print(f"[{_ts()}] [live] {key}: nao deu para manter aberto ({reason}) - usando o modo comum", flush=True)
    stats.clear()
    return await asyncio.to_thread(fresh)


async def _save_metrics(
    pool: Database, agent_id: int, thread_id: int, provider: str, model: str | None,
    started: datetime, asked_at: datetime | None, stats: dict[str, Any],
) -> None:
    """Tempo de cada etapa, para acompanhar o desempenho (Configuracoes > Sistema)."""
    clock: activity.RunClock | None = stats.get("clock")
    if clock is None or _quiet.get():
        return
    try:
        await pool.execute(
            """INSERT INTO run_metrics
                 (agent_id, thread_id, provider, model, warm, reply_s, ready_s, post_s, tools_s, tool_calls, total_s)
               SELECT ?1, ?2, ?3, ?4, ?5,
                 (SELECT (julianday(min(created_at)) - julianday(?6)) * 86400 FROM messages
                   WHERE sender_agent_id = ?1 AND thread_id = ?2 AND created_at >= ?7),
                 ?8, ?9, ?10, ?11, ?12""",
            agent_id, thread_id, provider, model, bool(stats.get("warm")), asked_at or started, started,
            clock.ready_s, clock.post_s, clock.tools_s, clock.tool_calls, stats["total_s"],
        )
    except Exception as exc:
        print(f"[{_ts()}] [metrics] nao foi possivel registrar: {exc!r}", flush=True)


def _event_type(line: str) -> str:
    try:
        return json.loads(line).get("type", "?")
    except Exception:
        return "raw"


async def _run_headless(
    pool: Database, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn,
    *,
    prompt: str,
    timeout: int = RUN_TIMEOUT_SECONDS,
    transport: CLITransport,
    model: str | None = None,
    provider: str = "anthropic",
    retried: bool = False,
    live: Callable[[dict], Awaitable[tuple[bytes, bytes]]] | None = None,
    asked_at: datetime | None = None,
) -> None:
    print(
        f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: iniciando execucao headless "
        f"(provider={provider}, model={model or 'default'})",
        flush=True,
    )

    session_key = f"{agent_code}:{thread_id}"
    if session_key in _stopped:
        return
    start_ts = datetime.now(timezone.utc)
    loop = asyncio.get_running_loop()

    try:
        stats: dict[str, Any] = {}
        if live is not None:
            stdout, stderr = await live(stats)
        else:
            stdout, stderr = await asyncio.to_thread(
                _run_streaming,
                transport.command, str(project_dir), agent_code, thread_id, broadcast, loop, timeout,
                transport.env_extras or None, transport.stream_json, stats,
            )
    except subprocess.TimeoutExpired:
        await _post_funny_prebuilt(pool, broadcast, agent_code, thread_id, _funny_timeout())
        return
    except Exception as exc:
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            f"Erro ao iniciar minha execução automática: {exc!r}",
        )
        return

    if session_key in _stopped:
        print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: interrompido", flush=True)
        return

    if "clock" in stats:
        stats["total_s"] = stats["clock"].elapsed()
        await _save_metrics(pool, agent_id, thread_id, provider, model, start_ts, asked_at, stats)

    summary = _extract_summary(stdout, stderr, stream_json=transport.stream_json)
    tech_log = _extract_technical_log(stdout) if transport.stream_json else None

    # Limite de uso, erro de autenticacao, etc.
    stderr_text = stderr.decode("utf-8", errors="replace")
    # No stream-json o stdout inclui o conteudo lido pelas ferramentas; os detectores
    # olham so o resultado final, o stderr e os eventos de erro.
    if transport.stream_json:
        all_output = summary + "\n" + stderr_text + "\n" + _cli_error_events(stdout)
    else:
        all_output = summary + "\n" + stderr_text + "\n" + stdout.decode("utf-8", errors="replace")
    # Se o agente ja respondeu nesta execucao, nao ha erro a reportar.
    already_posted = await pool.fetchval(
        "SELECT EXISTS(SELECT 1 FROM messages WHERE sender_agent_id = ?1 AND created_at > ?2 "
        "AND thread_id = ?3 AND content NOT LIKE '[execucao automatica]%')",
        agent_id, start_ts, thread_id,
    )
    if already_posted:
        all_output = ""
    limit_info = _detect_limit(all_output)
    if limit_info:
        kind, reset_time = limit_info
        # O limite e da conta: so um agente avisa por rodada.
        now = time.monotonic()
        last = _limit_announced.get(thread_id)
        if last is not None and now - last < _LIMIT_ANNOUNCE_WINDOW:
            print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: limite de uso - "
                  "outro agente ja avisou nesta conversa", flush=True)
            return
        _limit_announced[thread_id] = now
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            _funny_spend_limit(kind, reset_time),
        )
        return

    # Detecta erros de autenticacao / configuracao incorreta do provider.
    if _detect_auth_error(all_output):
        human = await repo.get_human_profile(pool)
        human_name = human.get("display_name", "") if human else ""
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            _funny_config_error(human_name),
            technical_detail=all_output[:3000],
        )
        return

    # Detecta CLIs que exigem terminal real (TTY) e falham via pipe/subprocess.
    if _detect_tty_error(all_output):
        human = await repo.get_human_profile(pool)
        human_name = human.get("display_name", "") if human else ""
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            _funny_tty_error(human_name),
            technical_detail=all_output[:3000],
        )
        return

    # Detecta modelo incompatível com conta ChatGPT no Codex CLI.
    if _detect_codex_model_error(all_output):
        human = await repo.get_human_profile(pool)
        human_name = human.get("display_name", "") if human else ""
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            _funny_codex_model_error(human_name),
            technical_detail=all_output[:3000],
        )
        return

    # Sem as ferramentas do chat ele nao leu a conversa: o texto final nao serve para publicar.
    if ProviderRegistry.get(provider).uses_claude_code and started_without_hub(stdout):
        print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: iniciou sem as ferramentas do hub"
              f"{' de novo' if retried else ' - tentando outra vez'}", flush=True)
        if not retried:
            await _run_headless(
                pool, agent_id, agent_code, thread_id, project_dir, broadcast, prompt=prompt,
                timeout=timeout, transport=transport, model=model, provider=provider, retried=True,
                live=live, asked_at=asked_at)
            return
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            "Não consegui abrir a conversa agora. Pode mandar de novo?",
            technical_detail="O Claude CLI iniciou duas vezes sem as ferramentas do agent-hub (MCP).",
        )
        return

    # Busca as mensagens que o agente postou durante esta execucao (via post_message MCP).
    agent_messages = await pool.fetch(
        "SELECT id FROM messages WHERE sender_agent_id = ?1 AND created_at > ?2 AND thread_id = ?3",
        agent_id, start_ts, thread_id,
    )
    reacted = _chat_calls(stdout, "react") if transport.stream_json else []
    for call in reacted:
        message = await repo.get_message(pool, call.get("message_id"))
        if message:
            await broadcast({"event": "message_reactions", "id": message["id"], "thread_id": message["thread_id"],
                             "reactions": (message.get("metadata") or {}).get("reactions") or {}})

    # Chamou post_message (ex: so [PASSO], descartado pelo MCP): nao publica o texto final.
    posted_texts = _post_message_calls(stdout) if transport.stream_json else []
    if not agent_messages and (posted_texts or reacted or is_pass(summary)):
        _register_pass(agent_code, thread_id, summary, *posted_texts)
    elif not agent_messages and _quiet.get():
        print(f"[{_ts()}] [idle] {agent_code} thread={thread_id}: nada publicado", flush=True)
    elif not agent_messages and transport.stream_json and not finished_well(stdout):
        # Interrompido ou com erro: a saida crua ("^C", eventos) nao e resposta dele.
        await _post_funny_prebuilt(
            pool, broadcast, agent_code, thread_id,
            "Não consegui terminar de responder agora. Pode mandar de novo?",
            technical_detail=(summary + "\n\n" + stderr_text).strip()[:3000],
        )
    elif not agent_messages:
        # Agente nao chamou post_message: posta o summary como fallback visivel.
        await repo.post_message(
            pool, thread_id=thread_id, sender_type="agent", sender_agent_code=agent_code,
            msg_type="note", notify_target=False, content=strip_pass(summary),
            technical_detail=tech_log or None,
        )
    else:
        # Injeta o log tecnico nas mensagens que o proprio agente postou (sem sobrescrever
        # se o agente ja preencheu technical_detail manualmente via MCP).
        if tech_log:
            ids = [r["id"] for r in agent_messages]
            updated = await pool.fetch(
                """UPDATE messages SET technical_detail = ?1
                   WHERE id IN (SELECT value FROM json_each(?2)) AND technical_detail IS NULL
                   RETURNING id""",
                tech_log, ids,
            )
            # Notifica o browser para adicionar o botao "detalhes tecnicos" em tempo real
            for row in updated:
                await broadcast({"event": "message_updated", "id": row["id"], "technical_detail": tech_log})

        # Se o modelo bateu no limite de tokens, a ultima mensagem pode estar truncada.
        # Appenda um aviso visivel para que o humano saiba e peca ao agente para continuar.
        if _detect_max_tokens(stdout):
            last_id = agent_messages[-1]["id"]
            await pool.execute(
                "UPDATE messages SET content = content || ?1 WHERE id = ?2",
                "\n\n⚠️ [mensagem pode estar incompleta — limite de tokens atingido. Peça para continuar.]",
                last_id,
            )
            await broadcast({
                "event": "message_content_updated",
                "id": last_id,
                "thread_id": thread_id,
                "content": (await pool.fetchval(
                    "SELECT content FROM messages WHERE id = ?1", last_id
                )),
            })

        await _log_note(pool, agent_code, thread_id, summary)


def _detect_max_tokens(stdout: bytes) -> bool:
    """Retorna True se o stream-json contiver stop_reason=max_tokens — indica que a
    resposta do modelo foi cortada pelo limite de tokens de saida."""
    text = stdout.decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            stop = event.get("stop_reason") or ""
            return "max_tokens" in stop.lower()
    return False


def _extract_technical_log(stdout: bytes) -> str:
    """Monta um log tecnico legivel a partir do stream-json capturado durante a execucao
    headless: cada tool_use com seu argumento principal, o resultado (truncado) e os
    blocos de texto do assistente (onde aparecem analises e diffs). Armazenado em
    technical_detail das mensagens postadas pelo agente nessa execucao. Vazio se ele so
    conversou: o log apenas repetiria a mensagem."""
    text = stdout.decode("utf-8", errors="replace")
    parts: list[str] = []
    worked = False
    # mapa tool_use_id -> nome, para correlacionar com o tool_result correspondente
    pending_tools: dict[str, str] = {}
    chat: set[str] = set()

    for raw_line in text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue

        etype = event.get("type")

        if etype == "assistant":
            for block in event.get("message", {}).get("content", []):
                btype = block.get("type")
                if btype == "tool_use":
                    name = block.get("name", "?")
                    tool_id = block.get("id", "")
                    if activity.tool_name(name) in activity.CHAT_TOOLS:
                        chat.add(tool_id)
                        continue
                    worked = True
                    inp = block.get("input", {})
                    primary = next(
                        (str(inp[k]) for k in ("path", "file_path", "command", "pattern", "query", "content") if k in inp),
                        json.dumps(inp, ensure_ascii=False),
                    )
                    parts.append(f"[{name}] {primary[:300]}")
                    pending_tools[tool_id] = name
                elif btype == "text":
                    t = block.get("text", "").strip()
                    if t:
                        parts.append(t)

        elif etype == "user":
            # tool_result chega empacotado como mensagem "user"
            for block in event.get("message", {}).get("content", []):
                if block.get("type") != "tool_result":
                    continue
                tool_id = block.get("tool_use_id", "")
                if tool_id in chat:
                    continue
                tool_name = pending_tools.pop(tool_id, "?")
                content = block.get("content", "")
                if isinstance(content, list):
                    result_text = " ".join(
                        b.get("text", "") for b in content if b.get("type") == "text"
                    ).strip()
                else:
                    result_text = str(content).strip()
                if result_text:
                    # Mostra so as primeiras linhas do resultado para nao explodir o campo
                    preview_lines = result_text.splitlines()[:30]
                    preview = "\n".join(preview_lines)
                    if len(preview_lines) < len(result_text.splitlines()):
                        preview += f"\n… ({len(result_text.splitlines())} linhas no total)"
                    parts.append(f"  ↳ {preview}")

    if not worked:
        return ""
    return "\n\n".join([conversation.AUTO_LOG, *(p for p in parts if p)]).strip()


def _extract_summary(stdout: bytes, stderr: bytes, *, stream_json: bool = True) -> str:
    """Extrai o resultado final da execucao.
    Com stream_json, procura o evento type=result (ver cli_events); sem, usa a saida crua."""
    text = cli_events.translate(stdout.decode("utf-8", errors="replace"))
    if not stream_json:
        err = stderr.decode("utf-8", errors="replace")
        clean = _strip_codex_banner(text) or _strip_codex_banner(err)
        return (clean or "(execucao automatica sem saida)")[:2000]
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
            if event.get("type") == "result":
                r = event.get("result") or ""
                return r[:2000] if r else "(resultado vazio)"
        except json.JSONDecodeError:
            continue
    # fallback: formato antigo (json unico) ou saida crua
    try:
        parsed = json.loads(text)
        r = parsed.get("result") or json.dumps(parsed)
        return r[:2000]
    except Exception:
        pass
    err = stderr.decode("utf-8", errors="replace")
    return (text or err or "(execucao automatica sem saida)")[:2000]


def get_dispatcher_status() -> dict:
    """Estado atual do dispatcher — consumido pelo endpoint /api/health."""
    active = len(_active_sessions)
    sem = _dispatch_sem
    if sem is None:
        return {"active": active, "max": MAX_CONCURRENT_DISPATCHES, "waiting": 0}
    waiting = len(getattr(sem, "_waiters", None) or [])
    return {"active": active, "max": MAX_CONCURRENT_DISPATCHES, "waiting": waiting}


async def _log_note(pool: Database, agent_code: str, thread_id: int, text: str) -> None:
    """Log interno de auditoria (prefixo "[execucao automatica]", oculto no dashboard)."""
    await repo.post_message(
        pool, thread_id=thread_id, sender_type="agent", sender_agent_code=agent_code,
        msg_type="note", notify_target=False, content=f"[execucao automatica] {text}",
    )
