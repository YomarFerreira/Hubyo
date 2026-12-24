"""OpenAI Codex CLI adapter (TransportType.CLI)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from server.providers.base import (
    CLIAdapter,
    CLITransport,
    DiagnosticResult,
    ModelInfo,
    _get_cli_version,
    _measure,
    _read_http_error,
    default_model,
)

_PROVIDER  = "openai"
_TRANSPORT = "cli"

def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _chatgpt_models() -> list[ModelInfo]:
    """Modelos que a conta ChatGPT aceita: o proprio Codex guarda esse catalogo e o atualiza."""
    path = _codex_home() / "models_cache.json"
    try:
        models = json.loads(path.read_text(encoding="utf-8"))["models"]
        return [ModelInfo(m["slug"], m.get("display_name") or m["slug"])
                for m in models if m.get("visibility") == "list"]
    except Exception:
        return []


def _codex_auth_info() -> dict | None:
    """O login guardado pelo Codex em auth.json. None se o arquivo nao existir."""
    try:
        info = json.loads((_codex_home() / "auth.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception:
        return {}
    return info if isinstance(info, dict) else {}


def _own_mcp_servers() -> list[str]:
    """Conectores que o usuario configurou no proprio Codex."""
    try:
        return list(tomllib.loads((_codex_home() / "config.toml").read_text(encoding="utf-8")).get("mcp_servers", {}))
    except (OSError, ValueError):
        return []


# Resposta do proprio Codex, por executavel: (instante, login).
_cli_login: dict[str, tuple[float, str | None]] = {}
_CLI_LOGIN_TTL = 30


def _login_from_cli(cli_path: str | None = None) -> str | None:
    """Sem auth.json, o login pode estar no cofre de senhas do sistema: so o Codex sabe."""
    bin_ = shutil.which(cli_path or "codex") or cli_path or "codex"
    known = _cli_login.get(bin_)
    if known and time.monotonic() - known[0] < _CLI_LOGIN_TTL:
        return known[1]
    login = None
    try:
        out = subprocess.run([bin_, "login", "status"],
                             capture_output=True, text=True, timeout=6, stdin=subprocess.DEVNULL)
        if out.returncode == 0:
            login = "chatgpt" if "chatgpt" in (out.stdout + out.stderr).lower() else "api_key"
    except Exception:
        pass
    _cli_login[bin_] = (time.monotonic(), login)
    return login


def codex_login(cli_path: str | None = None) -> str | None:
    """Como o Codex esta logado: "chatgpt", "api_key" ou None. Exige a credencial de verdade:
    com o arquivo vazio, ate o `codex login status` responde que ha login."""
    info = _codex_auth_info()
    if info is None:
        return _login_from_cli(cli_path)
    tokens = info.get("tokens") or {}
    if info.get("auth_mode") != "apikey" and (tokens.get("access_token") or tokens.get("refresh_token")):
        return "chatgpt"
    return "api_key" if info.get("OPENAI_API_KEY") else None


def _api_key() -> str:
    """A chave que o Codex vai usar: a do login dele ou a salva no Hubyo."""
    return (_codex_auth_info() or {}).get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "")


# Filtros para a lista dinâmica vinda de /v1/models:
# só modelos de chat/completion, sem embeddings, TTS, Whisper, etc.
_INCLUDE_RE = re.compile(
    r"^(gpt-|chatgpt-|o\d)",
    re.IGNORECASE,
)
_EXCLUDE_RE = re.compile(
    r"(whisper|tts|dall-e|embedding|moderation|babbage|davinci|"
    r"curie|ada|realtime|audio|transcribe|diarize|search|instruct|"
    r"vision-preview|text-davinci|text-curie|text-babbage|text-ada|"
    r"\d{4}-\d{2}-\d{2}|:)",  # aliases com data de versão
    re.IGNORECASE,
)

# Cache em memória: (timestamp, lista) — evita uma chamada à API por abertura do dropdown
_model_cache: tuple[float, list[ModelInfo]] | None = None
_MODEL_CACHE_TTL = 300  # segundos


def _fetch_models_from_api(api_key: str) -> list[ModelInfo]:
    """Consulta /v1/models e retorna ModelInfo filtrados para uso em chat."""
    global _model_cache
    now = time.monotonic()
    if _model_cache and now - _model_cache[0] < _MODEL_CACHE_TTL:
        return _model_cache[1]

    try:
        req = urllib.request.Request(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())

        models: list[ModelInfo] = []
        for m in sorted(data.get("data", []), key=lambda x: x.get("id", "")):
            mid = m.get("id", "")
            if not _INCLUDE_RE.match(mid):
                continue
            if _EXCLUDE_RE.search(mid):
                continue
            models.append(ModelInfo(mid, mid))

        if models:
            _model_cache = (now, models)
            return models
    except Exception:
        pass

    # API inacessível — devolve o fallback sem atualizar o cache
    return []


class CodexCliAdapter(CLIAdapter):
    provider = "openai"
    supports_model_discovery = True
    unset_model_label = "O que estiver configurado no Codex"

    @classmethod
    def key_env(cls) -> str | None:
        # Com o Codex logado a chave não é necessária; None evita que o pre-flight
        # check do runner bloqueie o dispatch.
        return None if codex_login() else "OPENAI_API_KEY"

    def auth_status(self, cli_path: str | None = None) -> dict:
        login = codex_login(cli_path) or ("api_key" if os.environ.get("OPENAI_API_KEY") else None)
        return {"has_key": bool(login), "auth_method": "chatgpt_oauth" if login == "chatgpt" else login}

    @classmethod
    def cli_name(cls) -> str:
        return "codex"

    def build_transport(
        self, prompt: str, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        bin_ = cli_path or shutil.which("codex") or "codex"
        model = model or default_model(_PROVIDER)
        model_flag = f" -m {model}" if model else ""
        prompt_esc = prompt.replace('"', '\\"').replace("\n", "\\n")
        cmd = (
            f'"{bin_}" exec --json "{prompt_esc}"{model_flag}'
            f" --skip-git-repo-check"
            f" -c \"approval_policy='never'\" -c \"sandbox_mode='read-only'\""
        )
        # Sem login, o Codex so aceita a chave por esta variavel; OPENAI_API_KEY ele ignora.
        key = os.environ.get("OPENAI_API_KEY")
        extras = {"CODEX_API_KEY": key} if key and not codex_login(cli_path) else None
        return CLITransport(command=cmd, env_extras=extras)

    def workspace_flags(self, workspace: Path, connectors: bool = True) -> str:
        """Chat (MCP) e escrita so no workspace e nas camadas de Escrita do agente."""
        options, write_dirs = self._workspace_options(workspace, connectors)
        return "".join(f' -c "{o}"' for o in options) + "".join(f' --add-dir "{d}"' for d in write_dirs)

    def build_live_transport(
        self, workspace: Path, model: str | None, cli_path: str | None = None, connectors: bool = True
    ) -> CLITransport | None:
        if not codex_login(cli_path):   # a chave salva no Hubyo so vale no `codex exec`
            return None
        bin_ = cli_path or shutil.which("codex") or "codex"
        model = model or default_model(_PROVIDER)
        options, write_dirs = self._workspace_options(workspace, connectors)
        roots = ", ".join(f"'{d}'" for d in write_dirs)
        options = ["approval_policy='never'", *options, f"sandbox_workspace_write.writable_roots=[{roots}]"]
        if model:
            options.append(f"model='{model}'")
        return CLITransport(command=f'"{bin_}" app-server' + "".join(f' -c "{o}"' for o in options),
                            live_protocol="app-server")

    @staticmethod
    def _workspace_options(workspace: Path, connectors: bool = True) -> tuple[list[str], list[str]]:
        """As opcoes de configuracao e as pastas em que o agente escreve."""
        def load(name: str) -> dict:
            path = workspace / name
            return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

        options = [
            "sandbox_mode='workspace-write'",
            "sandbox_workspace_write.network_access=true",   # git, npm etc., como nos outros
            "project_doc_max_bytes=200000",
        ]
        if not connectors:
            options += ["features.apps=false", "features.plugins=false",
                        *(f"mcp_servers.{name}.enabled=false" for name in _own_mcp_servers())]
        hub = load(".mcp.json").get("mcpServers", {}).get("agent-hub")
        if hub:
            args = ", ".join(f"'{a}'" for a in hub["args"])
            options += [
                f"mcp_servers.agent-hub.command='{hub['command']}'",
                f"mcp_servers.agent-hub.args=[{args}]",
                "mcp_servers.agent-hub.env_vars=['AGENT_HUB_THREAD_ID', 'AGENT_HUB_IS_AGENT_REPLY', 'AGENT_HUB_SOCIAL', "
                "'AGENT_HUB_TURN_FILE']",
                "mcp_servers.agent-hub.default_tools_approval_mode='approve'",
                # So comeca com o chat pronto; sem isto, as vezes ele iniciava sem as ferramentas.
                "mcp_servers.agent-hub.required=true",
                "mcp_servers.agent-hub.startup_timeout_sec=60",
                # Sem os nomes, ele gasta de 8 a 10 s procurando as ferramentas do chat; sem os campos
                # obrigatorios, erra algumas vezes antes de conseguir postar.
                "developer_instructions='No exec, chame direto tools.mcp__agent_hub__get_thread({thread_id}) e "
                "tools.mcp__agent_hub__post_message({thread_id, content, msg_type, notify, technical_detail}) e "
                "tools.mcp__agent_hub__react({message_id, emoji}), sem procurar em "
                "ALL_TOOLS nem comentar antes. Em conversa comum, msg_type e note, notify e false e technical_detail fica de fora. Para um "
                "colega agir, inclua target_agent_code e notify true.'",
            ]
        return options, load(".agent_hub.json").get("write_dirs", [])

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        login = codex_login(cli_path)
        api_key = _api_key()

        if not login and not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="O Codex não está logado e não há chave da OpenAI salva.",
                error_code="API_KEY_MISSING",
                suggestion="No terminal, execute 'codex login' para entrar com a conta ChatGPT, ou crie uma chave "
                           "em platform.openai.com/api-keys e salve acima.",
            )

        bin_ = shutil.which(cli_path or "codex")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="CLI 'codex' não encontrado.",
                error_code="CLI_NOT_FOUND",
                suggestion="Instale com: npm install -g @openai/codex",
            )
        cli_version = _get_cli_version(bin_)

        # Modo ChatGPT OAuth: não precisamos de API key para confirmar que está funcional
        if login == "chatgpt":
            plan_type = ""
            try:
                import base64
                payload = _codex_auth_info()["tokens"]["id_token"].split(".")[1]
                pad = payload + "=" * (-len(payload) % 4)
                claims = json.loads(base64.urlsafe_b64decode(pad))
                plan_type = claims.get("https://api.openai.com/auth", {}).get("chatgpt_plan_type", "")
            except Exception:
                pass
            plan_note = f" — plano: {plan_type}" if plan_type else ""
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Codex autenticado via ChatGPT OAuth ✓{plan_note}",
                error_code="OK",
                auth_method="chatgpt_oauth",
                cli_version=cli_version,
                cli_path_used=bin_,
                model_used=default_model(_PROVIDER),
                models_available=[m.id for m in _chatgpt_models()],
            )

        # Chave no cofre do sistema: o Codex a usa, mas nao da para le-la nem testa-la daqui.
        if not api_key:
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message="Codex logado com uma API Key guardada no sistema ✓",
                error_code="OK",
                auth_method="api_key",
                cli_version=cli_version,
                cli_path_used=bin_,
                model_used=default_model(_PROVIDER),
            )

        def _fetch():
            req = urllib.request.Request(
                "https://api.openai.com/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read()

        try:
            _, latency_ms = _measure(_fetch)
            discovered = _fetch_models_from_api(api_key)
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Conexão estabelecida ✓",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method="api_key",
                cli_version=cli_version,
                cli_path_used=bin_,
                api_version="v1",
                model_used=discovered[0].id if discovered else None,
                models_available=[m.id for m in discovered[:10]],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key OpenAI inválida ou sem permissão (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Verifique sua chave em platform.openai.com/api-keys",
                    auth_method="api_key", technical_detail=body,
                )
            if exc.code == 429:
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="Rate limit atingido na OpenAI. Aguarde antes de testar novamente.",
                    error_code="RATE_LIMIT", technical_detail=body,
                )
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro HTTP {exc.code} ao conectar com a OpenAI.",
                error_code=f"HTTP_{exc.code}",
                suggestion="Verifique status.openai.com",
                technical_detail=body,
            )
        except TimeoutError:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Timeout ao conectar com a OpenAI.",
                error_code="TIMEOUT",
                suggestion="Verifique sua conexão com a internet.",
            )
        except Exception as exc:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro de rede: {type(exc).__name__}",
                error_code="NETWORK_ERROR",
                suggestion="Verifique sua conexão com a internet.",
                technical_detail=repr(exc),
            )

    def list_models(self) -> list[ModelInfo]:
        if codex_login() == "chatgpt":
            return _chatgpt_models()
        api_key = _api_key()
        if api_key:
            return _fetch_models_from_api(api_key)
        return []
