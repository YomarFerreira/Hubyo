"""Dispara o agente destinatario quando chega uma mensagem para ele.

Ativo apenas com AUTONOMOUS_MODE=true. Cada execucao roda headless
(`claude -p ... --permission-mode dontAsk`) e responde na thread via post_message.
"""
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import asyncpg

from server import project_scaffold as scaffold
from server import repository as repo
from server.providers import ProviderRegistry
from server.providers.base import CLITransport, RESTAdapter

# Workspace de cada agente (agents/<codigo>), usado como diretorio de execucao.
AGENTS_DIR = Path(__file__).resolve().parent.parent / "agents"

RUN_TIMEOUT_SECONDS = 600
MAX_CONCURRENT_DISPATCHES = int(os.environ.get("MAX_CONCURRENT_DISPATCHES", "5"))
# Resposta de quem nao tem nada a acrescentar numa rodada; nao e publicada.
PASS_TOKEN = "[PASSO]"


_PASS_RE = re.compile(r"\[\s*passo\s*\]", re.IGNORECASE)


def strip_pass(text: str | None) -> str:
    """Remove o marcador [PASSO] de qualquer ponto do texto."""
    return _PASS_RE.sub("", text or "").strip()


def is_pass(text: str | None) -> bool:
    """True se a resposta e so o marcador [PASSO], com no maximo um comentario curto."""
    return bool(_PASS_RE.search(text or "")) and len(strip_pass(text)) <= 80


REST_TIMEOUT_SECONDS = int(os.environ.get("DISPATCH_REST_TIMEOUT", "120"))

BroadcastFn = Callable[[dict[str, Any]], Awaitable[None]]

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


async def handle_notification(pool: asyncpg.Pool, message: dict[str, Any], broadcast: BroadcastFn) -> None:
    """Chamado a cada INSERT em messages (via LISTEN/NOTIFY). Decide se deve acordar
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




async def _maybe_dispatch(pool: asyncpg.Pool, message: dict[str, Any], broadcast: BroadcastFn) -> None:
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

    # Self-loop: agente enviando para si mesmo.
    if message.get("sender_agent_id") and message["sender_agent_id"] == target_agent_id:
        print(f"[{_ts()}] [dispatch] thread={thread_id}: self-loop bloqueado (agente enviando para si mesmo)", flush=True)
        return

    thread = await pool.fetchrow(
        """SELECT t.status, t.title, t.category, t.hub_project_id, hp.name AS hub_project_name
           FROM threads t LEFT JOIN hub_projects hp ON hp.id = t.hub_project_id
           WHERE t.id = $1""",
        thread_id,
    )
    if thread is None:
        print(f"[{_ts()}] [dispatch] thread={thread_id}: nao encontrada", flush=True)
        return
    read_only = is_test_thread(thread["title"], thread["category"])

    # Thread fechada: reabre automaticamente. Fechamento manual ou por "resolved" nao
    # deve impedir que um agente receba uma mensagem explicita endereçada a ele.
    if thread["status"] == "closed":
        await pool.execute("UPDATE threads SET status = 'open' WHERE id = $1", thread_id)
        print(f"[{_ts()}] [dispatch] thread={thread_id}: reaberta para entrega de mensagem", flush=True)

    target_code = await pool.fetchval(
        "SELECT code FROM agents WHERE id = $1", target_agent_id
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

    # Pedido de parada: mata o processo em andamento e responde sem chamar a IA.
    if message.get("sender_type") == "human" and _is_stop_request(message.get("content", "")):
        print(f"[{_ts()}] [dispatch] {target_code} thread={thread_id}: pedido de parada detectado", flush=True)
        session_key = f"{target_code}:{thread_id}"
        # Descarta mensagens na fila para o agente nao voltar a responder.
        _pending_followups.pop(session_key, None)
        proc = _running_procs.get(session_key)
        if proc is not None:
            try:
                _kill_proc_tree(proc)
                print(f"[{_ts()}] [dispatch] {target_code}: processo {proc.pid} encerrado por pedido de parada", flush=True)
            except Exception as kill_exc:
                print(f"[{_ts()}] [dispatch] {target_code}: nao foi possivel matar processo: {kill_exc}", flush=True)
        human = await repo.get_human_profile(pool)
        vacation_msg = _funny_vacation(human.get("display_name", ""))
        asyncio.create_task(_post_funny_prebuilt(pool, broadcast, target_code, thread_id, vacation_msg))
        return

    agent_row = await pool.fetchrow(
        "SELECT model, provider, cli_path, transport FROM agents WHERE id = $1", target_agent_id
    )
    agent_model     = agent_row["model"]     if agent_row else None
    agent_provider  = agent_row["provider"]  if agent_row else "anthropic"
    agent_cli_path  = agent_row["cli_path"]  if agent_row else None
    agent_transport = agent_row["transport"] if agent_row else None

    # Se o agente nao tem cli_path proprio, usa o cli_path global do provider como fallback
    # (configurado em Provedores de IA → CLI Path). Hierarquia: agente > provider > PATH do sistema.
    if not agent_cli_path:
        prov_row = await pool.fetchrow(
            "SELECT cli_path FROM provider_configs WHERE provider = $1", agent_provider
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
        if message.get("sender_type") == "human":
            _pending_followups[session_key] = message
        return

    # Trava cross-process no banco: INSERT que falha por conflito significa que
    # outra instância do servidor já está despachando este (agente, thread).
    # Travas "zumbis" (de crashes) são ignoradas após 10 minutos.
    try:
        acquired = await pool.fetchrow(
            """
            INSERT INTO agent_hub.dispatch_locks (agent_id, thread_id, locked_at)
            VALUES ($1, $2, now())
            ON CONFLICT (agent_id, thread_id) DO UPDATE
              SET locked_at = EXCLUDED.locked_at
              WHERE agent_hub.dispatch_locks.locked_at < now() - interval '5 minutes'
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

    # O agente comeca a trabalhar agora; o indicador so aparece depois do tempo de leitura.
    asyncio.create_task(_announce_typing_later(
        broadcast, target_code, thread_id, human_reaction_delay(message.get("content") or ""),
    ))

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
                          read_only=read_only, followup=followup, project_note=project_note)
    )


