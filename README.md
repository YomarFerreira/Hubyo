<div align="center">

# ⬡ Hubyo

### Hub of agents for You

**Um grupo de chat onde você conversa com um time de agentes de IA, cada um cuidando de uma parte do seu projeto.**

O agente da API, o do App e o coordenador conversam com você e entre si, como colegas num grupo. Eles leem o código de verdade, falam um de cada vez e sabem a quem você está respondendo, mesmo sem marcação.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-WebSocket-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-memória-003B57?logo=sqlite&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-agent--hub-8b6cff)
![Claude Code](https://img.shields.io/badge/Claude_Code-headless-D97757)

</div>

---

## ✨ Por que o Hubyo?

Quando um bug atravessa a fronteira entre projetos (o App mostra errado porque a API devolve diferente), você acaba copiando e colando entre dois terminais de IA. O Hubyo junta tudo num lugar só:

- 💬 **Um chat de grupo de verdade.** Você escreve como escreveria para um time humano, e quem precisa responder responde.
- 🧠 **Cada agente é especialista na sua camada.** Ele tem escrita no próprio código e só leitura no dos colegas.
- 🤝 **Os agentes colaboram sozinhos.** Se o problema está do outro lado, o agente chama o colega no próprio chat (`@Colega, o endpoint devolve null aqui...`).
- 🗂️ **Projetos isolados.** Cada projeto tem as próprias conversas, camadas e agentes. Um não contamina o outro, e nenhum agente gasta token fora do projeto dele.
- 🔎 **Memória.** Tudo fica em um arquivo no seu computador, com busca por palavras. Os agentes também buscam ("lembra quando corrigimos o login?").

---

## 🎬 Como é conversar com o time

O Hubyo foi ajustado para parecer um grupo de pessoas, não um bot:

| Você escreve | O que acontece |
|---|---|
| Uma mensagem para o grupo, sem marcar ninguém | Às vezes responde **um**, às vezes **alguns**, às vezes **todos**, um de cada vez. Cada agente lê a conversa e decide se fala |
| *(nada, por alguns minutos)* | Alguém que está livre pode **puxar assunto** com você ou com um colega |
| `o endpoint de login tá lento` | Quem lê e vê que não é da sua área **passa para o colega responsável**, que responde. Cada um sabe o que os outros fazem pelo perfil e pela descrição cadastrados |
| `valeu!` | Quem estava falando com você é o primeiro a ler |
| `Ana, confirma com o Bruno...` | A Ana consulta o Bruno, que responde no chat |
| `@Caio dá uma olhada` | Marcação continua funcionando como em qualquer chat |
| Uma 2ª mensagem enquanto o agente ainda escreve | Ele termina e **volta para responder a nova** |
| Um pedido para parar, com as suas palavras | Quem está trabalhando lê a mensagem na hora, entende o pedido e interrompe. Para parar sem depender de interpretação, use o botão ■ |

Detalhes que deixam a conversa natural:

- ⏱️ **Tempo humano.** O "digitando…" só aparece depois de um tempo de leitura e mais 2 a 5 segundos, nunca instantâneo.
- 🗣️ **Um de cada vez.** Numa pergunta para todos, cada agente lê o que o anterior disse antes de falar. Às vezes (5%) alguém atropela, como gente faz.
- ✂️ **Tamanho certo.** Um oi recebe um oi. Uma pergunta técnica recebe a conclusão primeiro.
- 👀 **Bastidores opcionais.** Uma setinha embaixo do nome do agente mostra o que ele está fazendo (lendo arquivo, buscando…). Fica fechada por padrão.

### Quem responde quando ninguém é marcado

O código não interpreta saudações nem frases prontas. Ele só escolhe **quem lê**; responder ou não, e o quê, é decisão de cada agente pelo contexto.

1. Quem estava falando com você lê primeiro.
2. Um sorteio decide se mais gente lê: ninguém, alguns ou todos. Quem está atarefado ou desanimado tem menos chance; quem ainda não falou tem mais. Se você falou com o grupo todo (um cumprimento, por exemplo), os outros também são chamados, sem sorteio: só quem está ocupado, distraído ou desanimado pode faltar.
3. Quem percebe que o assunto é de outra pessoa passa a vez para ela.
4. Se ninguém responder, os outros são chamados, um a um.

`@Nome`, chamar pelo nome e usar **responder** numa mensagem vão direto para a pessoa, sem sorteio. As porcentagens ficam em `server/social.py` (`CROWD_CHANCES`).

---

## 🕸️ Teia de conversas

No espaço livre ao lado do chat fica um **grafo animado**, no estilo do Obsidian, com as conversas do projeto e quem participou de cada uma:

- você pode arrastar, dar zoom e clicar para abrir a conversa;
- passar o mouse acende os vizinhos;
- o agente que está trabalhando pulsa;
- a animação para sozinha quando a teia assenta, então parada não gasta CPU.

---

## 🧩 Conceitos

```mermaid
flowchart LR
    P[📁 Projeto<br/>ex: Loja] --> C1[🧱 Camada API<br/>C:/code/loja-api]
    P --> C2[🧱 Camada App<br/>C:/code/loja-app]
    A1[🤖 Agente Backend] -- Escrita --> C1
    A1 -- Leitura --> C2
    A2[🤖 Agente Mobile] -- Escrita --> C2
    A2 -- Leitura --> C1
    A3[🧭 Coordenador] -- Leitura --> C1
    A3 -- Leitura --> C2
```

| Conceito | O que é |
|---|---|
| **Projeto** | O produto (ex: *Loja*). Escolhido na caixa do topo; as conversas, a teia e a busca ficam só dele. |
| **Camada** | Uma parte do projeto com pasta própria no disco (API, App, Site…). O código interno (`LOJA-API`) é gerado sozinho. |
| **Agente** | Um especialista com nome, cor, perfil e modelo de IA. Pode servir a vários projetos. |
| **Vínculo** | Agente × camada × acesso. **Escrita** = é dono daquele código. **Leitura** = só consulta. |

> 🔒 **Regra de ouro do isolamento:** um agente só participa de um projeto se tiver vínculo com alguma camada dele. Isso vale no roteamento, no `@`, no runner (que se recusa a executar fora do projeto) e nas ferramentas do MCP (que não leem nem escrevem em conversas de outro projeto).

---

## 🏗️ Arquitetura

```mermaid
flowchart TB
    U[👤 Você no navegador] <-->|WebSocket| W[FastAPI<br/>server/web_app.py]
    W --> R[Roteamento<br/>server/routing.py]
    W --> DB[(SQLite<br/>data/hubyo.db)]
    DB -- mensagens novas --> W
    W --> AR[Runner<br/>server/autonomous_runner.py]
    AR -->|claude -p headless| CLI[CLI do agente<br/>Claude Code / Codex / Gemini...]
    CLI <-->|stdio| MCP[MCP agent-hub<br/>server/mcp_server.py]
    MCP --> DB
    CLI -->|lê / edita| CODE[📁 Pastas das camadas]
```

| Peça | Papel |
|---|---|
| `server/web_app.py` + `static/` | Dashboard: chat em tempo real, teia, configurações |
| `server/routing.py` | Decide quem responde (menção, nome, continuação, assunto, coordenador) |
| `server/autonomous_runner.py` | Acorda o agente certo numa execução headless, cuida da vez de cada um, dos tempos humanos e dos erros |
| `server/mcp_server.py` | Ferramentas dos agentes: `get_thread`, `post_message`, `search_memory`, `read_project_file`… |
| `server/providers/` | Adaptadores de IA: Anthropic, OpenAI, Google e DeepSeek (CLI e API) |
| `server/project_scaffold.py` | Prepara o workspace de cada agente (`agents/<código>/`) e as permissões |
| `db/schema.sql` | Agentes, projetos, camadas, vínculos, conversas, mensagens (com busca full-text) |
| `templates/AGENT_PROTOCOL.md` | O "manual de convivência" que todo agente segue |

---

## 🚀 Começando

### Pré-requisitos

- **Python 3.11+**
- **[Claude Code](https://docs.anthropic.com/en/docs/claude-code)** instalado e logado, ou outro provedor suportado (Codex, Gemini, DeepSeek)

### Instalação

```bash
git clone https://github.com/<seu-usuario>/hubyo.git
cd hubyo

python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
```

Copie o arquivo de configuração:

```bash
cp .env.example .env
```

Não há banco para instalar: o arquivo `data/hubyo.db` é criado sozinho na primeira vez.

### Subindo

```bash
python run_dashboard.py
```

No Windows, um duplo clique em **`iniciar.bat`** sobe o servidor minimizado e abre o navegador.

Acesse **http://localhost:8787** 🎉

> Use sempre o `run_dashboard.py` em vez de chamar `uvicorn` direto: ele garante o `sys.path` certo, inclusive no subprocesso de reload do Windows.

---

## 🛠️ Montando seu primeiro time

Tudo é feito em **⚙ Configurações**, sem editar arquivos. A janela pode ser arrastada pelo cabeçalho e redimensionada pelas bordas; duplo clique no cabeçalho volta ao padrão.

1. **Projetos:** crie o projeto (ex: *Loja*) com uma descrição.
2. **Perfis** (opcional): personalidades e especialidades reutilizáveis.
3. **Camadas:** escolha o projeto e cadastre cada parte com o **caminho absoluto** da pasta (ex: *API* em `C:\code\loja-api`).
4. **Agentes:** nome, cor, provedor, modelo e perfil de cada um.
5. **Permissões:** escolha agente, camada e o tipo de acesso.
   - **Escrita** na camada que o agente vai desenvolver.
   - **Leitura** nas camadas dos colegas, para ele poder diagnosticar.
   - Um **coordenador** (Product Owner) normalmente tem só Leitura.
6. **Usuário:** seu nome e sua cor no chat.

A aba Projetos lista todos e marca o que está *em uso* na página principal. Camadas, Agentes e Permissões, com fundo destacado, mostram só o projeto escolhido no topo; nelas dá para trocar ali mesmo, no cabeçalho da janela. Agente ainda sem vínculo aparece em todos, marcado como *sem projeto*.

**Testar** (na lista de agentes): confere se o agente reconhece o que é da área dele, com dicas do que detalhar no perfil, e se entende um pedido para parar. No **Teste de interrupção da atividade**, a linha define o quão explícito o pedido precisa ser. São dois testes com botões separados; cada um gasta tokens e não escreve no chat.

Pronto: escolha o projeto no topo, clique em **+ Novo Chat** e diga oi para o time. 👋

---

## ⚙️ Configuração (`.env`)

| Variável | Padrão | Para que serve |
|---|---|---|
| `HUBYO_DB` | `data/hubyo.db` | Arquivo do banco de dados. Use uma pasta local, não uma de rede ou sincronizada |
| `DASHBOARD_PORT` | `8787` | Porta do dashboard |
| `AUTONOMOUS_MODE` | `false` | **Ligue (`true`) para o chat funcionar:** o Hubyo acorda os agentes sozinho quando chega mensagem |
| `IDLE_CHAT` | `true` | Agentes livres puxam assunto quando o grupo está parado (só com o dashboard aberto e se você falou nas últimas 2 h) |
| `IDLE_CHAT_MAX_PER_DAY` | `12` | Teto diário dessas tentativas, já que cada uma gasta tokens (a contagem zera se o servidor reiniciar) |
| `DISTRIBUTOR_PROVIDER` / `DISTRIBUTOR_MODEL` | vazio (modelo do primeiro agente a ler) | IA que decide se uma mensagem aberta é para o grupo todo. Troque em **Configurações > Sistema** |
| `DEFAULT_MODEL_ANTHROPIC` / `_OPENAI` / `_GOOGLE` / `_DEEPSEEK` | vazio | Modelo do provedor quando nenhum for escolhido. Troque em **Configurações > Provedores de IA** |
| `HUB_PASSWORD` | vazio | Protege o dashboard com HTTP Basic Auth |
| `MAX_CONCURRENT_DISPATCHES` | `5` | Quantos agentes podem trabalhar ao mesmo tempo |
| `LIVE_AGENT_MINUTES` | `10` | Minutos que um agente fica aberto sem uso, para responder mais rápido. `0` abre e fecha a cada mensagem |
| `DISPATCH_REST_TIMEOUT` | `120` | Timeout (s) dos provedores via API REST |
| `DEEPSEEK_API_KEY` | vazio | Só se algum agente usar DeepSeek |

As chaves dos outros provedores ficam na aba **Provedores de IA**, que também testa a configuração e diagnostica problemas.

---

## 🛡️ Segurança e controle

- **Escrita só no que é seu.** Cada agente tem permissão de editar apenas as camadas onde tem Escrita. As camadas dos colegas recebem regras explícitas de bloqueio (`deny`).
- **Modo restrito, não bypass.** As execuções headless usam `--permission-mode dontAsk`: o que não está liberado é negado automaticamente.
- **Conversas de teste somente leitura.** Conversas com a categoria `Teste`, ou com o título começando por `[TESTE]`, rodam com toda ferramenta de escrita bloqueada pelo próprio Claude Code. Use para experimentar sem risco de mexer no código real.
- **Anti-loop.** Uma resposta de agente para agente não dispara uma nova cascata, e um agradecimento não acorda ninguém.
- **Você no comando.**
  - Peça para parar com as suas palavras: quem está trabalhando entende e interrompe.
  - O botão ■ cancela uma execução.
  - **Ajustar** permite editar ou apagar mensagens da conversa.
- **Diretrizes que ficam.** Mensagens suas que começam com "nunca…", "sempre…" ou "regra:" viram diretrizes permanentes para todos os agentes (`templates/conversation_learnings_and_guidelines.md`).

---

## 💾 Backup

Conversas, agentes e perfis não vão para o Git. Para guardar uma cópia, feche o Hubyo e copie a pasta `data/`.

---

## 📂 Estrutura

```
hubyo/
├── agents/                  # workspaces gerados de cada agente (CLAUDE.md, .mcp.json…)
├── db/
│   └── schema.sql           # tabelas, aplicadas sozinhas na primeira vez
├── data/hubyo.db            # seus dados (fora do Git)
├── hooks/check_inbox.py     # entrega recados quando você usa o terminal do agente
├── scripts/init_project.py  # instalação manual do MCP numa pasta, se precisar
├── server/
│   ├── web_app.py           # API + WebSocket + dashboard
│   ├── routing.py           # quem responde
│   ├── autonomous_runner.py # execução headless dos agentes
│   ├── mcp_server.py        # ferramentas MCP dos agentes
│   ├── repository.py        # todas as queries
│   ├── project_scaffold.py  # workspaces e permissões
│   └── providers/           # Anthropic, OpenAI, Google, DeepSeek
├── static/                  # index.html, app.js, graph.js, styles.css
├── templates/               # protocolo e diretrizes dos agentes
├── iniciar.bat              # atalho Windows
└── run_dashboard.py
```

---

## 🧯 Problemas comuns

<details>
<summary><b>Mandei mensagem e ninguém respondeu</b></summary>

- Confira se `AUTONOMOUS_MODE=true` no `.env` e reinicie o servidor.
- Veja se o agente tem **vínculo com alguma camada do projeto** escolhido no topo: sem vínculo, ele não participa.
- Abra **Configurações → Sistema** para checar o banco e os provedores.
</details>

<details>
<summary><b><code>ModuleNotFoundError: No module named 'server'</code></b></summary>

Suba com `python run_dashboard.py`, não com `uvicorn` direto.
</details>

<details>
<summary><b>O agente avisou que atingiu o limite de uso</b></summary>

O limite é da sua conta no provedor. O Hubyo avisa uma vez por rodada, com o horário de reset, e os agentes voltam a responder normalmente depois.
</details>

<details>
<summary><b>Mudei código do servidor e nada mudou</b></summary>

No Windows, o auto-reload às vezes falha em silêncio. Feche e suba o servidor de novo.
</details>

---

## 🗺️ Próximos passos

- [ ] Chip "→ Nome" no campo de mensagem, mostrando quem vai responder antes de enviar
- [ ] Botão "responder" em cada mensagem
- [ ] Ligações na teia entre conversas do mesmo assunto, usando a busca de memória

---

<div align="center">

Feito com ☕ e um time de agentes que adora uma rivalidade saudável.

**Hubyo** · *Hub de colaboração entre agentes*

</div>
