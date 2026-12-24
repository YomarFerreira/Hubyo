-- Hubyo - Hub de colaboracao entre agentes de IA
-- Banco SQLite em um unico arquivo. Aplicado sozinho por server/db.py na primeira vez.
-- Datas: texto em UTC, sempre no formato 2026-01-31T12:00:00.000+00:00.
-- AUTOINCREMENT: ids nunca se repetem, nem depois de apagar (os agentes guardam o ultimo lido).

-- Perfis de funcao que podem ser atribuidos aos agentes (ex: "Desenvolvedor DotNet").
CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    traits      TEXT NOT NULL DEFAULT '',   -- caracteristicas/instrucoes, texto livre
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS agents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    color           TEXT NOT NULL DEFAULT '#6c8bff',
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    model           TEXT,                                 -- NULL = padrao do provedor
    provider        TEXT NOT NULL DEFAULT 'anthropic',    -- anthropic | openai | google | deepseek
    cli_path        TEXT,                                 -- NULL = resolve pelo PATH
    transport       TEXT,                                 -- cli | api; NULL = padrao do provedor
    profile_id      INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
    -- Forca do pedido de parada: quanto maior, menos explicito precisa ser o pedido.
    stop_strength   INTEGER NOT NULL DEFAULT 50 CHECK (stop_strength BETWEEN 0 AND 100),
    use_connectors  INTEGER NOT NULL DEFAULT 1,           -- conectores da conta, alem do chat
    keep_open       INTEGER NOT NULL DEFAULT 1            -- fica aberto entre as mensagens
);

-- Projetos do hub (ex: "Loja"): agrupam camadas e conversas, para os contextos nao se misturarem.
CREATE TABLE IF NOT EXISTS hub_projects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    description TEXT NOT NULL DEFAULT ''
);

-- Camadas de um projeto (API, App...), cada uma com a sua pasta.
CREATE TABLE IF NOT EXISTS projects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL,
    path            TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    hub_project_id  INTEGER REFERENCES hub_projects(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS agent_project_access (
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    access      TEXT NOT NULL CHECK (access IN ('rw', 'ro')),
    PRIMARY KEY (agent_id, project_id)
);

CREATE TABLE IF NOT EXISTS threads (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    title               TEXT NOT NULL,
    category            TEXT NOT NULL DEFAULT 'Geral',
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'closed')),
    opened_by_agent_id  INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    hub_project_id      INTEGER REFERENCES hub_projects(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_threads_hub_project ON threads (hub_project_id);

CREATE TABLE IF NOT EXISTS messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id        INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    sender_type      TEXT NOT NULL CHECK (sender_type IN ('human', 'agent')),
    sender_agent_id  INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    target_agent_id  INTEGER REFERENCES agents(id) ON DELETE SET NULL,
    notify_target    INTEGER NOT NULL DEFAULT 1,
    msg_type         TEXT NOT NULL CHECK (msg_type IN (
                         'problem', 'analysis', 'cross_repo_finding', 'action',
                         'resolution_check', 'resolved', 'thanks', 'note', 'cancelled'
                     )),
    content          TEXT NOT NULL,
    technical_detail TEXT,
    metadata         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata)),
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    delivered_at     TEXT,
    read_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_thread_id ON messages (thread_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages (sender_agent_id);
CREATE INDEX IF NOT EXISTS idx_messages_target_inbox ON messages (target_agent_id, delivered_at);

-- Busca de memoria: indice das palavras de messages.content, sem diferenciar acentos.
CREATE VIRTUAL TABLE IF NOT EXISTS messages_search USING fts5(
    content, content = 'messages', content_rowid = 'id', tokenize = 'unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_search_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_search (rowid, content) VALUES (NEW.id, NEW.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_search_delete AFTER DELETE ON messages BEGIN
    INSERT INTO messages_search (messages_search, rowid, content) VALUES ('delete', OLD.id, OLD.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_search_update AFTER UPDATE OF content ON messages BEGIN
    INSERT INTO messages_search (messages_search, rowid, content) VALUES ('delete', OLD.id, OLD.content);
    INSERT INTO messages_search (rowid, content) VALUES (NEW.id, NEW.content);
END;

-- Perfil do humano (linha unica): nome e cor nas mensagens.
CREATE TABLE IF NOT EXISTS human_profile (
    id            INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    display_name  TEXT NOT NULL DEFAULT 'Você',
    color         TEXT NOT NULL DEFAULT '#8bd17c'
);
INSERT OR IGNORE INTO human_profile (id) VALUES (1);

-- Provedores de IA habilitados. As chaves de API ficam no .env, nao aqui.
CREATE TABLE IF NOT EXISTS provider_configs (
    provider    TEXT PRIMARY KEY,
    enabled     INTEGER NOT NULL DEFAULT 0,
    cli_path    TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);
INSERT OR IGNORE INTO provider_configs (provider, enabled) VALUES ('anthropic', 1);

-- Trava de execucao entre processos: uma por (agente, thread).
CREATE TABLE IF NOT EXISTS dispatch_locks (
    agent_id  INTEGER NOT NULL REFERENCES agents(id)  ON DELETE CASCADE,
    thread_id INTEGER NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    locked_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    PRIMARY KEY (agent_id, thread_id)
);

-- Mensagens do teste "de quem e este assunto?", conferidas pelo humano, por projeto.
CREATE TABLE IF NOT EXISTS area_test_cases (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    hub_project_id  INTEGER NOT NULL REFERENCES hub_projects(id) ON DELETE CASCADE,
    agent_id        INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    text            TEXT NOT NULL
);

-- Tempos de cada execucao.
CREATE TABLE IF NOT EXISTS run_metrics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    agent_id    INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    thread_id   INTEGER NOT NULL,
    provider    TEXT NOT NULL,
    model       TEXT,
    warm        INTEGER NOT NULL,   -- o agente ja estava aberto
    reply_s     REAL,               -- da mensagem ate a primeira resposta no chat
    ready_s     REAL,               -- ate o programa estar pronto
    post_s      REAL,               -- ate a resposta ficar escrita
    tools_s     REAL NOT NULL,      -- tempo gasto em ferramentas
    tool_calls  INTEGER NOT NULL,
    total_s     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS run_metrics_created_idx ON run_metrics (created_at);
