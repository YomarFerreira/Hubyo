"""Anthropic REST API adapter (TransportType.API) — stub, not yet implemented."""
from __future__ import annotations

from server.providers.base import DiagnosticResult, ModelInfo, RESTAdapter


class ClaudeApiAdapter(RESTAdapter):
    provider = "anthropic"

    def execute(self, prompt: str, model: str | None, timeout: int = 120, max_tokens: int = 8192) -> str:
        raise NotImplementedError("ClaudeApiAdapter não implementado — use ClaudeCliAdapter")

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        return DiagnosticResult(
            ok=False, provider="anthropic", transport="api",
            message="ClaudeApiAdapter não suportado — use o Claude Code CLI (Transport=CLI).",
            error_code="NOT_IMPLEMENTED",
            suggestion="Configure o provider Anthropic com Transport=CLI.",
        )

    def list_models(self) -> list[ModelInfo]:
        return []
