const state = {
  agents: [],
  profiles: [],
  projects: [],
  models: [],     // lista dinâmica buscada de /api/models
  providers: [],  // providers habilitados, buscados de /api/providers
  humanProfile: { display_name: "Você", color: "#8bd17c" },
  activeThreadId: null,
  oldestMsgId: null,         // id da mensagem mais antiga visível — usado pela paginação
  typing: new Map(),        // "agentCode:threadId" -> DOM do indicador de pontinhos
  activeSessions: new Map(), // "agentCode:threadId" -> true; alimenta o painel "Ativos agora"
  knownThreadIds: new Set(),
  threadOrder: [],
  threadsById: new Map(),
  lastHumanMsgDiv: null,   // div do último msg humano — recebe o botão de stop/edit
  editingMsgId: null,      // id da mensagem sendo editada (null = modo normal)
  editingMsgDiv: null,     // div DOM correspondente
  curationMode: false,     // modo curação ativo
  curationSelected: new Set(), // message_ids selecionados para exclusão
  replyTo: null,            // mensagem sendo respondida: {id, author, color, text}
  hubProjects: [],          // projetos do hub
  projectId: null,          // projeto escolhido no topo
  access: [],               // vinculos agente x camada
};

// ----------------------------------------------------------------- projetos --

const _PROJECT_KEY = "hubyo_project";

function projectQS(prefix = "?") {
  return state.projectId != null ? `${prefix}project_id=${state.projectId}` : "";
}

// Agentes com vinculo a alguma camada do projeto escolhido.
function projectAgents() {
  if (state.projectId == null) return state.agents;
  const layerProject = new Map(state.projects.map((p) => [p.code, p.hub_project_id]));
  return state.agents.filter((a) =>
    state.access.some((x) => x.agent_code === a.code && layerProject.get(x.project_code) === state.projectId));
}

async function loadHubProjects() {
  const res = await fetch("/api/hub-projects");
  state.hubProjects = res.ok ? await res.json() : [];
  let saved = null;
  try { saved = parseInt(localStorage.getItem(_PROJECT_KEY)); } catch {}
  const ids = state.hubProjects.map((p) => p.id);
  if (!ids.includes(state.projectId)) {
    state.projectId = ids.includes(saved) ? saved : (ids[0] ?? null);
  }
  const sel = el("project-select");
  sel.innerHTML = state.hubProjects.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("");
  if (state.projectId != null) sel.value = String(state.projectId);
  sel.closest(".project-picker").style.display = state.hubProjects.length ? "" : "none";
  const ps = el("p-project");
  if (ps) {
    const keep = ps.value;
    ps.innerHTML = state.hubProjects.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("");
    if (keep) ps.value = keep;
  }
  renderHubProjectsTable();
}

async function switchProject(id) {
  state.projectId = id;
  try { localStorage.setItem(_PROJECT_KEY, String(id)); } catch {}
  el("search-results").innerHTML = "";
  el("search-input").value = "";
  state.activeThreadId = null;
  await loadThreads();
  const firstId = state.threadOrder[0] ?? null;
  await selectThread(firstId, firstId != null ? state.threadsById.get(firstId)?.title : null);
}

const el = (id) => document.getElementById(id);

function esc(str) {
  return String(str ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function fmtTime(iso) {
  const d = new Date(iso);
  return d.toLocaleString("pt-BR");
}

function agentDisplayName(code) {
  const agent = state.agents.find((a) => a.code === code);
  return (agent && agent.display_name) || code || "?";
}

function senderLabel(msg) {
  if (msg.sender_type === "human") return state.humanProfile.display_name;
  return agentDisplayName(msg.sender_agent_code);
}

// Notas internas que nao aparecem na conversa.
const SYSTEM_NOTE_PREFIXES = ["[execucao automatica]", "[hub]"];

function isSystemNote(msg) {
  return typeof msg.content === "string" && SYSTEM_NOTE_PREFIXES.some((p) => msg.content.startsWith(p));
}

function isHidden(msg) {
  // hidden_duplicate: copia da mensagem do humano para cada destinatario extra.
  return isSystemNote(msg) || (msg.metadata && msg.metadata.hidden_duplicate);
}

function agentColor(code) {
  const agent = state.agents.find((a) => a.code === code);
  return (agent && agent.color) || "#6c8bff";
}

// Tokens especiais embutidos nas mensagens do runner que o backend gera.
// Formato: [[action:param]] — o frontend converte em elemento interativo.
const _INLINE_TOKEN_RE = /\[\[settings:([^\]]+)\]\]/g;

function _renderContent(container, rawText) {
  // Converte "\n" e "\t" literais em quebra de linha e tab.
  const text = (rawText || "").replace(/\\n/g, "\n").replace(/\\t/g, "\t");
  container.textContent = "";
  let last = 0;
  let m;
  _INLINE_TOKEN_RE.lastIndex = 0;
  while ((m = _INLINE_TOKEN_RE.exec(text)) !== null) {
    if (m.index > last) container.appendChild(document.createTextNode(text.slice(last, m.index)));
    const tab = m[1];
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "inline-settings-link";
    btn.textContent = "configurações";
    btn.title = "Abrir configurações";
    btn.addEventListener("click", () => {
      el("config-modal").classList.remove("hidden");
      loadConfig();
      // Ativa a aba correta
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      const targetBtn = document.querySelector(`.tab-btn[data-tab="${tab}"]`);
      const targetPanel = el(tab);
      if (targetBtn) targetBtn.classList.add("active");
      if (targetPanel) targetPanel.classList.add("active");
    });
    container.appendChild(btn);
    last = m.index + m[0].length;
  }
  if (last < text.length) container.appendChild(document.createTextNode(text.slice(last)));
}

function renderMessage(msg) {
  const div = document.createElement("div");
  const isHuman = msg.sender_type === "human";
  const color = isHuman ? state.humanProfile.color : agentColor(msg.sender_agent_code);
  const hasDetail = !!(msg.technical_detail && msg.technical_detail.trim());
  div.className = `msg ${isHuman ? "from-human" : "from-agent"}`;
  div.style.borderColor = color;
  if (msg.id) div.dataset.msgId = String(msg.id);

  const allTargets = msg.metadata && msg.metadata.all_targets;
  const target = allTargets
    ? `→ ${allTargets.map(agentDisplayName).join(", ")}`
    : msg.target_agent_code
      ? `→ ${agentDisplayName(msg.target_agent_code)}`
      : "(broadcast)";
  const replyTo = msg.metadata && msg.metadata.reply_to;
  const quote = replyTo
    ? `<div class="msg-quote" data-quote-id="${esc(replyTo.id)}" title="Ir para a mensagem">
         <span class="msg-quote-author">${esc(replyTo.de || "")}</span>
         <span class="msg-quote-text">${esc(replyTo.trecho || "")}</span>
       </div>`
    : "";
  div.innerHTML = `
    <div class="msg-head">
      <span class="sender" style="color:${esc(color)}">${esc(senderLabel(msg))}</span>
      <span class="badge">${esc(msg.msg_type)}</span>
      <span class="target">${esc(target)}</span>
      ${hasDetail ? '<button type="button" class="detail-toggle">detalhes técnicos ▾</button>' : ""}
    </div>
    ${quote}
    <div class="content"></div>
    ${hasDetail ? '<pre class="technical-detail hidden"></pre>' : ""}
    <div class="timestamp">${fmtTime(msg.created_at)} ${msg.thread_title ? "· " + esc(msg.thread_title) : ""}</div>
  `;
  _renderContent(div.querySelector(".content"), msg.content);

  if (hasDetail) _attachDetailToggle(div, msg.technical_detail);

  if (msg.id) {
    const reply = document.createElement("button");
    reply.type = "button";
    reply.className = "msg-reply-btn";
    reply.title = "Responder esta mensagem";
    reply.innerHTML = "&#8617; responder";
    reply.onclick = () => startReply(msg, color);
    div.querySelector(".timestamp")?.appendChild(reply);
  }

  // Curação: checkbox de seleção e lápis de edição inline
  if (msg.id) {
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.className = "msg-curate-check";
    chk.dataset.msgId = String(msg.id);
    if (state.curationSelected.has(msg.id)) { chk.checked = true; div.classList.add("curate-selected"); }
    chk.onchange = () => _curationToggleSelect(msg.id, div, chk.checked);
    div.prepend(chk);

    const pencil = document.createElement("button");
    pencil.type = "button";
    pencil.className = "msg-curate-edit";
    pencil.title = "Editar texto (curadoria)";
    pencil.innerHTML = "&#9998;";
    pencil.onclick = () => _curationInlineEdit(msg.id, div);
    div.querySelector(".msg-head")?.appendChild(pencil);
  }

  return div;
}

// --------------------------------------------------------------- responder --

function startReply(msg, color) {
  const text = String(msg.content || "").replace(/\s+/g, " ").trim();
  state.replyTo = { id: msg.id, author: senderLabel(msg), color, text };
  el("reply-quote-author").textContent = state.replyTo.author;
  el("reply-quote-author").style.color = color;
  el("reply-quote-text").textContent = text.length > 160 ? text.slice(0, 160) + "…" : text;
  el("reply-quote").style.borderLeftColor = color;
  el("reply-quote").classList.remove("hidden");
  messageInput.focus();
}

function cancelReply() {
  state.replyTo = null;
  el("reply-quote").classList.add("hidden");
}

el("reply-quote-cancel").addEventListener("click", cancelReply);

// Clique na citacao dentro de uma mensagem: rola ate a original e destaca.
el("timeline").addEventListener("click", (e) => {
  const q = e.target.closest(".msg-quote");
  if (!q) return;
  const target = document.querySelector(`.msg[data-msg-id="${q.dataset.quoteId}"]`);
  if (!target) return;
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  target.classList.remove("msg-flash");
  void target.offsetWidth;
  target.classList.add("msg-flash");
});

function _attachDetailToggle(msgDiv, technicalDetail) {
  const pre = msgDiv.querySelector(".technical-detail");
  const btn = msgDiv.querySelector(".detail-toggle");
  if (!pre || !btn) return;
  pre.textContent = technicalDetail;
  btn.onclick = () => {
    const nowHidden = pre.classList.toggle("hidden");
    btn.textContent = nowHidden ? "detalhes técnicos ▾" : "detalhes técnicos ▴";
  };
}

function _injectDetailToggle(msgDiv, technicalDetail) {
  if (msgDiv.querySelector(".detail-toggle")) return; // ja tem
  const head = msgDiv.querySelector(".msg-head");
  const content = msgDiv.querySelector(".content");
  if (!head || !content) return;

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "detail-toggle";
  btn.textContent = "detalhes técnicos ▾";
  head.appendChild(btn);

  const pre = document.createElement("pre");
  pre.className = "technical-detail hidden";
  content.after(pre);

  _attachDetailToggle(msgDiv, technicalDetail);
}

function _enterEditMode(msgId, msgDiv, content) {
  state.editingMsgId = msgId;
  state.editingMsgDiv = msgDiv;
  const ta = el("human-message-input");
  ta.value = content || "";
  ta.focus();
  ta.dispatchEvent(new Event("input"));
  el("human-message-form").querySelector('[type="submit"]').textContent = "Atualizar";
  let banner = document.getElementById("edit-mode-banner");
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "edit-mode-banner";
    banner.className = "edit-mode-banner";
    el("human-message-form").before(banner);
  }
  banner.innerHTML = `&#9998; Editando mensagem &mdash; <button type="button" class="edit-cancel-btn">cancelar (Esc)</button>`;
  banner.querySelector(".edit-cancel-btn").onclick = _cancelEditMode;
}

