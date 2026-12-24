// Teia de conversas: grafo de forcas em canvas.
// Nos: conversas, agentes e o humano. Arestas: quem falou em cada conversa e uma
// ligacao fraca entre conversas da mesma categoria. A simulacao para quando assenta.
(() => {
  const canvas = document.getElementById("graph-canvas");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const panel = document.getElementById("graph-panel");

  const HL = "#8b6cff";          // roxo do destaque (vizinhos do no sob o mouse)
  const C = {};                  // cores do tema atual, de styles.css
  function readColors() {
    const css = getComputedStyle(document.documentElement);
    for (const name of ["thread", "done", "label", "edge", "edge-cat"]) C[name] = css.getPropertyValue(`--graph-${name}`).trim();
    C.text = css.getPropertyValue("--text").trim();
    C.light = document.documentElement.dataset.theme === "light";
  }
  readColors();
  window.addEventListener("themechange", () => { readColors(); draw(); });

  // Mesma regra de .who em styles.css: cor clara demais escurece no tema claro.
  const ink = (color) => (C.light ? `oklch(from ${color} min(l, .48) c h)` : color);

  let nodes = [];                // {id, kind, label, threadId, r, color, x, y, vx, vy, fixed}
  let edges = [];                // {s, t, w, cat}
  let byId = new Map();
  let neighbors = new Map();     // id -> Set(id)
  let alpha = 0;
  let shake = 0;                 // chacoalhada ao abrir ou trocar de projeto; perde forca sozinha
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  let raf = 0;
  let W = 0, H = 0, dpr = 1;
  const view = { x: 0, y: 0, k: 1 };   // pan/zoom: tela = mundo * k + (x, y)
  let hover = null, drag = null, pan = null, moved = false;
  let userView = false;          // depois que o usuario mexe no zoom/pan, paramos de auto-enquadrar

  // ---------------------------------------------------------------- dados --

  async function refresh() {
    if (panel.classList.contains("collapsed")) { refresh.pending = true; return; }
    if (!state.configLoaded) return;   // sem o projeto viriam as conversas de todos; loadThreads chama de novo
    const project = state.projectId;
    let data;
    try {
      const res = await fetch("/api/graph" + (typeof projectQS === "function" ? projectQS() : ""));
      if (!res.ok) return;
      data = await res.json();
    } catch { return; }
    if (project !== state.projectId) return;   // trocou de projeto enquanto a resposta vinha
    const arrived = shown !== project;
    shown = project;
    build(data);
    if (arrived && !calm.matches) shake = 5;
  }

  let shown;                     // projeto desenhado agora
  let _timer = 0;
  function refreshSoon() {
    clearTimeout(_timer);
    // Projeto novo aparece na hora; mensagens em sequencia esperam e viram um pedido so.
    _timer = setTimeout(refresh, shown === state.projectId ? 800 : 0);
  }

  function build({ threads, links }) {
    const old = byId;
    const next = [];
    const add = (n) => {
      const prev = old.get(n.id);
      if (prev) Object.assign(n, { x: prev.x, y: prev.y, vx: prev.vx, vy: prev.vy });
      else {
        // nasce perto do centro com um pouco de ruido, a simulacao espalha
        const a = Math.random() * Math.PI * 2, d = 40 + Math.random() * 80;
        Object.assign(n, { x: Math.cos(a) * d, y: Math.sin(a) * d, vx: 0, vy: 0 });
      }
      next.push(n);
    };

    const who = new Set(links.map((l) => l.who));
    if (who.has("__human__")) {
      add({ id: "h", kind: "human", label: state.humanProfile.display_name,
            color: state.humanProfile.color, r: 9 });
    }
    (typeof projectAgents === "function" ? projectAgents() : state.agents).forEach((a) => {
      if (!who.has(a.code)) return;
      add({ id: "a:" + a.code, kind: "agent", label: a.display_name || a.code,
            color: a.color || "#6c8bff", r: 9 });
    });
    threads.forEach((t) => {
      add({ id: "t:" + t.id, kind: "thread", threadId: t.id, label: t.title,
            status: t.status, category: t.category || "Geral",
            r: 3.5 + Math.min(7, Math.sqrt(Number(t.messages) || 0) * 0.9) });
    });

    byId = new Map(next.map((n) => [n.id, n]));
    edges = [];
    links.forEach((l) => {
      const s = l.who === "__human__" ? "h" : "a:" + l.who;
      const t = "t:" + l.thread_id;
      if (byId.has(s) && byId.has(t)) edges.push({ s, t, w: Number(l.messages) || 1, cat: false });
    });
    // mesma categoria: corrente pela ordem de recencia (evita n^2 linhas)
    const lastOfCat = new Map();
    threads.forEach((t) => {
      const cat = t.category || "Geral";
      const prev = lastOfCat.get(cat);
      if (prev != null) edges.push({ s: "t:" + prev, t: "t:" + t.id, w: 1, cat: true });
      lastOfCat.set(cat, t.id);
    });

    neighbors = new Map(next.map((n) => [n.id, new Set()]));
    edges.forEach((e) => { neighbors.get(e.s).add(e.t); neighbors.get(e.t).add(e.s); });
    nodes = next;
    if (hover && !byId.has(hover.id)) hover = null;
    reheat(old.size ? 0.5 : 1);
  }

  // ----------------------------------------------------------- simulacao --

  function tick() {
    const n = nodes.length;
    // repulsao entre todos (n e pequeno: dezenas/centenas de nos)
    for (let i = 0; i < n; i++) {
      const a = nodes[i];
      for (let j = i + 1; j < n; j++) {
        const b = nodes[j];
        let dx = b.x - a.x, dy = b.y - a.y;
        let d2 = dx * dx + dy * dy;
        if (d2 < 0.01) { dx = Math.random() - 0.5; dy = Math.random() - 0.5; d2 = 0.25; }
        if (d2 > 90000) continue;
        const f = (500 * alpha) / d2;
        a.vx -= dx * f; a.vy -= dy * f;
        b.vx += dx * f; b.vy += dy * f;
      }
    }
    // molas
    edges.forEach((e) => {
      const a = byId.get(e.s), b = byId.get(e.t);
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.sqrt(dx * dx + dy * dy) || 1;
      const rest = e.cat ? 70 : 55;
      const k = (e.cat ? 0.02 : 0.05) * alpha;
      const f = ((d - rest) / d) * k;
      a.vx += dx * f; a.vy += dy * f;
      b.vx -= dx * f; b.vy -= dy * f;
    });
    // chacoalhada: cada bolinha balanca no proprio ritmo
    if (shake > 0.05) {
      const now = performance.now() / 1000;
      nodes.forEach((p, i) => {
        p.vx += Math.sin(now * (7 + i % 3) + i * 2.4) * shake;
        p.vy += Math.cos(now * (8 + i % 3) + i * 1.7) * shake;
      });
      shake *= 0.972;
    }
    // gravidade fraca pro centro + amortecimento
    nodes.forEach((p) => {
      p.vx -= p.x * 0.012 * alpha;
      p.vy -= p.y * 0.012 * alpha;
      if (p.fixed) { p.vx = p.vy = 0; return; }
      p.vx *= 0.6; p.vy *= 0.6;
      p.x += p.vx; p.y += p.vy;
    });
    alpha *= 0.985;
  }

  function reheat(a = 0.6) {
    alpha = Math.max(alpha, a);
    loop();
  }

  function loop() {
    if (raf) return;
    const step = () => {
      raf = 0;
      if (alpha > 0.004) { tick(); if (!userView) fit(0.15); }
      draw();
      // continua enquanto a teia se mexe, ha arraste ou alguem esta trabalhando (pulso)
      if (alpha > 0.004 || drag || hasActivity()) raf = requestAnimationFrame(step);
    };
    raf = requestAnimationFrame(step);
  }

  function hasActivity() {
    return state.activeSessions && state.activeSessions.size > 0;
  }
  function activeKeys() {
    const agents = new Set(), threads = new Set();
    (state.activeSessions || new Map()).forEach((_, key) => {
      const i = key.indexOf(":");
      agents.add("a:" + key.slice(0, i));
      threads.add("t:" + key.slice(i + 1));
    });
    return { agents, threads };
  }

  // Enquadra a teia inteira no painel (suave: ease = fracao do caminho por quadro).
  function fit(ease = 1) {
    if (!W || !nodes.length) return;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    nodes.forEach((p) => {
      x0 = Math.min(x0, p.x - p.r); x1 = Math.max(x1, p.x + p.r);
      y0 = Math.min(y0, p.y - p.r); y1 = Math.max(y1, p.y + p.r + 14);  // 14 = rotulo
    });
    const padX = 55, padY = 28;   // padX: espaco pros rotulos nas bordas laterais
    const k = Math.min(1.8, Math.max(0.3,
      Math.min((W - padX * 2) / Math.max(1, x1 - x0), (H - padY * 2) / Math.max(1, y1 - y0))));
    const tx = W / 2 - ((x0 + x1) / 2) * k, ty = H / 2 - ((y0 + y1) / 2) * k;
    view.k += (k - view.k) * ease;
    view.x += (tx - view.x) * ease;
    view.y += (ty - view.y) * ease;
  }

  // ------------------------------------------------------------- desenho --

  function resize() {
    const r = canvas.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const first = !W;
    dpr = window.devicePixelRatio || 1;
    W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    if (first) { view.x = W / 2; view.y = H / 2; }
    if (!userView) fit(1);
    draw();
  }

  function draw() {
    if (!W) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.setTransform(dpr * view.k, 0, 0, dpr * view.k, dpr * view.x, dpr * view.y);

    const focus = hover || null;
    const near = focus ? neighbors.get(focus.id) : null;
    const activeThread = state.activeThreadId != null ? "t:" + state.activeThreadId : null;
    const act = activeKeys();
    const pulse = 0.5 + 0.5 * Math.sin(performance.now() / 260);

    // linhas
    edges.forEach((e) => {
      const a = byId.get(e.s), b = byId.get(e.t);
      const lit = focus && (e.s === focus.id || e.t === focus.id);
      ctx.strokeStyle = lit ? HL : e.cat ? C["edge-cat"] : C.edge;
      ctx.globalAlpha = focus && !lit ? 0.35 : 1;
      ctx.lineWidth = (lit ? 1.4 : e.cat ? 0.6 : Math.min(2.2, 0.5 + Math.log2(e.w) * 0.35)) / view.k;
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    });
    ctx.globalAlpha = 1;

    // bolinhas
    nodes.forEach((p) => {
      const isFocus = focus && p.id === focus.id;
      const isNear = near && near.has(p.id);
      const dim = focus && !isFocus && !isNear;
      let fill = p.kind === "thread" ? (p.status === "open" ? C.thread : C.done) : ink(p.color);
      if (isFocus && p.kind === "thread") fill = HL;
      ctx.globalAlpha = dim ? 0.25 : 1;

      if (act.agents.has(p.id) || act.threads.has(p.id)) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r + 3 + pulse * 4, 0, Math.PI * 2);
        ctx.fillStyle = p.kind === "thread" ? HL : ink(p.color);
        ctx.globalAlpha *= 0.2;
        ctx.fill();
        ctx.globalAlpha = dim ? 0.25 : 1;
      }
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = fill;
      ctx.fill();
      if (p.id === activeThread) {
        ctx.lineWidth = 2 / view.k;
        ctx.strokeStyle = C.text;
        ctx.stroke();
      }
    });

    // rotulos: agentes sempre; conversas com zoom, no foco/vizinhanca ou a aberta
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    nodes.forEach((p) => {
      const isFocus = focus && p.id === focus.id;
      const isNear = near && near.has(p.id);
      const show = p.kind !== "thread" || isFocus || isNear || p.id === activeThread || view.k > 1.6;
      if (!show) return;
      const dim = focus && !isFocus && !isNear;
      const size = (p.kind === "thread" ? 10 : 11.5) / view.k;
      ctx.font = `${p.kind === "thread" ? 400 : 600} ${size}px system-ui, sans-serif`;
      ctx.globalAlpha = dim ? 0.25 : isFocus ? 1 : 0.8;
      ctx.fillStyle = p.kind === "thread" ? C.label : ink(p.color);
      let label = p.label || "";
      if (p.kind === "thread" && !isFocus && label.length > 28) label = label.slice(0, 27) + "…";
      ctx.fillText(label, p.x, p.y + p.r + 3 / view.k);
    });
    ctx.globalAlpha = 1;
  }

  // ---------------------------------------------------------- interacao --

  function toWorld(evt) {
    const r = canvas.getBoundingClientRect();
    return { x: (evt.clientX - r.left - view.x) / view.k, y: (evt.clientY - r.top - view.y) / view.k };
  }
  function hit(pt) {
    let best = null, bestD = Infinity;
    nodes.forEach((p) => {
      const d = Math.hypot(p.x - pt.x, p.y - pt.y);
      const reach = p.r + 5 / view.k;
      if (d < reach && d < bestD) { best = p; bestD = d; }
    });
    return best;
  }

  canvas.addEventListener("mousedown", (evt) => {
    const pt = toWorld(evt);
    const p = hit(pt);
    moved = false;
    if (p) { drag = p; p.fixed = true; reheat(0.3); }
    else pan = { x: evt.clientX - view.x, y: evt.clientY - view.y };
    evt.preventDefault();
  });

  window.addEventListener("mousemove", (evt) => {
    if (drag) {
      const pt = toWorld(evt);
      drag.x = pt.x; drag.y = pt.y;
      moved = true;
      reheat(0.3);
      return;
    }
    if (pan) {
      view.x = evt.clientX - pan.x; view.y = evt.clientY - pan.y;
      moved = true;
      userView = true;
      draw();
      return;
    }
    if (evt.target !== canvas) {
      if (hover) { hover = null; draw(); }
      return;
    }
    const p = hit(toWorld(evt));
    if (p !== hover) {
      hover = p;
      canvas.style.cursor = p ? "pointer" : "grab";
      canvas.title = p && p.kind === "thread" ? `${p.label}\n${p.category} · ${p.status}` : "";
      draw();
    }
  });

  window.addEventListener("mouseup", () => {
    if (drag) {
      const p = drag;
      p.fixed = false;
      drag = null;
      if (!moved && p.kind === "thread" && typeof selectThread === "function") {
        selectThread(p.threadId, p.label);
      }
    }
    pan = null;
  });

  canvas.addEventListener("mouseleave", () => {
    if (!drag && hover) { hover = null; draw(); }
  });

  canvas.addEventListener("wheel", (evt) => {
    evt.preventDefault();
    const r = canvas.getBoundingClientRect();
    const mx = evt.clientX - r.left, my = evt.clientY - r.top;
    const k = Math.min(4, Math.max(0.3, view.k * Math.exp(-evt.deltaY * 0.0015)));
    view.x = mx - ((mx - view.x) * k) / view.k;
    view.y = my - ((my - view.y) * k) / view.k;
    view.k = k;
    userView = true;
    draw();
  }, { passive: false });

  canvas.addEventListener("dblclick", () => {
    // duplo clique no fundo volta a enquadrar tudo automaticamente
    if (hover) return;
    userView = false;
    fit(1);
    draw();
  });

  new ResizeObserver(resize).observe(canvas);

  // ------------------------------------------------------ abrir/recolher --

  const KEY = "hubyo_graph_collapsed";
  function setCollapsed(c) {
    panel.classList.toggle("collapsed", c);
    const btn = document.getElementById("graph-toggle");
    if (btn) { btn.innerHTML = c ? "&#9673; Teia" : "&#8722;"; }
    try { localStorage.setItem(KEY, c ? "1" : "0"); } catch {}
    if (!c) {
      requestAnimationFrame(() => {
        resize();
        if (refresh.pending || !nodes.length) { refresh.pending = false; refresh(); }
      });
    }
  }
  document.getElementById("graph-toggle")?.addEventListener("click", () =>
    setCollapsed(!panel.classList.contains("collapsed")));
  let startCollapsed = false;
  try { startCollapsed = localStorage.getItem(KEY) === "1"; } catch {}
  setCollapsed(startCollapsed);

  window.HubGraph = {
    refresh: refreshSoon,
    redraw: () => { draw(); if (hasActivity()) loop(); },
  };
})();
