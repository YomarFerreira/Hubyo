"""OpenAI Codex CLI adapter (TransportType.CLI)."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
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
)

_PROVIDER  = "openai"
_TRANSPORT = "cli"

# Modelos que o Codex aceita com autenticação ChatGPT (OAuth, sem API Key).
# Usado como fallback quando não há OPENAI_API_KEY e/ou o Codex está em modo OAuth.
_CHATGPT_OAUTH_MODELS = [
    ModelInfo("o3",      "o3 — raciocínio avançado"),
    ModelInfo("o4-mini", "o4-mini — raciocínio rápido"),
]


def _codex_auth_info() -> dict:
    """Lê ~/.codex/auth.json e retorna o modo de autenticação e plano do Codex.
    Retorna {} se o arquivo não existir ou não puder ser lido."""
    path = Path.home() / ".codex" / "auth.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _codex_is_chatgpt_mode() -> bool:
    """Retorna True se o Codex CLI está em modo ChatGPT OAuth (não API Key).
    Nesse modo, o Codex não aceita a flag -m com modelos arbitrários."""
    info = _codex_auth_info()
    return info.get("auth_mode") == "chatgpt" or info.get("OPENAI_API_KEY") is None

# Filtros para a lista dinâmica vinda de /v1/models:
# só modelos de chat/completion, sem embeddings, TTS, Whisper, etc.
_INCLUDE_RE = re.compile(
    r"^(gpt-[34]|gpt-4\.|o[134]-|o3$|o4-|chatgpt-4)",
    re.IGNORECASE,
)
_EXCLUDE_RE = re.compile(
    r"(whisper|tts|dall-e|embedding|moderation|babbage|davinci|"
    r"curie|ada|realtime|audio|transcribe|diarize|search|instruct|"
    r"vision-preview|text-davinci|text-curie|text-babbage|text-ada|"
    r"\d{4}-\d{2}-\d{2}|:)",  # aliases com data de versão
    re.IGNORECASE,
)

# Descrições amigáveis para modelos conhecidos
_MODEL_LABELS: dict[str, str] = {
    "o3":              "o3 — raciocínio avançado",
    "o3-mini":         "o3-mini — raciocínio compacto",
    "o4-mini":         "o4-mini — raciocínio rápido",
    "o1":              "o1 — raciocínio preciso",
    "o1-mini":         "o1-mini — raciocínio rápido",
    "gpt-4.1":         "GPT-4.1 — última geração",
    "gpt-4.1-mini":    "GPT-4.1 mini — equilibrado",
    "gpt-4.1-nano":    "GPT-4.1 nano — ultrarrápido, econômico",
    "gpt-4o":          "GPT-4o — multimodal",
    "gpt-4o-mini":     "GPT-4o mini — rápido, econômico",
    "gpt-4-turbo":     "GPT-4 Turbo",
    "gpt-4":           "GPT-4",
    "gpt-3.5-turbo":   "GPT-3.5 Turbo",
    "gpt-3.5-turbo-16k":"GPT-3.5 Turbo 16k — contexto expandido",
}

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
            label = next((v for k, v in _MODEL_LABELS.items() if mid == k), mid)
            models.append(ModelInfo(mid, label))

        if models:
            _model_cache = (now, models)
            return models
    except Exception:
        pass

    # API inacessível — devolve o fallback sem atualizar o cache
    return _CHATGPT_OAUTH_MODELS


class CodexCliAdapter(CLIAdapter):
    provider = "openai"
    supports_model_discovery = True

    @classmethod
    def key_env(cls) -> str | None:
        # Em modo ChatGPT OAuth não é necessária API key; retorna None para
        # que o pre-flight check do runner não bloqueie o dispatch.
        return None if _codex_is_chatgpt_mode() else "OPENAI_API_KEY"

    @classmethod
    def cli_name(cls) -> str:
        return "codex"

    def build_transport(
        self, prompt: str, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        bin_ = cli_path or shutil.which("codex") or "codex"
        # Em modo ChatGPT OAuth (auth_mode=chatgpt) o Codex ignora a flag -m
        # com modelos que o plano não suporta. Detectamos o modo pelo auth.json
        # e omitimos -m completamente, deixando o Codex usar o padrão da conta.
        chatgpt_mode = _codex_is_chatgpt_mode()
        model_flag = f" -m {model}" if (model and not chatgpt_mode) else ""
        prompt_esc = prompt.replace('"', '\\"').replace("\n", "\\n")
        cmd = (
            f'"{bin_}" exec "{prompt_esc}"{model_flag}'
            f" --dangerously-bypass-approvals-and-sandbox"
            f" -s workspace-write"
        )
        return CLITransport(command=cmd, stream_json=False)

    def test_connection(self) -> DiagnosticResult:
        # Detecta modo de auth antes de qualquer outra coisa
        auth_info = _codex_auth_info()
        chatgpt_mode = _codex_is_chatgpt_mode()
        api_key = os.environ.get("OPENAI_API_KEY", "")

        if not chatgpt_mode and not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="OPENAI_API_KEY não configurada e Codex não está em modo ChatGPT.",
                error_code="API_KEY_MISSING",
                suggestion="Crie sua chave em platform.openai.com/api-keys e salve acima, ou execute 'codex auth' para autenticar via ChatGPT.",
            )

        bin_ = shutil.which("codex") or "codex"
        cli_installed = bool(shutil.which("codex"))
        cli_version = _get_cli_version(bin_) if cli_installed else None
        cli_note = (
            "" if cli_installed
            else " (⚠ CLI 'codex' não encontrado no PATH — instale com: npm install -g @openai/codex)"
        )
        plan = auth_info.get("tokens", {}).get("id_token", "")  # não expomos o token

        # Modo ChatGPT OAuth: não precisamos de API key para confirmar que está funcional
        if chatgpt_mode:
            plan_type = ""
            try:
                import base64
                payload = auth_info.get("tokens", {}).get("id_token", "").split(".")[1]
                pad = payload + "=" * (-len(payload) % 4)
                claims = json.loads(base64.urlsafe_b64decode(pad))
                plan_type = claims.get("https://api.openai.com/auth", {}).get("chatgpt_plan_type", "")
            except Exception:
                pass
            plan_note = f" — plano: {plan_type}" if plan_type else ""
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Codex autenticado via ChatGPT OAuth ✓{plan_note}{cli_note}",
                error_code="OK",
                auth_method="chatgpt_oauth",
                cli_version=cli_version,
                cli_path_used=bin_ if cli_installed else None,
                models_available=["(padrão da conta — flag -m desabilitada em modo ChatGPT)"],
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
                message=f"Conexão estabelecida ✓{cli_note}",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method="api_key",
                cli_version=cli_version,
                cli_path_used=bin_ if cli_installed else None,
                api_version="v1",
                model_used=discovered[0].id if discovered else "gpt-4o",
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
        if _codex_is_chatgpt_mode():
            # Em modo ChatGPT OAuth o Codex usa o modelo padrão da conta.
            # A flag -m não é passada, então a seleção de modelo não tem efeito.
            return _CHATGPT_OAUTH_MODELS
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if api_key:
            return _fetch_models_from_api(api_key)
        return _CHATGPT_OAUTH_MODELS
