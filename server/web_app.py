"""Dashboard web: API REST de configuracao e WebSocket com as mensagens em tempo real."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from dotenv import load_dotenv

from server import agent_tests
from server import autonomous_runner
from server import conversation
from server import idle_chat
from server import live_agents
from server import model_check
from server import project_scaffold as scaffold
from server import repository as repo
from server import routing
from server import social
from server.config import ENV_FILE, load_settings
from server.db import Database, close_pool, get_pool
from server.providers import CLIAdapter, ProviderRegistry
from server.providers.base import default_model, default_model_env

# Carrega o .env em os.environ antes de qualquer leitura das chaves dos providers.
load_dotenv(ENV_FILE, override=True)

# Os agentes gravam as mensagens de outros processos: o servidor confere se ha novas.
WATCH_SECONDS = 0.15

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
LEARNINGS_FILE = Path(__file__).resolve().parent.parent / "templates" / "conversation_learnings_and_guidelines.md"

ALL_AGENTS_TOKEN = "@todos"

# Tarefas de dispatch agendadas (ainda no sleep de delay) por thread — para cancel via stop.
_pending_dispatch_tasks: dict[int, list[asyncio.Task]] = {}

PROVIDER_DEFS: dict[str, dict] = {
    "anthropic": {
        "label": "Anthropic (Claude)",
        "always_enabled": False,
        "needs_key": True,
        "key_env": "ANTHROPIC_API_KEY",
        "cli_name": "claude",
        "install_cmd": "npm install -g @anthropic-ai/claude-code",
        "help_key": (
            "Crie sua API Key em console.anthropic.com/settings/keys. "
            "Alternativamente, se você já estiver logado no Claude Code CLI, "
            "o hub detecta o token OAuth automaticamente — a API Key só é "
            "necessária se quiser usar sem o Claude Code instalado."
        ),
        "help_cli": (
            "Caminho completo para o executável `claude` do Claude Code CLI. "
            "Deixe em branco para usar o `claude` que estiver no PATH do sistema. "
            "Exemplo: C:\\Users\\SeuNome\\AppData\\Roaming\\npm\\claude.cmd"
        ),
        "help_install":   "npm install -g @anthropic-ai/claude-code",
        "help_update":    "npm update -g @anthropic-ai/claude-code",
        "help_uninstall": "npm uninstall -g @anthropic-ai/claude-code",
        "help_terminal": [
            "Você já está autenticado! O hub detecta automaticamente o token OAuth do Claude Code CLI.",
            "Se precisar autenticar em um novo computador: abra um terminal PowerShell e execute <code>claude</code> — o navegador abrirá para login.",
            "Para verificar: execute <code>claude --version</code> e depois <code>claude whoami</code> no terminal.",
        ],
    },
    "deepseek": {
        "label": "DeepSeek",
        "always_enabled": False,
        "needs_key": True,
        "key_env": "DEEPSEEK_API_KEY",
        "cli_name": "claude",
        "install_cmd": "npm install -g @anthropic-ai/claude-code",
        "help_key": (
            "Crie sua API Key em "
            "<a href='https://platform.deepseek.com/api_keys' target='_blank'>platform.deepseek.com/api_keys</a> "
            "e cole aqui."
        ),
        "help_cli": (
            "Os agentes DeepSeek trabalham pelo Claude Code. Deixe em branco para usar o "
            "<code>claude</code> do PATH, ou informe o caminho completo dele."
        ),
        "help_install":   "npm install -g @anthropic-ai/claude-code",
        "help_update":    "npm update -g @anthropic-ai/claude-code",
        "help_uninstall": "npm uninstall -g @anthropic-ai/claude-code",
        "help_terminal": [
            "<strong>Passo 1 — Tenha o Claude Code instalado</strong>: os agentes DeepSeek usam o "
            "mesmo programa, só que ligado à sua conta DeepSeek.",
            "<strong>Passo 2 — Crie a API Key</strong>: acesse "
            "<a href='https://platform.deepseek.com/api_keys' target='_blank'>platform.deepseek.com/api_keys</a>, "
            "gere uma chave e cole no campo <em>API Key</em> acima.",
            "<strong>Passo 3 — Escolha o modelo</strong>: no campo <em>Modelo padrão</em> "
            "ou no cadastro de cada agente.",
            "<strong>Passo 4 — Salve e teste</strong>: clique em <em>Salvar</em> e depois em "
            "<em>Testar conexão</em>.",
        ],
    },
    "google": {
        "label": "Google (Gemini)",
        "always_enabled": False,
        "needs_key": True,
        "key_env": "GEMINI_API_KEY",
        "cli_name": "gemini",
        "install_cmd": "npm install -g @google/gemini-cli",
        "help_key": (
            "Crie sua API Key em <a href='https://aistudio.google.com/apikey' target='_blank'>aistudio.google.com</a> "
            "→ Get API Key e cole aqui."
        ),
        "help_cli": (
            "Caminho completo para o executável `gemini` do Gemini CLI. "
            "Deixe em branco para usar o `gemini` que estiver no PATH do sistema. "
            "Instale com: npm install -g @google/gemini-cli"
        ),
        "help_install":   "npm install -g @google/gemini-cli",
        "help_update":    "npm update -g @google/gemini-cli",
        "help_uninstall": "npm uninstall -g @google/gemini-cli",
        "help_terminal": [
            "Instale o Gemini CLI: <code>npm install -g @google/gemini-cli</code>",
            "Crie uma API Key no AI Studio e cole no campo <em>API Key</em>.",
            "Escolha um <em>Modelo padrão</em>.",
            "Clique em <em>Testar conexão</em> para confirmar.",
        ],
    },
    "openai": {
        "label": "OpenAI (Codex)",
        "always_enabled": False,
        "needs_key": True,
        "key_env": "OPENAI_API_KEY",
        "cli_name": "codex",
        "install_cmd": "npm install -g @openai/codex",
        "help_key": (
            "Só é usada se o Codex não estiver logado na sua conta ChatGPT. "
            "Crie em platform.openai.com/api-keys; a chave começa com `sk-`."
        ),
        "help_cli": (
            "Caminho completo para o executável `codex` do OpenAI Codex CLI. "
            "Deixe em branco para usar o `codex` do PATH, ou informe o caminho completo. "
            "Exemplo: C:\\Users\\SeuNome\\AppData\\Roaming\\npm\\codex.cmd"
        ),
        "help_install":   "npm install -g @openai/codex",
        "help_update":    "npm update -g @openai/codex",
        "help_uninstall": "npm uninstall -g @openai/codex",
        "help_terminal": [
            "Para usar sua conta ChatGPT, abra um terminal e execute: <code>codex login</code>.",
            "Para usar uma API Key, salve-a acima clicando em <em>Salvar</em>; o login não é necessário.",
            "Clique em <em>Testar conexão</em> para confirmar que está tudo certo.",
        ],
    },
}


def _write_env_key(key: str, value: str) -> None:
    """Atualiza ou adiciona uma chave no .env e em os.environ (runtime)."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    found = False
    new_lines = []
    for line in lines:
        if line.startswith(f"{key}=") or line.startswith(f"{key} ="):
            new_lines.append(f"{key}={value}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ[key] = value


async def _dispatch_clarify(
    pool: Database, agent_code: str, thread_id: int, content: str, broadcast,
) -> None:
    """Posta uma frase CLARIFY com delay e indicador de digitando.

    typing_stop so e enviado se o INSERT falhar: no caminho normal o frontend esconde
    o indicador ao receber new_message."""
    try:
        await asyncio.sleep(await autonomous_runner._pick_typing_delay())
        await broadcast({"event": "typing_start", "agent_code": agent_code, "thread_id": thread_id})
        # tempo de digitacao
        await asyncio.sleep(random.uniform(1.5, 3.0))
        try:
            await repo.post_message(
                pool, thread_id=thread_id, sender_type="agent", sender_agent_code=agent_code,
                msg_type="note", notify_target=False, content=content,
            )
        except Exception as exc:
            print(f"[dispatch_clarify] erro ao postar mensagem de {agent_code}: {exc}")
            await broadcast({"event": "typing_stop", "agent_code": agent_code, "thread_id": thread_id})
    except Exception as exc:
        import traceback
        print(f"[dispatch_clarify] excecao em {agent_code}: {exc!r}")
        traceback.print_exc()


# Chance de um agente falar por cima do anterior numa rodada para todos.
BARGE_IN_CHANCE = 0.05

# Mensagens que comecam com estes prefixos viram diretrizes em
# templates/conversation_learnings_and_guidelines.md.
LEARNING_TRIGGER_PREFIXES = (
    "nunca ", "jamais ", "sempre ", "proibido ", "proibidos ", "proibida ",
    "obrigatorio ", "obrigatorios ", "obrigatoria ", "regra:", "regras:",
    "never ", "always ", "rule:", "prohibited ", "mandatory ",
)


def _maybe_save_learning(content: str) -> None:
    """Se a mensagem e uma diretriz reconhecivel, appenda ao arquivo de aprendizados."""
    stripped = content.strip()
    lower = stripped.lower()
    for prefix in LEARNING_TRIGGER_PREFIXES:
        if lower.startswith(prefix):
            date_str = datetime.now().strftime("%Y-%m-%d")
            entry = f"- [{date_str}] {stripped}\n"
            LEARNINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LEARNINGS_FILE, "a", encoding="utf-8") as f:
                f.write(entry)
            break


