/* Only authorized navigation items rendered by Django participate in search. */
(() => {
  const heading = document.querySelector(".ops-list-head");
  const actions = document.querySelector("#content-main > .object-tools");
  if (heading && actions?.querySelector("li")) heading.append(actions);

  const drawer = document.querySelector(".pd-drawer");
  drawer?.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.isComposing) {
      event.preventDefault();
      drawer.close();
    }
  });
  drawer?.addEventListener("close", () => {
    const filter = document.getElementById("pd-menu-query");
    if (filter?.value) {
      filter.value = "";
      filter.dispatchEvent(new Event("input"));
    }
  });

  const search = document.getElementById("desk-query");
  const box = document.querySelector(".ops-results");
  if (!search || !box) return;
  const list = box.querySelector("[role=listbox]");
  const message = box.querySelector("[role=status]");
  const norm = text => text.toLowerCase().replace(/[\s·]/g, "");
  const options = Array.from(document.querySelectorAll("#pd-navigation .pd-nav-option > a:first-child"), link => {
    const group = link.closest(".pd-nav-set").querySelector(".pd-nav-main a").textContent.trim();
    const title = link.textContent.trim();
    return {group, title, url: link.href, terms: norm(group + title)};
  });
  let index = -1;
  function close() {
    box.hidden = true;
    search.setAttribute("aria-expanded", "false");
    search.removeAttribute("aria-activedescendant");
    index = -1;
  }
  function select(i) {
    if (!list.children.length) return;
    list.children[index]?.setAttribute("aria-selected", "false");
    index = (i + list.children.length) % list.children.length;
    const current = list.children[index];
    current.setAttribute("aria-selected", "true");
    search.setAttribute("aria-activedescendant", current.id);
    current.scrollIntoView({block: "nearest"});
  }
  function update() {
    close();
    const words = search.value.trim().toLowerCase().split(/\s+/).map(norm).filter(Boolean);
    if (!words.length) return;
    const matches = options.filter(item => words.every(word => item.terms.includes(word)))
      .sort((a, b) => Number(norm(b.title).includes(words[0])) - Number(norm(a.title).includes(words[0])));
    list.replaceChildren();
    matches.forEach((item, i) => {
      const link = document.createElement("a");
      const section = document.createElement("small");
      link.href = item.url;
      link.id = "ops-match-" + i;
      link.tabIndex = -1;
      link.setAttribute("role", "option");
      link.setAttribute("aria-selected", "false");
      section.textContent = item.group;
      link.append(item.title, section);
      list.append(link);
    });
    box.hidden = false;
    search.setAttribute("aria-expanded", "true");
    message.textContent = matches.length ? matches.length + "개 메뉴" : "일치하는 메뉴가 없습니다.";
  }
  search.addEventListener("input", update);
  search.addEventListener("focus", update);
  search.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      search.value = "";
      close();
    } else if (!box.hidden && ["ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault();
      select(event.key === "ArrowDown" ? index + 1 : index < 0 ? list.children.length - 1 : index - 1);
    } else if (!box.hidden && event.key === "Enter") {
      event.preventDefault();
      list.children[Math.max(0, index)]?.click();
    }
  });
  for (const event of ["focusin", "click"]) document.addEventListener(event, e => {
    if (!e.target.closest(".ops-search")) close();
  });
})();

(() => {
  const inbox = document.querySelector("[data-inbox]");
  if (!inbox) return;
  const message = inbox.querySelector("[data-refresh]");
  const ping = document.querySelector(".pd-ping");
  if (ping) ping.hidden = !Number(document.querySelector('[data-count="applications"]').textContent);
  let busy = false;
  async function updateCounts() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(inbox.dataset.inbox, {cache: "no-store"});
      if (!response.ok || response.redirected) throw new Error();
      const data = await response.json();
      for (const counter of document.querySelectorAll("[data-count]")) {
        const value = data[counter.dataset.count];
        if (!Number.isInteger(value)) continue;
        counter.textContent = value;
        const metric = counter.closest(".pd-new");
        metric?.classList.toggle("is-pending", value > 0);
        if (counter.dataset.count === "applications") {
          metric.setAttribute("title", "업체 권한 승인 대기 " + value + "건");
          if (ping) ping.hidden = !value;
        }
      }
      message.textContent = data.revision !== inbox.dataset.revision
        ? "예약 변동 · 일정은 새로고침 후 반영됩니다."
        : new Date().toLocaleTimeString("ko-KR") + " 접수함 확인";
    } catch {
      message.textContent = "접수함 갱신 실패 · 새로고침하세요.";
    } finally {
      busy = false;
    }
  }
  setInterval(updateCounts, 30000);
  document.addEventListener("visibilitychange", updateCounts);
})();
