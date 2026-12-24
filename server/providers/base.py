"""Base abstractions for provider adapters and transport types."""
from __future__ import annotations

import enum
import os
import subprocess
import time
import urllib.error
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


class TransportType(enum.Enum):
    CLI = "cli"
    API = "api"
    SDK = "sdk"
    MCP = "mcp"


# ---------------------------------------------------------------- result types

class ModelInfo:
    __slots__ = ("id", "display_name")

    def __init__(self, id: str, display_name: str) -> None:
        self.id = id
        self.display_name = display_name


@dataclass
class DiagnosticResult:
    """Rich result returned by adapter.test_connection(). All fields except the
    core three are optional — adapters fill whatever they can detect."""
    ok: bool
    provider: str
    transport: str                    # TransportType.value

    message: str                      # User-friendly one-liner (always present)

    error_code: str | None = None     # "OK" | "API_KEY_MISSING" | "CLI_NOT_FOUND" | …
    suggestion: str | None = None     # How to fix the error

    latency_ms: int | None = None     # Time of the validation HTTP call (ms)
    auth_method: str | None = None    # "oauth" | "api_key" | "none"

    cli_version: str | None = None    # Output of `binary --version`
    cli_path_used: str | None = None  # Resolved binary path

    api_version: str | None = None    # HTTP API version used
    model_used: str | None = None     # First model returned by the provider

    models_available: list[str] | None = None  # Up to 5 model IDs

    technical_detail: str | None = None  # Raw HTTP body or exception repr

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Legacy alias — kept so existing callers that check `.ok` / `.message` still work
class TestResult:
    __slots__ = ("ok", "message")

    def __init__(self, ok: bool, message: str) -> None:
        self.ok = ok
        self.message = message

    def to_diagnostic(self, provider: str, transport: str) -> DiagnosticResult:
        return DiagnosticResult(
            ok=self.ok, provider=provider, transport=transport,
            message=self.message,
            error_code="OK" if self.ok else "UNKNOWN",
        )


# -------------------------------------------------------------------- helpers

def default_model_env(provider: str) -> str:
    return f"DEFAULT_MODEL_{provider.upper()}"


def default_model(provider: str) -> str | None:
    """Modelo padrao escolhido em Configuracoes > Provedores de IA."""
    return os.environ.get(default_model_env(provider), "").strip() or None


NO_MODEL = "nenhum modelo disponível: não foi possível buscar a lista do provedor"

def _read_http_error(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace")[:500]
    except Exception:
        return f"HTTP {exc.code}"


def _get_cli_version(binary: str) -> str | None:
    try:
        result = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=6
        )
        out = (result.stdout or result.stderr).strip()
        return out or None
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _measure(fn) -> tuple[Any, int]:
    """Calls fn(), returns (result, elapsed_ms). Lets exceptions propagate."""
    t0 = time.monotonic()
    result = fn()
    return result, int((time.monotonic() - t0) * 1000)


# ------------------------------------------------------------------ transports

class CLITransport:
    """Describes a CLI-based execution: a shell command + optional env overrides."""
    transport_type = TransportType.CLI

    def __init__(
        self,
        command: str,
        env_extras: dict[str, str] | None = None,
        stream_json: bool = True,
        live_protocol: str | None = None,
    ) -> None:
        self.command = command
        self.env_extras: dict[str, str] = env_extras or {}
        self.stream_json = stream_json
        self.live_protocol = live_protocol   # como falar com ele aberto (ver rpc_live)


# ---------------------------------------------------------------- base adapter

class BaseAdapter(ABC):
    """Common interface every provider adapter must implement."""
    provider: str
    transport_type: TransportType

    uses_claude_code: bool = False
    """Roda pelo Claude Code: le o .mcp.json, respeita as permissoes e o modo somente leitura."""

    unset_model_label: str = "Automático (primeiro da lista)"
    """O que vale quando nenhum modelo foi escolhido, para mostrar na tela."""

    supports_model_discovery: bool = False
    """True if this adapter can return a useful list of available models.
    False for stubs or adapters with no known model catalog."""

    @classmethod
    def key_env(cls) -> str | None:
        """Env-var name for the API key, or None if not needed."""
        return None

    @classmethod
    def cli_name(cls) -> str | None:
        """Binary name for CLI detection. None for non-CLI adapters."""
        return None

    @abstractmethod
    def test_connection(self, cli_path: str | None = None) -> DiagnosticResult:
        """Validates credentials and connectivity. Returns a complete diagnostic.
        cli_path: executavel informado na tela; sem ele, o do PATH.
        Must never raise — all errors are captured in the returned DiagnosticResult."""
        ...

    def list_models(self) -> list[ModelInfo]:
        """Modelos que o provedor informa agora; vazio se nao deu para consultar."""
        return []

    def first_model(self, model: str | None) -> str | None:
        """Modelo pedido, o padrao escolhido ou o primeiro que o provedor listar."""
        chosen = model or default_model(self.provider)
        if chosen:
            return chosen
        return next((m.id for m in self.list_models()), None)

    def auth_status(self, cli_path: str | None = None) -> dict[str, Any]:
        return {}


class CLIAdapter(BaseAdapter, ABC):
    """Adapter that drives a local CLI binary."""
    transport_type = TransportType.CLI

    def workspace_flags(self, workspace: Path, connectors: bool = True) -> str:
        """Opcoes extras para trabalhar como agente no workspace (chat e pastas de escrita),
        quando o CLI nao le isso de um arquivo de la. connectors=False: das ferramentas da
        conta do usuario, nenhuma; so o chat."""
        return ""

    def build_live_transport(
        self, workspace: Path, model: str | None, cli_path: str | None = None, connectors: bool = True
    ) -> CLITransport | None:
        """Comando que deixa o agente aberto, se for outro que nao o comum; None se agora nao da (ex: sem login)."""
        return None

    @abstractmethod
    def build_transport(
        self, prompt: str, model: str | None, cli_path: str | None = None
    ) -> CLITransport: ...


class RESTAdapter(BaseAdapter, ABC):
    """Adapter that calls a remote REST API directly (no CLI subprocess)."""
    transport_type = TransportType.API

    @abstractmethod
    def execute(self, prompt: str, model: str | None, timeout: int = 120, max_tokens: int = 8192) -> str:
        """Synchronous HTTP call — run with asyncio.to_thread in async context.
        Returns the response text. Raises urllib.error.HTTPError on HTTP failures."""
        ...
