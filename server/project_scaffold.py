"""Escreve/remove, na pasta de um projeto, os arquivos que ligam ele ao hub:
.agent_hub.json (identidade do agente), .mcp.json (registro do MCP server) e
.claude/settings.local.json (hook de notificacao + permissoes). Usa settings.local.json,
nao settings.json: essa configuracao tem caminhos absolutos especificos desta maquina
(venv, localizacao do hub), entao nao faz sentido versionar/compartilhar com o time -
settings.local.json e a convencao do proprio Claude Code pra isso (fica de fora do git).
Tambem garante entradas no .gitignore do projeto para esses arquivos.

Usado tanto pela CLI (scripts/init_project.py) quanto automaticamente pelo dashboard quando
um vinculo de acesso 'rw' (Escrita) e criado/alterado/removido na aba de configuracao."""
import json
import sys
from pathlib import Path

HUB_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = HUB_ROOT / "agents"


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _hook_command() -> str:
    return f'"{sys.executable}" "{HUB_ROOT / "hooks" / "check_inbox.py"}"'


def _protocol_import_line() -> str:
    protocol_path = HUB_ROOT / "templates" / "AGENT_PROTOCOL.md"
    return f"@{protocol_path.resolve().as_posix()}"


def write_protocol_import(project_dir: Path) -> None:
    """Garante que o CLAUDE.md do projeto importa templates/AGENT_PROTOCOL.md (sintaxe
    @caminho do Claude Code) em vez de precisar colar o conteudo manualmente - assim,
    editar o protocolo aqui atualiza todos os projetos de uma vez (na proxima sessao),
    e o CLAUDE.md de cada projeto fica curto mesmo com varios MCPs/instrucoes."""
    claude_md = project_dir / "CLAUDE.md"
    import_line = _protocol_import_line()

    if claude_md.exists():
        content = claude_md.read_text(encoding="utf-8")
        if import_line in content:
            return
        if content and not content.endswith("\n"):
            content += "\n"
        content += f"\n---\n\n## Colaboração entre agentes (Hubyo)\n\n{import_line}\n"
    else:
        content = f"## Colaboração entre agentes (Hubyo)\n\n{import_line}\n"

    claude_md.write_text(content, encoding="utf-8")


GITIGNORE_ENTRIES = (".agent_hub.json", ".mcp.json", ".claude/settings.local.json")


def _gitignore_covers(existing_lines: list[str], entry: str) -> bool:
    stripped = {line.strip().rstrip("/") for line in existing_lines}
    if entry.rstrip("/") in stripped:
        return True
    # ".claude" (sem sufixo) ja cobre qualquer arquivo dentro da pasta, incluindo
    # settings.local.json.
    if entry.startswith(".claude/") and ".claude" in stripped:
        return True
    return False


def write_gitignore_entries(project_dir: Path) -> None:
    """Garante que .agent_hub.json, .mcp.json e .claude/settings.local.json estejam no
    .gitignore do projeto (criando o arquivo se nao existir) - eles tem caminhos
    absolutos especificos desta maquina e nao devem ser commitados."""
    gitignore = project_dir / ".gitignore"
    existing_text = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    lines = existing_text.splitlines()

    missing = [e for e in GITIGNORE_ENTRIES if not _gitignore_covers(lines, e)]
    if not missing:
        return

    if lines and lines[-1].strip():
        lines.append("")
    lines.append("# Hubyo (configuracao especifica desta maquina, nao commitar)")
    lines.extend(missing)
    gitignore.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _posix_pattern(path: Path) -> str:
    """Converte um caminho absoluto do Windows (ex: C:\\workspace\\Foo) para o formato
    posix que as regras de permissao do Claude Code usam para casar caminhos
    (ex: //c/workspace/Foo), para poder escopar Edit/Write a uma pasta especifica."""
    resolved = path.resolve()
    drive = resolved.drive
    if drive:
        rest = resolved.as_posix()[len(drive):]
        return f"//{drive.rstrip(':').lower()}{rest}"
    return resolved.as_posix()


def read_current_agent_code(project_dir: Path) -> str | None:
    return _load_json(project_dir / ".agent_hub.json").get("agent_code")


def write_agent_identity(project_dir: Path, agent_code: str, write_dirs: list[Path] | None = None) -> None:
    """write_dirs: camadas de Escrita do agente, para os CLIs que recebem as pastas no comando."""
    data: dict = {"agent_code": agent_code}
    if write_dirs is not None:
        data["write_dirs"] = [str(p) for p in write_dirs if p.is_dir()]
    _write_json(project_dir / ".agent_hub.json", data)


