"""Cria (se necessario) o banco de dados dedicado e aplica db/schema.sql, configurado em .env.
Idempotente: pode ser rodado quantas vezes for preciso."""
import sys
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_FILE = Path(__file__).resolve().parent / "schema.sql"
MAINTENANCE_DB = "postgres"  # banco padrao usado so para poder criar o banco do hub


def load_config() -> dict:
    env_file = ROOT / ".env"
    if not env_file.exists():
        print(f"Arquivo .env nao encontrado em {env_file}. Copie .env.example para .env e preencha.")
        sys.exit(1)
    return dotenv_values(env_file)


def conninfo(cfg: dict, dbname: str) -> str:
    return (
        f"host={cfg['PGHOST']} port={cfg['PGPORT']} "
        f"dbname={dbname} user={cfg['PGUSER']} password={cfg['PGPASSWORD']}"
    )


def ensure_database_exists(cfg: dict) -> None:
    target_db = cfg["PGDATABASE"]
    with psycopg.connect(conninfo(cfg, MAINTENANCE_DB), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,))
            if cur.fetchone() is None:
                print(f"Banco '{target_db}' nao existe, criando...")
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
            else:
                print(f"Banco '{target_db}' ja existe.")


def main() -> None:
    cfg = load_config()
    print(f"Conectando em {cfg['PGHOST']}:{cfg['PGPORT']} (usuario {cfg['PGUSER']}) ...")
    ensure_database_exists(cfg)

    sql_text = SCHEMA_FILE.read_text(encoding="utf-8")
    print(f"Aplicando schema em {cfg['PGDATABASE']} ...")
    with psycopg.connect(conninfo(cfg, cfg["PGDATABASE"]), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql_text)
    print(f"Banco '{cfg['PGDATABASE']}' pronto, com o schema 'agent_hub' aplicado com sucesso.")


if __name__ == "__main__":
    main()
