"""Codex e Gemini abertos entre uma mensagem e outra.

Os dois tem um modo em que ficam ouvindo e conversam em JSON-RPC, uma mensagem por linha:
`codex app-server` e `gemini --acp`. Os eventos sao repassados no formato do modo comum de cada um
(`codex exec --json` e `gemini --output-format stream-json`), que o resto do Hubyo ja entende
(ver cli_events)."""
from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from server.live_agents import LiveAgent

START_TIMEOUT_SECONDS = 30
Tell = Callable[[dict[str, Any]], None]


class RpcLive(LiveAgent):
    header: dict[str, str] = {}

    def __init__(self, key: str, sign: str, command: str, workspace: Path, env: dict[str, str]) -> None:
        super().__init__(key, sign, command, workspace, env)
        self._ids = itertools.count(1)
        self._env = env
        try:
            self._deadline = time.monotonic() + START_TIMEOUT_SECONDS
            self._session = self._open_session(workspace)
        except Exception:
            self.close(wait=0)
            raise

    def _open_session(self, workspace: Path) -> str:
        """Apresenta o Hubyo, abre a conversa e devolve o codigo dela."""
        raise NotImplementedError

    def _ask(self, text: str) -> int:
        """Manda a mensagem do usuario e devolve o numero do pedido."""
        raise NotImplementedError

    def _on_event(self, event: dict[str, Any], ident: int, tell: Tell) -> bool | None:
        """Repassa o evento. True: a resposta terminou. False: o pedido nem foi aceito."""
        raise NotImplementedError

    def _send(self, message: dict[str, Any]) -> None:
        self.proc.stdin.write((json.dumps({**self.header, **message}) + "\n").encode())
        self.proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any]) -> int:
        ident = next(self._ids)
        self._send({"id": ident, "method": method, "params": params})
        return ident

    def _next(self, deadline: float) -> dict[str, Any] | None:
        """O proximo evento; None se o programa terminou. TimeoutExpired se passou da hora."""
        while True:
            try:
                raw = self._lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                raise subprocess.TimeoutExpired(self.key, 0) from None
            if raw is None:
                return None
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if "id" in event and "method" in event:   # pedido de aprovacao: ninguem para responder
                self._send({"id": event["id"], "error": {"code": -32601, "message": "indisponivel no Hubyo"}})
                continue
            return event

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Pedido da abertura: espera a resposta."""
        ident = self._request(method, params)
        while True:
            try:
                event = self._next(self._deadline)
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"nao respondeu a {method}") from None
            if event is None:
                raise RuntimeError(f"fechou em {method}: " + b"".join(self.stderr).decode("utf-8", "replace")[-500:])
            if event.get("id") == ident:
                if "error" in event:
                    raise RuntimeError(f"{method}: {event['error']}")
                return event.get("result") or {}

    def turn(self, text: str, info: dict[str, str], on_line: Callable[[bytes], None], timeout: float) -> bool:
        self._turn_file.write_text(json.dumps(info), encoding="utf-8")
        deadline = time.monotonic() + timeout

        def tell(event: dict[str, Any]) -> None:
            on_line(json.dumps(event, ensure_ascii=False).encode())

        while not self._lines.empty():   # sobras da resposta anterior
            if self._lines.get_nowait() is None:
                return False
        try:
            ident = self._ask(text)
            tell({"type": "turn.started"})
            while (event := self._next(deadline)) is not None:
                finished = self._on_event(event, ident, tell)
                if finished is not None:
                    return finished
        except OSError:
            pass
        return False


class CodexLive(RpcLive):
    # Nomes do app-server -> nomes do `codex exec --json`.
    _items = {"agentMessage": "agent_message", "mcpToolCall": "mcp_tool_call", "webSearch": "web_search",
              "commandExecution": "command_execution", "fileChange": "file_change", "reasoning": "reasoning"}

    def _open_session(self, workspace: Path) -> str:
        self._call("initialize", {"clientInfo": {"name": "hubyo", "title": "Hubyo", "version": "1"}})
        self._send({"method": "initialized"})
        # Sem gravar a sessao em disco: o historico e o do Hubyo.
        started = self._call("thread/start", {"cwd": str(workspace), "ephemeral": True})
        sandbox = (started.get("sandbox") or {}).get("type")
        if sandbox != "workspaceWrite":   # os limites de escrita vem do comando; sem eles, nao trabalha
            raise RuntimeError(f"abriu com outro limite de escrita: {sandbox}")
        return started["thread"]["id"]

    def _ask(self, text: str) -> int:
        return self._request("turn/start", {"threadId": self._session, "input": [{"type": "text", "text": text}]})

    def _on_event(self, event: dict[str, Any], ident: int, tell: Tell) -> bool | None:
        if event.get("id") == ident and "error" in event:
            self.stderr.append(json.dumps(event["error"]).encode())
            return False
        method, params = event.get("method"), event.get("params") or {}
        if params.get("threadId") != self._session:
            return None
        if method in ("item/started", "item/completed"):
            item = params.get("item") or {}
            if item.get("type") in self._items:
                tell({"type": method.replace("/", "."), "item": {
                    **item, "type": self._items[item["type"]], "aggregated_output": item.get("aggregatedOutput")}})
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if turn.get("status") == "completed":
                tell({"type": "turn.completed"})
            else:
                tell({"type": "turn.failed", "error": turn.get("error") or {
                    "message": f"resposta terminou como {turn.get('status')}"}})
            return True
        return None


class GeminiLive(RpcLive):
    header = {"jsonrpc": "2.0"}

    def _open_session(self, workspace: Path) -> str:
        self._call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        self._tools: dict[str, str] = {}
        # O chat vai aqui, e nao so no .gemini/settings.json, para a conversa ja abrir com ele.
        config = json.loads((workspace / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["agent-hub"]
        info = {**{k: v for k, v in self._env.items() if k.startswith("AGENT_HUB_")},
                "AGENT_HUB_TURN_FILE": str(self._turn_file)}
        session = {"cwd": str(workspace), "mcpServers": [{
            "name": "agent-hub", "command": config["command"], "args": config["args"],
            "env": [{"name": k, "value": v} for k, v in info.items()]}]}
        try:
            return self._call("session/new", session)["sessionId"]
        except RuntimeError:
            if not (self._env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")):
                raise
            self._call("authenticate", {"methodId": "gemini-api-key"})
            return self._call("session/new", session)["sessionId"]

    def _ask(self, text: str) -> int:
        return self._request("session/prompt", {
            "sessionId": self._session, "prompt": [{"type": "text", "text": text}]})

    def _on_event(self, event: dict[str, Any], ident: int, tell: Tell) -> bool | None:
        if event.get("id") == ident:
            error = event.get("error")
            reason = (event.get("result") or {}).get("stopReason")
            if not error and reason in ("cancelled", "refusal"):
                error = {"message": f"resposta terminou como {reason}"}
            tell({"type": "result", "status": "error" if error else "success", "error": error})
            return True
        params = event.get("params") or {}
        if event.get("method") != "session/update" or params.get("sessionId") != self._session:
            return None
        update = params.get("update") or {}
        kind, ident_ = update.get("sessionUpdate"), update.get("toolCallId")
        if kind == "agent_message_chunk":
            tell({"type": "message", "role": "assistant", "content": (update.get("content") or {}).get("text") or ""})
        elif kind in ("tool_call", "tool_call_update"):
            if ident_ not in self._tools:
                # O codigo da chamada comeca pelo nome da ferramenta.
                name = self._tools[ident_] = str(ident_).split("__call_")[0]
                tell({"type": "tool_use", "tool_id": ident_, "tool_name": name,
                      "parameters": update.get("rawInput") or {"description": update.get("title")}})
            if update.get("status") in ("completed", "failed"):
                text = " ".join((c.get("content") or {}).get("text") or "" for c in update.get("content") or [])
                tell({"type": "tool_result", "tool_id": ident_, "output": text})
        return None


PROTOCOLS: dict[str, type[RpcLive]] = {"app-server": CodexLive, "acp": GeminiLive}
