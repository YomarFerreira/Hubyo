// Tema claro ou escuro (padrao), lembrado neste navegador. Carrega antes da pagina para ela
// nao piscar no tema errado.
(() => {
  const KEY = "hubyo_theme";
  const root = document.documentElement;

  function apply(theme) {
    root.dataset.theme = theme;
    const button = document.getElementById("btn-theme");
    if (button) {
      button.title = theme === "light" ? "Mudar para o tema escuro" : "Mudar para o tema claro";
      button.setAttribute("aria-label", button.title);
    }
    window.dispatchEvent(new Event("themechange"));
  }

  let saved = null;
  try { saved = localStorage.getItem(KEY); } catch {}
  apply(saved === "light" ? "light" : "dark");

  document.addEventListener("DOMContentLoaded", () => {
    apply(root.dataset.theme);
    document.getElementById("btn-theme").onclick = () => {
      const theme = root.dataset.theme === "light" ? "dark" : "light";
      try { localStorage.setItem(KEY, theme); } catch {}
      apply(theme);
    };
  });
  // Outra aba do Hubyo trocou o tema.
  window.addEventListener("storage", (e) => { if (e.key === KEY) apply(e.newValue === "light" ? "light" : "dark"); });
})();
