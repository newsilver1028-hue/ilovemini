/* Navigation and native list enhancements shared by both signed-in consoles. */
(() => {
  "use strict";
  const one = (selector, parent = document) => parent.querySelector(selector);
  const all = (selector, parent = document) => Array.from(parent.querySelectorAll(selector));
  const nav = one("#pd-navigation");
  if (!nav) return;

  const groups = all(".pd-nav-set", nav);
  function expand(group, open) {
    one(".pd-expand", group).setAttribute("aria-expanded", String(open));
    one(".pd-links", group).hidden = !open;
  }
  for (const group of groups) {
    const button = one(".pd-expand", group);
    expand(group, button.getAttribute("aria-expanded") === "true");
    button.addEventListener("click", () => expand(group, button.getAttribute("aria-expanded") !== "true"));
  }

  const filter = one("#pd-menu-query", nav);
  const normal = value => value.toLowerCase().replace(/[\s·]/g, "");
  filter.addEventListener("input", () => {
    const term = normal(filter.value);
    for (const group of groups) {
      const full = normal(one(".pd-nav-main", group).textContent).includes(term);
      const options = all(".pd-nav-option", group);
      for (const row of options) row.hidden = !full && !normal(row.textContent).includes(term);
      group.hidden = options.every(row => row.hidden);
      expand(group, term ? !group.hidden : group.classList.contains("is-active"));
    }
    for (const section of all(".pd-nav-section", nav)) section.hidden = Boolean(term);
    one(".pd-nav-find span", nav).hidden = !term || groups.some(group => !group.hidden);
  });

  const drawer = one(".pd-drawer");
  const rail = nav.parentElement;
  const compact = matchMedia("(max-width: 1023px)");
  if (drawer && typeof drawer.showModal === "function") {
    for (const link of all(".pd-menu-toggle")) {
      link.addEventListener("click", event => {
        if (!compact.matches) return;
        event.preventDefault();
        drawer.append(nav);
        drawer.showModal();
        one(".pd-nav-close", nav).focus();
      });
    }
    drawer.addEventListener("click", event => {
      if (event.target === drawer || event.target.closest(".pd-nav-close")) {
        event.preventDefault();
        drawer.close();
      } else if (event.target.closest("a")) {
        drawer.close();
      }
    });
    drawer.addEventListener("close", () => rail.append(nav));
    compact.addEventListener("change", () => { if (drawer.open) drawer.close(); });
  }
  document.body.classList.add("pd-ready");

  const popovers = all(".pd-popover");
  for (const popup of popovers) {
    popup.addEventListener("toggle", () => {
      if (popup.open) for (const item of popovers) if (item !== popup) item.open = false;
    });
  }
  for (const event of ["click", "focusin"]) {
    document.addEventListener(event, e => {
      for (const popup of popovers) if (popup.open && !popup.contains(e.target)) popup.open = false;
    });
  }
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      for (const popup of popovers) {
        if (popup.open) {
          popup.open = false;
          one("summary", popup).focus();
        }
      }
    }
    const search = one("#desk-query");
    if (search && event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey &&
        !event.isComposing && !one("dialog[open]") && !event.target.isContentEditable &&
        !event.target.closest("input, select, textarea, [role=textbox]")) {
      event.preventDefault();
      search.focus();
    }
  });

  // Django labels the combined datetime, but each editable part needs a name.
  function labelControl(control, title) {
    if (title && !control.labels?.length && !control.hasAttribute("aria-label") &&
        !control.hasAttribute("aria-labelledby")) control.setAttribute("aria-label", title);
  }
  for (const group of all("#content .datetime")) {
    const field = group.closest(".fieldBox") || group.closest(".form-row");
    const title = one("label", field || group)?.textContent.trim().replace(/[:：]$/, "");
    if (title) for (const input of all("input.vDateField, input.vTimeField", group)) {
      labelControl(input, title + (input.classList.contains("vTimeField") ? " 시간" : " 날짜"));
    }
  }

  // Keep Django's sort links (including multi-column sorting) available
  // when the narrow layout presents each result as a labelled card.
  const table = one("#result_list");
  if (table?.tHead) {
    const columns = Array.from(table.tHead.rows[0].cells);
    const rows = all("tbody tr", table);
    const labelled = rows.length && rows.every(row => row.cells.length === columns.length);
    const labels = columns.map(th => (one(".text", th) || th).textContent.trim());
    if (labelled) {
      for (const row of rows) {
        const subject = all(".field-partner, .field-weekday, .field-service_name", row)
          .map(cell => cell.textContent.trim()).join(" ");
        for (const cell of row.cells) {
          const title = labels[cell.cellIndex];
          cell.dataset.pdLabel = title;
          if (title) for (const input of all("input:not([type=hidden]), select, textarea", cell)) {
            labelControl(input, (subject + " " + title).trim());
          }
        }
      }
    }
    const selector = one("#action-toggle", table);
    if (labelled && (!selector || document.body.classList.contains("ops-desk"))) {
      // Keep Django's original bulk selection input and change handlers in place.
      if (selector) {
        table.classList.add("ops-bulk");
        const selectAll = document.createElement("label");
        selectAll.htmlFor = selector.id;
        selectAll.textContent = "이 페이지 전체 선택";
        selector.setAttribute("aria-label", selectAll.textContent);
        selector.after(selectAll);
        for (const row of rows) {
          const checkbox = one("input.action-select", row);
          if (checkbox) {
            const subject = one("th", row)?.textContent.trim() || row.rowIndex + "번째 행";
            checkbox.setAttribute("aria-label", subject.slice(0, 70) + " 선택");
          }
        }
      }
      const sorts = document.createElement("details");
      sorts.className = "pd-mobile-sort";
      const title = document.createElement("summary");
      title.textContent = "정렬 기준";
      sorts.append(title);
      for (const [i, th] of columns.entries()) {
        const original = one(".text a", th);
        if (!original) continue;
        const link = document.createElement("a");
        link.href = original.href;
        link.textContent = labels[i];
        if (th.classList.contains("sorted")) {
          link.textContent += th.classList.contains("descending") ? " · 내림차순" : " · 오름차순";
        }
        sorts.append(link);
        const remove = one(".sortremove", th);
        if (remove) {
          const reset = document.createElement("a");
          reset.href = remove.href;
          reset.textContent = labels[i] + " 정렬 해제";
          sorts.append(reset);
        }
      }
      if (sorts.childElementCount > 1) table.before(sorts);
      table.classList.add("pd-labelled");
    }
  }
})();
