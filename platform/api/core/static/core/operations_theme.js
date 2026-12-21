/* Reuse Django's existing preference, including choices made in the partner desk. */
(() => {
  "use strict";
  const system = matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  let mode = "auto";
  let group;

  function render(value) {
    mode = value === "dark" || value === "light" ? value : "auto";
    root.dataset.theme = mode;
    root.dataset.imPalette = mode === "auto" ? (system.matches ? "dark" : "light") : mode;
    if (!group) return;
    for (const button of group.querySelectorAll("[data-mode]")) {
      button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
    }
  }
  function restore() {
    try { render(localStorage.getItem("theme")); }
    catch { render(mode); }
  }
  restore();
  system.addEventListener("change", () => render(mode));
  window.addEventListener("storage", event => {
    if (event.key === "theme" || event.key === null) restore();
  });
  window.addEventListener("pageshow", event => { if (event.persisted) restore(); });
  document.addEventListener("DOMContentLoaded", () => {
    group = document.querySelector(".im-modes");
    if (!group) return;
    group.addEventListener("click", event => {
      const button = event.target.closest("button[data-mode]");
      if (!button) return;
      render(button.dataset.mode);
      try { localStorage.setItem("theme", mode); }
      catch { /* The current page still switches when storage is disabled. */ }
    });
    render(mode);
    group.hidden = false;
  });
})();
