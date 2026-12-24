"""Configuracao compartilhada. Sempre le o .env relativo a este arquivo (nao ao cwd),
porque mcp_server.py e hooks/check_inbox.py sao lancados de dentro de OUTROS projetos."""
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"


DEFAULT_DB_FILE = ROOT / "data" / "hubyo.db"


@dataclass(frozen=True)
class Settings:
    db_path: Path
    dashboard_port: int
    autonomous_mode: bool


def load_settings() -> Settings:
    """Sem .env (instalacao nova), valem os padroes."""
    cfg = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    return Settings(
        # Caminho relativo conta a partir da pasta do Hubyo.
        db_path=ROOT / (cfg.get("HUBYO_DB") or DEFAULT_DB_FILE),
        dashboard_port=int(cfg.get("DASHBOARD_PORT") or "8787"),
        autonomous_mode=(cfg.get("AUTONOMOUS_MODE") or "false").strip().lower() == "true",
    )
