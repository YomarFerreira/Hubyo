"""Rodar da raiz: python -m unittest discover tests"""
import random
import sys
import unittest
from unittest import mock
from types import SimpleNamespace
import asyncio
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import autonomous_runner as runner
from server import agent_tests, idle_chat, routing, social
from server.web_app import _mentioned_agents

AGENTS = [
    {"code": "PO", "display_name": "Maria", "description": "Product Owner"},
    {"code": "API", "display_name": "Marcelo", "description": "Desenvolvedor backend"},
    {"code": "APP", "display_name": "Moreti", "description": "Desenvolvedor mobile"},
]
def msg(sender, **meta):
    return {"sender_type": "agent" if sender else "human", "sender_agent_code": sender,
            "msg_type": "note", "metadata": meta, "created_at": datetime.now(timezone.utc)}


AFTER_MARIA = [msg(None, all_targets=["PO"]), msg(None, hidden_duplicate=True), msg("PO")]


def direct(text):
    who, rule = routing.direct_recipients(text, AGENTS, _mentioned_agents)
    return {a["code"] for a in who}, rule


class Routing(unittest.TestCase):
    def test_direct(self):
        self.assertEqual(direct("Moreti, bom dia"), ({"APP"}, "name"))
        self.assertEqual(direct("@Marcelo oi"), ({"API"}, "mention"))
        self.assertEqual(direct("@todos oi"), ({"PO", "API", "APP"}, "mention"))

    def test_wording_does_not_matter(self):
        for text in ("Opa pessoal!", "pessoal, bom dia", "Boa noite", "Mais alguém?",
                     "E porque eles não respondem?", "xyz"):
            self.assertEqual(direct(text), (set(), "open"), text)

    def test_interlocutor(self):
        self.assertEqual(routing.interlocutor(AGENTS, AFTER_MARIA)["code"], "PO")
        self.assertEqual(routing.interlocutor(AGENTS, [msg(None, interlocutor="APP")])["code"], "APP")
        self.assertIsNone(routing.interlocutor(AGENTS, []))
        self.assertEqual(routing.recent_speakers(AFTER_MARIA), {"PO"})


class Handoff(unittest.TestCase):
    def test_pass(self):
        for text in ("[PASSO]", "[PASSO: Marcelo]", "[ passo :  Marcelo ]"):
            self.assertTrue(runner.is_pass(text), text)
            self.assertEqual(runner.strip_pass(text), "")
        runner._register_pass("PO", 1, "[PASSO: Marcelo ]")
        self.assertEqual(runner.take_handoff("PO", 1), "Marcelo")
        self.assertIsNone(runner.take_handoff("PO", 1))
        runner._register_pass("PO", 1, "[PASSO]")
        self.assertIsNone(runner.take_handoff("PO", 1))

    def test_stop_check_is_shell_safe(self):
        prompt = runner._stop_check_prompt('para" & del x | $(rm) `ls` %PATH% \\')
        for char in '"&|$`%\\<>^':
            self.assertNotIn(char, prompt)


class AgentTest(unittest.TestCase):
    NAMES = {a["code"]: a["display_name"] for a in AGENTS}

    def test_strength(self):
        self.assertTrue(runner.stops_at(100, 0))
        self.assertFalse(runner.stops_at(99, 0))
        self.assertTrue(runner.stops_at(50, 50))
        self.assertFalse(runner.stops_at(49, 50))
        self.assertTrue(runner.stops_at(1, 100))
        self.assertFalse(runner.stops_at(0, 100))

    def test_parse_score(self):
        for text, score in (("85", 85), (" 0. ", 0), ("Nota: 70", 70), ("90/100", 90), ("**95**", 95)):
            self.assertEqual(runner.parse_score(text), score, text)
        for text in ("", None, "nao sei", "850", "entre 50 e 60"):
            self.assertIsNone(runner.parse_score(text), text)

    def test_parse_owner(self):
        team = AGENTS + [{"code": "X", "display_name": "Mari"}]
        self.assertEqual(agent_tests.parse_owner("Maria.", team), "PO")
        self.assertEqual(agent_tests.parse_owner("**Marcelo**\n\nNem Maria nem Moreti.", team), "API")
        self.assertIsNone(agent_tests.parse_owner("Maria ou Marcelo", team))
        self.assertIsNone(agent_tests.parse_owner(None, team))
        self.assertEqual(agent_tests.parse_suggestions("ok\n1. Moreti | a tela trava\nZé | x", team),
                         [{"owner": "APP", "text": "a tela trava"}])

    def test_hints(self):
        def r(owner, got, failed=False):
            return {"text": "t", "owner": owner, "got": got, "failed": failed}
        hints = agent_tests.area_hints("API", [
            r("API", "API"), r("API", "APP"), r("APP", "API"), r("APP", "PO"), r("PO", None), r("PO", None, True),
        ], self.NAMES)
        self.assertEqual(len(hints), 4)
        self.assertIn("perfil de Marcelo", hints[0]["fix"])
        self.assertIn("descrição de Moreti", hints[1]["fix"])
        self.assertIn("Marcelo assumiria, mas o esperado era Moreti", hints[1]["what"])


