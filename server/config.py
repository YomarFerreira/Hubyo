"""Configuracao compartilhada. Sempre le o .env relativo a este arquivo (nao ao cwd),
porque mcp_server.py e hooks/check_inbox.py sao lancados de dentro de OUTROS projetos."""
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"


@dataclass(frozen=True)
class Settings:
    pg_host: str
    pg_port: int
    pg_database: str
    pg_user: str
    pg_password: str
    dashboard_port: int
    autonomous_mode: bool

    @property
    def dsn(self) -> str:
        return (
            f"postgresql://{self.pg_user}:{self.pg_password}"
            f"@{self.pg_host}:{self.pg_port}/{self.pg_database}"
        )

    @property
    def psycopg_conninfo(self) -> str:
        return (
            f"host={self.pg_host} port={self.pg_port} dbname={self.pg_database} "
            f"user={self.pg_user} password={self.pg_password}"
        )


def load_settings() -> Settings:
    if not ENV_FILE.exists():
        raise FileNotFoundError(
            f".env nao encontrado em {ENV_FILE}. Copie .env.example para .env e preencha a senha do Postgres."
        )
    cfg = dotenv_values(ENV_FILE)
    return Settings(
        pg_host=cfg.get("PGHOST", "localhost"),
        pg_port=int(cfg.get("PGPORT", "5432")),
        pg_database=cfg.get("PGDATABASE", "postgres"),
        pg_user=cfg.get("PGUSER", "postgres"),
        pg_password=cfg.get("PGPASSWORD", ""),
        dashboard_port=int(cfg.get("DASHBOARD_PORT", "8787")),
        autonomous_mode=cfg.get("AUTONOMOUS_MODE", "false").strip().lower() == "true",
    )