def _mentioned_agents(content: str, agents: list[dict]) -> list[dict]:
    """Retorna os agentes explicitamente mencionados com @Nome em QUALQUER posicao da mensagem.

    Qualquer @Nome (no inicio, meio ou fim) conta como destinatario.
    '@todos' endereça todos.
    Retorna lista vazia se nao houver mencao explicita — o chamador decide o fallback."""
    # @todos em qualquer posicao
    if re.search(rf'{re.escape(ALL_AGENTS_TOKEN)}(?![a-zA-ZÀ-ÿ0-9_])', content, re.IGNORECASE):
        return list(agents)

    # @Nome em qualquer posicao — nomes mais longos primeiro para evitar match parcial
    by_length = sorted(agents, key=lambda a: -len(a["display_name"]))
    found: list[dict] = []
    seen: set[str] = set()
    for agent in by_length:
        pattern = rf'@{re.escape(agent["display_name"])}(?![a-zA-ZÀ-ÿ0-9_])'
        if re.search(pattern, content, re.IGNORECASE):
            if agent["code"] not in seen:
                found.append(agent)
                seen.add(agent["code"])
    return found


# Respostas prontas para "quem cuida disso?", sem chamar a IA.
CLARIFY_PHRASES = (
    "Quem fica com essa - eu ou o outro? Já adianto que topo, se ninguém se habilitar.",
    "Ninguém me chamou pelo nome... mas essa já parece ter a minha cara. E aí, é comigo?",
    "Peraí, isso é pra mim ou pro outro lado? Quero deixar claro antes de sair analisando à toa.",
)


class ConnectionManager:
    def __init__(self) -> None:
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        dead = []
        for ws in self.active:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


manager = ConnectionManager()


def _ts() -> str:
    return datetime.now().strftime("%d/%m %H:%M:%S")


async def _refresh_agent_workspace(pool: Database, agent_code: str) -> None:
    """Recria o workspace do agente (agents/<codigo>/) com perfil e camadas atuais."""
    try:
        agent = await repo.get_agent(pool, agent_code)
        accessible = await repo.get_accessible_projects(pool, agent_code)
        profile_traits: str | None = None
        if agent.get("profile_id"):
            try:
                profile = await repo.get_profile(pool, agent["profile_id"])
                profile_traits = profile.get("traits") or ""
            except repo.NotFoundError:
                pass
        scaffold.scaffold_agent_workspace(
            agent_code, agent["display_name"], profile_traits, accessible
        )
        print(f"[{_ts()}] [workspace] {agent_code}: workspace atualizado", flush=True)
    except Exception as exc:
        print(f"[{_ts()}] [workspace] erro ao regenerar workspace de {agent_code}: {exc!r}", flush=True)


async def _refresh_all_workspaces(pool: Database) -> None:
    """Regenera os workspaces de todos os agentes."""
    agents = await repo.list_agents(pool)
    for agent in agents:
        await _refresh_agent_workspace(pool, agent["code"])


async def _deliver(pool: Database, settings, message_id: int) -> None:
    """Mostra a mensagem nova no dashboard e acorda quem deve responder."""
    data = await repo.get_message(pool, message_id)
    if data is None:
        return   # apagada nesse meio tempo
    await manager.broadcast({"event": "new_message", "data": jsonable_encoder(data)})
    if settings.autonomous_mode:
        await autonomous_runner.handle_notification(pool, data, manager.broadcast)


async def _watch_messages(pool: Database, settings) -> None:
    last: int | None = None
    running: set[asyncio.Task] = set()   # sem a referencia, a tarefa pode ser descartada no meio

    def finished(task: asyncio.Task) -> None:
        running.discard(task)
        if not task.cancelled() and task.exception():
            print(f"[mensagens] erro ao entregar: {task.exception()!r}", flush=True)

    while True:
        try:
            if last is None:
                last = await pool.fetchval("SELECT coalesce(max(id), 0) FROM messages")
            for row in await pool.fetch("SELECT id FROM messages WHERE id > ?1 ORDER BY id", last):
                last = row["id"]
                task = asyncio.create_task(_deliver(pool, settings, last))
                running.add(task)
                task.add_done_callback(finished)
            await asyncio.sleep(WATCH_SECONDS)
        except Exception as exc:
            print(f"[mensagens] erro ao conferir novas: {exc!r}", flush=True)
            await asyncio.sleep(2)


async def _active_sessions_heartbeat(pool: Database) -> None:
    """A cada 30 s reenvia active_sessions com o estado do banco (corrige session_stop perdido)."""
    while True:
        try:
            await asyncio.sleep(30)
            rows = await pool.fetch(
                "SELECT a.code AS agent_code, dl.thread_id "
                "FROM dispatch_locks dl "
                "JOIN agents a ON a.id = dl.agent_id "
                "WHERE dl.locked_at > ago(600)"
            )
            active = [{"agent_code": r["agent_code"], "thread_id": r["thread_id"]} for r in rows]
            await manager.broadcast({"event": "active_sessions", "data": active})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[heartbeat] erro: {exc!r}", flush=True)


