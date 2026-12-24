"""OpenAI REST API adapter (TransportType.API) — stub, not yet implemented."""
from __future__ import annotations

from server.providers.base import DiagnosticResult, ModelInfo, RESTAdapter


class OpenAIApiAdapter(RESTAdapter):
    provider = "openai"

    @classmethod
    def key_env(cls) -> str:
        return "OPENAI_API_KEY"

    def execute(self, prompt: str, model: str | None, timeout: int = 120, max_tokens: int = 8192) -> str:
        raise NotImplementedError("OpenAIApiAdapter não implementado — use CodexCliAdapter")

    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        return DiagnosticResult(
            ok=False, provider="openai", transport="api",
            message="OpenAIApiAdapter não suportado — use o Codex CLI (Transport=CLI).",
            error_code="NOT_IMPLEMENTED",
            suggestion="Configure o provider OpenAI com Transport=CLI para usar o codex CLI.",
        )

    def list_models(self) -> list[ModelInfo]:
        return []
