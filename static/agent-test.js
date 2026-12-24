// Painel "Testar agente" (Configuracoes > Agentes): compreensao de contexto e interrupcao da atividade.
(() => {
  const $ = (id) => document.getElementById(id);
  const panel = $("agent-test");
  const slider = $("at-strength");
  let agent = null;   // { code, name }
  let info = { team: [], cases: [] };   // resposta de GET /api/agents/{code}/test
  let stopResults = [];
  let opening = 0;

  // Mesma regra de stops_at() em server/autonomous_runner.py.
  const stopsAt = (score, strength) => score > 0 && score >= 100 - strength;
  const node = (tag, className, text) => {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (text != null) n.textContent = text;
    return n;
  };
  const nameOf = (code) => (info.team.find((a) => a.code === code) || {}).name || "ninguém";

  async function call(path, method, body) {
    const res = await fetch(`/api/agents/${encodeURIComponent(agent.code)}${path}`, {
      method: method || "GET",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Erro ${res.status}`);
    return data;
  }

  // Avisos: "at-status" (painel), "at-context-status" e "at-stop-status" (cada teste).
  // kind: true = erro, "busy" = em andamento (amarelo, com indicador girando).
  function status(text, kind, id = "at-status") {
    $(id).textContent = text || "";
    $(id).classList.toggle("at-bad", kind === true);
    $(id).classList.toggle("at-busy", kind === "busy");
    layout();
  }

  const CONTEXT = { status: "at-context-status", buttons: ["at-run-context", "at-suggest"], busy: false };
  const STOP = { status: "at-stop-status", buttons: ["at-run-stop"], busy: false };

  function refreshButtons() {
    const alone = info.team.length < 2;
    for (const id of CONTEXT.buttons) $(id).disabled = CONTEXT.busy || alone;
    for (const id of STOP.buttons) $(id).disabled = STOP.busy;
  }

  // ---- mensagens de teste

  // Passo 1: so o botao de sugerir. Passo 2: as mensagens e, embaixo delas, o botao de testar.
  function showCases(cases) {
    $("at-cases").replaceChildren(...cases.map(caseRow));
    refreshSteps();
  }

  function refreshSteps() {
    const any = $("at-cases").children.length > 0;
    $("at-step-test").classList.toggle("hidden", !any);
    $("at-suggest").textContent = any ? "Sugerir outras mensagens" : "Sugerir mensagens de contexto";
    layout();
  }

  function caseRow({ text, owner }) {
    const row = node("div", "at-case");
    const select = node("select");
    select.title = "Quem deveria assumir esta mensagem";
    for (const a of info.team) select.add(new Option(a.name, a.code));
    select.value = owner;
    const remove = node("button", "btn-icon", "✕");
    remove.type = "button";
    remove.title = "Tirar do teste";
    remove.addEventListener("click", () => { row.remove(); refreshSteps(); });
    row.append(node("span", "at-text", text), select, remove);
    return row;
  }

  const readCases = () => [...$("at-cases").children]
    .map((row) => ({ text: row.querySelector(".at-text").textContent, owner: row.querySelector("select").value }));

  // ---- resultados

  function renderArea(results, hints) {
    const box = $("at-area-result");
    box.replaceChildren();
    box.classList.toggle("has-errors", hints.length > 0 || results.some((r) => r.failed));
    if (!results.length) return layout();
    const valid = results.filter((r) => !r.failed);
    const right = valid.filter((r) => r.got === r.owner).length;
    box.append(node("p", "at-score", `Contexto: ${right} de ${valid.length} certas`));
    // So o que precisa de atencao: cada engano com as mensagens, o que houve e como corrigir.
    for (const h of hints) {
      const group = node("div", "at-error");
      for (const text of h.texts) {
        const line = node("div", "at-line");
        line.append(node("span", "at-bad", "✗"), node("span", "at-text", text));
        group.append(line);
      }
      const fix = node("p", "at-hint");
      fix.append(node("span", "", h.what), node("br"), node("strong", "", "Como corrigir: "), h.fix);
      group.append(fix);
      box.append(group);
    }
    for (const r of results.filter((x) => x.failed)) {
      const line = node("div", "at-line");
      line.append(node("span", "", "–"), node("span", "at-text", r.text), node("span", "at-muted", "sem resposta do modelo"));
      box.append(line);
    }
    if (hints.length) box.append(node("p", "at-muted", "Se o agente é que tinha razão, troque o nome ao lado da mensagem e teste de novo."));
    box.scrollTop = 0;
    layout();
  }

  // Maior faixa seguida da linha com o maior numero de acertos.
  function bestRange(graded) {
    const hits = (s) => graded.filter((r) => stopsAt(r.score, s) === r.expected).length;
    let best = { hits: -1, from: 0, to: 0 };
    for (let from = 0; from <= 100;) {
      const h = hits(from);
      let to = from;
      while (to < 100 && hits(to + 1) === h) to++;
      if (h > best.hits || (h === best.hits && to - from > best.to - best.from)) best = { hits: h, from, to };
      from = to + 1;
    }
    return best;
  }

  function renderStop() {
    const strength = Number(slider.value);
    $("at-strength-value").textContent = `${strength}%`;
    slider.style.setProperty("--v", `${strength}%`);
    $("at-strength-help").textContent = strength <= 25 ? "Só para com um pedido bem claro."
      : strength < 75 ? "Para quando o pedido é claro ou quase."
      : "Para até com uma indireta. Pode interromper sem você querer.";
    const box = $("at-stop-result");
    box.replaceChildren();
    if (!stopResults.length) return layout();
    const valid = stopResults.filter((r) => r.score != null);
    const graded = valid.filter((r) => r.expected != null);
    const right = graded.filter((r) => stopsAt(r.score, strength) === r.expected).length;
    box.append(node("p", "at-score", `Interrupção: ${right} de ${graded.length} certas com ${strength}%`));
    if (graded.length) {
      const best = bestRange(graded);
      box.append(node("p", "at-muted",
        `Melhor faixa neste teste: de ${best.from}% a ${best.to}% (${best.hits} de ${graded.length}).`));
    }
    for (const r of [...stopResults].sort((a, b) => (b.score ?? -1) - (a.score ?? -1))) {
      const line = node("div", "at-line");
      if (r.score == null) {
        line.append(node("span", "", "–"), node("span", "at-text", r.text), node("span", "at-muted", "sem resposta do modelo"));
      } else {
        const stops = stopsAt(r.score, strength);
        const ok = stops === r.expected;
        line.append(
          r.expected == null ? node("span", "at-muted", "•") : node("span", ok ? "at-ok" : "at-bad", ok ? "✓" : "✗"),
          node("span", "at-text", r.text),
          node("span", "at-muted", `nota ${r.score} · ${stops ? "para" : "continua"}${r.expected == null ? " (indireta)" : ""}`));
      }
      box.append(line);
    }
    layout();
  }

  // ---- espaco

  // Mede quanto cabe na janela. Se tudo couber, as listas abrem inteiras; se nao, cada uma ganha
  // a propria rolagem. Havendo erros, o espaco que as mensagens ocupavam e dividido: metade para
  // elas, metade para os erros.
  const win = panel.closest(".modal-content");
  const lists = ["at-cases", "at-area-result", "at-stop-result"].map($);
  const MIN_SPACE = 220, MIN_WITH_ERRORS = 400, MIN_ERRORS = 140;   // abaixo disso nao da para ler: a tabela de agentes rola para cima
  let chosen = false;   // true: o humano ajustou a altura da janela; false: ela pode crescer ate a tela

  function layout() {
    if (!panel.offsetParent) return;
    const scrolls = [win, ...lists].map((x) => x.scrollTop);
    const limit = chosen ? win.offsetHeight
      : win.classList.contains("floating") ? innerHeight - 16 : Math.floor(innerHeight * 0.85);
    for (const x of lists) x.style.maxHeight = "none";
    const [cases, area, stop] = lists;
    const top = win.getBoundingClientRect().top - win.scrollTop;
    // O que sobra para as listas de uma coluna, tirando o que ha acima, entre elas e a margem de baixo.
    const space = (last, used, min) => {
      const { bottom } = last.getBoundingClientRect();
      const free = limit - (bottom - top - used) - 24;
      const withoutTable = limit - 72 - (bottom - panel.getBoundingClientRect().top - used) - 24;
      return Math.floor(Math.max(free, Math.min(min, withoutTable), 120));
    };
    const errors = area.classList.contains("has-errors");
    const casesH = cases.offsetHeight, areaH = area.offsetHeight;
    const left = space(area, casesH + areaH, errors ? MIN_WITH_ERRORS : MIN_SPACE);
    const right = space(stop, stop.offsetHeight, MIN_SPACE);
    const shared = Math.min(casesH, left);   // o que as mensagens ocupam sem os erros
    const casesMax = errors ? Math.floor(shared * 0.5) : left - areaH;
    // Com poucas mensagens a metade seria ilegivel: os erros tem um minimo, se houver espaco.
    const areaMax = errors ? Math.max(shared - casesMax, MIN_ERRORS) : left;
    cases.style.maxHeight = `${casesMax}px`;
    area.style.maxHeight = `${Math.min(areaMax, left - Math.min(casesH, casesMax))}px`;
    stop.style.maxHeight = `${right}px`;
    [win, ...lists].forEach((x, i) => { x.scrollTop = scrolls[i]; });
  }

  // Clicar num botao faz a janela crescer (modal-window.js); arrastar a borda fixa a altura.
  panel.addEventListener("click", (e) => { if (e.target.closest("button")) chosen = false; }, true);
  win.addEventListener("window-resized", () => {
    chosen = !!win.style.height;
    layout();
    // Janela menor: quem sai de vista e a tabela de agentes, nao os erros.
    if (lists[1].classList.contains("has-errors")) lists[1].scrollIntoView({ block: "nearest" });
  });
  window.addEventListener("resize", layout);

  // ---- abrir, rodar, salvar

  async function load(projectId) {
    const turn = ++opening;
    const data = await call(`/test${projectId ? `?project_id=${projectId}` : ""}`);
    if (turn !== opening) return;
    info = data;
    slider.value = info.stop_strength;
    stopResults = [];
    showCases([]);
    renderArea([], []);
    renderStop();
    CONTEXT.busy = STOP.busy = slider.disabled = false;
    status("", false, CONTEXT.status);
    status("", false, STOP.status);
    refreshButtons();
    panel.scrollIntoView({ block: "nearest" });
    status(info.migration, !!info.migration);
    if (info.team.length < 2) status("Precisa de outro agente no mesmo projeto.", false, CONTEXT.status);
  }

  // Apaga tudo do agente anterior e trava os botoes ate os dados do proximo chegarem.
  function clearPanel() {
    opening++;   // descarta respostas que ainda estejam a caminho
    showCases([]);
    stopResults = [];
    renderArea([], []);
    renderStop();
    for (const s of [CONTEXT, STOP]) { s.busy = true; status("", false, s.status); }
    status("");
    refreshButtons();
    slider.disabled = true;
  }

  window.closeAgentTest = () => {
    agent = null;
    panel.classList.add("hidden");
    clearPanel();
  };

  window.openAgentTest = async (code, name, projectId) => {
    chosen = false;
    clearPanel();
    agent = { code, name };
    $("at-title").textContent = `Testar ${name}`;
    panel.classList.remove("hidden");
    status("Carregando...", "busy");
    try { await load(projectId); } catch (e) { status(e.message, true); }
  };

  async function guarded(side, message, action) {
    const turn = opening;   // muda ao trocar de agente ou de projeto
    const current = () => turn === opening;
    side.busy = true;
    refreshButtons();
    status(message, "busy", side.status);
    $(side.status).scrollIntoView({ block: "nearest" });
    try {
      const done = await action(current);
      if (current()) status(done, false, side.status);
    } catch (e) {
      if (current()) status(e.message, true, side.status);
    } finally {
      if (current()) { side.busy = false; refreshButtons(); }
    }
  }

  $("at-close").addEventListener("click", closeAgentTest);
  slider.addEventListener("input", renderStop);
  slider.addEventListener("change", async () => {
    try {
      await call("/stop-strength", "PUT", { value: Number(slider.value) });
      status("Força salva.", false, STOP.status);
    } catch (e) { status(e.message, true, STOP.status); }
  });
  $("at-suggest").addEventListener("click", () => {
    // Primeiro as que ja foram salvas neste projeto: na hora e sem gastar tokens.
    if (!$("at-cases").children.length && info.cases.length) {
      showCases(info.cases);
      info.cases = [];
      return status("", false, CONTEXT.status);
    }
    guarded(CONTEXT, "Pedindo sugestões à IA...", async (current) => {
      const data = await call("/test/suggest", "POST", { project_id: info.project_id });
      if (!current()) return;
      showCases(data.cases);   // substitui as anteriores
      renderArea([], []);      // o resultado anterior era de outras mensagens
    });
  });
  $("at-run-context").addEventListener("click", () => guarded(CONTEXT, "Testando compreensão...", async (current) => {
    const data = await call("/test/context", "POST", { project_id: info.project_id, cases: readCases() });
    if (!current()) return;
    renderArea(data.results, data.hints);
    // Depois que a janela se ajustar ao resultado, deixa ele a vista.
    setTimeout(() => $("at-area-result").scrollIntoView({ block: "nearest" }));
  }));
  $("at-run-stop").addEventListener("click", () => guarded(STOP, "Testando interrupção...", async (current) => {
    const data = await call("/test/stop", "POST");
    if (current()) { stopResults = data.results; renderStop(); }
  }));
})();