class Writing(unittest.TestCase):
    def test_only_chat_message_counts(self):
        def start(name):
            return ('{"type":"stream_event","event":{"type":"content_block_start","index":1,'
                    '"content_block":{"type":"tool_use","name":"%s"}}}' % name)
        self.assertTrue(runner.writing_started(start("mcp__agent-hub__post_message")))
        self.assertIs(runner.writing_started(start("mcp__agent-hub__get_thread")), False)
        self.assertIsNone(runner.writing_started('{"type":"assistant","message":{}}'))


class MissingHub(unittest.TestCase):
    INIT = '{"type":"system","subtype":"init","tools":[%s]}\n'
    TEXT = '{"type":"result","subtype":"success","result":"Boa noite! (Nao consegui postar)"}\n'
    TOOL = '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Edit","input":{}}]}}\n'

    def test_detects_only_when_safe_to_repeat(self):
        no, yes = self.INIT % '"Read"', self.INIT % '"Read","mcp__agent-hub__post_message"'
        self.assertTrue(runner.started_without_hub((no + self.TEXT).encode()))
        self.assertFalse(runner.started_without_hub((yes + self.TEXT).encode()))
        self.assertFalse(runner.started_without_hub((no + self.TOOL + self.TEXT).encode()))

    def test_retries_once_and_never_publishes_the_text(self):
        posted, runs = [], []

        class Pool:
            async def fetchval(self, *a): return False
            async def fetch(self, *a): return []

        async def prebuilt(pool, broadcast, code, thread, content, **k): posted.append(content)
        async def broadcast(event): pass
        def streaming(*a):
            runs.append(1)
            return (self.INIT % '"Read"' + self.TEXT).encode(), b""

        with mock.patch.multiple(runner, _run_streaming=streaming, _post_funny_prebuilt=prebuilt):
            asyncio.run(runner._run_headless(
                Pool(), 1, "APP", 1, Path("."), broadcast, prompt="x",
                transport=SimpleNamespace(command="x", env_extras=None, stream_json=True)))
        self.assertEqual(len(runs), 2)
        self.assertEqual(posted, ["Não consegui abrir a conversa agora. Pode mandar de novo?"])


class OpenRound(unittest.TestCase):
    """Rodada completa de uma mensagem aberta, com banco e IA falsos."""

    def called(self, to_everyone, reads_first="APP"):
        from server import web_app
        dispatched, posts = [], []

        class Pool:
            async def fetchval(self, sql, *args):   # alguem ja escreveu depois do humano?
                return args[-1] == "agent" and bool(dispatched)

        async def post(pool, **kw):
            posts.append(kw)
            if kw.get("target_agent_code"):
                dispatched.append((kw["target_agent_code"], kw["metadata"]["social"]["everyone"]))
            return {"id": len(posts)}

        def ret(value):
            async def f(*a, **k): return value
            return f

        async def run():
            await web_app.api_human_message(web_app.HumanMessageIn(content="oi", thread_id=1))
            await asyncio.gather(*web_app._pending_dispatch_tasks.pop(1))

        first = next(a for a in AGENTS if a["code"] == reads_first)
        agents = [{**a, "is_active": True} for a in AGENTS]
        rest = [a for a in agents if a["code"] != reads_first]
        with mock.patch.multiple(web_app, get_pool=ret(Pool()), _project_agents=ret((agents, {})), _maybe_save_learning=lambda c: None), \
             mock.patch.multiple(web_app.repo, list_agents=ret(agents), post_message=post,
                                 get_thread=ret({"id": 1, "status": "open"}),
                                 get_thread_messages=ret({"messages": []})), \
             mock.patch.multiple(runner, speaks_to_everyone=ret(to_everyone), wait_turn_finished=ret(None)), \
             mock.patch.multiple(social, draw=lambda *a, **k: ([first], rest), mood_of=lambda *a, **k: social.FREE):
            asyncio.run(run())
        return dispatched

    def test_everyone_answers_when_he_talks_to_the_group(self):
        got = self.called(True)
        self.assertEqual({c for c, _ in got}, {"PO", "API", "APP"})
        self.assertEqual([e for _, e in got], [False, True, True])

    def test_one_is_enough_otherwise(self):
        self.assertEqual(self.called(False), [("APP", False)])

    def test_letter_with_explanation(self):
        self.assertEqual(runner.parse_letter("**A**\n\nA mensagem fala com B"), "A")
        self.assertEqual(runner.parse_letter("B"), "B")
        for bad in ("nao sei", "", runner._everyone_prompt("oi", []), "A resposta depende"):
            self.assertIsNone(runner.parse_letter(bad))


