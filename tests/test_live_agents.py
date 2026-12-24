"""Agente que fica aberto entre mensagens, com um "Claude Code" falso e um banco em memoria."""
import asyncio
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import autonomous_runner as runner, live_agents, rpc_live

FAKE_CODEX = """
import sys, json, os, time
mode = open("modo").read()
n = 0
def out(**m): print(json.dumps(m), flush=True)
for line in sys.stdin:
    m = json.loads(line); p = m.get("params", {})
    if m.get("method") == "initialize":
        if mode == "nao abre": sys.exit(3)
        out(id=m["id"], result={})
    elif m.get("method") == "thread/start":
        out(id=m["id"], result={"thread": {"id": "t"},
            "sandbox": {"type": "dangerFullAccess" if mode == "sem limite" else "workspaceWrite"}})
    elif m.get("method") == "turn/start":
        n += 1
        if mode == "recusa": out(id=m["id"], error={"message": "nao"}); continue
        out(id=99, method="item/commandExecution/requestApproval", params={"threadId": "t"})
        assert "error" in json.loads(sys.stdin.readline())
        out(id=m["id"], result={"turn": {"id": "1"}})
        out(method="turn/completed", params={"threadId": "outra", "turn": {"status": "completed"}})
        call = {"type": "mcpToolCall", "id": "c", "server": "agent-hub", "tool": "post_message", "arguments": {"content": "oi"}}
        if mode == "cai no meio":
            out(method="item/started", params={"threadId": "t", "item": call}); sys.exit(1)
        if mode == "trava": time.sleep(30)
        text = f"{os.getpid()} {n} " + open(os.environ["AGENT_HUB_TURN_FILE"]).read() + p["input"][0]["text"]
        out(method="item/completed", params={"threadId": "t", "item": call})
        out(method="item/completed", params={"threadId": "t", "item": {"type": "agentMessage", "id": "a", "text": text}})
        bad = {"status": "failed", "error": {"message": "usage limit"}}
        out(method="turn/completed", params={"threadId": "t", "turn": bad if mode == "erro" else {"status": "completed"}})
"""

FAKE = """
import sys, json, os
n = 0
print("x" * 200000, file=sys.stderr, flush=True)
for line in sys.stdin:
    n += 1
    text = json.loads(line)["message"]["content"]
    if "MORRA" in text: sys.exit(1)
    if "DEMORE" in text:
        import time; time.sleep(30)
    turn = json.load(open(os.environ["AGENT_HUB_TURN_FILE"]))
    print(json.dumps({"type": "system", "subtype": "init", "tools": ["post_message"]}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": "ERRO" in text,
                      "result": f"{os.getpid()} {n} {turn} {text}"}), flush=True)
"""

FAKE_GEMINI = """
import sys, json, os, time
mode = open("modo").read()
n = 0
def out(**m): print(json.dumps(m), flush=True)
def update(kind, session="s", **u): out(method="session/update", params={"sessionId": session, "update": {"sessionUpdate": kind, **u}})
for line in sys.stdin:
    m = json.loads(line); p = m.get("params", {})
    if m.get("method") == "initialize":
        if mode == "nao abre": sys.exit(3)
        print("aviso solto", flush=True)
        out(id=m["id"], result={})
    elif m.get("method") == "session/new":
        env = {e["name"]: e["value"] for e in p["mcpServers"][0]["env"]}
        out(id=m["id"], result={"sessionId": "s"})
    elif m.get("method") == "session/prompt":
        n += 1
        out(id=99, method="session/request_permission", params={"sessionId": "s"})
        assert "error" in json.loads(sys.stdin.readline())
        update("agent_thought_chunk", content={"type": "text", "text": "PENSAMENTO"})
        update("agent_message_chunk", session="outra", content={"type": "text", "text": "OUTRA"})
        call = {"toolCallId": "mcp_agent-hub_post_message__call_1"}
        update("tool_call", status="in_progress", title="post", **call)
        if mode == "cai no meio": sys.exit(1)
        if mode == "trava": time.sleep(30)
        update("tool_call_update", status="completed", content=[{"type": "content", "content": {"type": "text", "text": "ok"}}], **call)
        for part in (f"{os.getpid()} {n} ", open(env["AGENT_HUB_TURN_FILE"]).read(), p["prompt"][0]["text"]):
            update("agent_message_chunk", content={"type": "text", "text": part})
        if mode == "erro": out(id=m["id"], error={"code": 429, "message": "usage limit"})
        else: out(id=m["id"], result={"stopReason": "end_turn"})
"""