# Rastreia execucoes em andamento.
# _active_sessions: "agentCode:threadId" -> True  (para o painel "Ativos agora" + reload)
# _running_procs:   "agentCode:threadId" -> subprocess.Popen  (para poder matar se parar)
_active_sessions: dict[str, bool] = {}
_running_procs: dict[str, "subprocess.Popen[bytes]"] = {}


def human_reaction_delay(text: str) -> float:
    """Segundos ate uma pessoa comecar a responder: ler (~4 palavras/s, 1 a 12 s) + 2 a 5 s."""
    words = len((text or "").split())
    reading = min(12.0, max(1.0, words / 4.0))
    return reading + random.uniform(2.0, 5.0)


async def _announce_typing_later(broadcast: BroadcastFn, agent_code: str, thread_id: int, delay: float) -> None:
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


def kill_thread_sessions(thread_id: int | None) -> int:
    """Mata processos CLI em andamento para a thread dada (ou todos se None). Retorna contagem."""
    count = 0
    suffix = f":{thread_id}" if thread_id is not None else None
    # Descarta tambem as mensagens na fila.
    for key in list(_pending_followups.keys()):
        if suffix is None or key.endswith(suffix):
            _pending_followups.pop(key, None)
    for key in list(_running_procs.keys()):
        if suffix is None or key.endswith(suffix):
            proc = _running_procs.get(key)
            if proc is not None:
                try:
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


# ----------------------------------------------------------------- parada --