function _cancelEditMode() {
  state.editingMsgId = null;
  state.editingMsgDiv = null;
  el("human-message-form").querySelector('[type="submit"]').textContent = "Enviar";
  const banner = document.getElementById("edit-mode-banner");
  if (banner) banner.remove();
}

// ---------------------------------------------------------- curation mode --

function _curationToggleSelect(msgId, div, selected) {
  if (selected) {
    state.curationSelected.add(msgId);
    div.classList.add("curate-selected");
  } else {
    state.curationSelected.delete(msgId);
    div.classList.remove("curate-selected");
  }
  _updateCurateBar();
}

function _updateCurateBar() {
  const bar = el("curate-bar");
  if (!bar) return;
  const count = state.curationSelected.size;
  const countEl = bar.querySelector(".curate-bar-count");
  const delBtn = bar.querySelector(".btn-curate-delete");
  if (countEl) countEl.textContent = count > 0 ? `${count} selecionada${count > 1 ? "s" : ""}` : "Nenhuma selecionada";
  if (delBtn) delBtn.disabled = count === 0;
}

function _enterCurationMode() {
  state.curationMode = true;
  state.curationSelected.clear();
  el("timeline").classList.add("curation-mode");
  el("btn-curate").classList.add("active");
  // Barra flutuante
  let bar = el("curate-bar");
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "curate-bar";
    bar.className = "curate-bar";
    bar.innerHTML = `
      <span class="curate-bar-count">Nenhuma selecionada</span>
      <button type="button" class="btn-curate-delete" disabled>&#128465; Excluir selecionadas</button>
      <button type="button" class="btn-curate-close">Concluir</button>
    `;
    bar.querySelector(".btn-curate-delete").onclick = _curationDeleteSelected;
    bar.querySelector(".btn-curate-close").onclick = _exitCurationMode;
    el("timeline").after(bar);
  }
  bar.classList.remove("hidden");
}

function _exitCurationMode() {
  state.curationMode = false;
  state.curationSelected.clear();
  el("timeline").classList.remove("curation-mode");
  el("btn-curate").classList.remove("active");
  document.querySelectorAll(".msg.curate-selected").forEach((d) => d.classList.remove("curate-selected"));
  document.querySelectorAll(".msg-curate-check").forEach((c) => { c.checked = false; });
  const bar = el("curate-bar");
  if (bar) bar.classList.add("hidden");
}

async function _curationDeleteSelected() {
  if (state.curationSelected.size === 0) return;
  const ids = Array.from(state.curationSelected);
  const threadId = state.activeThreadId;
  if (!threadId) return;
  try {
    const res = await fetch(`/api/threads/${threadId}/messages`, {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message_ids: ids }),
    });
    if (!res.ok) throw new Error(await res.text());
    // O WS messages_deleted vai remover as divs; limpa seleção localmente
    state.curationSelected.clear();
    _updateCurateBar();
  } catch (err) {
    console.error("Erro ao excluir mensagens:", err);
  }
}

function _curationInlineEdit(msgId, div) {
  // Evita dupla edição
  if (div.querySelector(".curate-inline-wrap")) return;
  const contentEl = div.querySelector(".content");
  if (!contentEl) return;
  const original = div._msgContent || contentEl.textContent;
  const wrap = document.createElement("div");
  wrap.className = "curate-inline-wrap";
  wrap.innerHTML = `
    <textarea class="curate-inline-ta" rows="3">${esc(original)}</textarea>
    <div class="curate-inline-actions">
      <button type="button" class="btn-curate-save">Salvar</button>
      <button type="button" class="btn-curate-cancel-inline">Cancelar</button>
    </div>
  `;
  contentEl.after(wrap);
  const ta = wrap.querySelector(".curate-inline-ta");
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);

  wrap.querySelector(".btn-curate-cancel-inline").onclick = () => wrap.remove();
  wrap.querySelector(".btn-curate-save").onclick = async () => {
    const newContent = ta.value.trim();
    if (!newContent) return;
    wrap.querySelector(".btn-curate-save").disabled = true;
    try {
      const res = await fetch(`/api/messages/${msgId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: newContent, curation: true }),
      });
      if (!res.ok) throw new Error(await res.text());
      // O WS message_content_updated vai atualizar o div; remove o inline
      wrap.remove();
    } catch (err) {
      console.error("Erro ao salvar edição de curadoria:", err);
      wrap.querySelector(".btn-curate-save").disabled = false;
    }
  };
}

function _attachStopButton(div, msg) {
  const head = div.querySelector(".msg-head");
  if (!head) return;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "msg-stop-btn";
  btn.title = "Parar agentes";
  btn.innerHTML = "&#9632;"; // ■ stop square
  btn.onclick = async () => {
    btn.disabled = true;

    // Para imediatamente na UI — não espera resposta do servidor
    Array.from(state.activeSessions.keys()).forEach((key) => {
      const colonIdx = key.indexOf(":");
      const agentCode = key.slice(0, colonIdx);
      const tid = parseInt(key.slice(colonIdx + 1));
      if (tid === msg.thread_id) {
        state.activeSessions.delete(key);
        hideTyping(agentCode, tid);
      }
    });
    _renderActiveAgents();

    try {
      await fetch("/api/stop-dispatch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ thread_id: msg.thread_id }),
      });
    } catch (_) { /* silently ignore */ }

    btn.remove();
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "msg-edit-btn";
    editBtn.title = "Editar mensagem";
    editBtn.innerHTML = "&#9998;"; // ✎ pencil
    editBtn.onclick = () => _enterEditMode(msg.id, div, div._msgContent || msg.content);
    head.appendChild(editBtn);
  };
  head.appendChild(btn);
}

function _promoteLastHumanMsg(div, msg) {
  // Remove botão do anterior, coloca no novo
  if (state.lastHumanMsgDiv) {
    state.lastHumanMsgDiv.querySelector(".msg-stop-btn")?.remove();
    state.lastHumanMsgDiv.querySelector(".msg-edit-btn")?.remove();
  }
  state.lastHumanMsgDiv = div;
  if (div && msg) _attachStopButton(div, msg);
}

function appendMessage(msg) {
  // Notas ocultas tambem encerram o indicador de digitacao.
  hideTyping(msg.sender_agent_code, msg.thread_id);
  if (isHidden(msg)) return;
  const belongsToView = msg.thread_id === state.activeThreadId;
  if (!belongsToView) return;
  const timeline = el("timeline");
  const div = renderMessage(msg);
  timeline.appendChild(div);
  if (msg.sender_type === "human") _promoteLastHumanMsg(div, msg);
  // new_message chega via NOTIFY (Postgres), typing_stop via broadcast direto (mais rapido);
  // se chegarem fora de ordem, os pontinhos ficam por ultimo ate o typing_stop explicito.
  moveTypingIndicatorsToEnd(timeline, msg.thread_id);
  timeline.scrollTop = timeline.scrollHeight;
}

function renderTimeline(messages) {
  const timeline = el("timeline");
  // Remove so os nos da timeline; state.typing continua alimentando o painel lateral.
  state.typing.forEach((div, key) => {
    if (div && div.parentNode) div.parentNode.removeChild(div);
    state.typing.set(key, null); // limpa o no DOM, mantem o tracking
  });
  timeline.innerHTML = "";
  state.lastHumanMsgDiv = null;
  const visible = messages.filter((m) => !isHidden(m));
  const rendered = visible.map((m) => { const d = renderMessage(m); timeline.appendChild(d); return { d, m }; });
  state.oldestMsgId = visible.length > 0 ? visible[0].id : null;
  // Botão de stop/edit sempre no último msg humano visível
  const lastHuman = rendered.slice().reverse().find(({ m }) => m.sender_type === "human");
  if (lastHuman) _promoteLastHumanMsg(lastHuman.d, lastHuman.m);
  // Recria os divs de "digitando" para agentes que estao nesta thread especificamente.
  // Coleta primeiro, aplica depois — evita modificar o Map durante o forEach.
  const toRecreate = [];
  state.typing.forEach((_, key) => {
    const colonIdx = key.indexOf(":");
    const tid = parseInt(key.slice(colonIdx + 1));
    if (tid === state.activeThreadId) toRecreate.push(key);
  });
  toRecreate.forEach((key) => {
    state.typing.delete(key);
    const colonIdx = key.indexOf(":");
    const code = key.slice(0, colonIdx);
    const tid = parseInt(key.slice(colonIdx + 1));
    if (state.activeSessions.has(key)) {
      showSession(code, tid);
    } else {
      showTyping(code, tid);
    }
  });
  timeline.scrollTop = timeline.scrollHeight;
}

// --------------------------------------------------------------- typing --

function typingKey(agentCode, threadId) {
  return `${agentCode}:${threadId}`;
}

const _FUNNY_GERUNDS = [
  "pensamentando...", "perambulando...", "janelando...", "particulando...",
  "ejetando...", "apartando...", "zoando...", "amplexando...", "sonhando...",
  "pixelizando...", "rivotrilando...", "piscinando...", "viajando...", "gargarejando...",
  "angariando...", "encabeçando...", "atolando...", "odiando...", "arruinando...",
  "derrubando...", "gravetando...", "madeirando...", "luziando...", "zombetando...",
  "furiando...", "osculando...", "saltitando...", "draculando...", "sugando...",
  "sentando...", "quicando...", "putando...", "betizando...", "acrobaciando...",
  "neuralizando...", "turbinando...", "frescurando...", "cafeinando...", "despentelhando...",
  "espiralando...", "trambolhando...", "escorregando...", "bolhando...", "futicando...",
  "estourando...", "capotando...", "deslizando...", "tropicando...", "catucando...",
  "meditando...", "divagando...", "enrolando...", "lambendo...", "mamuteando...",
  "farofando...", "nauticando...", "borbulhando...", "espirrando...", "roncando...",
  "portunholando...", "descabelando...", "alucineando...", "debugando...",
  "desparafusando...", "martelando...", "escafedendo...", "procrastinando...",
  "sambando...", "piramidando...", "fantasiando...", "astronautando...", "firulando...",
  "babando...", "bolsonarando...", "lulando...", "floqueiando...", "jubilando...",
  "capivarizando...", "onçando...", "tucunarando...", "tapiocando...", "despenteando...",
  "trocando...", "quebrando...", "desencaffeinando...", "glitchando...", "fdpzando...",
  "resetando...", "carregando...", "piscando...", "fritando...", "deturpando...",
];

function _randomGerund() {
  return _FUNNY_GERUNDS[Math.floor(Math.random() * _FUNNY_GERUNDS.length)];
}

let _activeWordInterval = null;

function _startWordRotation() {
  if (_activeWordInterval) return;
  _activeWordInterval = setInterval(() => {
    document.querySelectorAll(".active-agent-thread").forEach((node) => {
      node.textContent = _randomGerund();
    });
  }, 8000);
}

function _stopWordRotation() {
  if (_activeWordInterval) { clearInterval(_activeWordInterval); _activeWordInterval = null; }
}

function _renderActiveAgents() {
  window.HubGraph?.redraw();
  const section = el("active-agents-section");
  const list = el("active-agents-list");
  list.innerHTML = "";
  const seen = new Map(); // agentCode -> threadId
  state.activeSessions.forEach((_, key) => {
    const colonIdx = key.indexOf(":");
    const code = key.slice(0, colonIdx);
    const tid = parseInt(key.slice(colonIdx + 1));
    if (!seen.has(code)) seen.set(code, tid);
  });
  if (seen.size === 0) { section.style.display = "none"; _stopWordRotation(); return; }
  section.style.display = "";
  seen.forEach((threadId, code) => {
    const color = agentColor(code);
    const thread = state.threadsById.get(threadId);
    const threadLabel = thread ? thread.title : `conversa #${threadId}`;
    const item = document.createElement("div");
    item.className = "active-agent-item";
    item.title = `Ir para: ${threadLabel}`;
    item.innerHTML = `
      <span class="active-agent-dot" style="background:${esc(color)}"></span>
      <span class="active-agent-info">
        <span class="active-agent-name">${esc(agentDisplayName(code))}</span>
        <span class="active-agent-thread">${esc(_randomGerund())}</span>
      </span>
    `;
    item.onclick = () => selectThread(threadId, threadLabel);
    list.appendChild(item);
  });
  _startWordRotation();
}

