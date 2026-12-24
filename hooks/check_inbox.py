#!/usr/bin/env python
"""Hook 'UserPromptSubmit' do Claude Code: a cada mensagem que o humano digita neste
terminal, checa (sincrono, rapido, via psycopg) se ha mensagens pendentes de outro agente
enderecadas a este, e injeta como contexto adicional antes do agente responder.

Registrado em .claude/settings.json de cada projeto (ver scripts/init_project.py).
Nunca deve travar o prompt do humano: qualquer erro aqui e engolido silenciosamente.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _agent_code(project_dir: Path) -> str | None:
    cfg_file = project_dir / ".agent_hub.json"
    if not cfg_file.exists():
        return None
    try:
        return json.loads(cfg_file.read_text(encoding="utf-8")).get("agent_code")
    except (json.JSONDecodeError, OSError):
        return None


def _format_inbox(messages: list[dict]) -> str:
    lines = [
        "[Hubyo] Voce tem mensagens novas de outro agente. Leia com atencao antes "
        "de continuar, e siga o protocolo de colaboracao (ver AGENT_PROTOCOL.md):",
        "",
    ]
    for m in messages:
        sender = m.get("sender_agent_code") or "humano"
        lines.append(
            f"- [thread #{m['thread_id']} \"{m.get('thread_title', '')}\"] "
            f"{sender} ({m['msg_type']}) em {m['created_at']}:\n  {m['content']}"
        )
    return "\n".join(lines)


def main() -> None:
    if os.environ.get("AGENT_HUB_TURN_FILE"):
        return   # agente aberto pelo hub: as mensagens novas ja vao no prompt
    try:
        raw_stdin = sys.stdin.read()
        hook_input = json.loads(raw_stdin) if raw_stdin.strip() else {}
        project_dir = Path(hook_input.get("cwd") or Path.cwd())

        agent_code = _agent_code(project_dir)
        if not agent_code:
            return  # projeto nao configurado para o hub, nada a fazer

        from server.db import sync_connection

        with sync_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT m.id, m.thread_id, m.msg_type, m.content, m.created_at,
                           sa.code AS sender_agent_code, t.title AS thread_title
                    FROM agent_hub.messages m
                    JOIN agent_hub.threads t ON t.id = m.thread_id
                    LEFT JOIN agent_hub.agents sa ON sa.id = m.sender_agent_id
                    JOIN agent_hub.agents ta ON ta.id = m.target_agent_id
                    WHERE ta.code = %s AND m.notify_target = TRUE AND m.delivered_at IS NULL
                    ORDER BY m.created_at
                    """,
                    (agent_code,),
                )
                columns = [c.name for c in cur.description]
                rows = [dict(zip(columns, row)) for row in cur.fetchall()]

                if not rows:
                    return

                ids = [r["id"] for r in rows]
                cur.execute(
                    "UPDATE agent_hub.messages SET delivered_at = now() WHERE id = ANY(%s::bigint[])",
                    (ids,),
                )

        for r in rows:
            r["created_at"] = str(r["created_at"])

        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": _format_inbox(rows),
            }
        }))
    except Exception:
        # Nunca bloquear o prompt do humano por causa de um erro no hook.
        return


if __name__ == "__main__":
    main()