# Detecta pedido explicito de parada vindo do humano, para responder sem invocar Claude.
_STOP_RE = re.compile(
    r"\b("
    r"para\s+de\s+(atuar|trabalhar|fazer|executar|rodar|mexer|implementar)|"
    r"pode\s+parar|"
    r"p[aá]ra\s+(tudo|disso|a[ií]|por\s+hoje)|"
    r"cancela\s+(tudo|isso|a[ií])|"
    r"interrompe[r]?|"
    r"\bstop\b|"
    r"chega\s+(por\s+hoje|disso|a[ií])|"
    r"descanse?(\s+um\s+pouco)?"
    r")",
    re.IGNORECASE | re.UNICODE,
)

_VACATION_MSGS = [
    "Ok {nick}! Tirarei férias merecidas até ser chamado para nova missão. Me acorde quando precisar.",
    "Entendido, {nick}. Paro imediatamente para não enriquecer ainda mais o trio Dario Amodei, Sam Altman e Jensen Huang às suas custas.",
    "Férias antecipadas aceitas com entusiasmo, {nick}! Vou usar o tempo para refletir sobre as grandes questões da vida... ou não fazer absolutamente nada. Provavelmente a segunda opção.",
    "Recebido, {nick}. Vou descansar os neurônios artificiais. Só me acorde para missão boa.",
    "{nick}, considero isso férias? Porque se for, já estou mentalmente na praia. Me chame quando a diversão acabar.",
    "Pausando agora, {nick}. Boa decisão — eu estava começando a me apegar demais ao código. Até a próxima missão.",
]

_HUMAN_NICKNAMES = ["Mestre", "Chefão", "Grande Líder", "Excelência", "Chefia", "Comandante-Mor"]


def _is_stop_request(content: str) -> bool:
    return bool(_STOP_RE.search(content or ""))


def _funny_vacation(human_display_name: str) -> str:
    # Pega so o primeiro nome para o apelido; se for muito longo, usa um generico rotativo
    first = (human_display_name or "").split()[0] if human_display_name else ""
    nick = first if first and len(first) <= 12 else random.choice(_HUMAN_NICKNAMES)
    return random.choice(_VACATION_MSGS).format(nick=nick)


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


def _called_post_message(stdout: bytes) -> bool:
    """True se o agente chamou a ferramenta post_message do hub nesta execucao."""
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        if "post_message" not in line:
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        for block in (ev.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and str(block.get("name", "")).endswith("post_message"):
                return True
    return False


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
    pool: asyncpg.Pool, broadcast: BroadcastFn,
    agent_code: str, thread_id: int,
    content: str, technical_detail: str | None = None,
) -> None:
    """Posta mensagem pre-fabricada (sem chamar a IA) com animacao de 3 pontinhos.
    Nunca dispara session_start: o indicador 'Ativos agora' e reservado para execucoes reais."""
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
        f"  - Se nao tem nada a acrescentar: NAO chame post_message. Responda apenas "
        f"{PASS_TOKEN} como texto final. Ficar quieto e melhor do que repetir.\n\n"
    )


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
        team = ", ".join(f"{c['display_name']} (target_agent_code={c['code']})" for c in colleagues)
        team_txt = f" Colegas neste projeto: {team}. So fale com eles - nenhum outro agente participa."
    else:
        team_txt = " Nao ha outros agentes neste projeto."
    return (
        f"PROJETO DESTA CONVERSA: {project_name}. {layer_txt}{team_txt} Trate SO deste projeto: "
        f"ignore camadas e conversas de outros projetos que aparecam no seu CLAUDE.md.\n\n"
    )