function showTyping(agentCode, threadId) {
  const key = typingKey(agentCode, threadId);
  // Só pula se já há um div vivo no DOM — null significa "agente rastreado mas sem div".
  const existing = state.typing.get(key);
  if (existing && existing.parentNode) return;

  const color = agentColor(agentCode);
  const belongsToView = threadId === state.activeThreadId;

  state.typing.set(key, null);

  if (!belongsToView) return;

  const div = document.createElement("div");
  div.className = "msg from-agent typing-msg";
  div.style.borderColor = color;
  div.dataset.threadId = String(threadId);
  div.innerHTML = `
    <div class="msg-head"><span class="sender" style="color:${esc(color)}">${esc(agentDisplayName(agentCode))}</span></div>
    <div class="typing-indicator"><span class="dot"></span><span class="dot"></span><span class="dot"></span></div>
    <div class="agent-activity-log"></div>
  `;
  const timeline = el("timeline");
  timeline.appendChild(div);
  timeline.scrollTop = timeline.scrollHeight;
  state.typing.set(key, div);
}

// Painel de atividade dos agentes: fechado por padrao, a preferencia fica no navegador.
const _ACTIVITY_KEY = "hubyo_activity_open";
try { document.body.classList.toggle("activity-open", localStorage.getItem(_ACTIVITY_KEY) === "1"); } catch {}
el("timeline").addEventListener("click", (e) => {
  if (!e.target.closest(".activity-toggle")) return;
  const open = document.body.classList.toggle("activity-open");
  try { localStorage.setItem(_ACTIVITY_KEY, open ? "1" : "0"); } catch {}
  if (open) document.querySelectorAll(".agent-activity-log").forEach((log) => { log.scrollTop = log.scrollHeight; });
});

function showSession(agentCode, threadId) {
  const key = typingKey(agentCode, threadId);
  // Só pula se já há um div vivo no DOM — null significa "agente rastreado mas sem div".
  const existing = state.typing.get(key);
  if (existing && existing.parentNode) return;

  const color = agentColor(agentCode);
  const belongsToView = threadId === state.activeThreadId;

  state.typing.set(key, null);

  if (!belongsToView) return;

  const div = document.createElement("div");
  div.className = "msg from-agent session-activity-msg";
  div.style.borderColor = color;
  div.dataset.threadId = String(threadId);
  div.innerHTML = `
    <div class="msg-head">
      <span class="sender" style="color:${esc(color)}">${esc(agentDisplayName(agentCode))}</span>
      <span class="session-working-badge"><span class="session-dots"><span></span><span></span><span></span></span></span>
    </div>
    <button type="button" class="activity-toggle" title="Mostrar/ocultar o que o agente está fazendo">
      <svg viewBox="0 0 24 12" width="11" height="6" aria-hidden="true"><polyline points="2,2 12,10 22,2" /></svg>
    </button>
    <div class="agent-activity-log"></div>
  `;
  const timeline = el("timeline");
  timeline.appendChild(div);
  timeline.scrollTop = timeline.scrollHeight;
  state.typing.set(key, div);
}

function hideTyping(agentCode, threadId) {
  const key = typingKey(agentCode, threadId);
  const el2 = state.typing.get(key);
  if (el2 && el2.parentNode) el2.parentNode.removeChild(el2);
  state.typing.delete(key);
}

function moveTypingIndicatorsToEnd(timeline, threadId) {
  const target = String(threadId);
  state.typing.forEach((div) => {
    if (div && div.dataset && div.dataset.threadId === target) {
      timeline.appendChild(div); // appendChild em no ja existente so move para o final
    }
  });
}

// ------------------------------------------------------------------- WS --

// Rastreia quando cada sessão começou (key -> timestamp ms).
// Usado para detectar sessões travadas que nunca receberam session_stop.
const _sessionStartTs = new Map();

// Sessao sem session_stop ha mais de 10 minutos e considerada travada.
setInterval(() => {
  const now = Date.now();
  const stale = [];
  _sessionStartTs.forEach((ts, key) => {
    if (now - ts > 10 * 60 * 1000) stale.push(key);
  });
  stale.forEach((key) => {
    _sessionStartTs.delete(key);
    state.activeSessions.delete(key);
    const colonIdx = key.indexOf(":");
    hideTyping(key.slice(0, colonIdx), parseInt(key.slice(colonIdx + 1)));
  });
  if (stale.length > 0) _renderActiveAgents();
}, 60_000);

let _wsDelay = 1000;

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/feed`);

  ws.onopen = () => {
    _wsDelay = 1000;
    el("conn-status").textContent = "conectado";
    el("conn-status").className = "status online";
    // Ao reconectar o servidor reenvia as sessoes ativas em "active_sessions".
    state.typing.forEach((div) => {
      if (div && div.parentNode) div.parentNode.removeChild(div);
    });
    state.typing.clear();
    state.activeSessions.clear();
    _sessionStartTs.clear();
    _renderActiveAgents();
  };
  ws.onerror = () => {
    // onclose fires right after onerror — let it handle scheduling the reconnect.
  };
  ws.onclose = () => {
    el("conn-status").textContent = "reconectando...";
    el("conn-status").className = "status offline";
    setTimeout(connectWs, _wsDelay);
    _wsDelay = Math.min(_wsDelay * 2, 30000);
  };
  ws.onmessage = (evt) => {
    const payload = JSON.parse(evt.data);
    if (payload.event === "history") {
      // nao usado: as threads sao abertas por selectThread
      void payload;
    } else if (payload.event === "new_message") {
      const threadId = payload.data.thread_id;
      const msgProject = payload.data.hub_project_id;
      if (state.projectId != null && msgProject != null && msgProject !== state.projectId) {
        return; // conversa de outro projeto
      }
      const isNewThread = !state.knownThreadIds.has(threadId);
      state.knownThreadIds.add(threadId);
      if (isNewThread) {
        // Thread nova: abre direto com a mensagem recebida (as respostas chegam depois pelo WS).
        const newTitle = payload.data.thread_title || "Nova conversa";
        state.activeThreadId = threadId;
        _setReplyContext(threadId, newTitle);
        el("chat-title").textContent = newTitle;
        const timeline = el("timeline");
        timeline.innerHTML = "";
        state.typing.clear();
        appendMessage(payload.data);
        loadThreads();
      } else {
        appendMessage(payload.data);
        loadThreads();
      }
    } else if (payload.event === "typing_start") {
      showTyping(payload.agent_code, payload.thread_id);
    } else if (payload.event === "agent_activity") {
      const key = typingKey(payload.agent_code, payload.thread_id);
      const typingDiv = state.typing.get(key);
      if (typingDiv) {
        const log = typingDiv.querySelector(".agent-activity-log");
        if (log) {
          const line = document.createElement("div");
          line.className = "activity-line";
          line.textContent = payload.text;
          log.appendChild(line);
          log.scrollTop = log.scrollHeight;
          el("timeline").scrollTop = el("timeline").scrollHeight;
        }
      }
    } else if (payload.event === "message_updated") {
      const div = document.querySelector(`[data-msg-id="${payload.id}"]`);
      if (div && payload.technical_detail) _injectDetailToggle(div, payload.technical_detail);
    } else if (payload.event === "message_content_updated") {
      const div = document.querySelector(`[data-msg-id="${payload.id}"]`);
      if (div) {
        const contentEl = div.querySelector(".content");
        if (contentEl) _renderContent(contentEl, payload.content);
        div._msgContent = payload.content;
        if (payload.all_targets && payload.all_targets.length > 0) {
          const targetEl = div.querySelector(".target");
          if (targetEl) targetEl.textContent = `→ ${payload.all_targets.map(agentDisplayName).join(", ")}`;
        }
      }
    } else if (payload.event === "thread_truncated") {
      // Edição: remove mensagens posteriores, atualiza bolha editada, reanexa botões.
      const timeline = el("timeline");
      const afterId = payload.after_msg_id;
      timeline.querySelectorAll("[data-msg-id]").forEach((div) => {
        if (parseInt(div.dataset.msgId) > afterId) div.remove();
      });
      // Limpa indicadores de sessão/typing desta thread (agentes foram parados)
      const keysToDelete = [];
      state.typing.forEach((typingDiv, key) => {
        const colonIdx = key.indexOf(":");
        const tid = parseInt(key.slice(colonIdx + 1));
        if (tid === payload.thread_id) {
          if (typingDiv && typingDiv.parentNode) typingDiv.parentNode.removeChild(typingDiv);
          keysToDelete.push(key);
        }
      });
      keysToDelete.forEach((k) => { state.typing.delete(k); state.activeSessions.delete(k); });
      _renderActiveAgents();
      // Atualiza a bolha editada
      const editedDiv = timeline.querySelector(`[data-msg-id="${afterId}"]`);
      if (editedDiv) {
        if (payload.content) {
          const contentEl = editedDiv.querySelector(".content");
          if (contentEl) _renderContent(contentEl, payload.content);
          editedDiv._msgContent = payload.content;
        }
        if (payload.all_targets && payload.all_targets.length > 0) {
          const targetEl = editedDiv.querySelector(".target");
          if (targetEl) targetEl.textContent = `→ ${payload.all_targets.map(agentDisplayName).join(", ")}`;
        }
        // Remove botões existentes e reanexar o correto
        editedDiv.querySelector(".msg-stop-btn")?.remove();
        editedDiv.querySelector(".msg-edit-btn")?.remove();
        const minMsg = { id: afterId, thread_id: payload.thread_id, content: editedDiv._msgContent || "" };
        if (payload.dispatching) {
          // Novo dispatch pendente: botão de stop
          state.lastHumanMsgDiv = null;
          _promoteLastHumanMsg(editedDiv, minMsg);
        } else {
          // Sem dispatch: botão de editar
          state.lastHumanMsgDiv = editedDiv;
          const eb = document.createElement("button");
          eb.type = "button"; eb.className = "msg-edit-btn"; eb.title = "Editar mensagem";
          eb.innerHTML = "&#9998;";
          eb.onclick = () => _enterEditMode(afterId, editedDiv, editedDiv._msgContent || "");
          editedDiv.querySelector(".msg-head")?.appendChild(eb);
        }
      }
    } else if (payload.event === "messages_deleted") {
      if (payload.thread_id === state.activeThreadId) {
        (payload.message_ids || []).forEach((id) => {
          document.querySelector(`[data-msg-id="${id}"]`)?.remove();
          state.curationSelected.delete(id);
        });
        _updateCurateBar();
        // Reajusta lastHumanMsgDiv se foi deletado
        const timeline = el("timeline");
        const humanDivs = Array.from(timeline.querySelectorAll(".from-human[data-msg-id]"));
        const newLast = humanDivs[humanDivs.length - 1] || null;
        if (newLast !== state.lastHumanMsgDiv) {
          state.lastHumanMsgDiv?.querySelector(".msg-stop-btn")?.remove();
          state.lastHumanMsgDiv?.querySelector(".msg-edit-btn")?.remove();
          state.lastHumanMsgDiv = newLast;
        }
      }
    } else if (payload.event === "typing_stop") {
      hideTyping(payload.agent_code, payload.thread_id);
    } else if (payload.event === "session_start") {
      const key = typingKey(payload.agent_code, payload.thread_id);
      // Limpa o indicador de uma sessao anterior que nao foi encerrada.
      if (state.typing.has(key)) {
        const oldDiv = state.typing.get(key);
        if (oldDiv && oldDiv.parentNode) oldDiv.parentNode.removeChild(oldDiv);
        state.typing.delete(key);
      }
      _sessionStartTs.set(key, Date.now());
      state.activeSessions.set(key, true);
      _renderActiveAgents();
      showSession(payload.agent_code, payload.thread_id);
    } else if (payload.event === "session_stop") {
      const key = typingKey(payload.agent_code, payload.thread_id);
      _sessionStartTs.delete(key);
      state.activeSessions.delete(key);
      _renderActiveAgents();
      hideTyping(payload.agent_code, payload.thread_id);
    } else if (payload.event === "active_sessions") {
      // Enviado pelo servidor ao (re)conectar.
      state.activeSessions.clear();
      (payload.data || []).forEach(({ agent_code, thread_id }) => {
        const k = typingKey(agent_code, thread_id);
        // Evita que state.typing[k]=null (residuo de renderTimeline) bloqueie showSession.
        if (state.typing.has(k) && !state.typing.get(k)?.parentNode) {
          state.typing.delete(k);
        }
        state.activeSessions.set(k, true);
        showSession(agent_code, thread_id);
      });
      _renderActiveAgents();
    }
  };
}

// --------------------------------------------------------------- threads --

async function loadThreads() {
  const res = await fetch("/api/threads" + projectQS());
  const threads = await res.json(); // ja vem do backend ordenado por updated_at DESC
  threads.forEach((t) => state.knownThreadIds.add(t.id));
  state.threadOrder = [];
  state.threadsById = new Map(threads.map((t) => [t.id, t]));

  const list = el("thread-list");
  list.innerHTML = "";

  // Botao "+ Novo Chat" fica destacado quando nenhuma thread esta aberta
  el("btn-new-chat").classList.toggle("active", state.activeThreadId === null);

  const byCategory = new Map();
  threads.forEach((t) => {
    const cat = t.category || "Geral";
    if (!byCategory.has(cat)) byCategory.set(cat, []);
    byCategory.get(cat).push(t);
  });

  // categorias ordenadas pela conversa mais recente
  const categoriesByRecency = [...byCategory.keys()].sort((a, b) => {
    const aTime = new Date(byCategory.get(a)[0].updated_at).getTime();
    const bTime = new Date(byCategory.get(b)[0].updated_at).getTime();
    return bTime - aTime;
  });

  categoriesByRecency.forEach((cat) => {
    const header = document.createElement("div");
    header.className = "thread-category";
    header.textContent = cat;
    list.appendChild(header);

    byCategory.get(cat).forEach((t) => {
      state.threadOrder.push(t.id);
      const item = document.createElement("div");
      item.className = `thread-item ${state.activeThreadId === t.id ? "active" : ""}`;
      item.innerHTML = `
        <div class="thread-item-title">${esc(t.title)} <span class="thread-status">${esc(t.status)}</span></div>
        <div class="thread-item-date">${fmtTime(t.created_at)}</div>
      `;
      item.onclick = () => selectThread(t.id, t.title);
      item.oncontextmenu = (evt) => showThreadContextMenu(evt, t.id, t.title);
      list.appendChild(item);
    });
  });  window.HubGraph?.refresh();
}

function hideThreadContextMenu() {
  const menu = el("thread-context-menu");
  if (menu) menu.remove();
}

function showThreadContextMenu(evt, threadId, title) {
  evt.preventDefault();
  hideThreadContextMenu();
  const menu = document.createElement("div");
  menu.id = "thread-context-menu";
  menu.className = "context-menu";
  menu.style.left = `${evt.clientX}px`;
  menu.style.top = `${evt.clientY}px`;
  menu.innerHTML = `
    <div class="context-menu-item" data-action="rename">Renomear</div>
    <div class="context-menu-item danger" data-action="delete">Excluir conversa</div>
  `;
  menu.querySelector("[data-action=rename]").onclick = () => {
    hideThreadContextMenu();
    showRenameModal(threadId, title);
  };
  menu.querySelector("[data-action=delete]").onclick = () => {
    hideThreadContextMenu();
    deleteThread(threadId, title);
  };
  document.body.appendChild(menu);
}

function showRenameModal(threadId, currentTitle) {
  const input = el("rename-input");
  input.value = currentTitle;
  el("rename-modal").classList.remove("hidden");
  input.focus();
  input.select();

  const ok = el("rename-ok");
  const cancel = el("rename-cancel");

  const finish = () => {
    el("rename-modal").classList.add("hidden");
    ok.onclick = null;
    cancel.onclick = null;
    input.onkeydown = null;
  };

  const save = async () => {
    const title = input.value.trim();
    if (!title) return;
    await fetch(`/api/threads/${threadId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    });
    finish();
    // Atualiza o titulo visivelmente sem precisar recarregar tudo
    if (state.activeThreadId === threadId) {
      el("chat-title").textContent = title;
      _setReplyContext(threadId, title);
    }
    state.threadsById.set(threadId, { ...(state.threadsById.get(threadId) || {}), title });
    await loadThreads();
  };

  ok.onclick = save;
  cancel.onclick = finish;
  input.onkeydown = (e) => {
    if (e.key === "Enter") save();
    if (e.key === "Escape") finish();
  };
}