class Live(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ws = Path(self.dir.name)
        (self.ws / "fake.py").write_text(FAKE, encoding="utf-8")
        (self.ws / "CLAUDE.md").write_text("perfil", encoding="utf-8")
        self.messages = [(1, "oi")]

    def tearDown(self):
        live_agents.close_all()
        for _ in range(30):   # no Windows a pasta fica presa ate o processo sair
            try:
                self.dir.cleanup()
                return
            except OSError:
                time.sleep(0.1)

    def say(self, info=None, timeout=20):
        test = self

        class Pool:
            async def fetchval(self, *a): return max(i for i, _ in test.messages)
            async def fetch(self, *a): return []
            async def execute(self, *a): pass

        async def read(pool, thread_id, limit=25, *, since=0, skip=frozenset()):
            return {"mensagens": [t for i, t in test.messages if i > since and i not in skip]}

        async def run():
            async def bc(_): pass
            stats = {}
            out, _ = await runner._run_live(
                Pool(), 1, "APP", 9, self.ws, bc,
                transport=SimpleNamespace(command=f'"{sys.executable}" fake.py', env_extras={}),
                words=lambda talk, warm: f"warm={warm} {talk}", turn_info=info or {}, stats=stats, timeout=timeout)
            return runner._extract_summary(out, b""), stats["warm"]
        with mock.patch.object(runner.conversation, "read", read):
            return asyncio.run(run())

    def test_stays_open_and_gets_only_what_is_new(self):
        first, warm = self.say()
        self.assertFalse(warm)
        self.assertIn('["oi"]', first)
        self.messages.append((2, "tudo bem?"))
        second, warm = self.say({"AGENT_HUB_IS_AGENT_REPLY": "1"})
        self.assertTrue(warm)
        self.assertEqual(first.split()[0], second.split()[0])   # mesmo processo
        self.assertIn('["tudo bem?"]', second)
        self.assertIn("IS_AGENT_REPLY", second)
        self.assertNotIn("IS_AGENT_REPLY", self.say()[0])       # vale so para aquela mensagem

    def test_reopens_with_whole_conversation_when_needed(self):
        pid = self.say()[0].split()[0]
        self.messages.append((2, "de novo"))
        (self.ws / "CLAUDE.md").write_text("perfil novo", encoding="utf-8")
        text, warm = self.say()
        self.assertFalse(warm)
        self.assertNotEqual(pid, text.split()[0])
        self.assertIn('["oi", "de novo"]', text)
        live_agents.drop_thread(9)                              # conversa editada
        self.assertFalse(self.say()[1])
        self.messages = [(3, "ERRO")]
        self.say()
        self.assertEqual(live_agents.count(), 0)                # depois de um erro nao fica aberto

    def test_dead_or_stuck_process(self):
        self.messages = [(1, "MORRA")]
        self.assertFalse(self.say()[1])                         # tentou duas vezes e devolveu vazio
        self.messages = [(1, "DEMORE")]
        with self.assertRaises(subprocess.TimeoutExpired):
            self.say(timeout=1)
        self.assertEqual(live_agents.count(), 0)

    def test_closes_when_idle(self):
        self.say()

        async def tick():
            with mock.patch.object(live_agents, "IDLE_SECONDS", -1), \
                 mock.patch.object(live_agents.asyncio, "sleep", mock.AsyncMock(side_effect=[None, asyncio.CancelledError])):
                await live_agents.reaper()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(tick())
        self.assertEqual(live_agents.count(), 0)


class CodexLiveTest(Live):
    """O mesmo comportamento, falando com um `codex app-server` falso."""
    test_stays_open_and_gets_only_what_is_new = test_reopens_with_whole_conversation_when_needed = None
    test_dead_or_stuck_process = test_closes_when_idle = None

    fake, protocol = FAKE_CODEX, "app-server"
    closed = ("nao abre", "sem limite", "recusa")

    def ask(self, mode="", timeout=20):
        (self.ws / "fake.py").write_text(self.fake, encoding="utf-8")
        (self.ws / ".mcp.json").write_text('{"mcpServers": {"agent-hub": {"command": "x", "args": []}}}')
        (self.ws / "modo").write_text(mode)
        fresh = mock.Mock(return_value=(b"reserva", b""))
        real = runner._run_live

        async def run(*a, stats, **k):
            out = await runner._live_or_fresh("APP:9", stats, real(*a, stats=stats, agent_class=rpc_live.PROTOCOLS[self.protocol], **k), fresh)
            stats.setdefault("warm", None)
            return out
        with mock.patch.object(runner, "_run_live", run):
            text, warm = self.say({"AGENT_HUB_IS_AGENT_REPLY": "1"}, timeout)
        return text, warm, fresh.called

    def test_stays_open(self):
        first, warm, fresh = self.ask()
        self.assertEqual((warm, fresh), (False, False))
        self.assertIn('["oi"]', first)
        self.assertIn("IS_AGENT_REPLY", first)
        self.messages.append((2, "tudo bem?"))
        second, warm, fresh = self.ask()
        self.assertEqual((warm, fresh, second.split()[:2]), (True, False, [first.split()[0], "2"]))
        self.assertIn('["tudo bem?"]', second)

    def test_falls_back_only_if_it_did_not_work_yet(self):
        for mode in self.closed:
            with self.subTest(mode):
                self.assertTrue(self.ask(mode)[2])
                self.assertEqual(live_agents.count(), 0)
        for mode in ("cai no meio", "erro"):   # repetir poderia postar ou editar duas vezes
            with self.subTest(mode):
                text, _, fresh = self.ask(mode)
                self.assertFalse(fresh)
                self.assertEqual(live_agents.count(), 0)
        self.assertIn("usage limit", text)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.ask("trava", timeout=1)
        self.assertEqual(live_agents.count(), 0)


class GeminiLiveTest(CodexLiveTest):
    """Idem, com um `gemini --acp` falso."""
    fake, protocol, closed = FAKE_GEMINI, "acp", ("nao abre",)


class PipesTest(unittest.TestCase):
    """Os canais do programa sao fechados quando ele termina e quando estoura o tempo."""

    def check(self, run, code, timeout, expired):
        procs, popen = [], subprocess.Popen

        def spy(*a, **k):
            proc = popen(*a, **k)
            if k.get("shell"):
                procs.append(proc)
            return proc
        with mock.patch.object(subprocess, "Popen", spy):
            try:
                run(f'"{sys.executable}" -c "{code}"', timeout)
                self.assertFalse(expired)
            except subprocess.TimeoutExpired:
                self.assertTrue(expired)
        deadline = time.monotonic() + 5
        pipes = [procs[0].stdout, procs[0].stderr]
        while not all(p.closed for p in pipes) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(all(p.closed for p in pipes))

    def test_pipes_are_closed(self):
        async def broadcast(event): pass
        loop = asyncio.new_event_loop()
        runs = {
            "quick": lambda cmd, t: runner._run_quick(cmd, None, t),
            "streaming": lambda cmd, t: runner._run_streaming(cmd, ".", "APP", 1, broadcast, loop, t, stream_json=False),
        }
        for name, run in runs.items():
            for code, timeout, expired in (("print(1)", 20, False), ("import time; time.sleep(30)", 1, True)):
                with self.subTest(run=name, expired=expired):
                    self.check(run, code, timeout, expired)
        loop.close()


if __name__ == "__main__":
    unittest.main()