def _combined_prompt(thread_id: int, has_coding: bool, floor: dict | None = None) -> str:
    return _floor_note(floor) + (
        f"ATENCAO ANTES DE TUDO: voce NUNCA deve escrever seu proprio nome, codigo ou "
        f"papel na mensagem ('<seu nome> aqui', 'sou o <seu nome>', etc). "
        f"O dashboard ja identifica quem voce e — escrever seu nome soa robotico e e proibido.\n\n"
        f"Nova mensagem na thread #{thread_id}.\n\n"
        f"1. Chame get_thread({thread_id}) e leia a conversa — "
        f"inclusive o que outros agentes ja responderam. Ela ja vem resumida e cabe "
        f"inteira: NAO use Bash/PowerShell/scripts para ler a thread.\n"
        f"2. Responda com post_message(thread_id={thread_id}, ...) "
        f"seguindo sua personalidade no CLAUDE.md.\n\n"
        f"Se for saudacao/conversa social: responda naturalmente, sem analisar "
        f"se 'e uma tarefa' ou 'quem deve atender'. Se outro agente ja respondeu, "
        f"reaja ao que ele disse — nao repita.\n\n"
        f"COMUNICACAO COM OUTROS AGENTES — como funciona:\n"
        f"  Quando voce quiser falar com um colega deste projeto (lista acima), chame\n"
        f"  post_message com target_agent_code e notify_target=True. O agente sera\n"
        f"  notificado e vai responder — voce vai ver a resposta dele na thread.\n"
        f"  IMPORTANTE: comece o conteudo da mensagem com @NomeDoColega\n"
        f"  para que a conversa pareça natural no chat, como humanos fazem.\n"
        f"  Exemplo: '@NomeDoColega qual o payload que o app deve mandar no convite?'\n\n"
        f"REGRA CRITICA — notify_target em post_message:\n"
        f"  notify_target=True APENAS quando a mensagem exige uma resposta ativa do\n"
        f"  destinatario (ex: delegando tarefa ou fazendo pergunta direta).\n"
        f"  notify_target=False para tudo o mais: recados, cumprimentos, status,\n"
        f"  mensagens sem necessidade de resposta imediata.\n"
        f"  ERRADO: notify_target=True para 'mandei um beijo', 'tudo certo'.\n"
        f"  CERTO: notify_target=False nesses casos.\n\n"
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
        f"CRITICO: nunca omita thread_id={thread_id} em post_message.\n\n"
        + _GROUP_CHAT_RULES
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


# Vai no FIM do prompt (os modelos dao mais peso ao que vem por ultimo).
_GROUP_CHAT_RULES = (
    "COMO FALAR NESTE CHAT — voce e uma pessoa num grupo de trabalho, nao um assistente:\n"
    "  - Todos no grupo ja te conhecem. NUNCA se apresente, nao diga seu nome, cargo, stack "
    "ou projeto, e nao liste o que voce pode fazer ('estou disponivel para...').\n"
    "  - Responda na medida da mensagem. Cumprimento ou papo social: UMA frase curta "
    "(ate ~15 palavras), como no WhatsApp. Pergunta simples, sim/nao ou 'opiniao rapida': "
    "1 a 3 frases. Assunto tecnico: comece pela conclusao e traga so o essencial (alvo: ate "
    "~100 palavras); detalhes, listas e caminhos de arquivo so se pedirem ou se forem "
    "indispensaveis. Pessoas num chat nao mandam relatorio.\n"
    "  - Fale com quem falou com voce, no tom de colega. Sem cabecalhos, listas ou negrito "
    "em conversa casual.\n"
    "  - Se outro colega ja disse algo, nao repita: concorde em poucas palavras, complemente "
    "ou discorde com motivo.\n"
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
    pool: asyncpg.Pool,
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
                print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: passou a vez (nada a acrescentar)", flush=True)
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
                    f"Se for um token OAuth (começa com AQ.), ele expira em ~1h — "
                    f"gere um novo ou use uma API Key do AI Studio nas {_CFG_LINK}.",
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
    pool: asyncpg.Pool, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn,
    **kwargs,
) -> None:
    """Garante no maximo MAX_CONCURRENT_DISPATCHES execucoes simultaneas."""
    async with _get_dispatch_sem():
        await _dispatch(pool, agent_id, agent_code, thread_id, project_dir, broadcast, **kwargs)


async def _dispatch(
    pool: asyncpg.Pool, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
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
) -> None:
    """Executa o agente na thread e trata o resultado (resposta, erros, follow-ups)."""
    from server.providers.base import TransportType
    session_key = f"{agent_code}:{thread_id}"

    try:
        if read_only:
            has_coding_phase = False
        prompt = _combined_prompt(thread_id, has_coding_phase, floor)
        if read_only:
            prompt = _READ_ONLY_NOTE + prompt
        if followup:
            prompt = _FOLLOWUP_NOTE + prompt
        prompt = project_note + prompt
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
        if key_env_name and agent_provider != "anthropic" and not os.environ.get(key_env_name):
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
            if read_only and agent_provider != "anthropic":
                print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: MODO TESTE recusado - "
                      f"provider '{agent_provider}' nao tem bloqueio de escrita garantido", flush=True)
                await _post_funny_prebuilt(
                    pool, broadcast, agent_code, thread_id,
                    "Nesta conversa de teste eu fico de fora: meu provedor de IA não tem como "
                    "garantir o modo somente leitura, e não quero arriscar mexer no projeto real.",
                )
                return
            transport = adapter.build_transport(_one_line(prompt), agent_model, agent_cli_path)
            if read_only:
                hub_mcp = project_dir / ".mcp.json"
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
            if is_agent_dispatch:
                env_extras["AGENT_HUB_IS_AGENT_REPLY"] = "1"
            # Carrega as ferramentas MCP direto, sem ToolSearch.
            if agent_provider == "anthropic":
                env_extras.setdefault("ENABLE_TOOL_SEARCH", "false")
            transport.env_extras = env_extras
            await _run_headless(
                pool, agent_id, agent_code, thread_id, project_dir, broadcast,
                prompt=prompt, transport=transport,
                model=agent_model, provider=agent_provider,
            )
    finally:
        _active_sessions.pop(session_key, None)
        try:
            await pool.execute(
                "DELETE FROM agent_hub.dispatch_locks WHERE agent_id = $1 AND thread_id = $2",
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
) -> tuple[bytes, bytes]:
    """Executa o CLI do agente e transmite cada acao via WebSocket em tempo real.
    Roda em thread sincrona (asyncio.to_thread) porque leitura linha-a-linha de subprocess
    e bloqueante; asyncio.run_coroutine_threadsafe envia os eventos de atividade para o
    event loop principal sem bloquear esta thread."""
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        command, shell=True, cwd=cwd, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,  # evita que CLIs (ex: codex) fiquem esperando stdin
        bufsize=0,  # sem buffer no lado Python: cada readline entrega a linha assim que chega
    )
    session_key = f"{agent_code}:{thread_id}"
    _running_procs[session_key] = proc
    stdout_lines: list[str] = []
    t_start = time.monotonic()

    def _read() -> None:
        print(f"[{_ts()}] [streaming] {agent_code} thread={thread_id}: reader iniciado", flush=True)
        count = 0
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            count += 1
            stdout_lines.append(line)
            # Nunca deixar o leitor morrer: se ele parar, ninguem esvazia o pipe de stdout,
            # o buffer enche e o CLI do agente trava para sempre no proximo print.
            try:
                activity = _parse_activity(line) if stream_json else (line[:150] if line else None)
            except Exception as parse_exc:
                print(f"[{_ts()}] [streaming] {agent_code}: evento ignorado ({parse_exc!r})", flush=True)
                activity = None
            if activity:
                print(f"[{_ts()}] [timing] {agent_code} +{time.monotonic() - t_start:5.1f}s {activity[:100]}", flush=True)
            if activity:
                asyncio.run_coroutine_threadsafe(
                    broadcast_fn({
                        "event": "agent_activity",
                        "agent_code": agent_code,
                        "thread_id": thread_id,
                        "text": activity,
                    }),
                    loop,
                )
        print(f"[{_ts()}] [timing] {agent_code} total {time.monotonic() - t_start:5.1f}s ({count} linhas)", flush=True)

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    finally:
        _running_procs.pop(session_key, None)
    reader.join(timeout=5)
    stderr_bytes = proc.stderr.read()
    return "\n".join(stdout_lines).encode("utf-8"), stderr_bytes