document.addEventListener("click", hideThreadContextMenu);
document.addEventListener("scroll", hideThreadContextMenu, true);

// -------------------------------------------------------- confirmacao custom --

function showConfirm(message, okLabel = "Excluir") {
  return new Promise((resolve) => {
    el("confirm-message").textContent = message;
    el("confirm-ok").textContent = okLabel;
    el("confirm-modal").classList.remove("hidden");
    const close = (result) => {
      el("confirm-modal").classList.add("hidden");
      resolve(result);
    };
    el("confirm-ok").onclick = () => close(true);
    el("confirm-cancel").onclick = () => close(false);
  });
}

async function deleteThread(threadId, title) {
  const ok = await showConfirm(`Excluir a conversa "${title}"? Todas as mensagens dela serão apagadas e isso não pode ser desfeito.`);
  if (!ok) return;
  // conversa vizinha que sera aberta depois da exclusao
  const idx = state.threadOrder.indexOf(threadId);
  const nextId = idx === -1 ? null : (state.threadOrder[idx + 1] ?? state.threadOrder[idx - 1] ?? null);
  const nextTitle = nextId !== null ? state.threadsById.get(nextId)?.title : null;

  await fetch(`/api/threads/${threadId}`, { method: "DELETE" });
  state.knownThreadIds.delete(threadId);
  if (state.activeThreadId === threadId) {
    await selectThread(nextId, nextTitle);
  } else {
    await loadThreads();
  }
}

function _setReplyContext(threadId, title) {
  const label = el("reply-context-label");
  const bar = el("reply-context");
  if (threadId !== null && title) {
    label.textContent = `↩ ${title}`;
    bar.classList.add("thread-active");
  } else {
    label.textContent = "Nova conversa — use @ para direcionar";
    bar.classList.remove("thread-active");
  }
}

// Contador de navegacao: so a ultima selectThread renderiza.
let _navSeq = 0;

async function selectThread(threadId, title) {
  if (state.curationMode) _exitCurationMode();
  cancelReply();
  const seq = ++_navSeq;
  state.activeThreadId = threadId;
  state.oldestMsgId = null;
  _setReplyContext(threadId, title);
  el("chat-title").textContent = threadId === null ? "Novo Chat" : title;
  await loadThreads();
  if (seq !== _navSeq) return; // outra navegacao aconteceu enquanto esperavamos
  if (threadId === null) {
    // Modo "novo chat": timeline vazia, usuario digita e inicia uma thread nova
    const timeline = el("timeline");
    state.typing.clear();
    timeline.innerHTML = "";
  } else {
    const res = await fetch(`/api/threads/${threadId}`);
    if (seq !== _navSeq) return; // chegou resposta de thread obsoleta
    const thread = await res.json();
    renderTimeline(thread.messages);
    if (thread.has_more) _prependLoadMoreBtn(threadId);
  }
}

function _prependLoadMoreBtn(threadId) {
  const timeline = el("timeline");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn-load-more";
  btn.textContent = "Carregar mensagens anteriores";
  btn.onclick = async () => {
    btn.remove();
    const qs = `before_id=${state.oldestMsgId}&limit=50`;
    const res = await fetch(`/api/threads/${threadId}/messages?${qs}`);
    const { messages, has_more } = await res.json();
    renderTimelinePrepend(messages, has_more, threadId);
  };
  timeline.insertBefore(btn, timeline.firstChild);
}

function renderTimelinePrepend(messages, hasMore, threadId) {
  const timeline = el("timeline");
  const prevHeight = timeline.scrollHeight;
  const visible = messages.filter((m) => !isHidden(m));
  const anchor = timeline.firstChild;
  visible.forEach((m) => timeline.insertBefore(renderMessage(m), anchor));
  if (visible.length > 0) state.oldestMsgId = visible[0].id;
  // Mantém o scroll na mesma mensagem (não salta para o topo)
  timeline.scrollTop = timeline.scrollHeight - prevHeight;
  if (hasMore) _prependLoadMoreBtn(threadId);
}

// ------------------------------------------------------- paineis redimensionaveis --

function makeResizable(handle, onDrag) {
  const cursor = handle.classList.contains("resizer-vertical") ? "col-resize" : "row-resize";
  let dragging = false;
  handle.addEventListener("mousedown", (e) => {
    dragging = true;
    handle.classList.add("dragging");
    document.body.classList.add("resizing");
    document.body.style.cursor = cursor;
    e.preventDefault();
  });
  document.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    onDrag(e);
  });
  document.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("dragging");
    document.body.classList.remove("resizing");
    document.body.style.cursor = "";
  });
}

makeResizable(el("sidebar-resizer"), (e) => {
  const layoutRect = el("layout").getBoundingClientRect();
  const min = 220;
  const max = layoutRect.width * 0.5;
  const width = Math.min(Math.max(e.clientX - layoutRect.left, min), max);
  el("sidebar").style.width = `${width}px`;
});

makeResizable(el("message-resizer"), (e) => {
  const chatRect = el("chat").getBoundingClientRect();
  const min = 68;
  const max = window.innerHeight * 0.5;
  const height = Math.min(Math.max(chatRect.bottom - e.clientY, min), max);
  el("human-message-form").style.height = `${height}px`;
});

// --------------------------------------------------------- envio do humano --

const messageInput = el("human-message-input");
const mentionDropdown = el("mention-dropdown");
const messageHighlight = el("message-highlight");

// Historico de mensagens enviadas, navegavel com as setas, salvo no localStorage.
const _HISTORY_KEY = "hubyo_input_history";
const _HISTORY_MAX = 200;
const _inputHistory = (() => {
  try { return JSON.parse(localStorage.getItem(_HISTORY_KEY) || "[]"); } catch { return []; }
})();
let _historyIdx = -1;   // -1 = rascunho atual
let _historyDraft = ""; // salva o texto em edição quando começa a navegar

function _saveHistory() {
  try { localStorage.setItem(_HISTORY_KEY, JSON.stringify(_inputHistory.slice(-_HISTORY_MAX))); } catch {}
}

