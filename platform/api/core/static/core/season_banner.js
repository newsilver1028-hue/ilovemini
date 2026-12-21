// Mirror the centered BoxFit.cover used by ManagedSeasonLaunch. The browser
// reads local files only. Never fetch an operator-supplied external URL here.
(() => {
  "use strict";
  const devices = [
    ["iPhone 17 Pro Max", 1320, 2868],
    ["iPhone Air", 1260, 2736],
    ["Galaxy A15", 1080, 2340],
    ["폴드 외부 예시", 1080, 2424],
    ["펼친 폴드 예시", 2076, 2152],
    ["가로 화면 예시", 2340, 1080],
  ];

  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function cropLabel(source, w, h) {
    const scale = Math.max(w / source.naturalWidth, h / source.naturalHeight);
    const x = (source.naturalWidth * scale - w) / 2;
    const y = (source.naturalHeight * scale - h) / 2;
    if (Math.max(x, y) < 0.05) return "잘림 없음";
    return (x > y ? "좌우" : "상하") + " 각 약 " + Math.max(x, y).toFixed(1) + "px 잘림";
  }

  function init() {
    const portrait = document.getElementById("id_image_upload");
    const wide = document.getElementById("id_wide_image_upload");
    if (!portrait || !wide) return;
    const external = document.getElementById("id_image_url");
    const panel = element("section", "", "launch-guide");
    const title = element("strong", "화면별 예상 모습");
    const info = element("div", "점선 안쪽에 글자와 로고를 배치하세요. 안전선은 앱에 표시되지 않습니다.");
    const grid = element("div", "", "launch-phones");
    const toggle = element("button", "안전선 숨기기");
    toggle.type = "button";
    toggle.setAttribute("aria-pressed", "true");
    toggle.addEventListener("click", () => {
      const hidden = grid.classList.toggle("launch-hide-guide");
      toggle.setAttribute("aria-pressed", String(!hidden));
      toggle.textContent = hidden ? "안전선 보기" : "안전선 숨기기";
    });
    panel.append(title, info, toggle, grid);
    (portrait.closest("fieldset") || portrait.parentElement).append(panel);
    const sources = new Map();
    function render() {
      grid.replaceChildren();
      const tall = sources.get(portrait);
      const panorama = sources.get(wide);
      const urlOnly = !tall && external?.value.trim();
      panel.hidden = !(tall || panorama);
      if (panel.hidden) return;
      for (const [device, w, h] of devices) {
        // Match ManagedSeasonLaunch. Display only trusted current media or
        // the locally chosen file. Never request an external URL in admin.
        const useWide = w >= h * .52;
        const source = (useWide && panorama) || tall || (!urlOnly && panorama);
        const card = element("div", "", "launch-card");
        card.append(element("strong", device), element("div", w + "×" + h));
        if (source) {
          const screen = element("div", "", "launch-screen");
          screen.style.aspectRatio = w + " / " + h;
          const photo = source.cloneNode();
          photo.alt = device + "에서 예상되는 시작 광고";
          screen.append(photo);
          card.append(screen, element("div", (source === panorama ? "공용" : "세로") + " · " + cropLabel(source, w, h)));
          if (useWide && !panorama) {
            card.append(element("div", "세로 파일의 상하 잘림에 주의하세요.", "launch-warning"));
          }
        } else {
          card.append(element("div", "외부 주소는 미리보기를 제공하지 않습니다."));
        }
        grid.append(card);
      }
    }

    function watch(input) {
      const clear = document.getElementById("id_clear_" + input.name);
      const width = Number(input.dataset.launchWidth);
      const height = Number(input.dataset.launchHeight);
      const status = element("div", "", "launch-status");
      status.setAttribute("role", "status");
      (input.closest(".form-row") || input.parentElement).append(status);
      let revision = 0;
      let reader;
      function refresh() {
        const current = ++revision;
        sources.delete(input);
        render();
        if (reader && reader.readyState === FileReader.LOADING) reader.abort();
        reader = null;
        const file = input.files[0];
        const saved = input.dataset.launchCurrent;
        status.textContent = "";
        status.className = "launch-status";
        if (!file && (!saved || clear?.checked)) return;
        function warn(message) {
          status.textContent = message;
          status.classList.add("launch-warning");
        }
        if (file && clear?.checked) {
          warn("새 파일을 등록하려면 기존 이미지 제거를 해제하세요.");
          return;
        }
        if (file && (file.size > 5 * 1024 * 1024 ||
            (file.type && !["image/png", "image/jpeg", "image/webp"].includes(file.type)))) {
          warn("5MB 이하의 PNG, JPEG, WebP 파일을 선택하세요.");
          return;
        }
        const source = new Image();
        source.onload = () => {
          if (current !== revision) return;
          const w = source.naturalWidth, h = source.naturalHeight;
          const label = (file ? "선택한 파일 " : "현재 파일 ") + w + "×" + h + "px · ";
          if (w === width && h === height) {
            status.textContent = label + "권장 규격과 일치";
          } else {
            warn(label + "권장 " + width + "×" + height + "px · 가장자리와 선명도를 확인하세요.");
          }
          sources.set(input, source);
          render();
        };
        source.onerror = () => {
          if (current === revision) warn("이미지를 읽을 수 없습니다. 파일을 확인하세요.");
        };
        if (!file) {
          source.src = saved;
          return;
        }
        // Admin CSP permits only same-origin images and data: URLs. Keep
        // the preview in this browser and limit the type to raster artwork.
        reader = new FileReader();
        reader.onload = event => {
          if (current !== revision) return;
          const url = event.target.result;
          if (typeof url !== "string" || !/^data:image\/(?:png|jpeg|webp);base64,/i.test(url)) {
            warn("PNG, JPEG, WebP 이미지 파일을 선택하세요.");
            return;
          }
          source.src = url;
        };
        reader.onerror = () => {
          if (current === revision) warn("이미지 파일을 읽을 수 없습니다. 파일을 다시 선택하세요.");
        };
        reader.readAsDataURL(file);
      }
      input.addEventListener("change", refresh);
      clear?.addEventListener("change", refresh);
      input.form?.addEventListener("reset", () => setTimeout(refresh, 0));
      refresh();
    }
    external?.addEventListener("input", render);
    watch(portrait);
    watch(wide);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