def write_agents_md(workspace: Path) -> None:
    """AGENTS.md: o CLAUDE.md com os arquivos importados (@caminho) ja dentro dele. Codex e Gemini
    nao carregam arquivos de fora do workspace."""
    source = workspace / "CLAUDE.md"
    if not source.is_file():
        return
    lines = []
    for line in source.read_text(encoding="utf-8").splitlines():
        imported = Path(line[1:]) if line.startswith("@") else None
        lines.append(imported.read_text(encoding="utf-8") if imported and imported.is_file() else line)
    (workspace / "AGENTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_mcp_config(project_dir: Path) -> None:
    """Gera .mcp.json (Claude Code) e .gemini/settings.json (Gemini CLI) com o MCP server."""
    # Claude Code
    mcp_file = project_dir / ".mcp.json"
    config = _load_json(mcp_file)
    config.setdefault("mcpServers", {})
    config["mcpServers"]["agent-hub"] = {
        "command": sys.executable,
        "args": [str(HUB_ROOT / "server" / "mcp_server.py")],
    }
    _write_json(mcp_file, config)

    # Gemini CLI — lê .gemini/settings.json no diretório de execução
    gemini_settings = project_dir / ".gemini" / "settings.json"
    gcfg = _load_json(gemini_settings)
    gcfg.setdefault("mcpServers", {})
    gcfg["mcpServers"]["agent-hub"] = {
        "command": sys.executable,
        "args": [str(HUB_ROOT / "server" / "mcp_server.py")],
    }
    _write_json(gemini_settings, gcfg)


def write_hook_config(project_dir: Path) -> None:
    settings_file = project_dir / ".claude" / "settings.local.json"
    config = _load_json(settings_file)
    config.setdefault("hooks", {})
    config["hooks"].setdefault("UserPromptSubmit", [])

    command = _hook_command()
    already_present = any(
        h.get("type") == "command" and h.get("command") == command
        for entry in config["hooks"]["UserPromptSubmit"]
        for h in entry.get("hooks", [])
    )
    if not already_present:
        config["hooks"]["UserPromptSubmit"].append(
            {"hooks": [{"type": "command", "command": command}]}
        )
    _write_json(settings_file, config)


def write_permissions_config(project_dir: Path, deny_paths: list[Path] | None = None) -> None:
    """Libera Edit/Write (sem prompt) SOMENTE dentro deste projeto, e todas as ferramentas
    do MCP agent-hub. Necessario para os modos 'dontAsk'/headless funcionarem sem travar
    esperando aprovacao humana; como efeito colateral, tambem reduz os prompts de
    permissao na sessao interativa normal para essas mesmas acoes dentro deste projeto.
    Bash e qualquer outra ferramenta continuam fora da lista (exigem aprovacao, ou sao
    negados em modo headless).

    Alem disso, adiciona regras de "deny" explicitas para Edit/Write nos caminhos de
    `deny_paths` (tipicamente os outros projetos do hub) — deny tem prioridade absoluta
    sobre allow, entao isso e uma barreira real contra o agente editar o projeto de outro
    agente, mesmo que ele tenha acesso de leitura la (o acesso de leitura deve ser feito
    via as ferramentas do MCP, nunca editando/escrevendo direto)."""
    settings_file = project_dir / ".claude" / "settings.local.json"
    config = _load_json(settings_file)
    config.setdefault("permissions", {})

    own_pattern = _posix_pattern(project_dir)
    allow = config["permissions"].setdefault("allow", [])
    for rule in (f"Edit({own_pattern}/**)", "mcp__agent-hub__*"):
        if rule not in allow:
            allow.append(rule)

    if deny_paths:
        deny = config["permissions"].setdefault("deny", [])
        for other in deny_paths:
            pattern = _posix_pattern(other)
            for rule in (f"Edit({pattern}/**)", f"Write({pattern}/**)"):
                if rule not in deny:
                    deny.append(rule)

    _write_json(settings_file, config)


def remove_permissions_config(project_dir: Path) -> None:
    """Remove apenas as regras de allow que este proprio projeto adicionou (o Edit
    escopado a ele e o wildcard do MCP). As regras de "deny" para outros projetos sao
    deixadas como estao — errar para o lado de manter uma restricao a mais e seguro,
    diferente de remover uma por engano."""
    settings_file = project_dir / ".claude" / "settings.local.json"
    if not settings_file.exists():
        return
    config = _load_json(settings_file)
    own_pattern = _posix_pattern(project_dir)
    allow = config.get("permissions", {}).get("allow", [])
    for rule in (f"Edit({own_pattern}/**)", "mcp__agent-hub__*"):
        if rule in allow:
            allow.remove(rule)
    if "permissions" in config:
        if not config["permissions"].get("allow"):
            config["permissions"].pop("allow", None)
        if not config["permissions"].get("deny") and not config["permissions"].get("allow"):
            config.pop("permissions", None)
    if config:
        _write_json(settings_file, config)
    else:
        settings_file.unlink()


def write_workspace_permissions(
    workspace: Path,
    rw_project_paths: list[Path],
    deny_paths: list[Path] | None = None,
) -> None:
    """Permissoes para o workspace hub do agente: Edit livre nos projetos rw dele,
    MCP agent-hub liberado, Edit negado nos projetos ro (que so devem ser lidos via MCP)."""
    settings_file = workspace / ".claude" / "settings.local.json"
    config = _load_json(settings_file)
    config.setdefault("permissions", {})

    allow = config["permissions"].setdefault("allow", [])
    if "mcp__agent-hub__*" not in allow:
        allow.append("mcp__agent-hub__*")

    ws_pattern = _posix_pattern(workspace)
    if f"Edit({ws_pattern}/**)" not in allow:
        allow.append(f"Edit({ws_pattern}/**)")

    # Read livre no hub inteiro: necessario para o @-import do AGENT_PROTOCOL.md no
    # CLAUDE.md e para o agente poder inspecionar qualquer arquivo do proprio workspace.
    hub_pattern = _posix_pattern(HUB_ROOT)
    if f"Read({hub_pattern}/**)" not in allow:
        allow.append(f"Read({hub_pattern}/**)")

    # Bash livre: necessario para git, npm, dotnet build, flutter, etc.
    # Em modo headless (--permission-mode dontAsk), so operacoes no allow list passam;
    # tudo fora e bloqueado automaticamente, mesmo que dontAsk "dispense perguntas".
    if "Bash(*)" not in allow:
        allow.append("Bash(*)")

    for rw_path in rw_project_paths:
        pattern = _posix_pattern(rw_path)
        # Read e necessario antes de Edit: sem ele o agente nao consegue ler o arquivo
        # para entender o que vai mudar (em dontAsk, Read fora do allow e bloqueado).
        for rule in (f"Read({pattern}/**)", f"Edit({pattern}/**)", f"Write({pattern}/**)"):
            if rule not in allow:
                allow.append(rule)

    if deny_paths:
        deny = config["permissions"].setdefault("deny", [])
        for other in deny_paths:
            pattern = _posix_pattern(other)
            for rule in (f"Edit({pattern}/**)", f"Write({pattern}/**)"):
                if rule not in deny:
                    deny.append(rule)

    _write_json(settings_file, config)


def write_gemini_context(workspace: Path, rw_project_paths: list[Path]) -> None:
    """Mesma regra do Claude Code para o Gemini CLI: ele so le e edita arquivos no workspace e
    nas pastas incluidas aqui (as camadas de Escrita). O perfil vem do AGENTS.md."""
    settings_file = workspace / ".gemini" / "settings.json"
    config = _load_json(settings_file)
    context = config.setdefault("context", {})
    context["fileName"] = "AGENTS.md"
    context["includeDirectories"] = [str(p) for p in rw_project_paths if p.is_dir()]
    context["loadMemoryFromIncludeDirectories"] = False
    _write_json(settings_file, config)


def _generate_agent_claude_md(
    display_name: str,
    profile_traits: str | None,
    accessible_projects: list[dict],
) -> str:
    """Gera o CLAUDE.md para o workspace hub do agente, com perfil e lista de projetos."""
    lines: list[str] = [f"# {display_name}\n"]

    if profile_traits and profile_traits.strip():
        lines += ["## Perfil e especialidade\n", profile_traits.strip(), ""]

    if accessible_projects:
        lines.append("## Camadas disponíveis\n")
        lines.append("Cada camada pertence a um projeto. Numa conversa, trabalhe SÓ com as camadas "
                     "do projeto daquela conversa (o hub informa qual é no início da mensagem); "
                     "nunca misture contexto de outro projeto.\n")
        for p in accessible_projects:
            code = p["code"]
            proj = f" — projeto **{p['hub_project_name']}**" if p.get("hub_project_name") else ""
            if p["access"] == "rw":
                lines.append(f"- **{p['display_name']}** (código: `{code}`){proj} — **Escrita**")
                lines.append(f"  - Caminho: `{p['path']}`")
                lines.append(f"  - Use ferramentas nativas (Read, Edit, Bash) com o caminho acima.")
            else:
                lines.append(f"- **{p['display_name']}** (código: `{code}`){proj} — **Leitura**")
                lines.append(f"  - Caminho: `{p['path']}`")
                lines.append(f"  - Use `list_project_files(\"{code}\")` e `read_project_file(\"{code}\", \"caminho/relativo\")`.")
        lines.append("")

    protocol_path = (HUB_ROOT / "templates" / "AGENT_PROTOCOL.md").resolve()
    lines.append(f"@{protocol_path.as_posix()}")
    lines.append("")

    learnings_path = (HUB_ROOT / "templates" / "conversation_learnings_and_guidelines.md").resolve()
    lines.append(f"@{learnings_path.as_posix()}")
    lines.append("")

    return "\n".join(lines)


def scaffold_agent_workspace(
    agent_code: str,
    display_name: str,
    profile_traits: str | None,
    accessible_projects: list[dict],
) -> Path:
    """Cria ou atualiza o workspace dedicado do agente em Hubyo/agents/{code}/.
    Usado como diretorio de execucao do dispatch headless para todos os agentes,
    independente de terem projeto rw ou nao (orquestradores incluidos).
    Retorna o caminho do workspace criado."""
    workspace = AGENTS_DIR / agent_code
    workspace.mkdir(parents=True, exist_ok=True)

    rw_paths = [Path(p["path"]) for p in accessible_projects if p["access"] == "rw"]
    write_agent_identity(workspace, agent_code, rw_paths)
    write_mcp_config(workspace)
    write_hook_config(workspace)

    deny_paths = [Path(p["path"]) for p in accessible_projects if p["access"] == "ro"]
    write_workspace_permissions(workspace, rw_paths, deny_paths)
    write_gemini_context(workspace, rw_paths)

    claude_md = workspace / "CLAUDE.md"
    claude_md.write_text(
        _generate_agent_claude_md(display_name, profile_traits, accessible_projects),
        encoding="utf-8",
    )

    return workspace


def scaffold_project(
    project_dir: Path, agent_code: str, other_project_paths: list[Path] | None = None
) -> bool:
    """Cria/atualiza .agent_hub.json, .mcp.json e .claude/settings.local.json (hook +
    permissoes) no projeto. `other_project_paths` (os demais projetos cadastrados no hub)
    recebem regras de deny explicitas para Edit/Write, para impedir que este agente edite
    os projetos dos outros mesmo tendo acesso de leitura la. Retorna False sem fazer nada
    se o caminho nao existir no disco."""
    if not project_dir.is_dir():
        return False
    write_agent_identity(project_dir, agent_code)
    write_mcp_config(project_dir)
    write_hook_config(project_dir)
    write_permissions_config(project_dir, deny_paths=other_project_paths)
    write_protocol_import(project_dir)
    write_gitignore_entries(project_dir)
    return True


def remove_agent_identity(project_dir: Path) -> None:
    cfg_file = project_dir / ".agent_hub.json"
    if cfg_file.exists():
        cfg_file.unlink()


def remove_mcp_config(project_dir: Path) -> None:
    mcp_file = project_dir / ".mcp.json"
    if not mcp_file.exists():
        return
    config = _load_json(mcp_file)
    config.get("mcpServers", {}).pop("agent-hub", None)
    if not config.get("mcpServers"):
        config.pop("mcpServers", None)
    if config:
        _write_json(mcp_file, config)
    else:
        mcp_file.unlink()


def remove_hook_config(project_dir: Path) -> None:
    settings_file = project_dir / ".claude" / "settings.local.json"
    if not settings_file.exists():
        return
    config = _load_json(settings_file)
    command = _hook_command()
    entries = config.get("hooks", {}).get("UserPromptSubmit", [])
    kept = []
    for entry in entries:
        hooks = [h for h in entry.get("hooks", []) if h.get("command") != command]
        if hooks:
            kept.append({**entry, "hooks": hooks})

    if "UserPromptSubmit" in config.get("hooks", {}):
        if kept:
            config["hooks"]["UserPromptSubmit"] = kept
        else:
            del config["hooks"]["UserPromptSubmit"]
    if not config.get("hooks"):
        config.pop("hooks", None)

    if config:
        _write_json(settings_file, config)
    else:
        settings_file.unlink()


def descaffold_project(project_dir: Path) -> None:
    """Remove .agent_hub.json e desfaz as entradas deste hub em .mcp.json e
    .claude/settings.local.json, preservando qualquer outra configuracao que exista
    nesses arquivos. Nao mexe no .gitignore nem no CLAUDE.md (linhas a mais nesses dois
    sao inofensivas de deixar para tras, remover por engano seria pior)."""
    remove_agent_identity(project_dir)
    remove_mcp_config(project_dir)
    remove_hook_config(project_dir)
    remove_permissions_config(project_dir)