function _setInputValue(val) {
  messageInput.value = val;
  setTimeout(() => { updateMessageHighlight(); autoGrowTextarea(); }, 0);
  messageInput.selectionStart = messageInput.selectionEnd = val.length;
}

messageInput.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && state.editingMsgId !== null) {
    e.preventDefault();
    _cancelEditMode();
    return;
  }
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    el("human-message-form").requestSubmit();
    return;
  }

  if (e.key === "ArrowUp" || e.key === "ArrowDown") {
    if (_inputHistory.length === 0) return;
    const val = messageInput.value;
    const sel = messageInput.selectionStart;

    if (e.key === "ArrowUp") {
      // Só navega se o cursor já estiver na posição 0 (sem linha acima, real ou visual).
      if (sel !== 0) return;
      if (_historyIdx === -1) _historyDraft = val; // salva rascunho
      if (_historyIdx < _inputHistory.length - 1) {
        _historyIdx++;
        e.preventDefault();
        _setInputValue(_inputHistory[_inputHistory.length - 1 - _historyIdx]);
      }
    } else {
      // Só navega se o cursor já estiver no final do texto (sem linha abaixo, real ou visual).
      if (sel !== val.length) return;
      if (_historyIdx > 0) {
        _historyIdx--;
        e.preventDefault();
        _setInputValue(_inputHistory[_inputHistory.length - 1 - _historyIdx]);
      } else if (_historyIdx === 0) {
        _historyIdx = -1;
        e.preventDefault();
        _setInputValue(_historyDraft);
      }
    }
  }
});

function escapeHtml(str) {
  return str.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// "@todos" chama todos os agentes (mesmo token de server/web_app.py).
const ALL_AGENTS_NAME = "todos";

// O textarea fica transparente; este espelho por baixo mostra o texto com as @mencoes coloridas.
function updateMessageHighlight() {
  const text = messageInput.value;
  const lower = text.toLowerCase();
  const ranges = [];
  const names = [...state.agents.map((a) => a.display_name), ALL_AGENTS_NAME];
  names.forEach((name) => {
    const needle = `@${name}`.toLowerCase();
    let from = 0;
    while (true) {
      const found = lower.indexOf(needle, from);
      if (found === -1) break;
      ranges.push([found, found + needle.length]);
      from = found + needle.length;
    }
  });
  ranges.sort((a, b) => a[0] - b[0]);

  let html = "";
  let cursor = 0;
  ranges.forEach(([start, end]) => {
    if (start < cursor) return; // sobreposicao (nomes um prefixo do outro) - ignora
    html += escapeHtml(text.slice(cursor, start));
    html += `<span class="mention-highlight-tag">${escapeHtml(text.slice(start, end))}</span>`;
    cursor = end;
  });
  html += escapeHtml(text.slice(cursor));
  messageHighlight.innerHTML = html;
}

messageInput.addEventListener("scroll", () => {
  messageHighlight.scrollTop = messageInput.scrollTop;
});

// Tudo depois do ultimo "@": o nome do agente pode ter espaco.
const MENTION_FRAGMENT_RE = /@([^@]*)$/;

function currentMentionFragment() {
  const pos = messageInput.selectionStart;
  const uptoCursor = messageInput.value.slice(0, pos);
  const match = uptoCursor.match(MENTION_FRAGMENT_RE);
  return match ? match[1] : null;
}

function updateMentionDropdown() {
  const fragment = currentMentionFragment();
  if (fragment === null) {
    mentionDropdown.classList.add("hidden");
    mentionDropdown.innerHTML = "";
    return;
  }
  const fragmentLower = fragment.toLowerCase();
  const matches = projectAgents().filter((a) => a.display_name.toLowerCase().startsWith(fragmentLower));
  const showAll = ALL_AGENTS_NAME.startsWith(fragmentLower);

  if (matches.length === 0 && !showAll) {
    mentionDropdown.classList.add("hidden");
    mentionDropdown.innerHTML = "";
    return;
  }
  const allItem = showAll
    ? `<div class="mention-item" data-name="${ALL_AGENTS_NAME}">${ALL_AGENTS_NAME} <span class="mention-code">(todos os agentes)</span></div>`
    : "";
  mentionDropdown.innerHTML =
    allItem +
    matches
      .map((a) => `<div class="mention-item" data-name="${a.display_name}">${a.display_name} <span class="mention-code">(${a.code})</span></div>`)
      .join("");
  mentionDropdown.classList.remove("hidden");
}

function autoGrowTextarea() {
  messageInput.style.height = "auto";
  messageInput.style.height = Math.min(messageInput.scrollHeight, 200) + "px";
}

messageInput.addEventListener("input", () => {
  updateMentionDropdown();
  updateMessageHighlight();
  autoGrowTextarea();
});
messageInput.addEventListener("click", updateMentionDropdown);
messageInput.addEventListener("scroll", () => { messageHighlight.scrollTop = messageInput.scrollTop; });
messageInput.addEventListener("blur", () => {
  // pequeno atraso pra deixar o clique no item do dropdown registrar antes de sumir.
  setTimeout(() => mentionDropdown.classList.add("hidden"), 150);
});

mentionDropdown.addEventListener("mousedown", (e) => {
  const item = e.target.closest(".mention-item");
  if (!item) return;
  e.preventDefault();
  const name = item.dataset.name;
  const pos = messageInput.selectionStart;
  const val = messageInput.value;
  const uptoCursor = val.slice(0, pos);
  const newUpto = uptoCursor.replace(MENTION_FRAGMENT_RE, `@${name} `);
  messageInput.value = newUpto + val.slice(pos);
  mentionDropdown.classList.add("hidden");
  updateMessageHighlight();
  messageInput.focus();
});

el("btn-new-chat").addEventListener("click", () => selectThread(null));

el("btn-curate").addEventListener("click", () => {
  if (state.curationMode) _exitCurationMode();
  else _enterCurationMode();
});

el("human-message-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const content = messageInput.value.trim();
  if (!content) return;

  // --- Modo edição: atualiza mensagem existente no lugar ---
  if (state.editingMsgId !== null) {
    const msgId = state.editingMsgId;
    const msgDiv = state.editingMsgDiv;
    _cancelEditMode();
    messageInput.value = "";
    messageInput.style.height = "";
    updateMessageHighlight();
    // Atualiza o conteúdo local imediatamente (antes do WS thread_truncated chegar)
    if (msgDiv) {
      const contentEl = msgDiv.querySelector(".content");
      if (contentEl) _renderContent(contentEl, content);
      msgDiv._msgContent = content;
    }
    fetch("/api/messages/" + msgId, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    }).catch(() => {});  // WS thread_truncated faz o resto
    return;
  }

  // --- Modo normal: envia nova mensagem ---
  // Adiciona ao histórico (evita duplicata consecutiva) e persiste no localStorage.
  if (_inputHistory.length === 0 || _inputHistory[_inputHistory.length - 1] !== content) {
    _inputHistory.push(content);
    _saveHistory();
  }
  _historyIdx = -1;
  _historyDraft = "";
  mentionDropdown.classList.add("hidden");
  messageInput.value = "";
  messageInput.style.height = "";
  updateMessageHighlight();

  const body = { content };
  if (state.activeThreadId !== null) body.thread_id = state.activeThreadId;
  else if (state.projectId != null) body.project_id = state.projectId;
  if (state.replyTo && state.activeThreadId !== null) body.reply_to_id = state.replyTo.id;
  cancelReply();
  const res = await fetch("/api/human-message", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const result = await res.json();
  // Thread nova: guarda o id ja, sem esperar o evento do WS.
  if (result.thread_id && state.activeThreadId === null) {
    state.activeThreadId = result.thread_id;
  }
});

// ---------------------------------------------------------------- search --

let searchTimer = null;
el("search-input").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  if (!q) {
    el("search-results").innerHTML = "";
    return;
  }
  searchTimer = setTimeout(() => runSearch(q), 300);
});

async function runSearch(q) {
  const res = await fetch(`/api/search?q=${encodeURIComponent(q)}${projectQS("&")}`);
  const results = await res.json();
  const box = el("search-results");
  box.innerHTML = "";
  results.forEach((r) => {
    const item = document.createElement("div");
    item.className = "search-item";
    item.innerHTML = `<div class="meta">${esc(r.thread_title)} · ${esc(senderLabel(r))} · ${fmtTime(r.created_at)}</div>${esc(r.content.slice(0, 140))}`;
    item.onclick = () => selectThread(r.thread_id, r.thread_title);
    box.appendChild(item);
  });
  if (results.length === 0) {
    box.innerHTML = '<div class="search-item">Nada encontrado na memória.</div>';
  }
}

function accessLabel(access) {
  return access === "rw" ? "Escrita" : "Leitura";
}

// --------------------------------------------------------- config selects --

function refreshAgentSelects() {
  const accSelect = el("acc-agent");
  accSelect.innerHTML = "";
  state.agents.forEach((a) => {
    const opt = document.createElement("option");
    opt.value = a.code;
    opt.textContent = a.display_name;
    accSelect.appendChild(opt);
  });
}

function refreshProfileSelect() {
  const sel = el("a-profile");
  const current = sel.value;
  sel.innerHTML = '<option value=""> - </option>';
  state.profiles.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.name;
    sel.appendChild(opt);
  });
  if (current) sel.value = current;
}

function refreshProjectSelect() {
  // Projeto -> camadas do projeto.
  const hub = el("acc-hub-project");
  const keep = hub.value;
  hub.innerHTML = state.hubProjects.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("");
  if (keep && state.hubProjects.some((p) => String(p.id) === keep)) hub.value = keep;
  else if (state.projectId != null) hub.value = String(state.projectId);
  refreshLayerSelect();
}

function refreshLayerSelect() {
  const hubId = parseInt(el("acc-hub-project").value);
  const sel = el("acc-project");
  sel.innerHTML = "";
  state.projects
    .filter((p) => Number.isNaN(hubId) || p.hub_project_id === hubId)
    .forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.code;
      opt.textContent = p.display_name;
      sel.appendChild(opt);
    });
}

// --------------------------------------------------------- providers tab --

function filterProviderDropdown(providers) {
  const sel = el("a-provider");
  if (!sel) return;
  const current = sel.value;
  sel.innerHTML = providers.map((p) => {
    const label = p.enabled ? p.label : `${p.label} (não configurado)`;
    return `<option value="${p.provider}">${label}</option>`;
  }).join("");
  if (current) sel.value = current;
}

// ------------------------------------------------------------------ diagnostic

function _authMethodLabel(m) {
  return { oauth: "OAuth (Claude Code)", oauth_token: "OAuth Token (expira em ~1h)", api_key: "API Key", none: "Nenhuma" }[m] || m;
}

function _renderDiagnostic(r) {
  const cls  = r.ok ? "diag-ok" : "diag-fail";
  const icon = r.ok ? "✓" : "✗";

  const rows = [];
  if (r.transport)      rows.push(["Transport", r.transport.toUpperCase()]);
  if (r.auth_method)    rows.push(["Autenticação", _authMethodLabel(r.auth_method)]);
  if (r.latency_ms != null) rows.push(["Latência", `${r.latency_ms} ms`]);
  if (r.cli_version)    rows.push(["Versão CLI", r.cli_version]);
  if (r.cli_path_used)  rows.push(["CLI Path", `<code>${r.cli_path_used}</code>`]);
  if (r.api_version)    rows.push(["Versão API", r.api_version]);
  if (r.model_used)     rows.push(["Modelo testado", r.model_used]);
  if (!r.ok && r.error_code && r.error_code !== "UNKNOWN") rows.push(["Código de erro", `<code>${r.error_code}</code>`]);

  const tableHtml = rows.length
    ? `<table class="diag-table">${rows.map(([k, v]) =>
        `<tr><td class="diag-key">${k}</td><td class="diag-val">${v}</td></tr>`).join("")}</table>`
    : "";

  const modelsHtml = r.models_available?.length
    ? `<div class="diag-models">Modelos disponíveis: ${r.models_available.join(", ")}</div>`
    : "";

  const suggestionHtml = r.suggestion
    ? `<div class="diag-suggestion">💡 ${r.suggestion}</div>`
    : "";

  const techHtml = r.technical_detail
    ? `<details class="diag-tech"><summary>Detalhes técnicos</summary><pre>${r.technical_detail}</pre></details>`
    : "";

  return `<div class="diag-panel ${cls}">
    <div class="diag-message">${icon} ${r.message}</div>
    ${tableHtml}${modelsHtml}${suggestionHtml}${techHtml}
  </div>`;
}

