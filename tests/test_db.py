"""Banco local: consultas do hub em um arquivo temporario, sem tocar no banco de verdade."""
import asyncio
import contextlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import idle_chat, repository as repo, web_app
from server.db import Database, connect, search_terms

WRITER = """
import sys; sys.path.insert(0, sys.argv[1])
from pathlib import Path
from server.db import connect
c = connect(Path(sys.argv[2]))
for i in range(100):
    c.execute("INSERT INTO messages (thread_id, sender_type, msg_type, content) VALUES (1, 'human', 'note', ?)", (f"{sys.argv[3]} {i}",))
c.close()
"""


class DatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory(dir=ROOT)
        self.path = Path(self.dir.name) / "nova pasta" / "t.db"
        self.db = Database(self.path)
        await repo.upsert_agent(self.db, "APP", "Moreti")
        await repo.upsert_agent(self.db, "API", "Ágata", use_connectors=False)
        self.project = await repo.ensure_hub_project(self.db, "Loja")
        await repo.upsert_project(self.db, "LOJA-API", "API", "C:/x", hub_project_id=self.project)
        await repo.set_access(self.db, "API", "LOJA-API", "rw")
        self.thread = (await repo.create_thread(self.db, "Login", hub_project_id=self.project))["id"]

    async def asyncTearDown(self):
        await self.db.close()
        self.dir.cleanup()

    async def say(self, text, **kw):
        kw = {"sender_type": "human", "msg_type": "note", "notify_target": False, **kw}
        return await repo.post_message(self.db, self.thread, content=text, **kw)

    async def test_types_survive(self):
        m = await self.say("oi", metadata={"all_targets": ["API"], "acao": "é"})
        self.assertEqual(m["metadata"], {"all_targets": ["API"], "acao": "é"})
        self.assertIs(m["notify_target"], False)
        self.assertLess(abs((datetime.now(timezone.utc) - m["created_at"]).total_seconds()), 5)
        self.assertIs((await repo.get_agent(self.db, "API"))["use_connectors"], False)
        await repo.upsert_agent(self.db, "API", "Ágata")   # sem informar, mantem
        self.assertIs((await repo.get_agent(self.db, "API"))["use_connectors"], False)

    async def test_reactions_and_details_reach_colleagues(self):
        from server import conversation
        said = {"sender_type": "agent", "sender_agent_code": "API"}
        await self.say("achei", **said, technical_detail="Login.cs linha 10")
        m = await self.say("so papo", **said, technical_detail=conversation.AUTO_LOG + " Read", metadata={"acao": 1})
        await asyncio.gather(repo.react(self.db, m["id"], "APP", "👍"), repo.react(self.db, m["id"], conversation.HUMAN, "😂"))
        found, talk = (await conversation.read(self.db, self.thread))["mensagens"]
        self.assertEqual(found["detalhe_tecnico"], "Login.cs linha 10")
        self.assertNotIn("detalhe_tecnico", talk)
        self.assertEqual(sorted(talk["reacoes"].values()), sorted(["👍", "😂"]))
        self.assertEqual(talk["reacoes"]["Moreti"], "👍")
        left = await repo.react(self.db, m["id"], "APP", None)
        self.assertEqual(left["reactions"], {conversation.HUMAN: "😂"})
        self.assertEqual((await repo.get_message(self.db, m["id"]))["metadata"]["acao"], 1)
        with self.assertRaises(repo.NotFoundError):
            await repo.react(self.db, 999, "APP", "👍")

    async def test_upgrades_old_database(self):
        self.assertIs((await repo.get_agent(self.db, "APP"))["keep_open"], True)
        await repo.upsert_agent(self.db, "APP", "Moreti", keep_open=False)
        await repo.upsert_agent(self.db, "APP", "Moreti")
        self.assertIs((await repo.get_agent(self.db, "APP"))["keep_open"], False)
        old = Path(self.dir.name) / "antigo.db"
        with contextlib.closing(sqlite3.connect(old)) as c:   # a tabela como era na versao 1
            c.execute("CREATE TABLE agents (code TEXT, display_name TEXT,\n"
                      "  use_connectors INTEGER NOT NULL DEFAULT 1   -- conectores da conta\n)")
            c.execute("INSERT INTO agents (code, display_name) VALUES ('X', 'Xis')")
            c.execute("PRAGMA user_version = 1")
            c.commit()
        with ThreadPoolExecutor(6) as pool:   # varios programas abrindo ao mesmo tempo
            for c in pool.map(lambda _: connect(old), range(6)):
                self.assertEqual(c.execute("SELECT display_name, keep_open FROM agents").fetchall(), [("Xis", 1)])
                c.close()

    async def test_alphabetical_ignores_accents(self):
        await repo.set_access(self.db, "APP", "LOJA-API", "ro")
        members = await repo.project_members(self.db, self.project)
        self.assertEqual([(m["display_name"], m["writes"]) for m in members], [("Ágata", True), ("Moreti", False)])

    async def test_search(self):
        fixed = await self.say("O erro de sessão foi corrigido ontem")
        await self.say("Bom dia, time")
        find = lambda q, p=None: repo.search_memory(self.db, q, hub_project_id=p)
        for query in ("corrigimos", "SESSAO", 'erro "sessão" (login) AND *', "corrigimos a impressora"):
            self.assertEqual([m["id"] for m in await find(query)], [fixed["id"]], query)
        self.assertEqual(await find("sessão", self.project + 1), [])
        self.assertEqual(await find("  ?! "), [])
        await repo.update_message_content(self.db, fixed["id"], "trocado")
        self.assertEqual(await find("sessão"), [])
        self.assertEqual(len(await find("trocado")), 1)
        await repo.delete_thread(self.db, self.thread)
        self.assertEqual(await find("trocado"), [])
        await self.db.execute("INSERT INTO messages_search (messages_search) VALUES ('integrity-check')")

    async def test_inbox_and_delete(self):
        ids = [(await self.say(str(i), target_agent_code="API", notify_target=True))["id"] for i in range(3)]
        await repo.mark_delivered(self.db, ids[:1])
        self.assertEqual([m["id"] for m in await repo.get_inbox(self.db, "API")], ids[1:])
        self.assertEqual(await repo.delete_messages(self.db, self.thread, ids), 3)
        self.assertGreater((await self.say("novo"))["id"], ids[-1])   # ids nao se repetem
        with self.assertRaises(repo.NotFoundError):
            await repo.delete_thread(self.db, 999)

    async def test_transaction_is_all_or_nothing(self):
        await repo.save_area_cases(self.db, self.project, [{"owner": "API", "text": "a"}])
        with self.assertRaises(sqlite3.IntegrityError):
            async with self.db.transaction() as conn:
                await conn.execute("DELETE FROM area_test_cases")
                await conn.execute("INSERT INTO area_test_cases (hub_project_id, agent_id, text) VALUES (999, 1, 'x')")
        self.assertEqual(await repo.list_area_cases(self.db, self.project), [{"text": "a", "owner": "API"}])

    async def test_canceled_transaction_releases_the_database(self):
        async def stuck():
            async with self.db.transaction() as conn:
                await conn.execute("DELETE FROM threads")
                await asyncio.sleep(60)
        task = asyncio.create_task(stuck())
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(await repo.list_threads(self.db)), 1)

    async def test_performance_and_idle(self):
        for warm, reply in ((1, 1.0), (1, 3.0), (1, 9.0), (0, None)):
            await self.db.execute("INSERT INTO run_metrics (agent_id, thread_id, provider, warm, reply_s, tools_s, "
                                  "tool_calls, total_s) VALUES (1, 1, 'x', $1, $2, 1, 0, 4)".replace("$", "?"), warm, reply)
        row, = await repo.performance(self.db, 7)
        self.assertEqual((row["runs"], row["warm_runs"], row["warm_reply_s"], row["cold_reply_s"], row["tools_share"]),
                         (4, 3, 3.0, None, 0.25))
        human = await self.say("oi")
        last = await self.say("olá", sender_type="agent", sender_agent_code="API", metadata={"social": "idle"})
        await self.say("x", sender_type="agent", sender_agent_code="APP", metadata={"hidden_duplicate": True})
        idle = await self.db.fetchrow(idle_chat._LAST_THREAD_SQL)
        self.assertEqual((idle["human_id"], idle["last_id"], idle["last_agent"], idle["openings"]),
                         (human["id"], last["id"], "API", 1))
        self.assertTrue(-0.1 < idle["idle"] < 5)

    async def test_other_processes_write_and_server_sees_all(self):
        seen = []

        async def deliver(pool, settings, message_id):
            seen.append(message_id)
        with unittest.mock.patch.object(web_app, "_deliver", deliver):
            watcher = asyncio.create_task(web_app._watch_messages(self.db, None))
            await asyncio.sleep(0.1)
            procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(ROOT), str(self.path), str(n)]) for n in range(4)]
            for i in range(50):
                await self.say(f"daqui {i}")
            codes = await asyncio.gather(*[asyncio.to_thread(p.wait, 40) for p in procs])
            await asyncio.sleep(0.5)
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        self.assertEqual(codes, [0] * 4)
        self.assertEqual(seen, [r["id"] for r in await self.db.fetch("SELECT id FROM messages ORDER BY id")])
        self.assertEqual(len(seen), 450)

    async def test_search_terms(self):
        self.assertEqual(search_terms("o login corrigimos"), ['"logi"*', '"corrigi"*'])


if __name__ == "__main__":
    unittest.main()
