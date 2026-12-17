(() => {
  const root = document.querySelector(".estimate-items-editor");
  if (!root || root.dataset.ready) return;
  root.dataset.ready = "true";
  const input = root.querySelector("textarea");
  const booking = input.form.querySelector("[name=booking]");
  const rows = root.querySelector(".estimate-item-rows");
  const addButton = root.querySelector(".add-estimate-item");
  const won = n => n.toLocaleString("ko-KR") + "원";

  function sync() {
    let total = 0;
    const items = Array.from(rows.children, row => {
      const kind = row.querySelector(".kind").value;
      const quantity = row.querySelector(".quantity").valueAsNumber;
      const price = row.querySelector(".price");
      const unit = price.valueAsNumber;
      const amount = unit * quantity;
      price.setCustomValidity(amount > 100000000 ? "항목당 최대 1억 원입니다." : "");
      row.querySelector("output").textContent = Number.isFinite(amount) ? won(amount) : "—";
      if (Number.isFinite(amount)) total += amount;
      const item = {kind, title: row.querySelector(".title").value.trim(), quantity,
        unit_price_krw: unit, amount_krw: amount};
      if (kind === "part") item.part_id = Number(row.querySelector(".part").value);
      return item;
    });
    input.value = JSON.stringify(items);
    addButton.disabled = items.length >= 50;
    root.querySelector(".estimate-total").textContent = "합계 " + won(total);
  }

  function add(item = {}) {
    const row = root.querySelector("template").content.firstElementChild.cloneNode(true);
    const kind = row.querySelector(".kind"), title = row.querySelector(".title");
    const quantity = row.querySelector(".quantity"), price = row.querySelector(".price");
    const part = row.querySelector(".part"), search = row.querySelector("[type=search]");
    const status = row.querySelector("small");
    kind.value = item.kind || (item.part_id ? "part" : "labor");
    title.value = item.title || "";
    quantity.value = item.quantity ?? 1;
    price.value = item.unit_price_krw ?? item.amount_krw ?? "";
    let revision = 0, timer, choices = [];
    async function loadParts() {
      const current = ++revision;
      const enabled = kind.value === "part";
      row.querySelector(".catalog").hidden = !enabled;
      part.required = enabled;
      if (!enabled) return;
      const selected = part.selectedOptions[0];
      part.replaceChildren(new Option("재고 부품 선택", ""));
      if (selected?.value) {
        part.add(selected);
        part.value = selected.value;
      }
      if (!booking?.value) {
        status.textContent = "연결 예약을 먼저 선택하세요.";
        return;
      }
      const url = new URL(input.dataset.partsUrl, location.href);
      url.searchParams.set("booking", booking.value);
      url.searchParams.set("q", search.value.trim());
      status.textContent = "부품 조회 중";
      try {
        const response = await fetch(url);
        if (!response.ok) throw new Error();
        const result = await response.json();
        if (current !== revision) return;
        choices = result.parts;
        for (const p of choices) {
          if (String(p.id) === selected?.value) continue;
          const label = [p.name, p.sku || p.part_number, "재고 " + p.stock_quantity + p.unit,
            won(p.sale_price_krw)].filter(Boolean).join(" · ");
          part.add(new Option(label, p.id));
        }
        status.textContent = result.more ? "첫 50개만 표시됩니다. 검색어를 입력하세요." :
          (choices.length ? "" : "일치하는 부품이 없습니다.");
      } catch {
        if (current === revision) status.textContent = "부품을 불러오지 못했습니다. 다시 검색하세요.";
      }
    }
    if (item.part_id) part.add(new Option(title.value, item.part_id, true, true));
    row.oninput = sync;
    kind.onchange = () => {
      if (kind.value !== "part" && part.value) {
        part.replaceChildren();
        title.value = price.value = search.value = "";
      }
      loadParts();
      sync();
    };
    search.onkeydown = event => { if (event.key === "Enter") event.preventDefault(); };
    search.oninput = () => { clearTimeout(timer); timer = setTimeout(loadParts, 250); };
    part.onchange = () => {
      const chosen = choices.find(p => p.id === Number(part.value));
      if (chosen) {
        title.value = chosen.name;
        price.value = chosen.sale_price_krw;
      } else if (!part.value) {
        title.value = price.value = "";
      }
      sync();
    };
    row.onbookingchange = () => {
      if (kind.value === "part") {
        part.replaceChildren();
        title.value = price.value = search.value = "";
      }
      loadParts();
    };
    row.querySelector(".remove").onclick = () => {
      clearTimeout(timer);
      row.remove();
      if (!rows.children.length) add();
      sync();
    };
    rows.append(row);
    loadParts();
  }
  let initial;
  try { initial = JSON.parse(input.value); } catch { initial = []; }
  (Array.isArray(initial) && initial.length ? initial : [{}]).forEach(item => add(item || {}));
  booking?.addEventListener("change", () => {
    for (const row of rows.children) row.onbookingchange();
    sync();
  });
  addButton.onclick = () => { if (rows.children.length < 50) add(); sync(); };
  input.form.addEventListener("submit", sync);
  sync();
})();