function _providerCard(p) {
  const bodyHidden = !p.enabled && !p.always_enabled;
  const statusText = p.provider === "anthropic"
    ? (p.auth_method === "oauth"    ? "autenticado via Claude Code ✓"
     : p.auth_method === "api_key"  ? "autenticado via API Key ✓"
     :                                "sem autenticação")
    : p.enabled && p.has_key  ? "configurado ✓"
    : p.enabled && p.needs_key ? "⚠ sem API Key"
    : "";
  const statusCls = statusText.includes("✓") ? "ok" : statusText.includes("⚠") ? "err" : "";
  const checkHtml = `<input type="checkbox" class="prov-checkbox" ${p.enabled ? "checked" : ""} />`;

  const installCmdsHtml = p.help_install ? `
    <div class="prov-help-section">
      <strong>Instalação do CLI</strong>
      <p>Se preferir, clique em <em>⬇ Instalar</em> para instalar automaticamente. Ou execute manualmente no terminal:</p>
      <div class="prov-help-cmds">
        <div class="prov-help-cmd-row"><span class="prov-help-cmd-label">Instalar</span><code>${p.help_install}</code></div>
        <div class="prov-help-cmd-row"><span class="prov-help-cmd-label">Atualizar</span><code>${p.help_update}</code></div>
        <div class="prov-help-cmd-row"><span class="prov-help-cmd-label">Desinstalar</span><code>${p.help_uninstall}</code></div>
      </div>
    </div>` : "";

  const terminalHtml = (p.help_terminal && p.help_terminal.length) ? `
    <div class="prov-help-section">
      <strong>Configuração do terminal</strong>
      <p style="margin-bottom:6px;font-size:12px;color:var(--muted)">Execute estes passos uma vez para autenticar o CLI no seu computador:</p>
      <ol class="prov-help-steps">
        ${p.help_terminal.map((s) => `<li>${s}</li>`).join("")}
      </ol>
    </div>` : "";

  const helpKeyHtml = p.help_key ? `
    <div class="prov-help hidden">
      ${terminalHtml}
      <div class="prov-help-section"><strong>API Key</strong><p>${p.help_key}</p></div>
      <div class="prov-help-section"><strong>CLI Path</strong><p>${p.help_cli}</p></div>
      ${installCmdsHtml}
    </div>` : "";

  let bodyHtml = "";
  if (!p.always_enabled) {
    const keyRow = p.needs_key ? `
      <div class="provider-row">
        <label>API Key</label>
        <input class="prov-key-input" type="password" placeholder="${p.key_env}" value="${p.has_key ? "••••••••" : ""}" autocomplete="off" />
      </div>` : "";
    const cliRow = `
      <div class="provider-row">
        <label>CLI Path</label>
        <input class="prov-cli-input" type="text" placeholder="caminho do executável (opcional)" />
      </div>`;
    const cliStatus = p.needs_install
      ? `<button type="button" class="btn-icon btn-small btn-install-prov">⬇ Instalar ${p.cli_name} CLI</button>`
      : `<span style="font-size:11px;color:${p.cli_installed ? "#6fcf97" : "var(--muted)"}">${p.cli_installed ? "✓ CLI instalado" : "CLI não encontrado no PATH"}</span>`;
    bodyHtml = `${keyRow}${cliRow}
      <div class="provider-actions">
        <button type="button" class="btn-primary btn-small btn-save-prov">Salvar</button>
        <button type="button" class="btn-icon btn-small btn-test-prov">Testar conexão</button>
        ${cliStatus}
      </div>
      ${helpKeyHtml}
      <div class="provider-install-output" style="display:none"></div>
      <div class="prov-diag-area"></div>`;
  }

  return `<div class="provider-card" id="prov-card-${p.provider}">
    <div class="provider-card-header">
      ${checkHtml}
      <span class="prov-label">${p.label}</span>
      <button type="button" class="btn-prov-help" title="Como configurar">?</button>
      <span class="prov-status ${statusCls}">${statusText}</span>
    </div>
    <div class="provider-card-body${bodyHidden ? " hidden" : ""}">
      ${bodyHtml}
    </div>
  </div>`;
}

function _bindProviderCard(p, providers) {
  const card = el(`prov-card-${p.provider}`);
  if (!card) return;
  const checkbox = card.querySelector(".prov-checkbox");
  const body = card.querySelector(".provider-card-body");

  if (checkbox && !p.always_enabled) {
    checkbox.addEventListener("change", () => body.classList.toggle("hidden", !checkbox.checked));
  }

  const helpBtn = card.querySelector(".btn-prov-help");
  const helpPanel = card.querySelector(".prov-help");
  if (helpBtn && helpPanel) {
    let bodyOpenedByHelp = false;
    helpBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const nowHidden = helpPanel.classList.toggle("hidden");
      helpBtn.classList.toggle("active", !nowHidden);
      if (!nowHidden) {
        // opening: expand body if it was collapsed, and remember we did it
        if (body.classList.contains("hidden")) {
          body.classList.remove("hidden");
          bodyOpenedByHelp = true;
        }
      } else {
        // closing: collapse body only if we were the ones who opened it
        if (bodyOpenedByHelp) {
          body.classList.add("hidden");
          bodyOpenedByHelp = false;
        }
      }
    });
  }

  const testBtn = card.querySelector(".btn-test-prov");
  if (testBtn) {
    testBtn.addEventListener("click", async () => {
      testBtn.disabled = true; testBtn.textContent = "Salvando...";
      // Salva automaticamente a chave antes de testar, para garantir que o servidor
      // tenha o valor atualizado em os.environ (o teste lê de lá, não do body).
      const keyInput  = card.querySelector(".prov-key-input");
      const cliInput  = card.querySelector(".prov-cli-input");
      const keyVal    = keyInput ? keyInput.value : "";
      const isMasked  = /^[•]+$/.test(keyVal);
      if (keyVal && !isMasked) {
        await fetch(`/api/providers/${p.provider}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            enabled:  checkbox ? checkbox.checked : true,
            api_key:  keyVal,
            cli_path: cliInput ? cliInput.value : "",
          }),
        });
      }
      testBtn.textContent = "Testando...";
      const r = await fetch(`/api/providers/${p.provider}/test`, { method: "POST" }).then((x) => x.json());
      // Update header badge
      const st = card.querySelector(".prov-status");
      if (st) { st.textContent = r.ok ? "✓" : "✗"; st.className = "prov-status " + (r.ok ? "ok" : "err"); }
      // Render full diagnostic panel
      const diagArea = card.querySelector(".prov-diag-area");
      if (diagArea) diagArea.innerHTML = _renderDiagnostic(r);
      testBtn.disabled = false; testBtn.textContent = "Testar conexão";
    });
  }

  const installBtn = card.querySelector(".btn-install-prov");
  if (installBtn) {
    installBtn.addEventListener("click", async () => {
      installBtn.disabled = true; installBtn.textContent = "Instalando...";
      const r = await fetch(`/api/providers/${p.provider}/install`, { method: "POST" }).then((x) => x.json());
      const out = card.querySelector(".provider-install-output");
      if (out) { out.textContent = r.output; out.style.display = "block"; }
      installBtn.disabled = false; installBtn.textContent = r.ok ? "✓ Instalado" : "Tentar novamente";
    });
  }

  const saveBtn = card.querySelector(".btn-save-prov");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      saveBtn.disabled = true; saveBtn.textContent = "Salvando...";
      const keyInput = card.querySelector(".prov-key-input");
      const cliInput = card.querySelector(".prov-cli-input");
      await fetch(`/api/providers/${p.provider}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled:  checkbox ? checkbox.checked : true,
          api_key:  keyInput ? keyInput.value : "",
          cli_path: cliInput ? cliInput.value : "",
        }),
      });
      saveBtn.disabled = false; saveBtn.textContent = "Salvar";
      await loadProviders();
    });
  }
}

async function loadProviders() {
  const providers = await fetch("/api/providers").then((r) => r.json());
  state.providers = providers;
  const container = el("providers-list");
  if (container) {
    container.innerHTML = providers.map(_providerCard).join("");
    providers.forEach((p) => _bindProviderCard(p, providers));
  }
  filterProviderDropdown(providers);
}

// ------------------------------------------------------------- system health --

let _healthPollTimer = null;

function _shDot(state, title) {
  const cls = state === "ok" ? "sh-dot-ok" : state === "fail" ? "sh-dot-fail" : "sh-dot-unk";
  const sym = state === "ok" ? "🟢" : state === "fail" ? "🔴" : "🟡";
  return `<span class="sh-dot ${cls}" title="${esc(title)}">${sym}</span>`;
}

function _renderHealthInfra(infra) {
  const db = infra.database;
  const ws = infra.websocket;
  const dp = infra.dispatcher;
  el("sh-infra").innerHTML = `
    <div class="sh-row">
      ${_shDot(db.ok ? "ok" : "fail", db.ok ? "ok" : "falha")}
      <span class="sh-label">Banco</span>
      <span class="sh-detail">${db.ok ? db.latency_ms + "ms" : "falha na conexão"}</span>
    </div>
    <div class="sh-row">
      ${_shDot("ok", "ok")}
      <span class="sh-label">WebSocket</span>
      <span class="sh-detail">${ws.connections} cliente(s) conectado(s)</span>
    </div>
    <div class="sh-row">
      ${_shDot(dp.active < dp.max ? "ok" : "unk", dp.active < dp.max ? "capacidade disponível" : "no limite")}
      <span class="sh-label">Dispatcher</span>
      <span class="sh-detail">${dp.active}/${dp.max} ativos · autônomo: ${dp.autonomous_mode ? "on" : "off"}</span>
    </div>
    <div class="sh-row">
      ${_shDot(dp.waiting === 0 ? "ok" : "unk", dp.waiting === 0 ? "fila vazia" : "aguardando slot")}
      <span class="sh-label">Fila</span>
      <span class="sh-detail">${dp.waiting === 0 ? "vazia" : dp.waiting + " aguardando"}</span>
    </div>
  `;
}

function _renderHealthProviders(providers) {
  const box = el("sh-providers");
  box.innerHTML = providers.map((p) => `
    <div class="sh-provider-row" id="sh-prow-${esc(p.provider)}">
      ${_shDot(p.configured ? "unk" : "fail", p.configured ? "configurado, não testado" : "não configurado")}
      <span class="sh-label">${esc(p.label)}</span>
      <span class="sh-pstatus sh-detail">${p.configured ? "configurado" : "não configurado"}</span>
      ${p.configured
        ? `<button type="button" class="btn-small sh-test-btn" data-provider="${esc(p.provider)}">Testar</button>`
        : ""}
    </div>
  `).join("");
  box.querySelectorAll(".sh-test-btn").forEach((btn) => {
    btn.onclick = () => _runProviderDiag(btn.dataset.provider);
  });
}

