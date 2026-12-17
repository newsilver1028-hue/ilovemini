(() => {
  if (!window.isSecureContext || !window.BarcodeDetector || !navigator.mediaDevices?.getUserMedia) return;
  let stopActive = () => {};
  window.addEventListener("pagehide", () => stopActive());
  document.addEventListener("visibilitychange", () => { if (document.hidden) stopActive(); });
  for (const box of document.querySelectorAll(".work-order-qr")) {
    const button = box.querySelector("button"), video = box.querySelector("video");
    const text = box.querySelector("small"), input = box.querySelector("input");
    let session = 0;
    function stop() {
      session++;
      video.srcObject?.getTracks().forEach(t => t.stop());
      video.srcObject = null;
      video.hidden = true;
      button.textContent = "카메라로 읽기";
    }
    box.closest("details")?.addEventListener("toggle", event => {
      if (!event.target.open) stop();
    });
    button.hidden = false;
    button.onclick = async () => {
      const running = video.srcObject;
      stopActive();
      if (running) return;
      stopActive = stop;
      const id = ++session;
      try {
        const detector = new BarcodeDetector({formats: ["qr_code"]});
        const stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: "environment"}}});
        if (id !== session) {
          stream.getTracks().forEach(t => t.stop());
          return;
        }
        video.srcObject = stream;
        video.hidden = false;
        button.textContent = "카메라 끄기";
        await video.play();
        while (id === session) {
          const codes = await detector.detect(video);
          if (id !== session) return;
          const found = codes.find(code => code.rawValue.startsWith("ilovemini://vehicle/"));
          if (found) {
            input.value = found.rawValue;
            text.textContent = "QR을 읽었습니다. 실물 번호판과 대조하세요.";
            stop();
            return;
          }
          await new Promise(resolve => setTimeout(resolve, 250));
        }
      } catch {
        if (id === session) {
          stop();
          text.textContent = "카메라를 열 수 없습니다. QR 리더기를 사용하거나 코드를 붙여넣으세요.";
        }
      }
    };
  }
})();
