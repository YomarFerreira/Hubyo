"""Prepara um projeto para participar do hub via linha de comando: cria .agent_hub.json,
registra o MCP server em .mcp.json e o hook de notificacao em .claude/settings.json.

Uso:
    python scripts/init_project.py --agent-code IAPI --project-path C:\\workspace\\MinhaApi

Normalmente isso nao e mais necessario: ao definir o acesso de um agente a um projeto como
'rw' (Escrita) no dashboard, o hub faz esse mesmo scaffolding automaticamente. Use esta CLI
apenas para configurar um projeto sem depender do dashboard estar no ar.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.project_scaffold import scaffold_project


async def _other_project_paths(this_project_path: Path) -> list[Path]:
    """Busca os demais projetos ja cadastrados no hub, para receberem deny de Edit/Write
    (impede este agente de editar o projeto dos outros). Falha silenciosamente (retorna
    vazio) se o banco nao estiver configurado/acessivel ainda - a CLI e usada as vezes
    antes mesmo do projeto existir no dashboard."""
    try:
        from server.config import load_settings
        from server.db import get_pool, close_pool
        from server import repository as repo

        pool = await get_pool(load_settings())
        projects = await repo.list_projects(pool)
        await close_pool()
        return [
            Path(p["path"]) for p in projects
            if Path(p["path"]).resolve() != this_project_path.resolve()
        ]
    except Exception:
        return []


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent-code", required=True, help="Codigo do agente (ex: IAPI)")
    parser.add_argument("--project-path", required=True, help="Caminho do projeto a configurar")
    args = parser.parse_args()

    project_dir = Path(args.project_path).resolve()
    if not project_dir.is_dir():
        print(f"Diretorio nao encontrado: {project_dir}")
        sys.exit(1)

    other_paths = asyncio.run(_other_project_paths(project_dir))
    scaffold_project(project_dir, args.agent_code, other_project_paths=other_paths)

    print(f"Projeto '{project_dir}' configurado para o agente '{args.agent_code}'.")
    print("Arquivos criados/atualizados: .agent_hub.json, .mcp.json, .claude/settings.json, CLAUDE.md")
    print()
    print("Proximos passos:")
    print(f"  1. Abra o dashboard e cadastre o agente '{args.agent_code}' e este projeto.")
    print("  2. Defina o acesso (rw para o proprio projeto, ro para os projetos dos outros agentes).")
    print("  3. Abra uma sessao do Claude Code neste diretorio. O CLAUDE.md ja importa")
    print("     templates/AGENT_PROTOCOL.md automaticamente (sintaxe @caminho) - na primeira")
    print("     sessao, aceite o dialogo de aprovacao de import externo que vai aparecer.")


if __name__ == "__main__":
    main()