async function loadSystemHealth() {
  try {
    const data = await fetch("/api/health").then((r) => r.json());
    _renderHealthInfra(data.infrastructure);
    _renderHealthProviders(data.providers);
    el("sh-timestamp").textContent = "atualizado: " + new Date(data.ts + "Z").toLocaleTimeString("pt-BR");
  } catch (_) {
    el("sh-infra").innerHTML = '<span style="color:var(--danger);font-size:12px">erro ao carregar</span>';
  }
}

async function _runProviderDiag(provider) {
  const row = el(`sh-prow-${provider}`);
  if (!row) return;
  const btn = row.querySelector(".sh-test-btn");
  if (btn) { btn.disabled = true; btn.textContent = "testando..."; }
  try {
    const diag = await fetch(`/api/providers/${provider}/test`, { method: "POST" }).then((r) => r.json());
    _applyProviderDiagResult(row, provider, diag);
  } catch (_) {
    if (btn) { btn.disabled = false; btn.textContent = "Testar"; }
  }
}

function _applyProviderDiagResult(row, provider, diag) {
  const dot = _shDot(diag.ok ? "ok" : "fail", diag.message);
  const parts = [];
  if (diag.latency_ms != null) parts.push(diag.latency_ms + "ms");
  if (diag.cli_version) parts.push("CLI " + diag.cli_version);
  if (diag.auth_method) parts.push(diag.auth_method);
  const summary = parts.join(" · ") || diag.message;

  const diagJson = JSON.stringify({
    provider:    diag.provider,
    transport:   diag.transport,
    status:      diag.ok ? "Healthy" : "Unhealthy",
    error_code:  diag.error_code ?? null,
    latency_ms:  diag.latency_ms ?? null,
    models:      diag.models_available?.length ?? null,
    cli_version: diag.cli_version ?? null,
    auth_method: diag.auth_method ?? null,
    api_version: diag.api_version ?? null,
    message:     diag.message,
  }, null, 2);

  row.innerHTML = `
    ${dot}
    <span class="sh-label">${esc(diag.provider)}</span>
    <span class="sh-pstatus sh-detail">${esc(summary)}</span>
    <button type="button" class="btn-small sh-test-btn" data-provider="${esc(provider)}">Retestar</button>
    <button type="button" class="btn-small sh-copy-btn" title="Copiar JSON diagnóstico">📋 JSON</button>
    <details class="sh-diag-details">
      <summary class="sh-diag-summary">${esc(diag.message)}${diag.suggestion ? " — " + esc(diag.suggestion) : ""}</summary>
      <pre class="sh-diag-json">${esc(diagJson)}</pre>
    </details>
  `;
  row.querySelector(".sh-test-btn").onclick = () => _runProviderDiag(provider);
  row.querySelector(".sh-copy-btn").onclick = () => {
    navigator.clipboard.writeText(diagJson).catch(() => {});
  };
}

function _startHealthPoll() {
  loadSystemHealth();
  if (!_healthPollTimer) _healthPollTimer = setInterval(loadSystemHealth, 30000);
}

function _stopHealthPoll() {
  clearInterval(_healthPollTimer);
  _healthPollTimer = null;
}

el("btn-refresh-health").addEventListener("click", loadSystemHealth);

el("btn-test-all-providers").addEventListener("click", async () => {
  const btns = el("sh-providers").querySelectorAll(".sh-test-btn");
  for (const btn of btns) btn.click();
});

// --------------------------------------------------------------- config --

el("btn-config").onclick = () => {
  el("config-modal").classList.remove("hidden");
  loadConfig();
};
el("btn-close-config").onclick = () => el("config-modal").classList.add("hidden");

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    el(btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "tab-sistema") _startHealthPoll();
    else _stopHealthPoll();
  };
});

function _humanHasProfile() {
  return !!(state.humanProfile && state.humanProfile.display_name &&
            state.humanProfile.display_name !== "Você");
}

function renderHumanTab() {
  const hasProfile = _humanHasProfile();
  const table = el("human-profile-table");
  const form = el("human-profile-form");

  if (hasProfile) {
    // Exibe tabela, esconde form (ate clicar em Editar)
    el("human-table-body").innerHTML = `<tr>
      <td><span class="color-swatch" style="background:${esc(state.humanProfile.color)}"></span></td>
      <td>${esc(state.humanProfile.display_name)}</td>
      <td class="row-actions">
        <button type="button" class="btn-small" data-action="edit">Editar</button>
      </td>
    </tr>`;
    table.style.display = "";
    table.classList.remove("hidden");
    form.style.display = "none";
    form.classList.add("hidden");
    el("human-cancel").classList.remove("hidden");
  } else {
    // Primeiro acesso: mostra so o form, sem tabela
    table.style.display = "none";
    table.classList.add("hidden");
    form.style.display = "flex";
    form.classList.remove("hidden");
    el("human-cancel").classList.add("hidden");
  }
}

async function loadHumanProfile() {
  const res = await fetch("/api/human-profile");
  state.humanProfile = await res.json();
  renderHumanTab();
}

function editHuman() {
  el("human-name").value = state.humanProfile.display_name;
  el("human-color").value = state.humanProfile.color;
  el("human-profile-form").style.display = "flex";
  el("human-profile-form").classList.remove("hidden");
  el("human-cancel").classList.remove("hidden");
}

function resetHumanForm() {
  el("human-profile-form").reset();
  renderHumanTab();
}

el("human-table-body").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  editHuman();
});

el("human-cancel").addEventListener("click", resetHumanForm);

el("human-profile-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await fetch("/api/human-profile", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      display_name: el("human-name").value.trim(),
      color: el("human-color").value,
    }),
  });
  state.humanProfile = await res.json();
  renderHumanTab();
});

async function loadConfig() {
  const [agents, profiles, projects, access] = await Promise.all([
    fetch("/api/agents").then((r) => r.json()),
    fetch("/api/profiles").then((r) => r.json()),
    fetch("/api/projects").then((r) => r.json()),
    fetch("/api/access").then((r) => r.json()),
    loadHumanProfile(),
    loadProviders(),
  ]);
  state.agents = agents;
  state.profiles = profiles;
  state.projects = projects;
  state.access = access;
  await loadHubProjects();

  el("agents-table-body").innerHTML = agents
    .map(
      (a) => {
        const providerObj = state.providers.find((x) => x.provider === a.provider);
        const providerLabel = providerObj ? providerObj.label : (a.provider || "Anthropic");
        const providerOk = providerObj ? providerObj.enabled : true;
        const providerCell = providerOk
          ? esc(providerLabel)
          : `${esc(providerLabel)} <span style="color:var(--danger);font-size:11px" title="Provider não configurado">⚠</span>`;
        const modelLabel = a.model ? esc(a.model) : '<span style="color:var(--muted)">Padrão</span>';
        return `<tr>
        <td><span class="color-swatch" style="background:${esc(a.color || "#6c8bff")}"></span></td>
        <td>${esc(a.code)}</td><td>${esc(a.display_name)}</td>
        <td>${providerCell}</td>
        <td>${modelLabel}</td>
        <td>${a.profile_name ? esc(a.profile_name) : '<span style="color:var(--muted)">—</span>'}</td>
        <td>${esc(a.description || "")}</td>
        <td class="row-actions">
          <button type="button" class="btn-small" data-action="edit" data-code="${esc(a.code)}">Editar</button>
          <button type="button" class="btn-small danger" data-action="delete" data-code="${esc(a.code)}">Excluir</button>
        </td>
      </tr>`;
      }
    )
    .join("");

  el("profiles-table-body").innerHTML = profiles
    .map(
      (p) => `<tr>
        <td>${esc(p.name)}</td>
        <td style="max-width:400px"><div style="max-height:80px;overflow-y:auto;white-space:pre-wrap;word-break:break-word;resize:none">${esc(p.traits || "")}</div></td>
        <td class="row-actions">
          <button type="button" class="btn-small" data-action="edit" data-id="${p.id}">Editar</button>
          <button type="button" class="btn-small danger" data-action="delete" data-id="${p.id}" data-name="${esc(p.name)}">Excluir</button>
        </td>
      </tr>`
    )
    .join("");

  el("projects-table-body").innerHTML = projects
    .map(
      (p) => `<tr>
        <td>${esc(p.hub_project_name || "—")}</td>
        <td>${esc(p.display_name)}</td><td>${esc(p.path)}</td><td>${esc(p.description || "")}</td>
        <td class="row-actions">
          <button type="button" class="btn-small" data-action="edit" data-code="${esc(p.code)}">Editar</button>
          <button type="button" class="btn-small danger" data-action="delete" data-code="${esc(p.code)}">Excluir</button>
        </td>
      </tr>`
    )
    .join("");

  el("access-table-body").innerHTML = access
    .map(
      (a) => `<tr>
        <td>${esc(agentDisplayName(a.agent_code))}</td><td>${esc(a.hub_project_name || "—")}</td>
        <td>${esc(a.project_name)}</td>
        <td>${accessLabel(a.access)}</td>
        <td class="row-actions">
          <button type="button" class="btn-small" data-action="edit" data-agent="${esc(a.agent_code)}" data-project="${esc(a.project_code)}" data-access="${esc(a.access)}">Editar</button>
          <button type="button" class="btn-small danger" data-action="delete" data-agent="${esc(a.agent_code)}" data-project="${esc(a.project_code)}">Excluir</button>
        </td>
      </tr>`
    )
    .join("");

  refreshAgentSelects();
  refreshProfileSelect();
  refreshProjectSelect();
}

// ------------------------------------------------------------ agents CRUD --

// Cache de modelos por provider — evita refetches desnecessários.
const _modelsCache = {};

function _modelCacheKey(provider) {
  return provider || "anthropic";
}

function _getProviderLabel(providerCode) {
  const p = state.providers.find((x) => x.provider === providerCode);
  return p ? p.label : providerCode || "Anthropic";
}

function _getProviderCliName(providerCode) {
  const p = state.providers.find((x) => x.provider === providerCode);
  return p?.cli_name || null;
}

function _setModelField(supportsDiscovery, models, currentModel) {
  const sel    = el("a-model");
  const manual = el("a-model-manual");
  if (supportsDiscovery && models.length) {
    sel.style.display = "";
    manual.style.display = "none";
    sel.innerHTML = '<option value="">Padrão</option>' +
      models.map((m) => `<option value="${m.id}">${m.display_name}</option>`).join("");
    if (currentModel) sel.value = currentModel;
    if (!sel.value && currentModel) manual.value = currentModel; // fallback if model not in list
  } else {
    sel.style.display = "none";
    manual.style.display = "";
    manual.value = currentModel || "";
    manual.placeholder = supportsDiscovery ? "Padrão" : "modelo (ex: gpt-4o)";
  }
}

function _currentModelValue() {
  const sel    = el("a-model");
  const manual = el("a-model-manual");
  if (sel.style.display !== "none") return sel.value || null;
  return manual.value.trim() || null;
}

const _MODELS_CACHE_TTL = 600_000; // 10 minutos

