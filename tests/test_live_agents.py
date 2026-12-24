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

from server import autonomous_runner as runner, live_agents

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


if __name__ == "__main__":
    unittest.main()
