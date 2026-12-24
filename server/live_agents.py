"""Agentes que ficam abertos entre uma mensagem e outra (Claude Code com entrada stream-json;
Codex e Gemini em rpc_live).

Abrir o programa, conectar as ferramentas e reler a conversa leva varios segundos. Aberto, o
agente responde na hora e lembra do que ja leu. Ha um processo por agente e conversa; ele fecha
depois de LIVE_AGENT_MINUTES sem uso ou quando perfil, modelo ou permissoes mudam.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

IDLE_SECONDS = 60 * float(os.environ.get("LIVE_AGENT_MINUTES") or 10)
MAX_LIVE = 6

_open: dict[str, "LiveAgent"] = {}   # "codigo:thread"
_guard = threading.Lock()


def enabled() -> bool:
    return IDLE_SECONDS > 0


def signature(command: str, env: dict[str, str], workspace: Path) -> str:
    """Muda quando o agente precisa ser reaberto: comando, ambiente, perfil ou permissoes."""
    digest = hashlib.sha256(json.dumps([command, sorted(env.items())]).encode())
    files = [workspace / n for n in ("CLAUDE.md", "AGENTS.md", ".mcp.json", ".agent_hub.json", ".claude/settings.json",
                                     ".gemini/settings.json")]
    if files[0].is_file():
        files += [Path(p.strip()) for p in re.findall(r"^@(.+)$", files[0].read_text(encoding="utf-8"), re.M)]
    for path in files:
        digest.update(path.read_bytes() if path.is_file() else b"-")
    return digest.hexdigest()


def _is_result(raw: bytes) -> bool:
    if b'"result"' not in raw:
        return False
    try:
        event = json.loads(raw)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") == "result"


class LiveAgent:
    def __init__(self, key: str, sign: str, command: str, workspace: Path, env: dict[str, str]) -> None:
        self.key, self.signature = key, sign
        self.seen = 0                  # ultima mensagem da conversa que ele ja recebeu
        self.own: set[int] = set()     # mensagens que ele mesmo escreveu (ja estao na memoria dele)
        self.busy = False
        self.last_used = time.monotonic()
        self.stderr: deque[bytes] = deque(maxlen=200)
        fd, name = tempfile.mkstemp(prefix="hubyo_turn_", suffix=".json")
        os.close(fd)
        self._turn_file = Path(name)
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self.proc = subprocess.Popen(
            command, shell=True, cwd=str(workspace), bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, **env, "AGENT_HUB_TURN_FILE": name,
                 # Um comando em segundo plano abriria uma resposta fora de hora.
                 "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},
        )
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()

    # Cada leitor fecha o seu canal quando o programa termina.
    def _read(self) -> None:
        with self.proc.stdout:
            for raw in iter(self.proc.stdout.readline, b""):
                self._lines.put(raw)
        self._lines.put(None)

    def _read_errors(self) -> None:
        with self.proc.stderr:
            self.stderr.extend(self.proc.stderr)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def turn(self, text: str, info: dict[str, str], on_line: Callable[[bytes], None], timeout: float) -> bool:
        """Manda uma mensagem e repassa os eventos ate o fim da resposta. False se o processo
        terminou antes; TimeoutExpired se demorou demais."""
        self._turn_file.write_text(json.dumps(info), encoding="utf-8")
        while not self._lines.empty():
            if self._lines.get_nowait() is None:
                return False
        payload = {"type": "user", "message": {"role": "user", "content": text}}
        try:
            self.proc.stdin.write((json.dumps(payload) + "\n").encode())
            self.proc.stdin.flush()
        except OSError:
            return False
        deadline = time.monotonic() + timeout
        while True:
            try:
                raw = self._lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                raise subprocess.TimeoutExpired(self.key, timeout) from None
            if raw is None:
                return False
            on_line(raw)
            if _is_result(raw):
                return True

    def close(self, wait: float = 3) -> None:
        """Fecha a entrada (o Claude Code termina sozinho) e, se ele nao sair, encerra."""
        from server.autonomous_runner import _kill_proc_tree
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(wait)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(self.proc)
        self._turn_file.unlink(missing_ok=True)


def get(key: str, sign: str) -> LiveAgent | None:
    """O agente aberto, se ainda serve; se mudou algo nele, fecha."""
    agent = _open.get(key)
    if agent is None:
        return None
    if agent.alive() and agent.signature == sign:
        agent.busy, agent.last_used = True, time.monotonic()
        return agent
    drop(key)
    return None


def launch(key: str, sign: str, command: str, workspace: Path, env: dict[str, str],
           agent_class: type[LiveAgent] = LiveAgent) -> LiveAgent:
    drop(key)
    idle = sorted((a for a in list(_open.values()) if not a.busy), key=lambda a: a.last_used)
    for agent in idle[:max(0, len(_open) - MAX_LIVE + 1)]:
        drop(agent.key)
    agent = agent_class(key, sign, command, workspace, env)
    agent.busy = True
    with _guard:
        _open[key] = agent
    return agent


def release(agent: LiveAgent, keep: bool) -> None:
    agent.busy, agent.last_used = False, time.monotonic()
    if not keep or not agent.alive():
        drop(agent.key, only=agent)


def drop(key: str, only: LiveAgent | None = None) -> None:
    with _guard:
        agent = _open.get(key)
        if agent is None or (only is not None and agent is not only):
            return
        del _open[key]
    threading.Thread(target=agent.close, daemon=True).start()


def drop_thread(thread_id: int | None) -> None:
    """A conversa foi editada, parada ou apagada: a memoria de quem estava nela nao vale mais."""
    for key in list(_open):
        if thread_id is None or key.endswith(f":{thread_id}"):
            drop(key)


def count() -> int:
    return sum(a.alive() for a in list(_open.values()))


async def reaper() -> None:
    while True:
        await asyncio.sleep(20)
        now = time.monotonic()
        for key, agent in list(_open.items()):
            if not agent.alive() or (not agent.busy and now - agent.last_used > IDLE_SECONDS):
                drop(key)


def close_all() -> None:
    """Ao desligar o servidor."""
    agents = list(_open.values())
    _open.clear()
    closing = [threading.Thread(target=a.close, args=(1.5,), daemon=True) for a in agents]
    for t in closing:
        t.start()
    for t in closing:
        t.join(4)
