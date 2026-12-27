(() => {
  function init() {
    const upload = document.getElementById("id_logo_upload");
    const clear = document.getElementById("id_clear_logo");
    const preview = document.getElementById("partner-logo-preview");
    if (!upload || !clear || !preview) return;
    const initial = Array.from(preview.childNodes);
    let revision = 0;
    function redraw() {
      const current = ++revision;
      const file = upload.files[0];
      if (clear.checked) {
        preview.textContent = "저장하면 로고가 삭제되고 기본 아이콘이 표시됩니다.";
        return;
      }
      if (!file) {
        preview.replaceChildren(...initial);
        return;
      }
      if (!["image/png", "image/jpeg", "image/webp"].includes(file.type) ||
          file.size > 5 * 1024 * 1024) {
        preview.textContent = "5MB 이하의 PNG, JPEG, WebP 이미지를 선택해 주세요.";
        return;
      }
      const reader = new FileReader();
      const error = () => {
        if (revision === current) preview.textContent = "로고 파일을 확인해 주세요.";
      };
      reader.onerror = error;
      reader.onload = () => {
        if (revision !== current) return;
        const img = new Image(72, 72);
        img.alt = "저장할 업체 로고";
        img.style.cssText = "object-fit:contain;background:white;border-radius:10px;padding:5px";
        img.onerror = error;
        img.onload = () => {
          if (revision === current) preview.replaceChildren(img, " 저장 전 미리보기");
        };
        img.src = reader.result;
      };
      reader.readAsDataURL(file);
    }
    upload.addEventListener("change", () => {
      if (upload.files.length) clear.checked = false;
      redraw();
    });
    clear.addEventListener("change", () => {
      if (clear.checked) upload.value = "";
      redraw();
    });
    redraw();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
