"""O que o agente esta fazendo agora, em uma linha para o chat, e quanto tempo cada etapa levou."""
from __future__ import annotations

import re
import time
from typing import Any

_LAST_PART = re.compile(r"[^\\/]+(?=[\\/]*$)")


def _file(data: dict[str, Any]) -> str:
    path = str(data.get("file_path") or data.get("path") or data.get("relative_path")
               or data.get("notebook_path") or data.get("subpath") or "")
    found = _LAST_PART.search(path)
    return found.group(0) if found else ""


def _short(text: Any, limit: int = 60) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


# So conversar no chat: nao conta como trabalho nos detalhes tecnicos.
CHAT_TOOLS = {"get_thread", "post_message", "react", "whoami", "get_inbox", "mark_read", "ToolSearch"}


def tool_name(name: str) -> str:
    """O nome da ferramenta sem o prefixo que cada CLI coloca."""
    return re.split(r"__|(?<=agent-hub)_", name)[-1]


def describe_tool(name: str, data: dict[str, Any]) -> str:
    """Frase curta em portugues para uma ferramenta; nomes dos tres CLIs."""
    tool = tool_name(name)
    low = tool.lower()
    if low == "get_thread":
        return "lendo a conversa"
    if low == "post_message":
        return "enviando a mensagem"
    if low == "react":
        return "reagindo"
    if low == "whoami":
        return "conferindo quem é do time"
    if low in ("search_memory", "list_threads", "get_inbox"):
        return "consultando a memória do time"
    if low in ("read", "read_file", "read_project_file", "read_many_files"):
        return f"lendo {_file(data) or 'arquivos'}"
    if low in ("ls", "list_directory", "list_project_files"):
        return f"olhando a pasta {_file(data)}".strip()
    if low in ("edit", "write", "multiedit", "notebookedit", "write_file", "replace"):
        return f"editando {_file(data) or 'arquivos'}"
    if low in ("grep", "glob", "search_file_content", "grep_search"):
        return f"procurando “{_short(data.get('pattern') or data.get('query'), 40)}”"
    if low in ("bash", "powershell", "terminal", "run_shell_command"):
        return f"executando {_short(data.get('command'))}"
    if low in ("websearch", "webfetch", "google_web_search", "web_fetch"):
        return "pesquisando na web"
    if low in ("agent", "task"):
        return "analisando uma parte com um ajudante"
    return f"usando {_short(tool, 40)}"


class RunClock:
    """Acompanha os eventos (no formato do Claude Code) de uma execucao."""

    def __init__(self) -> None:
        self._start = time.monotonic()
        self._open: dict[Any, float] = {}
        self.ready_s: float | None = None    # programa pronto
        self.post_s: float | None = None     # primeira mensagem escrita
        self.tools_s = 0.0
        self.tool_calls = 0

    def elapsed(self) -> float:
        return time.monotonic() - self._start

    def feed(self, event: dict[str, Any]) -> str | None:
        """Atualiza os tempos e devolve a nova atividade, se mudou."""
        now, status = self.elapsed(), None
        if self.ready_s is None:
            self.ready_s = now
            status = "pensando"
        status = {"thinking": "pensando", "writing": "escrevendo"}.get(event.get("subtype"), status)
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                self.tool_calls += 1
                self._open[block.get("id")] = now
                status = describe_tool(str(block.get("name") or "?"), block.get("input") or {})
                if str(block.get("name")).endswith("post_message") and self.post_s is None:
                    self.post_s = now
            elif block.get("type") == "tool_result":
                # Ferramentas em paralelo: conta o intervalo uma vez so, da primeira a abrir.
                began = self._open.pop(block.get("tool_use_id"), None)
                if began is not None and not self._open:
                    self.tools_s += now - max(began, getattr(self, "_counted", 0.0))
                    self._counted = now
                    status = "pensando"
        return status