async def _check_startup(pool: Database) -> None:
    """Verifica configuracoes criticas ao iniciar e imprime avisos no console."""
    try:
        await pool.fetchval("SELECT 1")
        print("[startup] banco de dados: OK", flush=True)
    except Exception as exc:
        print(f"[startup] ⚠ banco de dados: FALHA — {exc!r}", flush=True)

    if not os.environ.get("HUB_PASSWORD"):
        print("[startup] ⚠ HUB_PASSWORD nao configurado — dashboard acessivel sem autenticacao", flush=True)

    for env_key in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
        if not os.environ.get(env_key):
            print(f"[startup]   info: {env_key} nao configurado (opcional se provider nao for usado)", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    pool = await get_pool(settings)

    await _check_startup(pool)

    # Locks de dispatch de uma execucao anterior do servidor sao sempre obsoletos.
    try:
        result = await pool.fetch("DELETE FROM dispatch_locks RETURNING agent_id")
        if result:
            print(f"[startup] {len(result)} dispatch lock(s) obsoleto(s) removido(s)", flush=True)
    except Exception as exc:
        print(f"[startup] aviso: nao foi possivel limpar dispatch_locks: {exc!r}", flush=True)

    # Garante que todos os workspaces estejam atualizados ao iniciar o servidor.
    asyncio.create_task(_refresh_all_workspaces(pool))

    watchdog_task = asyncio.create_task(_watch_messages(pool, settings))
    heartbeat_task = asyncio.create_task(_active_sessions_heartbeat(pool))
    background = [watchdog_task, heartbeat_task, asyncio.create_task(live_agents.reaper())]
    if settings.autonomous_mode:
        background.append(asyncio.create_task(
            idle_chat.loop(pool, manager.broadcast, lambda: bool(manager.active))))

    yield

    for task in background:
        task.cancel()
    try:
        await asyncio.gather(*background, return_exceptions=True)
    except asyncio.CancelledError:
        pass
    await asyncio.to_thread(live_agents.close_all)
    await close_pool()


app = FastAPI(title="Hubyo - Hub of agents for You", lifespan=lifespan)
app.include_router(agent_tests.router)


@app.middleware("http")
async def _basic_auth_middleware(request, call_next):
    """HTTP Basic Auth opcional. So ativo se HUB_PASSWORD estiver configurado.
    Rotas /ws/* sao excluidas pois browsers nao enviam Authorization no WS upgrade."""
    password = os.environ.get("HUB_PASSWORD", "")
    if not password or request.url.path.startswith("/ws/"):
        return await call_next(request)
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            _, _, pwd = decoded.partition(":")
            if secrets.compare_digest(pwd.encode(), password.encode()):
                return await call_next(request)
        except Exception:
            pass
    from starlette.responses import Response as StarletteResponse
    return StarletteResponse(
        "Unauthorized", status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Hubyo"'},
    )


@app.middleware("http")
async def _no_stale_frontend(request, call_next):
    """Pagina e arquivos estaticos sempre revalidados pelo navegador."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/api/page-version")
async def api_page_version():
    """Muda quando algum arquivo da pagina muda: a pagina aberta compara e avisa que ficou velha."""
    def digest() -> str:
        files = sorted(f for f in STATIC_DIR.rglob("*") if f.is_file())
        return hashlib.sha256(b"".join(f.name.encode() + f.read_bytes() for f in files)).hexdigest()[:16]
    return {"version": await asyncio.to_thread(digest)}


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _handle_not_found(exc: repo.NotFoundError):
    raise HTTPException(status_code=404, detail=str(exc))


# ------------------------------------------------------------------ profiles --

class ProfileIn(BaseModel):
    name: str
    traits: str = ""


@app.get("/api/profiles")
async def api_list_profiles():
    return await repo.list_profiles(await get_pool())


@app.post("/api/profiles")
async def api_create_profile(body: ProfileIn):
    return await repo.create_profile(await get_pool(), body.name, body.traits)


@app.put("/api/profiles/{profile_id}")
async def api_update_profile(profile_id: int, body: ProfileIn):
    pool = await get_pool()
    try:
        result = await repo.update_profile(pool, profile_id, body.name, body.traits)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    # Regenera workspaces de todos os agentes que usam este perfil
    agents = await repo.list_agents(pool)
    for agent in agents:
        if agent.get("profile_id") == profile_id:
            asyncio.create_task(_refresh_agent_workspace(pool, agent["code"]))
    return result


@app.delete("/api/profiles/{profile_id}")
async def api_delete_profile(profile_id: int):
    await repo.delete_profile(await get_pool(), profile_id)
    return {"ok": True}


# ------------------------------------------------------------------- agents --

class AgentIn(BaseModel):
    code: str
    display_name: str
    description: str = ""
    color: str = "#6c8bff"
    profile_id: int | None = None
    model: str | None = None
    provider: str = "anthropic"
    cli_path: str | None = None
    use_connectors: bool | None = None   # None = mantem como esta
    keep_open: bool | None = None        # idem
    transport: str | None = None  # 'cli' | 'api' | 'sdk' | 'mcp' | None = provider default


def _normalize_agent_transport(provider: str, transport: str | None) -> str | None:
    if provider == "openai" and transport == "api":
        return None
    return transport


# "provider:transport" -> (quando, lista). Falha nao fica guardada; a lista se renova sozinha.
_models_cache: dict[str, tuple[float, dict]] = {}
_MODELS_TTL_SECONDS = 600


@app.get("/api/models")
async def api_list_models(provider: str = "anthropic", transport: str | None = None):
    from server.providers.base import TransportType
    transport_enum: TransportType | None = None
    if transport:
        try:
            transport_enum = TransportType(transport)
        except ValueError:
            pass

    cache_key = f"{provider}:{transport or ''}"
    cached = _models_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _MODELS_TTL_SECONDS:
        return _with_status(provider, cached[1])

    try:
        adapter = ProviderRegistry.get(provider, transport_enum)
        models = await asyncio.to_thread(adapter.list_models)
        result = {
            "supports_discovery": adapter.supports_model_discovery,
            "models": [{"id": m.id, "display_name": m.display_name} for m in models],
        }
    except Exception as exc:
        print(f"[models] falha ao buscar modelos para '{provider}:{transport}': {exc}")
        result = {"supports_discovery": False, "models": []}

    if result["models"]:
        _models_cache[cache_key] = (time.monotonic(), result)
    return _with_status(provider, result)


def _with_status(provider: str, listed: dict) -> dict:
    """Junta a cada modelo o resultado da ultima verificacao, se houve."""
    results = model_check.status(provider)["results"]
    return {**listed, "models": [{**m, **results.get(m["id"], {})} for m in listed["models"]]}


@app.get("/api/providers/{provider}/check-models")
async def api_models_check_status(provider: str):
    return model_check.status(provider)


@app.post("/api/providers/{provider}/check-models")
async def api_check_models(provider: str, auto: bool = False):
    """Pergunta algo curto a cada modelo da lista. auto: chamado pelo Testar conexao, que so
    segue quando a verificacao e barata."""
    if provider not in PROVIDER_DEFS:
        raise HTTPException(status_code=404, detail="Provedor desconhecido")
    models = [m["id"] for m in (await api_list_models(provider))["models"]]
    if auto and not model_check.runs_by_itself(provider, len(models)):
        return {**model_check.status(provider), "skipped": True}
    return model_check.start(await get_pool(), provider, models)


# ----------------------------------------------------------------- providers --

@app.get("/api/providers")
async def api_list_providers():
    pool = await get_pool()
    db_rows = {r["provider"]: r for r in await repo.list_provider_configs(pool)}
    result = []
    for prov, defs in PROVIDER_DEFS.items():
        db = db_rows.get(prov, {})
        try:
            adapter = ProviderRegistry.get(prov)
            auth = adapter.auth_status(db.get("cli_path"))
            has_key = auth.get("has_key")
            auth_method = auth.get("auth_method")
            cli_n = type(adapter).cli_name()
            unset_label = adapter.unset_model_label
            uses_cli = isinstance(adapter, CLIAdapter)
        except KeyError:
            has_key = None
            auth_method = None
            cli_n = defs.get("cli_name")
            unset_label = ""
            uses_cli = True
        # Adapters que nao implementam auth_status() retornam {} -> has_key None.
        # Fallback: verifica a env var diretamente.
        if has_key is None:
            has_key = bool(os.environ.get(defs.get("key_env", "") or ""))
        if cli_n == "agy":
            agy_default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
            cli_installed = bool(shutil.which("agy") or agy_default.exists())
        else:
            cli_installed = bool(shutil.which(db.get("cli_path") or cli_n)) if cli_n else False
        result.append({
            "provider": prov,
            "label": defs["label"],
            "always_enabled": defs["always_enabled"],
            "needs_key": defs["needs_key"],
            "key_env": defs["key_env"],
            "enabled": db.get("enabled", defs["always_enabled"]),
            "has_key": has_key,
            "cli_path": db.get("cli_path"),
            "uses_cli": uses_cli,   # False: fala direto com a API, sem programa instalado
            "default_model": default_model(prov) or "",
            "unset_model_label": unset_label,
            "auth_method": auth_method,
            "cli_name": defs["cli_name"],
            "cli_installed": cli_installed,
            "needs_install": defs["install_cmd"] is not None,
            "install_cmd": defs["install_cmd"],
            "help_key":       defs.get("help_key", ""),
            "help_cli":       defs.get("help_cli", ""),
            "help_install":   defs.get("help_install", ""),
            "help_update":    defs.get("help_update", ""),
            "help_uninstall": defs.get("help_uninstall", ""),
            "help_terminal":  defs.get("help_terminal", []),
        })
    return result


class ProviderConfigIn(BaseModel):
    enabled: bool = True
    api_key: str = ""
    cli_path: str = ""
    default_model: str | None = None


@app.post("/api/providers/{provider}")
async def api_save_provider(provider: str, body: ProviderConfigIn):
    if provider not in PROVIDER_DEFS:
        raise HTTPException(status_code=404, detail="Provider desconhecido")
    defs = PROVIDER_DEFS[provider]
    pool = await get_pool()
    if body.default_model is not None:
        _write_env_key(default_model_env(provider), _valid_model(body.default_model))
    if defs["key_env"] and body.api_key.strip() and not set(body.api_key.strip()) <= {"•"}:
        _write_env_key(defs["key_env"], body.api_key.strip())
        model_check.forget(provider)
    await repo.upsert_provider_config(pool, provider, body.enabled, body.cli_path.strip() or None)
    for key in [k for k in _models_cache if k.startswith(f"{provider}:")]:
        del _models_cache[key]   # chave nova pode dar acesso a outros modelos
    return {"ok": True}


def _valid_model(model: str) -> str:
    """O nome vai na linha de comando: so aceita caracteres de nome de modelo."""
    model = model.strip()
    if not re.fullmatch(r"[A-Za-z0-9._:/-]{0,100}", model):
        raise HTTPException(status_code=400, detail="Nome de modelo inválido")
    return model


class DistributorIn(BaseModel):
    provider: str
    model: str = ""


@app.get("/api/distributor")
async def api_get_distributor():
    current = autonomous_runner.distributor()
    return {"provider": current["provider"], "model": current["model"]} if current else {"provider": "", "model": None}


@app.post("/api/distributor")
async def api_save_distributor(body: DistributorIn):
    """Salva a escolha no .env e testa com uma mensagem de exemplo."""
    if body.provider and body.provider not in PROVIDER_DEFS:
        raise HTTPException(status_code=404, detail="Provedor desconhecido")
    model = _valid_model(body.model)
    _write_env_key("DISTRIBUTOR_PROVIDER", body.provider)
    _write_env_key("DISTRIBUTOR_MODEL", model)
    judge = autonomous_runner.distributor()
    if judge is None:
        return {"ok": True, "seconds": None, "problem": None}
    return await autonomous_runner.test_distributor(await get_pool(), judge)


@app.post("/api/providers/{provider}/install")
async def api_install_provider(provider: str):
    defs = PROVIDER_DEFS.get(provider)
    if not defs or not defs["install_cmd"]:
        return {"ok": True, "output": "Nenhuma instalação necessária."}
    import subprocess as _sp
    try:
        result = await asyncio.to_thread(
            lambda: _sp.run(defs["install_cmd"], shell=True, capture_output=True, text=True, timeout=120)
        )
        ok = result.returncode == 0
        output = (result.stdout + result.stderr).strip()
        return {"ok": ok, "output": output[:2000]}
    except Exception as exc:
        return {"ok": False, "output": str(exc)}


_ANSWER_FIX = {
    "openai": "Em Provedores de IA, escolha outro Modelo padrão no cartão da OpenAI e teste de novo.",
    "deepseek": "Confira o saldo da conta em platform.deepseek.com. Isso não se ajusta pelo Hubyo.",
}


@app.post("/api/providers/{provider}/test")
async def api_test_provider(provider: str):
    if provider not in PROVIDER_DEFS:
        raise HTTPException(status_code=404, detail="Provider desconhecido")
    try:
        adapter = ProviderRegistry.get(provider)
        pool = await get_pool()
        cli_path = next((r["cli_path"] for r in await repo.list_provider_configs(pool)
                         if r["provider"] == provider), None)
        result = (await asyncio.to_thread(adapter.test_connection, cli_path)).to_dict()
        # Login ou chave valida nao garante resposta (sem credito, modelo recusado): pergunta algo.
        access = {"name": "Acesso", "ok": result["ok"], "detail": result["message"].replace("✓", "").strip()}
        if not result["ok"]:
            answer = {"name": "Resposta da IA", "ok": None, "detail": "não testada, porque o acesso falhou"}
        else:
            reply = await autonomous_runner.test_provider_answer(pool, provider)
            result["model_used"] = default_model(provider) or (
                result["model_used"] if model_check._uses_api(provider) else None)
            seconds = str(reply["seconds"]).replace(".", ",")
            answer = {"name": "Resposta da IA", "ok": reply["ok"],
                      "detail": f"respondeu em {seconds} s" if reply["ok"] else reply["problem"]}
            if not reply["ok"]:
                result.update(ok=False, error_code="NO_ANSWER", suggestion=_ANSWER_FIX.get(provider),
                              message=f"O acesso está certo, mas a IA não respondeu: {reply['problem']}")
        return {**result, "checks": [access, answer]}
    except Exception as exc:
        from server.providers.base import DiagnosticResult
        return DiagnosticResult(
            ok=False, provider=provider, transport="?",
            message=f"Erro interno ao testar: {exc!r}",
            error_code="INTERNAL_ERROR",
        ).to_dict()


@app.get("/api/performance")
async def api_performance(days: int = 7):
    """Tempo de resposta por agente (mediana), com o agente ja aberto e abrindo do zero."""
    return {"days": days, "open_now": live_agents.count(),
            "agents": await repo.performance(await get_pool(), max(1, min(days, 90)))}


@app.get("/api/agents")
async def api_list_agents():
    return await repo.list_agents(await get_pool())


@app.post("/api/agents")
async def api_upsert_agent(body: AgentIn):
    pool = await get_pool()
    normalized_transport = _normalize_agent_transport(body.provider, body.transport)
    result = await repo.upsert_agent(
        pool, body.code, body.display_name, body.description, body.color,
        body.profile_id, body.model, body.provider, body.cli_path, normalized_transport,
        body.use_connectors, body.keep_open,
    )
    asyncio.create_task(_refresh_agent_workspace(pool, body.code))
    return result


class HumanProfileIn(BaseModel):
    display_name: str
    color: str = "#8bd17c"


@app.get("/api/human-profile")
async def api_get_human_profile():
    return await repo.get_human_profile(await get_pool())


@app.put("/api/human-profile")
async def api_set_human_profile(body: HumanProfileIn):
    return await repo.set_human_profile(await get_pool(), body.display_name, body.color)


@app.delete("/api/agents/{code}")
async def api_delete_agent(code: str):
    pool = await get_pool()
    owned_projects = await repo.get_accessible_projects(pool, code)
    for p in owned_projects:
        if p["access"] == "rw" and scaffold.read_current_agent_code(Path(p["path"])) == code:
            scaffold.descaffold_project(Path(p["path"]))
    await repo.delete_agent(pool, code)
    return {"status": "ok"}


# ----------------------------------------------------------------- projects --

class ProjectIn(BaseModel):
    code: str = ""             # codigo atual, so na edicao
    display_name: str          # nome da camada
    path: str
    description: str = ""
    hub_project_id: int | None = None


class HubProjectIn(BaseModel):
    id: int | None = None      # None = projeto novo
    name: str
    description: str = ""


@app.get("/api/projects")
async def api_list_projects():
    return await repo.list_projects(await get_pool())


@app.get("/api/hub-projects")
async def api_list_hub_projects():
    return await repo.list_hub_projects(await get_pool())


@app.post("/api/hub-projects")
async def api_save_hub_project(body: HubProjectIn):
    pool = await get_pool()
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Informe o nome do projeto")
    same = [p for p in await repo.list_hub_projects(pool) if p["name"].lower() == name.lower()]
    if any(p["id"] != body.id for p in same):
        raise HTTPException(status_code=409, detail=f"Já existe um projeto chamado \"{name}\".")
    try:
        if body.id is None:
            return await repo.create_hub_project(pool, name, body.description)
        row = await repo.update_hub_project(pool, body.id, name, body.description)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Renomear assim repetiria o código de uma camada de outro projeto.")
    # o codigo das camadas muda com o nome do projeto
    asyncio.create_task(_refresh_all_workspaces(pool))
    return row


@app.delete("/api/hub-projects/{hub_project_id}")
async def api_delete_hub_project(hub_project_id: int):
    pool = await get_pool()
    proj = next((p for p in await repo.list_hub_projects(pool) if p["id"] == hub_project_id), None)
    if proj is None:
        raise HTTPException(status_code=404, detail="Projeto não encontrado")
    if proj["layers"] or proj["threads"]:
        raise HTTPException(
            status_code=409,
            detail=f"O projeto \"{proj['name']}\" ainda tem {proj['layers']} camada(s) e "
                   f"{proj['threads']} conversa(s). Remova as camadas e conversas antes de excluir.",
        )
    await repo.delete_hub_project(pool, hub_project_id)
    return {"status": "ok"}


@app.post("/api/projects")
async def api_upsert_project(body: ProjectIn):
    pool = await get_pool()
    if body.hub_project_id is None:
        raise HTTPException(status_code=400, detail="Escolha o projeto desta camada")
    if not body.display_name.strip():
        raise HTTPException(status_code=400, detail="Informe o nome da camada")
    try:
        hub_project = await repo.get_hub_project(pool, body.hub_project_id)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    # Codigo gerado de projeto + camada (ex: LOJA-BACKEND).
    new_code = repo.layer_code(hub_project["name"], body.display_name)
    old_code = body.code.strip()
    if new_code != old_code:
        try:
            clash = await repo.get_project(pool, new_code)
        except repo.NotFoundError:
            clash = None
        if clash:
            raise HTTPException(
                status_code=409,
                detail=f"O projeto \"{hub_project['name']}\" já tem uma camada "
                       f"\"{body.display_name.strip()}\". Use outro nome de camada.",
            )
        if old_code:
            await repo.rename_project_code(pool, old_code, new_code)
    row = await repo.upsert_project(
        pool, new_code, body.display_name.strip(), body.path, body.description, body.hub_project_id
    )
    # CLAUDE.md dos agentes lista as camadas.
    asyncio.create_task(_refresh_all_workspaces(pool))
    return row


@app.delete("/api/projects/{code}")
async def api_delete_project(code: str):
    pool = await get_pool()
    try:
        project = await repo.get_project(pool, code)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    scaffold.descaffold_project(Path(project["path"]))
    await repo.delete_project(pool, code)
    # os vinculos da camada foram removidos junto
    asyncio.create_task(_refresh_all_workspaces(pool))
    return {"status": "ok"}


# ------------------------------------------------------------------- access --

class AccessIn(BaseModel):
    agent_code: str
    project_code: str
    access: str


@app.get("/api/access")
async def api_list_access():
    return await repo.list_access(await get_pool())


@app.post("/api/access")
async def api_set_access(body: AccessIn):
    pool = await get_pool()
    try:
        project = await repo.get_project(pool, body.project_code)
        await repo.set_access(pool, body.agent_code, body.project_code, body.access)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    project_dir = Path(project["path"])
    scaffolded = None
    if body.access == "rw":
        # Escrita: instala MCP e hook na pasta e nega Edit/Write nas demais camadas.
        all_projects = await repo.list_projects(pool)
        other_paths = [Path(p["path"]) for p in all_projects if p["code"] != body.project_code]
        scaffolded = scaffold.scaffold_project(project_dir, body.agent_code, other_project_paths=other_paths)
    elif scaffold.read_current_agent_code(project_dir) == body.agent_code:
        # Estava com Escrita e foi rebaixado para Leitura: desfaz a instalacao.
        scaffold.descaffold_project(project_dir)

    asyncio.create_task(_refresh_agent_workspace(pool, body.agent_code))
    return {"status": "ok", "scaffolded": scaffolded}


@app.delete("/api/access")
async def api_delete_access(agent_code: str, project_code: str):
    pool = await get_pool()
    try:
        project = await repo.get_project(pool, project_code)
        await repo.delete_access(pool, agent_code, project_code)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)

    if scaffold.read_current_agent_code(Path(project["path"])) == agent_code:
        scaffold.descaffold_project(Path(project["path"]))
    asyncio.create_task(_refresh_agent_workspace(pool, agent_code))
    return {"status": "ok"}


# ------------------------------------------------------------------ threads --

@app.get("/api/threads")
async def api_list_threads(status: str | None = None, project_id: int | None = None):
    return await repo.list_threads(await get_pool(), status, project_id)


@app.get("/api/graph")
async def api_graph(project_id: int | None = None):
    return await repo.conversation_graph(await get_pool(), project_id)


@app.get("/api/threads/{thread_id}")
async def api_get_thread(thread_id: int):
    try:
        return await repo.get_thread(await get_pool(), thread_id)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)


@app.get("/api/threads/{thread_id}/messages")
async def api_get_thread_messages(thread_id: int, before_id: int | None = None, limit: int = 50):
    return await repo.get_thread_messages(
        await get_pool(), thread_id, before_id=before_id, limit=min(limit, 100)
    )


@app.get("/api/health")
async def api_health():
    """Snapshot de saude do sistema: infraestrutura + status de configuracao dos providers."""
    pool = await get_pool()
    settings = load_settings()

    # Banco
    db_ok, db_latency_ms = False, None
    try:
        t0 = time.monotonic()
        await pool.fetchval("SELECT 1")
        db_latency_ms = int((time.monotonic() - t0) * 1000)
        db_ok = True
    except Exception:
        pass

    # Dispatcher / fila
    disp = autonomous_runner.get_dispatcher_status()

    cli_paths = {r["provider"]: r["cli_path"] for r in await repo.list_provider_configs(pool)} if db_ok else {}
    # Providers — so verifica se estao configurados; teste completo e sob demanda
    providers_status = []
    for provider_code, pdef in PROVIDER_DEFS.items():
        key_env = pdef.get("key_env", "")
        has_key = ProviderRegistry.get(provider_code).auth_status(cli_paths.get(provider_code)).get("has_key")
        if has_key is None:
            has_key = bool(os.environ.get(key_env, ""))
        providers_status.append({
            "provider": provider_code,
            "label": pdef["label"],
            "configured": has_key,
            "key_env": key_env,
            "cli_name": pdef.get("cli_name"),
        })

    return {
        "infrastructure": {
            "database":   {"ok": db_ok, "latency_ms": db_latency_ms},
            "websocket":  {"ok": True,  "connections": len(manager.active)},
            "dispatcher": {
                "ok": True,
                "autonomous_mode": settings.autonomous_mode,
                "active":  disp["active"],
                "max":     disp["max"],
                "waiting": disp["waiting"],
            },
        },
        "providers": providers_status,
        "ts": datetime.utcnow().isoformat(),
    }


@app.delete("/api/threads/{thread_id}")
async def api_delete_thread(thread_id: int):
    try:
        await repo.delete_thread(await get_pool(), thread_id)
        live_agents.drop_thread(thread_id)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    return {"ok": True}


class ThreadPatchIn(BaseModel):
    title: str


@app.patch("/api/threads/{thread_id}")
async def api_rename_thread(thread_id: int, body: ThreadPatchIn):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Título não pode ser vazio")
    pool = await get_pool()
    await pool.execute(
        "UPDATE threads SET title = ?1, updated_at = now() WHERE id = ?2",
        title, thread_id,
    )
    return {"ok": True}


class HumanMessageIn(BaseModel):
    content: str
    thread_id: int | None = None
    thread_title: str | None = None
    thread_category: str = "Geral"
    project_id: int | None = None   # projeto de uma conversa nova
    reply_to_id: int | None = None  # mensagem que esta sendo respondida


async def _project_agents(
    pool: Database, agents: list[dict], hub_project_id: int | None
) -> tuple[list[dict], dict[str, list[dict]]]:
    """Agentes com vinculo a alguma camada do projeto, e as camadas de cada um nele."""
    out, by_code = [], {}
    for a in agents:
        here = await repo.get_accessible_projects(pool, a["code"], hub_project_id)
        if here or hub_project_id is None:
            out.append(a)
            by_code[a["code"]] = here
    return out, by_code


@app.post("/api/human-message")
async def api_human_message(body: HumanMessageIn):
    pool = await get_pool()
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Mensagem vazia")

    _maybe_save_learning(content)

    agents = [a for a in await repo.list_agents(pool) if a["is_active"]]
    history: list[dict] = []

    if body.thread_id is not None:
        try:
            thread = await repo.get_thread(pool, body.thread_id)
        except repo.NotFoundError as exc:
            _handle_not_found(exc)
        thread_id = thread["id"]
        # Mensagem nova reabre a thread.
        if thread.get("status") in ("closed", "resolved"):
            await repo.set_thread_status(pool, thread_id, "open")
        history = (await repo.get_thread_messages(pool, thread_id, limit=40))["messages"]
    else:
        title = (body.thread_title or content[:80]).strip() or "Nova conversa"
        thread = await repo.create_thread(
            pool, title=title, category=body.thread_category or "Geral",
            hub_project_id=body.project_id,
        )
        thread_id = thread["id"]

    # So participam os agentes do projeto da conversa.
    agents, projects_by_code = await _project_agents(pool, agents, thread.get("hub_project_id"))

    idle_chat.human_spoke(thread_id)

    recipients, route = routing.direct_recipients(content, agents, _mentioned_agents)

    # Resposta a uma mensagem: vai para o autor dela, a menos que o humano tenha
    # marcado ou chamado alguem pelo nome.
    reply_to = None
    if body.reply_to_id is not None:
        ref = await repo.get_message(pool, body.reply_to_id)
        if ref and ref["thread_id"] == thread_id:
            if ref["sender_type"] == "human":
                author = ((await repo.get_human_profile(pool)) or {}).get("display_name") or "Humano"
            else:
                author = ref.get("sender_agent_name") or ref.get("sender_agent_code") or "?"
            excerpt = " ".join((ref.get("content") or "").split())
            reply_to = {
                "id": ref["id"],
                "de": author,
                "agent_code": ref.get("sender_agent_code"),
                "trecho": excerpt[:200] + ("..." if len(excerpt) > 200 else ""),
            }
            author_agent = next((a for a in agents if a["code"] == reply_to["agent_code"]), None)
            if author_agent and route not in ("mention", "name"):
                recipients, route = [author_agent], "reply"

    # Pedido direto (@, nome ou resposta a uma mensagem) x mensagem aberta ao grupo.
    explicit = route != "open"
    reserves: list[dict] = []
    talking_to: dict | None = None
    moods: dict[str, str] = {}
    if not explicit and agents:
        talking_to = routing.interlocutor(agents, history)
        busy = social.busy_elsewhere(autonomous_runner._active_sessions, thread_id)
        moods = {a["code"]: social.mood_of(a["code"], a["code"] in busy) for a in agents}
        recipients, reserves = social.draw(
            agents, moods, first=talking_to, spoke=routing.recent_speakers(history))
    print(f"[route] thread={thread_id} regra={route} → {[a['code'] for a in recipients]} "
          f"reservas={[a['code'] for a in reserves]}", flush=True)

    # all_targets alimenta o "→ Nome" no cabecalho: so quando o humano chamou alguem.
    if explicit:
        addressing: dict = {"all_targets": [a["code"] for a in recipients]}
    else:
        addressing = {"interlocutor": talking_to["code"]} if talking_to else {}
    posted = await repo.post_message(
        pool, thread_id=thread_id, sender_type="human", msg_type="note",
        content=content, notify_target=False,
        metadata={**addressing, "route": route, **({"reply_to": reply_to} if reply_to else {})},
    )

    async def _dispatch_trigger(
        delay: float, agent: dict, floor: dict | None = None, note: dict | None = None,
    ) -> None:
        await asyncio.sleep(delay)
        # explicit_mention=True quando o humano chamou o agente direto (@ ou pelo nome).
        meta: dict = {"hidden_duplicate": True}
        if explicit:
            meta["explicit_mention"] = True
        if floor:
            meta["floor"] = floor
        if note:
            meta["social"] = note
        await repo.post_message(
            pool, thread_id=thread_id, sender_type="human", msg_type="note",
            content=content, target_agent_code=agent["code"], notify_target=True,
            metadata=meta,
        )

    # Pequeno escalonamento entre destinatarios.
    delay_range = (0.2, 0.8)
    tasks = _pending_dispatch_tasks.setdefault(thread_id, [])

    async def _since_posted(sender_type: str) -> bool:
        """Alguem desse tipo ja escreveu (de forma visivel) depois da mensagem do humano?"""
        return await pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM messages WHERE thread_id = ?1 AND id > ?2 AND sender_type = ?3 "
            "AND content NOT LIKE '[execucao automatica]%' "
            "AND NOT COALESCE(metadata->>'hidden_duplicate', FALSE))",
            thread_id, posted["id"], sender_type,
        )

    async def _open_round() -> None:
        """Os sorteados leem um de cada vez. Quem passa pode indicar o colega responsavel, que
        vira o proximo; se ninguem responder, as reservas sao chamadas. Se o humano falou com o
        grupo todo, os demais tambem entram; isso e avaliado enquanto o primeiro ja le."""
        everyone = False
        talk = [(m.get("sender_agent_name") or m.get("sender_agent_code") or "Chefe", m.get("content") or "")
                for m in history if not routing._meta(m).get("hidden_duplicate")
                and not (m.get("content") or "").startswith("[execucao automatica]")]
        check = asyncio.create_task(
            autonomous_runner.speaks_to_everyone(pool, recipients[0], content, talk)) if len(agents) > 1 else None
        queue, waiting = list(recipients), list(reserves)
        called: list[dict] = []
        handed_by: dict[str, str] = {}
        while True:
            answered = await _since_posted("agent")
            if not queue and (answered or not waiting):
                return
            agent = queue.pop(0) if queue else waiting.pop(0)
            called.append(agent)
            code = agent["code"]
            await _dispatch_trigger(random.uniform(*delay_range), agent, note={
                "kind": "open", "mood": moods[code],
                "likely": talking_to is not None and code == talking_to["code"],
                "handed_by": handed_by.get(code),
                "everyone": everyone,
                "silence": not answered and not queue and not waiting,
            } if len(agents) > 1 else None)
            # Com BARGE_IN_CHANCE o proximo comeca sem esperar.
            if not queue or random.random() >= BARGE_IN_CHANCE:
                await autonomous_runner.wait_turn_finished(code, thread_id)
            # Mensagem nova do humano abre outra rodada: esta perde o sentido.
            if await _since_posted("human"):
                return
            if check and not everyone and (queue or waiting) and await check:
                everyone = True
                coming = social.who_shows_up(waiting, moods)
                queue += coming
                waiting = [a for a in waiting if a not in coming]
                print(f"[route] thread={thread_id} falou com todos → {[a['code'] for a in queue]}", flush=True)
            for reader in called:
                named = (autonomous_runner.take_handoff(reader["code"], thread_id) or "").lstrip("@").casefold()
                target = next((a for a in queue + waiting
                               if named in (a["code"].casefold(), a["display_name"].casefold())), None)
                if target:
                    queue = [target] + [a for a in queue if a is not target]
                    waiting = [a for a in waiting if a is not target]
                    handed_by[target["code"]] = reader["display_name"]

    async def _group_round() -> None:
        """Varios chamados diretamente: um de cada vez, em ordem aleatoria."""
        ordered = random.sample(recipients, len(recipients))
        total = len(ordered)
        for pos, agent in enumerate(ordered, start=1):
            await _dispatch_trigger(random.uniform(*delay_range), agent,
                                    floor={"position": pos, "total": total})
            # Com BARGE_IN_CHANCE o proximo comeca sem esperar.
            if pos < total and random.random() >= BARGE_IN_CHANCE:
                await autonomous_runner.wait_turn_finished(agent["code"], thread_id)

    # Quem esta trabalhando nesta conversa ouve a mensagem na hora: pode ser um pedido de parada.
    working = [a for a in (recipients if explicit else agents)
               if f"{a['code']}:{thread_id}" in autonomous_runner._active_sessions]
    tasks[:] = [t for t in tasks if not t.done()]
    earlier = list(tasks)

    async def _start() -> None:
        if working and await autonomous_runner.asks_to_stop(pool, working[0], content):
            for task in earlier:
                task.cancel()
            idle_chat.mute(thread_id)
            await autonomous_runner.stop_sessions([a["code"] for a in working], thread_id)
            for agent in working if explicit else working[:1]:
                await _dispatch_trigger(random.uniform(*delay_range), agent, note={"kind": "stopped"})
        elif moods:
            await _open_round()
        elif len(recipients) > 1:
            await _group_round()
        else:
            for agent in recipients:
                await _dispatch_trigger(random.uniform(*delay_range), agent)

    tasks.append(asyncio.create_task(_start()))

    return {"thread_id": thread_id}


class ReactionIn(BaseModel):
    emoji: str | None = Field(default=None, max_length=8)   # None tira a reacao


@app.post("/api/messages/{message_id}/reaction")
async def api_react(message_id: int, body: ReactionIn):
    try:
        changed = await repo.react(await get_pool(), message_id, conversation.HUMAN, body.emoji or None)
    except repo.NotFoundError as exc:
        _handle_not_found(exc)
    await manager.broadcast({"event": "message_reactions", **changed})
    return changed


class StopDispatchIn(BaseModel):
    thread_id: int | None = None


@app.post("/api/stop-dispatch")
async def api_stop_dispatch(body: StopDispatchIn):
    tid = body.thread_id
    idle_chat.mute(tid)
    cancelled = 0
    if tid is not None:
        for task in _pending_dispatch_tasks.pop(tid, []):
            task.cancel()
            cancelled += 1
    else:
        for tasks in list(_pending_dispatch_tasks.values()):
            for t in tasks:
                t.cancel()
                cancelled += 1
        _pending_dispatch_tasks.clear()

    # Coleta sessoes ativas antes de matar (para emitir session_stop imediatamente)
    sessions_to_stop = []
    suffix = f":{tid}" if tid is not None else None
    for key in list(autonomous_runner._active_sessions.keys()):
        if suffix is None or key.endswith(suffix):
            sessions_to_stop.append(key)

    killed = autonomous_runner.kill_thread_sessions(tid)

    # Limpa _active_sessions e emite session_stop antes do processo terminar.
    for key in sessions_to_stop:
        autonomous_runner._active_sessions.pop(key, None)
        idx = key.index(":")
        agent_code = key[:idx]
        thread_id = int(key[idx + 1:])
        await manager.broadcast({"event": "session_stop", "agent_code": agent_code, "thread_id": thread_id})

    return {"ok": True, "cancelled_pending": cancelled, "killed_running": killed}


class PatchMessageIn(BaseModel):
    content: str
    curation: bool = False  # True = edição de curadoria: só atualiza texto, sem re-dispatch


class DeleteMessagesIn(BaseModel):
    message_ids: list[int]


@app.delete("/api/threads/{thread_id}/messages")
async def api_delete_messages(thread_id: int, body: DeleteMessagesIn):
    if not body.message_ids:
        raise HTTPException(status_code=400, detail="message_ids não pode ser vazio")
    pool = await get_pool()
    deleted = await repo.delete_messages(pool, thread_id, body.message_ids)
    live_agents.drop_thread(thread_id)   # quem esta aberto ainda lembraria delas
    await manager.broadcast({
        "event": "messages_deleted",
        "thread_id": thread_id,
        "message_ids": body.message_ids,
    })
    return {"ok": True, "deleted": deleted}


@app.patch("/api/messages/{msg_id}")
async def api_patch_message(msg_id: int, body: PatchMessageIn):
    pool = await get_pool()
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Conteúdo não pode ser vazio")

    msg = await repo.get_message(pool, msg_id)
    if not msg:
        raise HTTPException(status_code=404, detail="Mensagem não encontrada")
    thread_id = msg["thread_id"]

    # 1. Atualiza o texto da mensagem editada.
    await repo.update_message_content(pool, msg_id, content)

    # Edição de curadoria: só atualiza o texto e notifica o frontend, sem re-dispatch.
    if body.curation:
        await manager.broadcast({
            "event": "message_content_updated",
            "id": msg_id,
            "thread_id": thread_id,
            "content": content,
        })
        return {"ok": True, "recipients": []}

    # 2. Remove todas as mensagens posteriores na mesma thread (respostas de agentes
    #    estao desatualizadas apos a edicao; hidden_duplicates de dispatch tambem somem).
    await pool.execute(
        "DELETE FROM messages WHERE thread_id = ?1 AND id > ?2",
        thread_id, msg_id,
    )

    # 3. Para processos headless em andamento e cancela tarefas de dispatch pendentes.
    for task in _pending_dispatch_tasks.pop(thread_id, []):
        task.cancel()
    sessions_stopped = []
    for key in list(autonomous_runner._active_sessions.keys()):
        if key.endswith(f":{thread_id}"):
            autonomous_runner._active_sessions.pop(key, None)
            idx = key.index(":")
            sessions_stopped.append((key[:idx], int(key[idx + 1:])))
    autonomous_runner.kill_thread_sessions(thread_id)

    # 4. Determina destinatarios via @mencao (sem fallback aleatorio).
    agents = [a for a in await repo.list_agents(pool) if a["is_active"]]
    agents, _ = await _project_agents(pool, agents, await repo.thread_hub_project(pool, thread_id))
    targets = _mentioned_agents(content, agents)
    recipients = list(targets)

    # 5. Atualiza metadata com novos destinatarios (se houver @mencao).
    if recipients:
        await pool.execute(
            "UPDATE messages SET metadata = ?1 WHERE id = ?2",
            {"all_targets": [a["code"] for a in recipients], "edited": True}, msg_id,
        )

    # 6. Notifica o frontend: trunca timeline + atualiza bolha + indica se vai disparar.
    await manager.broadcast({
        "event": "thread_truncated",
        "thread_id": thread_id,
        "after_msg_id": msg_id,
        "content": content,
        "all_targets": [a["code"] for a in recipients] if recipients else None,
        "dispatching": bool(recipients),
    })
    # session_stop para cada sessao que foi encerrada manualmente acima.
    for agent_code, tid in sessions_stopped:
        await manager.broadcast({"event": "session_stop", "agent_code": agent_code, "thread_id": tid})

    if not recipients:
        return {"ok": True, "recipients": []}

    # 7. Agenda dispatch para os agentes mencionados.
    async def _dispatch_trigger_edit(delay: float, agent: dict) -> None:
        await asyncio.sleep(delay)
        await repo.post_message(
            pool, thread_id=thread_id, sender_type="human", msg_type="note",
            content=content, target_agent_code=agent["code"], notify_target=True,
            metadata={"hidden_duplicate": True},
        )

    # Edicao sempre tem @mencao (sem fallback aleatorio) → 1-3 s.
    tasks = _pending_dispatch_tasks.setdefault(thread_id, [])
    for agent in recipients:
        task = asyncio.create_task(_dispatch_trigger_edit(random.uniform(1, 3), agent))
        tasks.append(task)

    return {"ok": True, "recipients": [a["code"] for a in recipients]}


@app.get("/api/messages/recent")
async def api_recent_messages(limit: int = 100):
    return await repo.recent_messages(await get_pool(), limit)


@app.get("/api/search")
async def api_search(q: str, limit: int = 20, project_id: int | None = None):
    return await repo.search_memory(await get_pool(), q, limit, project_id)


# --------------------------------------------------------------- websocket --

@app.websocket("/ws/feed")
async def ws_feed(ws: WebSocket):
    await manager.connect(ws)
    try:
        recent = await repo.recent_messages(await get_pool(), 50)
        # ws.send_json nao serializa datetime; jsonable_encoder converte antes.
        await ws.send_json(jsonable_encoder({"event": "history", "data": recent}))
        # Sessoes ativas a partir de dispatch_locks (vale entre processos).
        pool = await get_pool()
        active_rows = await pool.fetch(
            "SELECT a.code AS agent_code, dl.thread_id "
            "FROM dispatch_locks dl "
            "JOIN agents a ON a.id = dl.agent_id "
            "WHERE dl.locked_at > ago(600)"
        )
        active = [{"agent_code": r["agent_code"], "thread_id": r["thread_id"]} for r in active_rows]
        if active:
            await ws.send_json({"event": "active_sessions", "data": active})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(ws)
    except Exception as exc:
        # qualquer erro remove a conexao de manager.active
        print(f"[ws_feed] erro inesperado: {exc!r}")
        manager.disconnect(ws)
