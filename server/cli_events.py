"""Traduz os eventos do Codex (`exec --json`) e do Gemini (`stream-json`) para o formato do
Claude Code, que e o que o resto do Hubyo le: atividade ao vivo, detalhes tecnicos, texto final
e erros funcionam igual para todos os provedores."""
from __future__ import annotations

import json
from typing import Any


def _result_text(result: Any) -> str:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return " ".join(str(c.get("text", "")) for c in result["content"] if isinstance(c, dict)).strip()
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False) if result else ""


class EventTranslator:
    """Um por execucao. feed() recebe uma linha e devolve as equivalentes; as que ja estao no
    formato do Claude Code (ou nao sao eventos) passam como vieram."""

    def __init__(self) -> None:
        self.translated = False       # a saida e de um CLI que precisou de traducao
        self._text: list[str] = []    # o que o modelo disse depois da ultima ferramenta
        self._open: set[str] = set()  # ferramentas iniciadas e ainda sem resultado
        self._posted = False          # ja mandou mensagem ao chat

    def feed(self, line: str) -> list[str]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return [line]
        if not isinstance(event, dict):
            return [line]
        kind = event.get("type") or ""
        if kind.startswith(("thread.", "turn.", "item.")):
            out = self._codex(kind, event)
        elif (kind == "message" and "role" in event) or (kind == "init" and "session_id" in event) \
                or (kind == "tool_use" and "tool_name" in event) \
                or (kind == "tool_result" and "tool_id" in event) \
                or (kind == "result" and "status" in event and "subtype" not in event):
            out = self._gemini(kind, event)
        elif kind == "error" and self.translated:
            return []   # aviso de nova tentativa; a falha de verdade vem no evento final
        else:
            return [line]
        self.translated = True
        return [json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in out]

    def _codex(self, kind: str, event: dict) -> list[dict]:
        if kind == "turn.started":
            return [_phase("thinking")]
        if kind == "turn.completed":
            return self._finish()
        if kind == "turn.failed":
            return self._finish(error=(event.get("error") or {}).get("message") or "falha sem descricao")
        item = event.get("item") or {}
        what, ident, done = item.get("type"), str(item.get("id")), kind == "item.completed"
        if what == "agent_message":
            return self._say(item.get("text") or "", whole=True) if done else []
        if what == "reasoning":   # terminou de pensar: comeca a escrever a mensagem
            if not done:
                return [_phase("thinking")]
            return [] if self._posted else [_phase("writing")]
        if what == "mcp_tool_call":
            name = f"mcp__{item.get('server')}__{item.get('tool')}"
            data, answer = item.get("arguments") or {}, item.get("error") or item.get("result")
        elif what == "command_execution":
            name, data, answer = "Terminal", {"command": item.get("command")}, item.get("aggregated_output")
        elif what == "file_change":
            paths = ", ".join(str(c.get("path")) for c in item.get("changes") or [])
            name, data, answer = "Edit", {"path": paths}, item.get("status")
        elif what == "web_search":
            name, data, answer = "WebSearch", {"query": item.get("query")}, None
        else:
            return []   # lista de tarefas, avisos
        out = [] if ident in self._open else self._start_tool(ident, name, data)
        return out + (self._end_tool(ident, _result_text(answer)) if done else [])

    def _gemini(self, kind: str, event: dict) -> list[dict]:
        if kind == "message":
            return self._say(str(event.get("content") or "")) if event["role"] == "assistant" else []
        if kind == "tool_use":
            return self._start_tool(event.get("tool_id"), event["tool_name"], event.get("parameters") or {})
        if kind == "tool_result":
            return self._end_tool(event["tool_id"], _result_text(event.get("output") or event.get("error")))
        if kind == "result":
            error = event.get("error") or {}
            return self._finish(error=None if event["status"] == "success"
                                else error.get("message") or json.dumps(event, ensure_ascii=False))
        return []

    def _say(self, text: str, whole: bool = False) -> list[dict]:
        if whole:
            self._text = [text]
        else:
            self._text.append(text)
        return [_assistant({"type": "text", "text": text})] if text.strip() else []

    def _start_tool(self, ident: Any, name: str, data: dict) -> list[dict]:
        self._text = []
        self._open.add(ident)
        self._posted = self._posted or name.endswith("post_message")
        return [_assistant({"type": "tool_use", "id": ident, "name": name, "input": data})]

    def _end_tool(self, ident: Any, text: str) -> list[dict]:
        self._open.discard(ident)
        return [{"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": ident, "content": text}]}}]

    def _finish(self, error: str | None = None) -> list[dict]:
        return [{"type": "result", "subtype": "error" if error else "success", "is_error": bool(error),
                 "result": error or "".join(self._text).strip()}]


def _assistant(block: dict) -> dict:
    return {"type": "assistant", "message": {"content": [block]}}


def _phase(name: str) -> dict:
    """thinking ou writing: so para mostrar no chat."""
    return {"type": "system", "subtype": name}


def translate(text: str) -> str:
    translator = EventTranslator()
    return "\n".join(out for line in text.splitlines() for out in translator.feed(line))


class WritingWatch:
    """Codex e Gemini so mostram a mensagem quando ela esta pronta. Conta como escrever o tempo
    entre terminar de pensar (o Codex avisa) ou ler a conversa e publicar, se nada mais for usado."""

    def __init__(self) -> None:
        self._names: dict[Any, str] = {}

    def feed(self, line: str) -> bool | None:
        """True: escrevendo. False: fazendo outra coisa ou ja publicou. None: nada mudou."""
        event = json.loads(line)
        change = {"thinking": False, "writing": True}.get(event.get("subtype"))
        for block in (event.get("message") or {}).get("content") or []:
            if block.get("type") == "tool_use":
                self._names[block.get("id")] = block["name"]
                change = block["name"].endswith("post_message")
            elif block.get("type") == "tool_result":
                name = self._names.get(block.get("tool_use_id"), "")
                change = True if name.endswith("get_thread") else False if name.endswith("post_message") else change
        return change