async function _loadModels(provider, currentModel) {
  const key = _modelCacheKey(provider);
  // 1. In-memory cache (mais rápido)
  if (_modelsCache[key]) {
    _setModelField(_modelsCache[key].supports_discovery, _modelsCache[key].models, currentModel);
    return;
  }
  // 2. localStorage com TTL
  try {
    const lsKey = `hubyo_models_${key}`;
    const stored = localStorage.getItem(lsKey);
    if (stored) {
      const { ts, data } = JSON.parse(stored);
      if (Date.now() - ts < _MODELS_CACHE_TTL) {
        _modelsCache[key] = data;
        _setModelField(data.supports_discovery, data.models, currentModel);
        return;
      }
    }
  } catch (_) { /* localStorage indisponível ou dado corrompido */ }
  // 3. HTTP fetch
  try {
    const data = await fetch(`/api/models?provider=${provider}`).then((r) => r.json());
    _modelsCache[key] = data;
    try {
      localStorage.setItem(`hubyo_models_${key}`, JSON.stringify({ ts: Date.now(), data }));
    } catch (_) { /* localStorage cheio ou bloqueado */ }
    _setModelField(data.supports_discovery, data.models, currentModel);
  } catch (_) {
    _setModelField(false, [], currentModel);
  }
}

async function _syncProviderFields(provider, currentModel) {
  await _loadModels(provider || "anthropic", currentModel);
}

el("a-provider").addEventListener("change", () => {
  _syncProviderFields(el("a-provider").value, "");
});

async function editAgent(code) {
  const a = state.agents.find((x) => x.code === code);
  if (!a) return;
  el("a-code").value = a.code;
  el("a-code").readOnly = true;
  el("a-name").value = a.display_name;
  el("a-desc").value = a.description || "";
  el("a-color").value = a.color || "#6c8bff";
  el("a-provider").value = a.provider || "anthropic";
  el("a-profile").value = a.profile_id != null ? String(a.profile_id) : "";
  await _syncProviderFields(a.provider || "anthropic", a.model || "");
  showAgentForm();
}

function showAgentForm() {
  el("agent-form").style.display = "flex";
  el("agent-form").classList.remove("hidden");
}

function resetAgentForm() {
  el("agent-form").reset();
  el("agent-form").style.display = "none";
  el("agent-form").classList.add("hidden");
  el("a-code").readOnly = false;
  el("a-color").value = "#1d2130";
  el("a-provider").value = "anthropic";
  el("a-model").value = "";
  el("a-model-manual").value = "";
  el("a-profile").value = "";
  _syncProviderFields("anthropic", "");
}

el("btn-new-agent").addEventListener("click", showAgentForm);
el("a-cancel").addEventListener("click", resetAgentForm);

async function deleteAgent(code) {
  if (!(await showConfirm(`Excluir o agente "${code}"? Isso também remove os vínculos de acesso dele.`))) return;
  await fetch(`/api/agents/${encodeURIComponent(code)}`, { method: "DELETE" });
  await loadConfig();
}

el("agents-table-body").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "edit") editAgent(btn.dataset.code);
  else deleteAgent(btn.dataset.code);
});

el("agent-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const profileVal = el("a-profile").value;
  await fetch("/api/agents", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      code: el("a-code").value.trim(),
      display_name: el("a-name").value.trim(),
      description: el("a-desc").value.trim(),
      color: el("a-color").value,
      provider: el("a-provider").value || "anthropic",
      transport: null,
      model: _currentModelValue(),
      profile_id: profileVal ? parseInt(profileVal) : null,
    }),
  });
  resetAgentForm();
  await loadConfig();
});

// ------------------------------------------------------- projetos do hub CRUD --

let _editingHubProjectId = null;

function renderHubProjectsTable() {
  el("hub-projects-table-body").innerHTML = state.hubProjects
    .map(
      (p) => `<tr>
        <td>${esc(p.name)}</td><td>${esc(p.description || "")}</td>
        <td>${p.layers}</td><td>${p.threads}</td>
        <td class="row-actions">
          <button type="button" class="btn-small" data-action="edit" data-id="${p.id}">Editar</button>
          <button type="button" class="btn-small danger" data-action="delete" data-id="${p.id}">Excluir</button>
        </td>
      </tr>`
    )
    .join("");
}

function showHubProjectForm() {
  el("hub-project-form").style.display = "flex";
  el("hub-project-form").classList.remove("hidden");
  el("hp-name").focus();
}

function resetHubProjectForm() {
  el("hub-project-form").reset();
  el("hub-project-form").style.display = "none";
  el("hub-project-form").classList.add("hidden");
  _editingHubProjectId = null;
}

el("btn-new-hub-project").addEventListener("click", () => { resetHubProjectForm(); showHubProjectForm(); });
el("hp-cancel").addEventListener("click", resetHubProjectForm);

el("hub-projects-table-body").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const p = state.hubProjects.find((x) => x.id === parseInt(btn.dataset.id));
  if (!p) return;
  if (btn.dataset.action === "edit") {
    _editingHubProjectId = p.id;
    el("hp-name").value = p.name;
    el("hp-desc").value = p.description || "";
    showHubProjectForm();
    return;
  }
  if (!(await showConfirm(`Excluir o projeto "${p.name}"?`))) return;
  const res = await fetch(`/api/hub-projects/${p.id}`, { method: "DELETE" });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    alert(err.detail || "Não foi possível excluir o projeto.");
    return;
  }
  await loadConfig();
  if (state.projectId != null) await switchProject(state.projectId);
});

el("hub-project-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await fetch("/api/hub-projects", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: _editingHubProjectId,
      name: el("hp-name").value.trim(),
      description: el("hp-desc").value.trim(),
    }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    alert(err.detail || "Não foi possível salvar o projeto.");
    return;
  }
  resetHubProjectForm();
  await loadConfig();
});

// ---------------------------------------------------------- camadas CRUD --

// Codigo da camada em edicao.
let _editingLayerCode = null;

function editProject(code) {
  const p = state.projects.find((x) => x.code === code);
  if (!p) return;
  el("p-project").value = p.hub_project_id != null ? String(p.hub_project_id) : "";
  _editingLayerCode = p.code;
  el("p-name").value = p.display_name;
  el("p-path").value = p.path;
  el("p-desc").value = p.description || "";
  showProjectForm();
}

function showProjectForm() {
  if (!state.hubProjects.length) {
    alert("Cadastre um projeto primeiro, na aba Projetos.");
    return;
  }
  el("project-form").style.display = "flex";
  el("project-form").classList.remove("hidden");
}

function resetProjectForm() {
  el("project-form").reset();
  el("project-form").style.display = "none";
  el("project-form").classList.add("hidden");
  _editingLayerCode = null;
}

el("btn-new-project").addEventListener("click", () => {
  resetProjectForm();
  // camada nova ja vem no projeto escolhido no topo
  if (state.projectId != null) el("p-project").value = String(state.projectId);
  showProjectForm();
  el("p-name").focus();
});
el("p-cancel").addEventListener("click", resetProjectForm);

async function deleteProject(code) {
  if (!(await showConfirm(`Excluir a camada "${code}"? Isso também remove os vínculos de acesso dela.`))) return;
  await fetch(`/api/projects/${encodeURIComponent(code)}`, { method: "DELETE" });
  await loadConfig();
}

el("projects-table-body").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "edit") editProject(btn.dataset.code);
  else deleteProject(btn.dataset.code);
});

el("project-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await fetch("/api/projects", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      hub_project_id: parseInt(el("p-project").value),
      code: _editingLayerCode || "",   // vazio = camada nova
      display_name: el("p-name").value.trim(),
      path: el("p-path").value.trim(),
      description: el("p-desc").value.trim(),
    }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    alert(err.detail || "Não foi possível salvar a camada.");
    return;
  }
  resetProjectForm();
  await loadConfig();
});

// ------------------------------------------------------------ profiles CRUD --

let _editingProfileId = null;

function editProfile(id) {
  const p = state.profiles.find((x) => x.id === id);
  if (!p) return;
  _editingProfileId = id;
  el("pf-name").value = p.name;
  el("pf-traits").value = p.traits || "";
  el("profile-form").style.display = "flex";
  el("profile-form").classList.remove("hidden");
  el("profile-form").scrollIntoView({ behavior: "smooth", block: "nearest" });
  el("pf-traits").focus();
}

function showProfileForm() {
  el("profile-form").style.display = "flex";
  el("profile-form").classList.remove("hidden");
}

function resetProfileForm() {
  _editingProfileId = null;
  el("profile-form").reset();
  el("profile-form").style.display = "none";
  el("profile-form").classList.add("hidden");
}

el("btn-new-profile").addEventListener("click", showProfileForm);
el("pf-cancel").addEventListener("click", resetProfileForm);

async function deleteProfile(id, name) {
  if (!(await showConfirm(`Excluir o perfil "${name}"? Os agentes que o usam ficarão sem perfil.`))) return;
  await fetch(`/api/profiles/${id}`, { method: "DELETE" });
  await loadConfig();
}

el("profiles-table-body").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "edit") editProfile(parseInt(btn.dataset.id));
  else deleteProfile(parseInt(btn.dataset.id), btn.dataset.name);
});

el("profile-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { name: el("pf-name").value.trim(), traits: el("pf-traits").value.trim() };
  if (_editingProfileId != null) {
    await fetch(`/api/profiles/${_editingProfileId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } else {
    await fetch("/api/profiles", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }
  resetProfileForm();
  await loadConfig();
});

// ------------------------------------------------------------ access CRUD --

function editAccess(agentCode, projectCode, access) {
  const layer = state.projects.find((p) => p.code === projectCode);
  if (layer && layer.hub_project_id != null) el("acc-hub-project").value = String(layer.hub_project_id);
  refreshLayerSelect();
  el("acc-agent").value = agentCode;
  el("acc-project").value = projectCode;
  el("acc-level").value = access;
  el("acc-agent").disabled = true;
  el("acc-hub-project").disabled = true;
  el("acc-project").disabled = true;
  el("access-form").style.display = "flex";
  el("access-form").classList.remove("hidden");
}

function showAccessForm() {
  el("access-form").style.display = "flex";
  el("access-form").classList.remove("hidden");
}

function resetAccessForm() {
  el("acc-agent").disabled = false;
  el("acc-hub-project").disabled = false;
  el("acc-project").disabled = false;
  el("acc-level").value = "rw";
  el("access-form").style.display = "none";
  el("access-form").classList.add("hidden");
}

el("btn-new-access").addEventListener("click", () => { refreshProjectSelect(); showAccessForm(); });
el("acc-hub-project").addEventListener("change", refreshLayerSelect);
el("acc-cancel").addEventListener("click", resetAccessForm);

async function deleteAccess(agentCode, projectCode) {
  if (!(await showConfirm(`Remover o vínculo entre "${agentCode}" e "${projectCode}"?`, "Remover"))) return;
  const qs = `agent_code=${encodeURIComponent(agentCode)}&project_code=${encodeURIComponent(projectCode)}`;
  await fetch(`/api/access?${qs}`, { method: "DELETE" });
  await loadConfig();
}

el("access-table-body").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { agent, project, access } = btn.dataset;
  if (btn.dataset.action === "edit") editAccess(agent, project, access);
  else deleteAccess(agent, project);
});

el("access-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await fetch("/api/access", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      agent_code: el("acc-agent").value,
      project_code: el("acc-project").value,
      access: el("acc-level").value,
    }),
  });
  const result = await res.json();
  if (result.scaffolded === false) {
    alert(
      "Vínculo salvo, mas o caminho do projeto não foi encontrado no disco — o MCP " +
        "não pôde ser instalado automaticamente nessa pasta. Confira o campo Caminho do projeto."
    );
  }
  resetAccessForm();
  await loadConfig();
});

// ------------------------------------------------------------------- init --

el("project-select").addEventListener("change", (e) => switchProject(parseInt(e.target.value)));

(async function init() {
  connectWs();
  await loadConfig();
  await loadThreads();
  // Abre a conversa mais recente, ou fica em "novo chat" se nao houver nenhuma.
  const firstId = state.threadOrder[0] ?? null;
  if (firstId !== null) {
    await selectThread(firstId, state.threadsById.get(firstId)?.title);
  }
})();
