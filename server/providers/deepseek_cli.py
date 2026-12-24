"""DeepSeek adapter — reuses Claude Code CLI with ANTHROPIC_BASE_URL override (TransportType.CLI)."""
from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.request

from server.providers.base import (
    CLIAdapter,
    CLITransport,
    DiagnosticResult,
    ModelInfo,
    _get_cli_version,
    _measure,
    _read_http_error,
)

_PROVIDER  = "deepseek"
_TRANSPORT = "cli"
_BASE_URL  = "https://api.deepseek.com/anthropic"   # endereco compativel com o Claude Code

_deepseek_model_cache: tuple[float, list[ModelInfo]] | None = None
_MODEL_CACHE_TTL = 300


def _fetch_deepseek_models(api_key: str) -> list[ModelInfo]:
    """Consulta api.deepseek.com/models (OpenAI-compat) e retorna a lista de modelos."""
    global _deepseek_model_cache
    now = time.monotonic()
    if _deepseek_model_cache and now - _deepseek_model_cache[0] < _MODEL_CACHE_TTL:
        return _deepseek_model_cache[1]

    try:
        req = urllib.request.Request(
            "https://api.deepseek.com/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())

        models = [
            ModelInfo(m["id"], m["id"])
            for m in data.get("data", [])
            if m.get("id")
        ]
        if models:
            _deepseek_model_cache = (now, models)
            return models
    except Exception:
        pass

    return []


class DeepSeekCliAdapter(CLIAdapter):
    provider = "deepseek"
    supports_model_discovery = True
    uses_claude_code = True

    @classmethod
    def key_env(cls) -> str:
        return "DEEPSEEK_API_KEY"

    @classmethod
    def cli_name(cls) -> str:
        return "claude"

    def build_transport(
        self, prompt: str | None, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        """prompt None: fica aberto e recebe as mensagens pela entrada (ver live_agents)."""
        bin_ = cli_path or shutil.which("claude") or "claude"
        model = self.first_model(model)
        model_flag = f" --model {model}" if model else ""
        prompt_arg = ("--input-format stream-json" if prompt is None
                      else '"' + prompt.replace('"', '\\"') + '"')
        cmd = (
            f'"{bin_}" -p {prompt_arg}{model_flag}'
            f" --permission-mode dontAsk --output-format stream-json --verbose"
            f" --include-partial-messages"
        )
        deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "")
        env = {"ANTHROPIC_BASE_URL": _BASE_URL, "ANTHROPIC_API_KEY": deepseek_key}
        if model:   # tarefas auxiliares do Claude Code tambem precisam de um modelo do DeepSeek
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = model
        return CLITransport(command=cmd, env_extras=env)

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        # 1. Resolve base CLI (claude)
        bin_ = shutil.which(cli_path or "claude")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Claude Code CLI não encontrado em {cli_path or 'PATH'} (necessário para o DeepSeek).",
                error_code="CLI_NOT_FOUND",
                suggestion="Execute: npm install -g @anthropic-ai/claude-code",
            )

        cli_version = _get_cli_version(bin_)

        # 2. API key
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="DEEPSEEK_API_KEY não configurada.",
                error_code="API_KEY_MISSING",
                suggestion="Crie sua chave em platform.deepseek.com/api_keys e salve acima.",
                cli_version=cli_version,
            )

        # 3. Models endpoint with timing
        def _fetch():
            req = urllib.request.Request(
                "https://api.deepseek.com/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read()

        try:
            _, latency_ms = _measure(_fetch)
            discovered = _fetch_deepseek_models(api_key)
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message="Conexão estabelecida ✓",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method="api_key",
                cli_version=cli_version,
                cli_path_used=bin_,
                api_version="v1",
                model_used=discovered[0].id if discovered else None,
                models_available=[m.id for m in discovered],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key DeepSeek inválida ou expirada (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Verifique sua chave em platform.deepseek.com/api_keys",
                    auth_method="api_key", cli_version=cli_version, technical_detail=body,
                )
            if exc.code == 429:
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="Rate limit atingido no DeepSeek. Aguarde antes de testar novamente.",
                    error_code="RATE_LIMIT", cli_version=cli_version, technical_detail=body,
                )
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro HTTP {exc.code} ao conectar com o DeepSeek.",
                error_code=f"HTTP_{exc.code}",
                cli_version=cli_version, technical_detail=body,
            )
        except TimeoutError:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Timeout ao conectar com o DeepSeek.",
                error_code="TIMEOUT",
                suggestion="Verifique sua conexão com a internet.",
                cli_version=cli_version,
            )
        except Exception as exc:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro de rede: {type(exc).__name__}",
                error_code="NETWORK_ERROR",
                suggestion="Verifique sua conexão com a internet.",
                cli_version=cli_version, technical_detail=repr(exc),
            )

    def list_models(self) -> list[ModelInfo]:
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")
        if api_key:
            return _fetch_deepseek_models(api_key)
        return []
