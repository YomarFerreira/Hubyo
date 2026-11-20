"""Provider adapter package — exposes ProviderRegistry pre-populated with all adapters."""
from server.providers.base import (
    BaseAdapter,
    CLIAdapter,
    CLITransport,
    ModelInfo,
    RESTAdapter,
    TestResult,
    TransportType,
)
from server.providers.registry import ProviderRegistry

# Import and register all adapters
from server.providers.claude_cli import ClaudeCliAdapter
from server.providers.claude_api import ClaudeApiAdapter
from server.providers.deepseek_tui import DeepSeekTuiAdapter
from server.providers.deepseek_cli import DeepSeekCliAdapter
from server.providers.deepseek_api import DeepSeekApiAdapter
from server.providers.gemini_api import GeminiApiAdapter
from server.providers.gemini_cli import GeminiCliAdapter
from server.providers.codex_cli import CodexCliAdapter
from server.providers.openai_api import OpenAIApiAdapter

ProviderRegistry.register(ClaudeCliAdapter, default=True)   # anthropic/CLI
ProviderRegistry.register(ClaudeApiAdapter)                  # anthropic/API (stub)
ProviderRegistry.register(DeepSeekTuiAdapter,  default=True) # deepseek/CLI via codewhale (default)
ProviderRegistry.register(DeepSeekApiAdapter)                # deepseek/API (texto, sem ferramentas)
ProviderRegistry.register(DeepSeekCliAdapter)                # deepseek/CLI legado (via claude redirect)
ProviderRegistry.register(GeminiApiAdapter,  default=True)  # google/API
ProviderRegistry.register(GeminiCliAdapter)                  # google/CLI (stub)
ProviderRegistry.register(CodexCliAdapter,   default=True)  # openai/CLI
ProviderRegistry.register(OpenAIApiAdapter)                  # openai/API (stub)

__all__ = [
    "ProviderRegistry",
    "BaseAdapter",
    "CLIAdapter",
    "RESTAdapter",
    "CLITransport",
    "TransportType",
    "TestResult",
    "ModelInfo",
    # adapters
    "ClaudeCliAdapter",
    "ClaudeApiAdapter",
    "DeepSeekTuiAdapter",
    "DeepSeekApiAdapter",
    "DeepSeekCliAdapter",
    "GeminiApiAdapter",
    "GeminiCliAdapter",
    "CodexCliAdapter",
    "OpenAIApiAdapter",
]
