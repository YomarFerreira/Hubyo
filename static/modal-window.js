// Janela de Configuracoes: arrastar pelo cabecalho, redimensionar por qualquer borda ou canto.
// Duplo clique no cabecalho volta ao tamanho e posicao padrao.
// Quando um botao mostra campos novos, a janela cresce para eles caberem e depois volta.
(() => {
  const KEY = "hubyo_config_window";
  const MIN_W = 480, MIN_H = 260, GAP = 8;
  const OUT = 8, IN = 3;   // faixa de captura da borda, quase toda para fora: nao cobre a barra de rolagem
  const overlay = document.getElementById("config-modal");
  const box = overlay.querySelector(".modal-content");
  const header = overlay.querySelector(".modal-header");
  let win = null;          // { left, top, width, height } — height null = altura do conteudo
  let action = null;
  let needed = 0;          // altura que o conteudo pede
  let accepted = 0;        // a que ele pedia quando o humano escolheu o tamanho atual
  let grown = 0;           // altura temporaria, enquanto houver campos que nao cabem na escolhida

  try { win = JSON.parse(localStorage.getItem(KEY)); } catch {}
  if (!win || ![win.left, win.top, win.width].every(Number.isFinite)) win = null;

  const clamp = (v, min, max) => Math.max(min, Math.min(v, Math.max(min, max)));

  // Altura natural do conteudo, sem os limites da janela.
  function measure() {
    const { height, maxHeight } = box.style;
    const scroll = box.scrollTop;
    box.style.height = "auto";
    box.style.maxHeight = "none";
    const natural = box.offsetHeight;
    box.style.height = height;
    box.style.maxHeight = maxHeight;
    box.scrollTop = scroll;
    return natural;
  }

  function apply() {
    box.classList.toggle("floating", !!win);
    if (!win) { box.style.cssText = ""; return; }
    // Ajuste so na tela: se a janela do navegador crescer de novo, o tamanho salvo volta.
    const maxH = innerHeight - 2 * GAP;
    const width = clamp(win.width, Math.min(MIN_W, innerWidth - 2 * GAP), innerWidth - 2 * GAP);
    box.style.width = `${width}px`;
    const height = win.height && clamp(Math.max(win.height, grown), Math.min(MIN_H, maxH), maxH);
    const used = height || Math.min(needed || MIN_H, maxH);
    box.style.left = `${clamp(win.left, GAP, innerWidth - width - GAP)}px`;
    box.style.top = `${clamp(win.top, GAP, innerHeight - used - GAP)}px`;   // sobe se faltar espaco embaixo
    box.style.height = height ? `${height}px` : "";
    box.style.maxHeight = `calc(100vh - ${2 * GAP}px)`;   // vale mesmo antes do evento resize
  }

  // O conteudo mudou: cresce se ele passou a pedir mais, encolhe de volta quando pede menos.
  // `asked`: um botao foi clicado, entao o que ele mostra tem que caber, mesmo que ja estivesse
  // aberto. Fora isso, quem diminuiu a janela de proposito e respeitado.
  function fit(asked) {
    if (!win || action || overlay.classList.contains("hidden")) return;
    const before = needed;
    needed = measure();
    if (needed > before || (asked && needed === before)) {
      grown = needed;
      accepted = Math.min(accepted, needed - 1);
    } else if (needed <= accepted) grown = 0;
    else grown = Math.min(grown, needed);
    apply();
  }

  const PANELS = "form, #agent-test";
  let clicked = false;
  box.addEventListener("click", (e) => { if (e.target.closest("button")) clicked = true; }, true);
  new MutationObserver((records) => {
    const inside = records.filter((r) => r.target !== box);
    if (!inside.length) return;
    let reveal = null;
    // Formulario ou painel aberto (ou reaberto) por um botao: garante que fique a vista.
    for (const r of inside) {
      if (r.attributeName === "class" && r.target.matches(PANELS) && r.target.offsetParent) reveal = r.target;
    }
    fit(clicked || !!reveal);
    clicked = false;
    if (reveal) reveal.scrollIntoView({ block: "nearest" });
  }).observe(box, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["class", "style"] });

  // Ao abrir a janela vale o tamanho escolhido; so mudancas a partir dai a fazem crescer.
  new MutationObserver(() => {
    if (!win || overlay.classList.contains("hidden")) return;
    grown = 0;
    needed = accepted = measure();
    apply();
  }).observe(overlay, { attributes: true, attributeFilter: ["class"] });

  function edgeAt(e) {
    const r = box.getBoundingClientRect();
    const { clientX: x, clientY: y } = e;
    if (x < r.left - OUT || x > r.right + OUT || y < r.top - OUT || y > r.bottom + OUT) return "";
    const v = y <= r.top + IN ? "n" : y >= r.bottom - IN ? "s" : "";
    const h = x <= r.left + IN ? "w" : x >= r.right - IN ? "e" : "";
    return v + h;
  }

  overlay.addEventListener("pointermove", (e) => {
    if (!action) {
      const edge = edgeAt(e);
      overlay.style.cursor = box.style.cursor = edge ? `${edge}-resize` : "";
      return;
    }
    const dx = e.clientX - action.x, dy = e.clientY - action.y, s = action.start, edge = action.edge;
    if (!action.moved && Math.hypot(dx, dy) < 3) return;   // clique, nao arraste
    action.moved = true;
    if (!edge) {
      win = { left: clamp(s.left + dx, GAP, innerWidth - s.width - GAP),
              top: clamp(s.top + dy, GAP, innerHeight - s.height - GAP),
              width: s.width, height: action.height };
    } else {
      const right = s.left + s.width, bottom = s.top + s.height;
      win = { left: s.left, top: s.top, width: s.width, height: /[ns]/.test(edge) ? s.height : action.height };
      if (/[ns]/.test(edge)) grown = 0;
      if (edge.includes("e")) win.width = clamp(s.width + dx, MIN_W, innerWidth - s.left - GAP);
      if (edge.includes("s")) win.height = clamp(s.height + dy, MIN_H, innerHeight - s.top - GAP);
      if (edge.includes("w")) { win.left = clamp(s.left + dx, GAP, right - MIN_W); win.width = right - win.left; }
      if (edge.includes("n")) { win.top = clamp(s.top + dy, GAP, bottom - MIN_H); win.height = bottom - win.top; }
    }
    apply();
    if (edge) box.dispatchEvent(new Event("window-resized"));   // agent-test.js refaz a divisao do espaco
  });

  overlay.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const edge = edgeAt(e);
    if (!edge && (!header.contains(e.target) || e.target.closest("button, label"))) return;
    const r = box.getBoundingClientRect();
    action = { edge, x: e.clientX, y: e.clientY, moved: false, height: win ? win.height : null,
               start: { left: r.left, top: r.top, width: r.width, height: r.height } };
    try { overlay.setPointerCapture(e.pointerId); } catch {}
    e.preventDefault();
  });

  function finish() {
    if (action && action.moved) {
      const vertical = /[ns]/.test(action.edge);
      needed = measure();
      if (vertical) accepted = needed;   // so mover ou alargar nao muda a altura escolhida
      apply();
      try { localStorage.setItem(KEY, JSON.stringify(win)); } catch {}
    }
    action = null;
  }
  overlay.addEventListener("pointerup", finish);
  overlay.addEventListener("pointercancel", finish);

  // Com a captura do ponteiro, o dblclick chega no overlay: confere pela posicao.
  overlay.addEventListener("dblclick", (e) => {
    const r = header.getBoundingClientRect();
    const inside = e.clientX > r.left && e.clientX < r.right && e.clientY > r.top && e.clientY < r.bottom;
    if (!inside || e.target.closest("button, label")) return;
    win = null;
    grown = needed = accepted = 0;
    try { localStorage.removeItem(KEY); } catch {}
    apply();
    box.dispatchEvent(new Event("window-resized"));
  });

  window.addEventListener("resize", apply);
  apply();
})();
