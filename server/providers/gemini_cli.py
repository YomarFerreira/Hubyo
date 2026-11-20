"""Google Gemini CLI adapter (TransportType.CLI) — uses the official `gemini` CLI (v0.53+)."""
from __future__ import annotations

import os
import shutil

from server.providers.base import (
    CLIAdapter,
    CLITransport,
    DiagnosticResult,
    ModelInfo,
    _get_cli_version,
)
from server.providers.gemini_api import _GEMINI_FALLBACK, _fetch_gemini_models

_PROVIDER  = "google"
_TRANSPORT = "cli"


def detect_gemini_path() -> str | None:
    return shutil.which("gemini")


class GeminiCliAdapter(CLIAdapter):
    """Adapter para o Gemini CLI oficial (npm install -g @google/gemini-cli).
    Usa `gemini -p "prompt"` para execução headless não-interativa."""
    provider = "google"
    supports_model_discovery = True

    @classmethod
    def key_env(cls) -> str:
        return "GEMINI_API_KEY"

    @classmethod
    def cli_name(cls) -> str:
        return "gemini"

    def build_transport(
        self, prompt: str, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        bin_ = cli_path or shutil.which("gemini") or "gemini"
        model_flag = f" --model {model}" if model else ""
        prompt_esc = prompt.replace('"', '\\"').replace("\n", "\\n")
        cmd = f'"{bin_}" -p "{prompt_esc}"{model_flag}'
        # Passa a API Key via env se disponível; senão, o CLI usa as credenciais
        # armazenadas via `gemini auth` (arquivo ~/.gemini/credentials.json)
        api_key = os.environ.get("GEMINI_API_KEY", "")
        env_extras = {"GEMINI_API_KEY": api_key} if api_key else {}
        return CLITransport(command=cmd, env_extras=env_extras, stream_json=False)

    def test_connection(self) -> DiagnosticResult:
        bin_ = shutil.which("gemini")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Gemini CLI não encontrado no PATH.",
                error_code="CLI_NOT_FOUND",
                suggestion="Instale com: npm install -g @google/gemini-cli e depois execute `gemini auth`.",
                cli_path_used=None,
            )

        cli_version = _get_cli_version(bin_)
        api_key = os.environ.get("GEMINI_API_KEY", "")

        if api_key:
            auth_note = ""
            auth_method = "api_key"
        else:
            auth_note = " (usando credenciais armazenadas via `gemini auth`)"
            auth_method = "stored_credentials"

        discovered = _fetch_gemini_models(api_key) if api_key else _GEMINI_FALLBACK
        return DiagnosticResult(
            ok=True, provider=_PROVIDER, transport=_TRANSPORT,
            message=f"Gemini CLI encontrado ✓{auth_note}",
            error_code="OK",
            auth_method=auth_method,
            cli_version=cli_version,
            cli_path_used=bin_,
            model_used=discovered[0].id if discovered else "gemini-2.5-flash",
            models_available=[m.id for m in discovered[:5]],
        )

    def list_models(self) -> list[ModelInfo]:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if api_key:
            return _fetch_gemini_models(api_key)
        return _GEMINI_FALLBACK
