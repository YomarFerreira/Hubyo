-- Hubyo - Hub de colaboracao entre agentes de IA
-- Roda em um banco de dados dedicado (hubyo), separado dos demais bancos da
-- instancia Postgres. O schema "agent_hub" organiza as tabelas dentro desse banco.

CREATE SCHEMA IF NOT EXISTS agent_hub;

SET search_path TO agent_hub;

CREATE TABLE IF NOT EXISTS agent_hub.agents (
    id            SERIAL PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    color         TEXT NOT NULL DEFAULT '#6c8bff',
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Bancos que ja existiam antes da coluna color ser adicionada.
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS color TEXT NOT NULL DEFAULT '#6c8bff';

-- Modelo usado nas execucoes headless deste agente.
-- NULL = usa o default do CLI. Exemplos: 'claude-haiku-4-5-20251001', 'gpt-4o', 'gemini-2.0-flash'.
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS model TEXT;

-- Provider de IA do agente: 'anthropic' | 'openai' | 'google' | 'deepseek'.
-- Determina qual CLI sera usado na execucao headless.
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'anthropic';

-- Caminho completo para o binario do CLI deste provider.
-- NULL = resolve pelo PATH do sistema (ex: 'claude', 'codex', 'gemini').
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS cli_path TEXT;

-- Mecanismo de transporte preferido: 'cli' | 'api' | 'sdk' | 'mcp'.
-- NULL = usa o transport padrao do provider (ex: anthropic -> cli, google -> api).
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS transport TEXT;

CREATE TABLE IF NOT EXISTS agent_hub.projects (
    id            SERIAL PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    path          TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_hub.agent_project_access (
    agent_id    INTEGER NOT NULL REFERENCES agent_hub.agents(id) ON DELETE CASCADE,
    project_id  INTEGER NOT NULL REFERENCES agent_hub.projects(id) ON DELETE CASCADE,
    access      TEXT NOT NULL CHECK (access IN ('rw', 'ro')),
    PRIMARY KEY (agent_id, project_id)
);

CREATE TABLE IF NOT EXISTS agent_hub.threads (
    id                  SERIAL PRIMARY KEY,
    title               TEXT NOT NULL,
    category            TEXT NOT NULL DEFAULT 'Geral',
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'closed')),
    opened_by_agent_id  INTEGER REFERENCES agent_hub.agents(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Bancos que ja existiam antes da coluna category ser adicionada.
ALTER TABLE agent_hub.threads ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'Geral';

CREATE TABLE IF NOT EXISTS agent_hub.messages (
    id               BIGSERIAL PRIMARY KEY,
    thread_id        INTEGER NOT NULL REFERENCES agent_hub.threads(id) ON DELETE CASCADE,
    sender_type      TEXT NOT NULL CHECK (sender_type IN ('human', 'agent')),
    sender_agent_id  INTEGER REFERENCES agent_hub.agents(id) ON DELETE SET NULL,
    target_agent_id  INTEGER REFERENCES agent_hub.agents(id) ON DELETE SET NULL,
    notify_target    BOOLEAN NOT NULL DEFAULT TRUE,
    msg_type         TEXT NOT NULL CHECK (msg_type IN (
                         'problem', 'analysis', 'cross_repo_finding', 'action',
                         'resolution_check', 'resolved', 'thanks', 'note', 'cancelled'
                     )),
    content          TEXT NOT NULL,
    technical_detail TEXT,
    metadata         JSONB NOT NULL DEFAULT '{}',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at     TIMESTAMPTZ,
    read_at          TIMESTAMPTZ,
    search_vector    tsvector GENERATED ALWAYS AS (to_tsvector('portuguese', content)) STORED
);

-- Bancos que ja existiam antes da coluna technical_detail ser adicionada.
ALTER TABLE agent_hub.messages ADD COLUMN IF NOT EXISTS technical_detail TEXT;

-- Atualiza a constraint em bancos que ja existiam antes do tipo 'cancelled' ser adicionado.
ALTER TABLE agent_hub.messages DROP CONSTRAINT IF EXISTS messages_msg_type_check;
ALTER TABLE agent_hub.messages ADD CONSTRAINT messages_msg_type_check CHECK (msg_type IN (
    'problem', 'analysis', 'cross_repo_finding', 'action',
    'resolution_check', 'resolved', 'thanks', 'note', 'cancelled'
));

-- Perfis de função que podem ser atribuídos aos agentes (ex: "Desenvolvedor DotNet").
-- traits armazena o texto livre com as características/instruções do perfil.
CREATE TABLE IF NOT EXISTS agent_hub.profiles (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    traits      TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Vínculo opcional entre agente e perfil (SET NULL ao excluir o perfil).
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS profile_id INTEGER REFERENCES agent_hub.profiles(id) ON DELETE SET NULL;

-- Perfil do humano (linha unica, id=1): nome e cor nas mensagens.
CREATE TABLE IF NOT EXISTS agent_hub.human_profile (
    id            SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    display_name  TEXT NOT NULL DEFAULT 'Você',
    color         TEXT NOT NULL DEFAULT '#8bd17c'
);
INSERT INTO agent_hub.human_profile (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- Configuracao de providers de IA habilitados no hub.
-- Chaves de API sao armazenadas no .env, nao aqui.
CREATE TABLE IF NOT EXISTS agent_hub.provider_configs (
    provider    TEXT PRIMARY KEY,
    enabled     BOOLEAN NOT NULL DEFAULT FALSE,
    cli_path    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO agent_hub.provider_configs (provider, enabled) VALUES ('anthropic', true) ON CONFLICT DO NOTHING;

CREATE INDEX IF NOT EXISTS idx_messages_search_vector ON agent_hub.messages USING GIN (search_vector);
CREATE INDEX IF NOT EXISTS idx_messages_thread_id ON agent_hub.messages (thread_id);
CREATE INDEX IF NOT EXISTS idx_messages_target_inbox ON agent_hub.messages (target_agent_id, delivered_at) WHERE notify_target = TRUE;

-- Trava de dispatch entre processos: uma execucao por (agente, thread).
-- Travas com mais de 10 minutos sao consideradas obsoletas.
CREATE TABLE IF NOT EXISTS agent_hub.dispatch_locks (
    agent_id  INTEGER      NOT NULL REFERENCES agent_hub.agents(id)  ON DELETE CASCADE,
    thread_id INTEGER      NOT NULL REFERENCES agent_hub.threads(id) ON DELETE CASCADE,
    locked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, thread_id)
);

-- Notifica o dashboard a cada nova mensagem. O payload leva so o id
-- (pg_notify tem limite de 8000 bytes); o servidor busca a linha completa.
CREATE OR REPLACE FUNCTION agent_hub.notify_new_message() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('agent_hub_messages', json_build_object('id', NEW.id)::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_notify_new_message ON agent_hub.messages;
CREATE TRIGGER trg_notify_new_message
    AFTER INSERT ON agent_hub.messages
    FOR EACH ROW EXECUTE FUNCTION agent_hub.notify_new_message();

-- Projetos do hub (ex: "Loja"): agrupam camadas (tabela projects: API, App...) e
-- conversas. Cada conversa pertence a um projeto, para os contextos nao se misturarem.
-- Agentes sao compartilhados: participam dos projetos onde tem acesso a alguma camada.
CREATE TABLE IF NOT EXISTS agent_hub.hub_projects (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE agent_hub.projects ADD COLUMN IF NOT EXISTS hub_project_id INTEGER
    REFERENCES agent_hub.hub_projects(id) ON DELETE SET NULL;
ALTER TABLE agent_hub.threads ADD COLUMN IF NOT EXISTS hub_project_id INTEGER
    REFERENCES agent_hub.hub_projects(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_threads_hub_project ON agent_hub.threads (hub_project_id);
ALTER TABLE agent_hub.hub_projects ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '';

-- Forca do pedido de parada (0 a 100): quanto maior, menos explicito precisa ser o pedido.
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS stop_strength SMALLINT NOT NULL DEFAULT 50
    CHECK (stop_strength BETWEEN 0 AND 100);

-- Mensagens do teste "de quem e este assunto?", conferidas pelo humano, por projeto.
CREATE TABLE IF NOT EXISTS agent_hub.area_test_cases (
    id              SERIAL PRIMARY KEY,
    hub_project_id  INTEGER NOT NULL REFERENCES agent_hub.hub_projects(id) ON DELETE CASCADE,
    agent_id        INTEGER NOT NULL REFERENCES agent_hub.agents(id) ON DELETE CASCADE,
    text            TEXT NOT NULL
);

-- Conectores da conta (bancos, e-mail...) alem do chat, e tempos de cada execucao.
ALTER TABLE agent_hub.agents ADD COLUMN IF NOT EXISTS use_connectors BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE IF NOT EXISTS agent_hub.run_metrics (
    id          BIGSERIAL PRIMARY KEY,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    agent_id    INTEGER NOT NULL REFERENCES agent_hub.agents(id) ON DELETE CASCADE,
    thread_id   INTEGER NOT NULL,
    provider    TEXT NOT NULL,
    model       TEXT,
    warm        BOOLEAN NOT NULL,   -- o agente ja estava aberto
    reply_s     REAL,               -- da mensagem ate a primeira resposta no chat
    ready_s     REAL,               -- ate o programa estar pronto
    post_s      REAL,               -- ate a resposta ficar escrita
    tools_s     REAL NOT NULL,      -- tempo gasto em ferramentas
    tool_calls  INTEGER NOT NULL,
    total_s     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS run_metrics_created_idx ON agent_hub.run_metrics (created_at);
