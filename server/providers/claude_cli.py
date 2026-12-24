"""Claude Code CLI adapter (TransportType.CLI)."""
from __future__ import annotations

import json
import os
import shutil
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

_PROVIDER  = "anthropic"
_TRANSPORT = "cli"
_API_VER   = "2023-06-01"


def read_claude_oauth_token() -> str | None:
    """Reads the OAuth access token stored by the Claude Code CLI."""
    creds_path = Path.home() / ".claude" / ".credentials.json"
    if not creds_path.exists():
        return None
    try:
        data = json.loads(creds_path.read_text(encoding="utf-8"))
        return data.get("claudeAiOauth", {}).get("accessToken")
    except Exception:
        return None


class ClaudeCliAdapter(CLIAdapter):
    provider = "anthropic"
    supports_model_discovery = True  # fetches live from Anthropic API
    uses_claude_code = True
    unset_model_label = "O padrão do Claude Code"

    @classmethod
    def cli_name(cls) -> str:
        return "claude"

    def build_transport(
        self, prompt: str | None, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        """prompt None: fica aberto e recebe as mensagens pela entrada (ver live_agents)."""
        bin_ = cli_path or shutil.which("claude") or "claude"
        model = model or default_model(_PROVIDER)
        model_flag = f" --model {model}" if model else ""
        prompt_arg = ("--input-format stream-json" if prompt is None
                      else '"' + prompt.replace('"', '\\"') + '"')
        cmd = (
            f'"{bin_}" -p {prompt_arg}{model_flag}'
            f" --permission-mode dontAsk --output-format stream-json --verbose"
            f" --include-partial-messages"   # avisa quando a resposta comeca a ser escrita
        )
        return CLITransport(command=cmd)

    # ------------------------------------------------------------------ diag

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        # 1. Resolve binary
        bin_ = shutil.which(cli_path or "claude")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Claude Code CLI não encontrado em {cli_path or 'PATH'}.",
                error_code="CLI_NOT_FOUND",
                suggestion="Execute: npm install -g @anthropic-ai/claude-code",
            )

        # 2. CLI version
        cli_version = _get_cli_version(bin_)

        # 3. Auth
        token  = read_claude_oauth_token()
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not token and not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Claude Code não autenticado.",
                error_code="CLI_NOT_AUTHENTICATED",
                suggestion="Execute 'claude' no terminal para fazer login via browser.",
                cli_version=cli_version,
                cli_path_used=bin_,
            )

        auth_method = "oauth" if token else "api_key"
        headers = (
            {"Authorization": f"Bearer {token}", "anthropic-version": _API_VER}
            if token
            else {"x-api-key": api_key, "anthropic-version": _API_VER}
        )

        # 4. Models API call (measures latency)
        def _fetch():
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/models?limit=10", headers=headers
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        try:
            data, latency_ms = _measure(_fetch)
            models = [m["id"] for m in data.get("data", []) if m["id"].startswith("claude-")]
            auth_label = "via Claude Code" if auth_method == "oauth" else "via API Key"
            return DiagnosticResult(
                ok=True, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Autenticado {auth_label} ✓",
                error_code="OK",
                latency_ms=latency_ms,
                auth_method=auth_method,
                cli_version=cli_version,
                cli_path_used=bin_,
                api_version=_API_VER,
                model_used=models[0] if models else None,
                models_available=models[:5],
            )
        except urllib.error.HTTPError as exc:
            body = _read_http_error(exc)
            if exc.code in (401, 403):
                if auth_method == "oauth":
                    return DiagnosticResult(
                        ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                        message="Token OAuth expirado ou inválido.",
                        error_code="OAUTH_EXPIRED",
                        suggestion="Execute 'claude' no terminal para reautenticar.",
                        auth_method=auth_method, cli_version=cli_version, technical_detail=body,
                    )
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="API Key inválida ou sem permissão (HTTP 401/403).",
                    error_code="API_KEY_INVALID",
                    suggestion="Verifique a ANTHROPIC_API_KEY em console.anthropic.com/settings/keys",
                    auth_method=auth_method, cli_version=cli_version, technical_detail=body,
                )
            if exc.code == 429:
                return DiagnosticResult(
                    ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                    message="Rate limit atingido. Aguarde antes de testar novamente.",
                    error_code="RATE_LIMIT", cli_version=cli_version, technical_detail=body,
                )
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro HTTP {exc.code} ao conectar com a Anthropic.",
                error_code=f"HTTP_{exc.code}",
                suggestion="Verifique status.anthropic.com",
                cli_version=cli_version, technical_detail=body,
            )
        except TimeoutError:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Timeout ao conectar com a Anthropic.",
                error_code="TIMEOUT",
                suggestion="Verifique sua conexão com a internet.",
                cli_version=cli_version, cli_path_used=bin_,
            )
        except Exception as exc:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Erro de rede: {type(exc).__name__}",
                error_code="NETWORK_ERROR",
                suggestion="Verifique sua conexão com a internet.",
                cli_version=cli_version, technical_detail=repr(exc),
            )

    # ---------------------------------------------------------------- models

    def list_models(self) -> list[ModelInfo]:
        token = read_claude_oauth_token()
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not token and not api_key:
            return []
        auth = {"Authorization": f"Bearer {token}"} if token else {"x-api-key": api_key}
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/models?limit=100",
                headers={**auth, "anthropic-version": _API_VER},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            return [
                ModelInfo(m["id"], m.get("display_name", m["id"]))
                for m in data.get("data", [])
                if m["id"].startswith("claude-")
            ]
        except Exception:
            return []

    def auth_status(self, cli_path: str | None = None) -> dict:
        token = read_claude_oauth_token()
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        has_key = bool(token or api_key)
        auth_method = "oauth" if token else ("api_key" if api_key else None)
        return {"has_key": has_key, "auth_method": auth_method}