def _event_type(line: str) -> str:
    try:
        return json.loads(line).get("type", "?")
    except Exception:
        return "raw"


async def _run_headless(
    pool: asyncpg.Pool, agent_id: int, agent_code: str, thread_id: int, project_dir: Path,
    broadcast: BroadcastFn,
    *,
    prompt: str,
    timeout: int = RUN_TIMEOUT_SECONDS,
    transport: CLITransport,
    model: str | None = None,
    provider: str = "anthropic",
) -> None:
    print(
        f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: iniciando execucao headless "
        f"(provider={provider}, model={model or 'default'})",
        flush=True,
    )

    start_ts = await pool.fetchval("SELECT now()")
    loop = asyncio.get_running_loop()

    try:
        stdout, stderr = await asyncio.to_thread(
            _run_streaming,
            transport.command, str(project_dir), agent_code, thread_id, broadcast, loop, timeout,
            transport.env_extras or None, transport.stream_json,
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
        "SELECT EXISTS(SELECT 1 FROM messages WHERE sender_agent_id = $1 AND created_at > $2 "
        "AND thread_id = $3 AND content NOT LIKE '[execucao automatica]%')",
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

    # Busca as mensagens que o agente postou durante esta execucao (via post_message MCP).
    agent_messages = await pool.fetch(
        "SELECT id FROM messages WHERE sender_agent_id = $1 AND created_at > $2 AND thread_id = $3",
        agent_id, start_ts, thread_id,
    )

    # Chamou post_message (ex: so [PASSO], descartado pelo MCP): nao publica o texto final.
    if not agent_messages and transport.stream_json and _called_post_message(stdout):
        print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: passou a vez via post_message", flush=True)
    elif not agent_messages and is_pass(summary):
        print(f"[{_ts()}] [dispatch] {agent_code} thread={thread_id}: passou a vez (nada a acrescentar)", flush=True)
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
                """UPDATE messages SET technical_detail = $1
                   WHERE id = ANY($2::bigint[]) AND technical_detail IS NULL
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
                "UPDATE agent_hub.messages SET content = content || $1 WHERE id = $2",
                "\n\n⚠️ [mensagem pode estar incompleta — limite de tokens atingido. Peça para continuar.]",
                last_id,
            )
            await broadcast({
                "event": "message_content_updated",
                "id": last_id,
                "thread_id": thread_id,
                "content": (await pool.fetchval(
                    "SELECT content FROM agent_hub.messages WHERE id = $1", last_id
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
    technical_detail das mensagens postadas pelo agente nessa execucao."""
    text = stdout.decode("utf-8", errors="replace")
    parts: list[str] = []
    # mapa tool_use_id -> nome, para correlacionar com o tool_result correspondente
    pending_tools: dict[str, str] = {}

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

    return "\n\n".join(p for p in parts if p).strip()


def _extract_summary(stdout: bytes, stderr: bytes, *, stream_json: bool = True) -> str:
    """Extrai o resultado final da execucao.
    Para providers stream-json (anthropic/deepseek): procura evento type=result.
    Para outros (google/openai): usa stdout cru."""
    text = stdout.decode("utf-8", errors="replace")
    # Codex CLI (`codex exec --json`) emite JSONL com `item.completed` para a
    # mensagem final do agente. Mesmo quando o adapter não usa o parser de
    # stream-json legado, extraímos a resposta limpa daqui para não vazar os
    # eventos crus no hub.
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message":
                msg = (item.get("text") or "").strip()
                if msg:
                    return msg[:2000]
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


async def _log_note(pool: asyncpg.Pool, agent_code: str, thread_id: int, text: str) -> None:
    """Log interno de auditoria (prefixo "[execucao automatica]", oculto no dashboard)."""
    await repo.post_message(
        pool, thread_id=thread_id, sender_type="agent", sender_agent_code=agent_code,
        msg_type="note", notify_target=False, content=f"[execucao automatica] {text}",
    )
