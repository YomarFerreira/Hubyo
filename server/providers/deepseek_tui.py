"""DeepSeek adapter via Codewhale CLI (TransportType.CLI).

Codewhale (npm install -g codewhale, antigo deepseek-tui) é um agente de código
headless com suporte nativo ao DeepSeek — sem gambiarra de redirect de URL.
Usa `codewhale exec --auto --output-format stream-json` para execução não-interativa
com ferramentas de arquivo e MCP, idêntica ao fluxo do Claude Code CLI.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

from server.providers.base import (
    CLIAdapter,
    CLITransport,
    DiagnosticResult,
    ModelInfo,
    _get_cli_version,
)

_PROVIDER  = "deepseek"
_TRANSPORT = "cli"

_CODEWHALE_MODELS = [
    ModelInfo("deepseek-v4-flash", "DeepSeek V4 Flash — rápido, equilibrado"),
    ModelInfo("deepseek-v4-pro",   "DeepSeek V4 Pro — mais capaz"),
]


def _list_models_live(bin_: str) -> list[ModelInfo]:
    """Consulta `codewhale model list --provider deepseek` para lista atualizada."""
    try:
        result = subprocess.run(
            [bin_, "model", "list", "--provider", "deepseek"],
            capture_output=True, text=True, timeout=10,
        )
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
        models = []
        for line in lines:
            mid = line.split()[0]
            label = _CODEWHALE_MODELS_MAP.get(mid, mid)
            models.append(ModelInfo(mid, label))
        return models or _CODEWHALE_MODELS
    except Exception:
        return _CODEWHALE_MODELS


_CODEWHALE_MODELS_MAP = {m.id: m.display_name for m in _CODEWHALE_MODELS}


class DeepSeekTuiAdapter(CLIAdapter):
    """Adapter para o Codewhale CLI (antigo deepseek-tui).
    Executa headless com `codewhale exec --auto --output-format stream-json`."""
    provider = "deepseek"
    supports_model_discovery = True

    @classmethod
    def key_env(cls) -> str:
        return "DEEPSEEK_API_KEY"

    @classmethod
    def cli_name(cls) -> str:
        return "codewhale"

    def build_transport(
        self, prompt: str, model: str | None, cli_path: str | None = None
    ) -> CLITransport:
        bin_ = cli_path or shutil.which("codewhale") or "codewhale"
        model_id = model or "deepseek-v4-flash"
        prompt_esc = prompt.replace('"', '\\"').replace("\n", "\\n")
        cmd = (
            f'"{bin_}" --provider deepseek --model {model_id} '
            f'exec --auto --output-format stream-json "{prompt_esc}"'
        )
        deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "")
        env_extras = {"DEEPSEEK_API_KEY": deepseek_key} if deepseek_key else {}
        return CLITransport(command=cmd, env_extras=env_extras, stream_json=True)

    def test_connection(self) -> DiagnosticResult:
        bin_ = shutil.which("codewhale")
        if not bin_:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="Codewhale CLI não encontrado no PATH.",
                error_code="CLI_NOT_FOUND",
                suggestion="Instale com: npm install -g codewhale",
                cli_path_used=None,
            )

        cli_version = _get_cli_version(bin_)
        api_key = os.environ.get("DEEPSEEK_API_KEY", "")

        if not api_key:
            return DiagnosticResult(
                ok=False, provider=_PROVIDER, transport=_TRANSPORT,
                message="DEEPSEEK_API_KEY não configurada.",
                error_code="API_KEY_MISSING",
                suggestion="Crie sua chave em platform.deepseek.com/api_keys e salve acima.",
                cli_version=cli_version, cli_path_used=bin_,
            )

        discovered = _list_models_live(bin_)
        return DiagnosticResult(
            ok=True, provider=_PROVIDER, transport=_TRANSPORT,
            message="Codewhale CLI encontrado ✓ — provider deepseek configurado",
            error_code="OK",
            auth_method="api_key",
            cli_version=cli_version,
            cli_path_used=bin_,
            model_used=discovered[0].id if discovered else "deepseek-v4-flash",
            models_available=[m.id for m in discovered],
        )

    def list_models(self) -> list[ModelInfo]:
        bin_ = shutil.which("codewhale")
        if bin_:
            return _list_models_live(bin_)
        return _CODEWHALE_MODELS