class Distributor(unittest.TestCase):
    def test_choice_and_default(self):
        with mock.patch.dict("os.environ", {"DISTRIBUTOR_PROVIDER": "", "DISTRIBUTOR_MODEL": ""}):
            self.assertIsNone(runner.distributor())
        with mock.patch.dict("os.environ", {"DISTRIBUTOR_PROVIDER": "deepseek", "DISTRIBUTOR_MODEL": ""}):
            d = runner.distributor()
            self.assertEqual((d["provider"], d["model"], d["transport"]), ("deepseek", None, "api"))

    def judge(self, answers):
        asked = []

        async def ask(pool, agent, prompt, **k):
            asked.append(agent["code"])
            answer = answers[len(asked) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(runner, "ask_agent", ask), \
             mock.patch.dict("os.environ", {"DISTRIBUTOR_PROVIDER": "openai"}):
            result = asyncio.run(runner.speaks_to_everyone(None, {"code": "APP"}, "oi", []))
        return result, asked

    def test_falls_back_to_the_first_agent(self):
        self.assertEqual(self.judge(["A"]), (True, ["distribuidor"]))
        self.assertEqual(self.judge([TimeoutError(), "A"]), (True, ["distribuidor", "APP"]))
        self.assertEqual(self.judge(["ERROR", "B"]), (False, ["distribuidor", "APP"]))
        self.assertEqual(self.judge([TimeoutError(), "?"]), (False, ["distribuidor", "APP"]))

    def test_provider_test_tells_access_from_answer(self):
        from server import web_app
        from server.providers.base import DiagnosticResult

        def run(access, reply):
            adapter = SimpleNamespace(test_connection=lambda cli_path=None: DiagnosticResult(
                ok=access, provider="openai", transport="cli", message="Autenticado ✓"))

            async def answer(pool, provider): return reply
            async def pool(): return None
            async def configs(pool): return []
            with mock.patch.object(web_app.ProviderRegistry, "get", return_value=adapter), \
                 mock.patch.object(web_app, "get_pool", pool), \
                 mock.patch.object(web_app.repo, "list_provider_configs", configs), \
                 mock.patch.object(runner, "test_provider_answer", answer):
                got = asyncio.run(web_app.api_test_provider("openai"))
            return got["ok"], [c["ok"] for c in got["checks"]]

        good, bad = {"ok": True, "seconds": 3.2, "problem": None}, {"ok": False, "seconds": 1, "problem": "sem crédito"}
        self.assertEqual(run(True, good), (True, [True, True]))
        self.assertEqual(run(True, bad), (False, [True, False]))
        self.assertEqual(run(False, good), (False, [False, None]))

    def test_openai_model_choice_reaches_the_command(self):
        from server.providers.codex_cli import CodexCliAdapter
        cmd = lambda model: CodexCliAdapter().build_transport("oi", model).command
        with mock.patch.dict("os.environ", {"DEFAULT_MODEL_OPENAI": "gpt-padrao"}):
            self.assertIn(" -m gpt-escolhido", cmd("gpt-escolhido"))
            self.assertIn(" -m gpt-padrao", cmd(None))
        with mock.patch.dict("os.environ", {"DEFAULT_MODEL_OPENAI": ""}):
            self.assertNotIn(" -m ", cmd(None))

    def test_without_choice_uses_the_first_model_the_provider_lists(self):
        from server.providers import ProviderRegistry
        from server.providers.base import ModelInfo, TransportType
        for provider, transport in (("google", TransportType.API), ("deepseek", None), ("deepseek", TransportType.API)):
            adapter = ProviderRegistry.get(provider, transport)
            key = f"DEFAULT_MODEL_{provider.upper()}"
            with mock.patch.object(type(adapter), "list_models", lambda s: [ModelInfo("novo", "Novo")]):
                with mock.patch.dict("os.environ", {key: ""}):
                    self.assertEqual(adapter.first_model(None), "novo")
                    self.assertEqual(adapter.first_model("pedido"), "pedido")
                with mock.patch.dict("os.environ", {key: "padrao"}):
                    self.assertEqual(adapter.first_model(None), "padrao")

    def test_deepseek_runs_through_claude_code(self):
        from server.providers import DeepSeekCliAdapter, ProviderRegistry
        adapter = ProviderRegistry.get("deepseek")
        self.assertIsInstance(adapter, DeepSeekCliAdapter)
        self.assertTrue(adapter.uses_claude_code)
        env = adapter.build_transport("oi", "modelo").env_extras
        self.assertTrue(env["ANTHROPIC_BASE_URL"].endswith("/anthropic"))

    def test_connection_test_respects_the_informed_path(self):
        from server.providers import ProviderRegistry
        for provider in ("anthropic", "deepseek"):
            got = ProviderRegistry.get(provider).test_connection("C:/nao/existe/claude.exe")
            self.assertEqual((got.ok, got.error_code), (False, "CLI_NOT_FOUND"))

    def test_gemini_list_survives_mixed_names(self):
        import io, json
        from server.providers import gemini_api as g
        ids = ["gemma-4-1b", "gemini-3-flash", "gemini-3.1-pro", "gemini-10-x", "gemini-pro-latest", "gemini-3-tts"]
        body = json.dumps({"models": [
            {"name": f"models/{i}", "supportedGenerationMethods": ["generateContent"]} for i in ids]}).encode()
        with mock.patch.object(g, "_gemini_model_cache", None), \
             mock.patch.object(g.urllib.request, "urlopen", return_value=io.BytesIO(body)):
            got = [m.id for m in g._fetch_gemini_models("x")]
        self.assertEqual(got, ["gemini-pro-latest", "gemini-10-x", "gemini-3.1-pro", "gemini-3-flash", "gemma-4-1b"])

    def test_gemini_works_like_the_others(self):
        import json, tempfile
        from server import project_scaffold as scaffold
        from server.providers import CLIAdapter, ProviderRegistry
        self.assertIsInstance(ProviderRegistry.get("google"), CLIAdapter)
        with tempfile.TemporaryDirectory() as d:
            rw = Path(d) / "camada"; rw.mkdir()
            scaffold.write_gemini_context(Path(d), [rw, Path(d) / "sumiu"])
            context = json.loads((Path(d) / ".gemini/settings.json").read_text(encoding="utf-8"))["context"]
        self.assertEqual(context["includeDirectories"], [str(rw)])
        lines = [{"type": "message", "role": "assistant", "content": "vou olhar"},
                 {"type": "tool_use", "tool_name": "x"},
                 {"type": "message", "role": "assistant", "content": "Boa "},
                 {"type": "message", "role": "assistant", "content": "noite"},
                 {"type": "result", "status": "success", "stats": {}}]
        out = "\n".join(map(json.dumps, lines)).encode()
        self.assertEqual(runner._extract_summary(out, b""), "Boa noite")

    def test_codex_login_is_not_assumed(self):
        from server.providers import codex_cli as c
        chatgpt = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {"access_token": "t"}}
        cases = [   # auth.json, o que o Codex responde, chave no Hubyo -> login, teste ok, chave repassada
            (None, None, "", None, False, None),
            ({}, None, "", None, False, None),
            ({"auth_mode": None, "OPENAI_API_KEY": None}, "chatgpt", "", None, False, None),
            ({"auth_mode": "chatgpt", "tokens": {}}, "chatgpt", "", None, False, None),
            (chatgpt, None, "", "chatgpt", True, None),
            (chatgpt, None, "sk-hub", "chatgpt", True, None),   # a chave nao passa na frente da conta
            (None, "chatgpt", "", "chatgpt", True, None),       # login no cofre do sistema
            (None, "api_key", "", "api_key", True, None),       # idem, com chave que nao da para ler
            ({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-codex"}, None, "", "api_key", True, None),
            ({}, None, "sk-hub", None, True, "sk-hub"),
        ]
        for info, cli, key, login, ok, passed in cases:
            with self.subTest(info=info, cli=cli, key=key), \
                 mock.patch.multiple(c, _codex_auth_info=lambda: info, _login_from_cli=lambda path: cli,
                                     _get_cli_version=lambda b: "1", _measure=lambda fn: (b"", 1),
                                     _fetch_models_from_api=lambda k: []), \
                 mock.patch.object(c.shutil, "which", lambda b: "codex"), \
                 mock.patch.dict("os.environ", {"OPENAI_API_KEY": key}):
                codex = c.CodexCliAdapter()
                self.assertEqual(c.codex_login(), login)
                self.assertEqual(codex.key_env(), None if login else "OPENAI_API_KEY")
                self.assertEqual(codex.auth_status()["has_key"], ok)
                self.assertEqual(codex.test_connection().ok, ok)
                self.assertEqual((codex.build_transport("oi", None).env_extras or {}).get("CODEX_API_KEY"), passed)
        with mock.patch.multiple(c, _codex_auth_info=lambda: chatgpt), mock.patch.object(c.shutil, "which", lambda b: None):
            self.assertEqual(c.CodexCliAdapter().test_connection().error_code, "CLI_NOT_FOUND")

    def test_codex_login_asks_the_configured_program(self):
        from server.providers import codex_cli as c
        asked = []

        def run(cmd, **k):
            asked.append(cmd[0])
            ok = cmd[0] == "D:/meu/codex.cmd"
            return mock.Mock(returncode=0 if ok else 1, stdout="", stderr="Logged in using an API key" if ok else "Not logged in")
        with mock.patch.multiple(c, _codex_auth_info=lambda: None, _cli_login={}, _get_cli_version=lambda b: "1"), \
             mock.patch.object(c.shutil, "which", lambda b: b), mock.patch.object(c.subprocess, "run", run), \
             mock.patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            codex = c.CodexCliAdapter()
            self.assertFalse(codex.auth_status()["has_key"])
            for _ in range(2):
                self.assertTrue(codex.auth_status("D:/meu/codex.cmd")["has_key"])
            result = codex.test_connection("D:/meu/codex.cmd")
            self.assertEqual((result.ok, result.auth_method), (True, "api_key"))
            self.assertFalse(codex.test_connection().ok)
        self.assertEqual(asked, ["codex", "D:/meu/codex.cmd"])   # a resposta vale por um tempo

    def test_codex_gets_chat_and_write_limits(self):
        import json, tempfile
        from server import project_scaffold as scaffold
        from server.providers import ProviderRegistry
        codex = ProviderRegistry.get("openai")
        quick = codex.build_transport("oi", None).command
        self.assertNotIn("bypass", quick)
        self.assertIn("read-only", quick)
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "ws"; rw = Path(d) / "camada"; ws.mkdir(); rw.mkdir()
            (Path(d) / "prot.md").write_text("regra comum", encoding="utf-8")
            (ws / "CLAUDE.md").write_text(f"# Perfil\n@{(Path(d) / 'prot.md').as_posix()}\n", encoding="utf-8")
            scaffold.write_agent_identity(ws, "APP", [rw])
            scaffold.write_mcp_config(ws)
            scaffold.write_agents_md(ws)
            flags = codex.workspace_flags(ws)
            self.assertIn("regra comum", (ws / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertEqual(scaffold.read_current_agent_code(ws), "APP")
        self.assertIn(f'--add-dir "{rw}"', flags)
        self.assertIn("mcp_servers.agent-hub.command=", flags)

    def test_connectors_can_be_turned_off_everywhere(self):
        import tempfile
        from server.providers import ProviderRegistry, codex_cli
        with tempfile.TemporaryDirectory() as d, mock.patch.object(codex_cli, "_codex_home", return_value=Path(d)):
            (Path(d) / "config.toml").write_text("[mcp_servers.banco]\ncommand = 'x'\n", encoding="utf-8")
            for provider, expected in (("openai", "mcp_servers.banco.enabled=false"),
                                       ("google", "--allowed-mcp-server-names agent-hub")):
                flags = ProviderRegistry.get(provider).workspace_flags
                self.assertIn(expected, flags(Path(d), False))
                self.assertNotIn(expected, flags(Path(d), True))

    def test_codex_kept_open_has_the_same_limits(self):
        import json, tempfile
        from server.providers import ProviderRegistry, codex_cli
        codex = ProviderRegistry.get("openai")
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / ".agent_hub.json").write_text(json.dumps({"write_dirs": ["C:/camada"]}), encoding="utf-8")
            with mock.patch.object(codex_cli, "codex_login", return_value="chatgpt"):
                command = codex.build_live_transport(ws, "modelo-x").command
            with mock.patch.object(codex_cli, "codex_login", return_value=None):
                self.assertIsNone(codex.build_live_transport(ws, None))   # a chave do Hubyo so vale no exec
        for option in ("app-server", "approval_policy='never'", "sandbox_mode='workspace-write'",
                       "writable_roots=['C:/camada']", "model='modelo-x'"):
            self.assertIn(option, command)
        live = ProviderRegistry.get("google").build_live_transport(Path("."), "modelo-x", connectors=False)
        self.assertEqual(live.live_protocol, "acp")
        for command in (live.command, ProviderRegistry.get("google").build_transport("oi", None).command):
            policy = Path(command.split('--policy "')[1].split('"')[0])   # sem terminal: ele ignora as pastas
            self.assertIn('toolName = "run_shell_command"\ndecision = "deny"', policy.read_text(encoding="utf-8"))
        for option in (" --acp", "--model modelo-x", "--approval-mode yolo", "--allowed-mcp-server-names agent-hub"):
            self.assertIn(option, live.command)
        self.assertNotIn("stream-json", live.command)
        self.assertEqual(live.env_extras["GEMINI_CLI_TRUST_WORKSPACE"], "true")
        self.assertNotIn(" -p ", live.command)

    def test_model_check_tells_busy_from_unavailable(self):
        import io
        import urllib.error
        from server import model_check as mc

        def fail(code, body=b""): return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))
        answers = {"bom": ["ok"], "pago": [fail(429, b"free_tier, limit: 0, model: x")],
                   "gasto": [fail(429, b"free_tier, limit: 20, model: x")], "cheio": [fail(503)], "negado": [fail(404)], "teimoso": [fail(401), "ok"],
                   "lento": [TimeoutError()], "recusado": [fail(401), fail(401)]}

        def execute(prompt, model, timeout, max_tokens):
            got = answers[model].pop(0)
            if isinstance(got, Exception):
                raise got
            return got

        async def run():
            state = mc.start(None, "google", list(answers))
            self.assertIs(mc.start(None, "google", ["outro"]), state)   # nao roda duas vezes
            await mc._tasks["google"]
            return state

        async def nosleep(_): pass
        with mock.patch.object(mc.ProviderRegistry, "get", return_value=SimpleNamespace(execute=execute)), \
             mock.patch.object(mc.asyncio, "sleep", nosleep), mock.patch.dict(mc._state, clear=True):
            state = asyncio.run(run())
        self.assertEqual({m: r["status"] for m, r in state["results"].items()}, {
            "bom": "ok", "pago": "no", "gasto": "busy", "cheio": "busy", "negado": "no", "teimoso": "ok", "lento": "busy", "recusado": "no"})
        self.assertFalse(state["running"])
        with mock.patch.dict(mc._state, {"google": state}):
            self.assertFalse(mc.runs_by_itself("google", 27))   # acabou de verificar: nao gasta a cota de novo
        self.assertFalse(mc.runs_by_itself("anthropic", 16))
        self.assertTrue(mc.runs_by_itself("google", 27))

    def test_codex_and_gemini_events_read_like_claude(self):
        import json
        from server import cli_events
        tool = lambda phase, name, res=None: {"type": f"item.{phase}", "item": {
            "id": name, "type": "mcp_tool_call", "server": "agent-hub", "tool": name,
            "arguments": {"content": "oi"}, "result": res}}
        ok = {"content": [{"type": "text", "text": "ok"}]}
        codex = [{"type": "thread.started"}, {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "Vou ler."}},
                 tool("started", "get_thread"), tool("completed", "get_thread", ok),
                 tool("started", "post_message"), tool("completed", "post_message", ok),
                 {"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "Feito."}}, {"type": "turn.completed"}]
        gem = lambda t, name: {"type": t, "tool_name": f"mcp_agent-hub_{name}", "tool_id": name, "parameters": {"content": "oi"}, "output": "ok"}
        gemini = [{"type": "init", "session_id": "x"}, {"type": "message", "role": "user", "content": "prompt"},
                  gem("tool_use", "get_thread"), gem("tool_result", "get_thread"),
                  gem("tool_use", "post_message"), gem("tool_result", "post_message"),
                  {"type": "message", "role": "assistant", "content": "Fei"}, {"type": "message", "role": "assistant", "content": "to."},
                  {"type": "result", "status": "success", "stats": {}}]
        for events in (codex, gemini):
            raw = "\n".join(map(json.dumps, events))
            text = cli_events.translate(raw)
            self.assertEqual(runner._extract_summary(raw.encode(), b""), "Feito.")
            self.assertEqual(runner._post_message_calls(text.encode()), ["oi"])
            self.assertEqual(runner._cli_error_events(text.encode()), "")
            watch = cli_events.WritingWatch()
            self.assertEqual([c for c in map(watch.feed, text.splitlines()) if c is not None], [False, True, True, False])
        failed = json.dumps({"type": "turn.failed", "error": {"message": "usage limit"}})
        self.assertIn("usage limit", runner._cli_error_events(cli_events.translate(failed).encode()))
        claude = '{"type":"result","subtype":"success","result":"oi"}'
        self.assertEqual(cli_events.translate(claude), claude)

    def test_codex_shows_thinking_and_writing(self):
        import json
        item = lambda when, **i: {"type": f"item.{when}", "item": i}
        post = {"id": "p", "type": "mcp_tool_call", "server": "agent-hub", "tool": "post_message", "arguments": {}}
        events = [{"type": "turn.started"}, item("started", id="r", type="reasoning"), item("completed", id="r", type="reasoning"),
                  item("started", id="c", type="command_execution", command="dir"), item("completed", id="c", type="command_execution", command="dir"),
                  item("completed", id="r2", type="reasoning"), item("started", **post), item("completed", **post),
                  item("completed", id="r3", type="reasoning"), {"type": "turn.completed"}]
        handler = runner._StreamHandler("X", 1, None, None)
        sent = []
        handler._send = sent.append
        for event in events:
            handler.feed(json.dumps(event).encode())
        self.assertEqual([e["text"] for e in sent if e["event"] == "agent_status"],
                         ["pensando", "pensando", "escrevendo", "executando dir", "pensando", "escrevendo", "enviando a mensagem", "pensando"])
        self.assertEqual([e["writing"] for e in sent if e["event"] == "agent_writing"], [True, False, True, False])

    def test_details_only_when_there_was_work(self):
        import json
        def run(*names):
            lines = []
            for i, name in enumerate(names):
                lines += [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": {"content": "OI", "file_path": "C:/x/Login.cs"}}]}},
                          {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": f"saida de {name}"}]}}]
            return "\n".join(map(json.dumps, lines)).encode()
        chat = ("ToolSearch", "mcp__agent-hub__get_thread", "mcp_agent-hub_post_message", "mcp__agent-hub__react")
        self.assertEqual(runner._extract_technical_log(run(*chat)), "")
        log = runner._extract_technical_log(run("Read", *chat, "Bash"))
        self.assertIn("[Read] C:/x/Login.cs", log)
        self.assertIn("saida de Bash", log)
        self.assertNotIn("OI", log.replace("[Bash] C:/x/Login.cs", ""))
        self.assertEqual(runner._chat_calls(run(*chat), "react"), [{"content": "OI", "file_path": "C:/x/Login.cs"}])

    def test_interrupted_run_is_not_an_answer(self):
        self.assertFalse(runner.finished_well(b"^C"))
        self.assertFalse(runner.finished_well(b'{"type":"result","is_error":true,"result":"x"}'))
        self.assertFalse(runner.finished_well(b'{"type":"result","is_error":false,"result":""}'))
        self.assertTrue(runner.finished_well(b'{"type":"result","subtype":"success","result":"oi"}'))

    def test_agent_with_long_stderr_does_not_freeze(self):
        async def run():
            async def bc(_): pass
            cmd = f'"{sys.executable}" -c "import sys; sys.stderr.write(\'x\'*300000); print(\'fim\')"'
            return await asyncio.to_thread(runner._run_streaming, cmd, ".", "X", 1, bc,
                                           asyncio.get_running_loop(), 15)
        out, err = asyncio.run(run())
        self.assertEqual((out, len(err)), (b"fim", 300000))

    def test_status_line_and_clock(self):
        from server import activity
        self.assertEqual(activity.describe_tool("Read", {"file_path": "C:\\x\\Login.cs"}), "lendo Login.cs")
        self.assertEqual(activity.describe_tool("mcp__agent-hub__get_thread", {}), "lendo a conversa")
        self.assertEqual(activity.describe_tool("mcp_agent-hub_post_message", {}), "enviando a mensagem")
        self.assertEqual(activity.describe_tool("Bash", {"command": "npm  test"}), "executando npm test")
        clock = activity.RunClock()
        use = {"message": {"content": [{"type": "tool_use", "id": 1, "name": "x__post_message", "input": {}}]}}
        self.assertEqual(clock.feed({"type": "system"}), "pensando")
        self.assertEqual(clock.feed(use), "enviando a mensagem")
        self.assertEqual(clock.feed({"message": {"content": [{"type": "tool_result", "tool_use_id": 1}]}}), "pensando")
        self.assertIsNotNone(clock.post_s)

    def test_no_model_name_in_the_code(self):
        import re
        root = Path(__file__).resolve().parent.parent
        name = re.compile(r"(claude-(haiku|sonnet|opus|fable)|gemini-|gpt-|deepseek-(v|chat|flash|reasoner))\d*[\w.]*\d")
        files = [*(root / "server").rglob("*.py"), *(root / "static").glob("*.*")]
        found = [f"{f.name}: {m.group()}" for f in files for m in name.finditer(f.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])

    def test_rejects_model_that_would_break_the_command(self):
        from fastapi import HTTPException
        from server import web_app
        with mock.patch.object(web_app, "_write_env_key") as write, self.assertRaises(HTTPException):
            asyncio.run(web_app.api_save_distributor(
                web_app.DistributorIn(provider="anthropic", model='x" & calc')))
        write.assert_not_called()


class Presence(unittest.TestCase):
    def test_draw_varies(self):
        moods = {a["code"]: social.FREE for a in AGENTS}
        rng = random.Random(1)
        for first, chances in ((None, social.CROWD_CHANCES), (AGENTS[0], social.CROWD_CHANCES_IN_DIALOG)):
            sizes = []
            for _ in range(5000):
                now, rest = social.draw(AGENTS, moods, first=first, rng=rng)
                self.assertEqual({a["code"] for a in now + rest}, {"PO", "API", "APP"})
                if first:
                    self.assertIs(now[0], first)
                sizes.append(len(now))
            for size, chance in zip((1, 2, 3), chances):
                self.assertAlmostEqual(sizes.count(size) / 5000, chance, delta=0.03)

    def test_busy_and_recent_speakers_are_drawn_less(self):
        rng = random.Random(1)
        moods = {"PO": social.FREE, "API": social.FREE, "APP": social.BUSY}
        firsts = [social.draw(AGENTS, moods, spoke={"PO"}, rng=rng)[0][0]["code"] for _ in range(3000)]
        self.assertGreater(firsts.count("API"), firsts.count("PO"))
        self.assertGreater(firsts.count("API"), firsts.count("APP"))
        self.assertGreater(firsts.count("APP"), 0)

    def test_small_teams(self):
        moods = {"PO": social.FREE, "API": social.FREE}
        for n in (1, 2):
            sizes = {len(social.draw(AGENTS[:n], moods)[0]) for _ in range(200)}
            self.assertEqual(sizes, set(range(1, n + 1)))

    def test_everyone_shows_up_when_free(self):
        rng = random.Random(1)
        moods = {"PO": social.FREE, "API": social.FREE, "APP": social.BUSY}
        came = [[a["code"] for a in social.who_shows_up(AGENTS, moods, rng)] for _ in range(1000)]
        self.assertTrue(all({"PO", "API"} <= set(c) for c in came))
        self.assertAlmostEqual(sum("APP" in c for c in came) / 1000, 0.6, delta=0.06)

    def test_mood_stable_and_mostly_free(self):
        self.assertEqual(social.mood_of("API", now=1000), social.mood_of("API", now=1100))
        self.assertEqual(social.mood_of("API", really_busy=True), social.BUSY)
        moods = [social.mood_of("API", now=i * social.MOOD_SLOT_SECONDS) for i in range(2000)]
        self.assertTrue(0.65 < moods.count(social.FREE) / 2000 < 0.8)
        self.assertEqual(set(moods), set(social._DRAW_WEIGHT))

    def test_busy_elsewhere(self):
        self.assertEqual(social.busy_elsewhere(["API:1", "APP:2"], 1), {"APP"})


class Idle(unittest.TestCase):
    def setUp(self):
        for state in (idle_chat._muted, idle_chat._thresholds, idle_chat._attempts):
            state.clear()
        idle_chat._mute_all = False
        idle_chat._today = (idle_chat.date.min, 0)
        self.row = {"thread_id": 1, "title": "t", "category": "Geral", "status": "open", "hub_project_id": 1,
                    "human_id": 5, "human_idle": 60.0, "last_id": 6,
                    "last_agent": "PO", "idle": 10.0, "openings": 0}

    def test_limits(self):
        self.assertTrue(idle_chat.allowed(self.row))
        for change in ({"openings": 2}, {"human_idle": 9e4}, {"status": "resolved"},
                       {"category": "Teste"}):
            self.assertFalse(idle_chat.allowed({**self.row, **change}), change)
        idle_chat.mute(1)
        self.assertFalse(idle_chat.allowed(self.row))
        idle_chat.human_spoke(1)
        for _ in range(3):
            idle_chat._register_attempt(self.row)
        self.assertFalse(idle_chat.allowed(self.row))
        self.assertTrue(idle_chat.allowed({**self.row, "human_id": 9}))

    def test_waits_for_silence(self):
        self.assertFalse(idle_chat.is_due(self.row))
        self.assertFalse(idle_chat.is_due({**self.row, "idle": 200.0}))
        self.assertTrue(idle_chat.is_due({**self.row, "idle": 721.0}))
        self.assertFalse(idle_chat.is_due({**self.row, "last_id": 7, "idle": 5000.0}))


class Prompt(unittest.TestCase):
    def test_fits_command_line(self):
        for kind in ("open", "idle_reply"):
            for mood in social._DRAW_WEIGHT:
                text = runner._combined_prompt(1, True, {"position": 3, "total": 3}, {"kind": kind, "mood": mood, "likely": True, "silence": True})
                self.assertLess(len(runner._one_line(text)), 6300)


if __name__ == "__main__":
    unittest.main()
