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
    default_model,
)
from server.providers.gemini_api import GeminiApiAdapter, _fetch_gemini_models

_PROVIDER  = "google"
_TRANSPORT = "cli"


def detect_gemini_path() -> str | None:
    return shutil.which("gemini")


class GeminiCliAdapter(CLIAdapter):
    """Adapter para o Gemini CLI oficial (npm install -g @google/gemini-cli).
    Usa `gemini -p "prompt"` para execução headless não-interativa."""
    provider = "google"
    supports_model_discovery = True
    unset_model_label = "O padrão do Gemini CLI"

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
        model = model or default_model(_PROVIDER)
        model_flag = f" --model {model}" if model else ""
        prompt_esc = prompt.replace('"', '\\"').replace("\n", "\\n")
        # yolo: sem ninguem para aprovar; o alcance dos arquivos vem do .gemini/settings.json.
        cmd = (
            f'"{bin_}" -p "{prompt_esc}"{model_flag}'
            f" --approval-mode yolo --skip-trust --output-format stream-json"
        )
        # Passa a API Key via env se disponível; senão, o CLI usa as credenciais
        # armazenadas via `gemini auth` (arquivo ~/.gemini/credentials.json)
        api_key = os.environ.get("GEMINI_API_KEY", "")
        env_extras = {"GEMINI_API_KEY": api_key} if api_key else {}
        return CLITransport(command=cmd, env_extras=env_extras)

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        bin_ = shutil.which(cli_path or "gemini")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message=f"Gemini CLI não encontrado em {cli_path or 'PATH'}.",
                error_code="CLI_NOT_FOUND",
                suggestion="Instale com: npm install -g @google/gemini-cli e depois execute `gemini auth`.",
                cli_path_used=None,
            )

        cli_version = _get_cli_version(bin_)
        if os.environ.get("GEMINI_API_KEY", ""):
            result = GeminiApiAdapter().test_connection()   # a chave vale?
            result.transport, result.cli_version, result.cli_path_used = _TRANSPORT, cli_version, bin_
            return result
        return DiagnosticResult(
            ok=True, provider=_PROVIDER, transport=_TRANSPORT,
            message="Gemini CLI encontrado ✓ (usando o login do próprio CLI)",
            error_code="OK",
            auth_method="stored_credentials",
            cli_version=cli_version,
            cli_path_used=bin_,
        )

    def list_models(self) -> list[ModelInfo]:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if api_key:
            return _fetch_gemini_models(api_key)
        return []
