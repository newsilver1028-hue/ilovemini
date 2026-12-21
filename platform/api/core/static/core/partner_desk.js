/* All business actions are server links. This file only enhances navigation
   and refreshes the same read-only intake counters as the reception desk. */
(() => {
  "use strict";
  const one = (selector, parent = document) => parent.querySelector(selector);
  const all = (selector, parent = document) => Array.from(parent.querySelectorAll(selector));
  const nav = one("#pd-navigation");
  if (!nav) return;

  function revealGuide() {
    const guide = one("#pd-help");
    if (guide && location.hash === "#pd-help") guide.open = true;
  }
  revealGuide();
  window.addEventListener("hashchange", revealGuide);
  one(".pd-nav-help")?.addEventListener("click", () => {
    const guide = one("#pd-help");
    if (guide) guide.open = true;
  });

  const toggle = one(".pd-toggle-tasks");
  if (toggle) {
    const rows = all("#pd-task-list > :nth-child(n+4)");
    const show = open => {
      for (const row of rows) row.hidden = !open;
      toggle.setAttribute("aria-expanded", String(open));
      toggle.textContent = open ? "접기" : "더 보기";
    };
    toggle.hidden = false;
    show(false);
    toggle.addEventListener("click", () => show(toggle.getAttribute("aria-expanded") !== "true"));
  }

  const notice = one("[data-counts-url]");
  if (!notice) return;
  let busy = false;
  const message = text => {
    one("span", notice).textContent = text;
    notice.hidden = !text;
  };
  async function refresh() {
    if (document.hidden || busy) return;
    busy = true;
    try {
      const response = await fetch(notice.dataset.countsUrl, {cache: "no-store"});
      if (!response.ok || response.redirected) throw new Error();
      const data = await response.json();
      for (const key of ["total", "unattended", "applications"]) {
        for (const node of all("[data-pd-" + key + "]")) node.textContent = data[key] ?? "–";
      }
      one(".pd-new").classList.toggle("is-pending", data.total > 0);
      const ping = one(".pd-ping");
      if (ping) ping.hidden = !data.total && !data.applications;
      const hint = one("[data-pd-delayed]");
      if (hint) hint.textContent = "1시간 이상 미응답 " + data.delayed + "건 · " + new Date().toLocaleTimeString("ko-KR") + " 확인";
      message(data.revision !== notice.dataset.revision ? "예약이 변경되었습니다. 새로고침하면 목록에도 반영됩니다." : "");
    } catch {
      message("예약 현황 갱신 실패 · 다시 로그인하거나 새로고침하세요.");
    } finally {
      busy = false;
    }
  }
  setInterval(refresh, 30000);
  document.addEventListener("visibilitychange", refresh);
})();
