(() => {
  if (globalThis.__tranlateImageTranslator?.alive?.()) return;
  try {
    globalThis.__tranlateImageTranslator?.destroy?.();
  } catch {
    // Ignore stale cleanup
  }

  const MIN_IMG_WIDTH = 150;
  const MIN_IMG_HEIGHT = 120;

  let settings = {
    enabled: true,
    sourceLanguage: 'auto',
    targetLanguage: 'vi',
    provider: 'gtx',
    fontScale: 1.0,
    imageAutoScroll: false,
    imageHoverButton: true,
  };

  // Map<Element, ImageState>
  // ImageState: { el, anchor, shadow, layerEl, btnEl, status, blocks, hiddenOverlay, srcSig, ro }
  const trackedStates = new Map();
  let globalOverlayHidden = false;
  let autoScrollActive = false;
  let activeHoverState = null;
  let fabHost = null;
  let fabShadow = null;
  let fabDismissed = false;

  // Concurrency queue for image OCR + translation (max 2 parallel so scrolling stays smooth)
  const translateQueue = [];
  let activeWorkers = 0;
  const MAX_CONCURRENT = 2;

  const anchorSheet = new CSSStyleSheet();
  anchorSheet.replaceSync(`
    :host {
      all: initial;
      display: block;
      position: absolute;
      pointer-events: none;
      z-index: 25;
      font-family: "Segoe UI", Arial, "Helvetica Neue", Roboto, sans-serif !important;
      -webkit-font-smoothing: antialiased;
    }

    .canvas-layer {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      pointer-events: none;
      overflow: hidden;
    }

    .canvas-layer[hidden] {
      display: none !important;
    }

    .bubble {
      position: absolute;
      box-sizing: border-box;
      display: flex;
      align-items: center;
      justify-content: center;
      text-align: center;
      padding: 3px 6px;
      border-radius: 6px;
      font-family: "Segoe UI", Arial, "Helvetica Neue", Roboto, sans-serif !important;
      font-variant-east-asian: normal !important;
      font-feature-settings: normal !important;
      font-weight: 600;
      line-height: 1.28;
      letter-spacing: normal !important;
      word-break: break-word;
      overflow-wrap: break-word;
      pointer-events: auto;
      user-select: text;
      cursor: default;
      transition: opacity 140ms ease, transform 140ms ease;
    }

    .bubble.light {
      background: rgba(255, 255, 255, 0.96);
      color: #0f172a;
      border: 1px solid rgba(15, 23, 42, 0.14);
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.16);
    }

    .bubble.dark {
      background: rgba(15, 18, 28, 0.93);
      color: #f8fafc;
      border: 1px solid rgba(255, 255, 255, 0.16);
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.38);
    }

    .bubble.textured {
      background: rgba(17, 19, 27, 0.56);
      backdrop-filter: blur(2px);
      color: #ffffff;
      border: none;
      font-weight: 700;
      -webkit-text-stroke: 0.6px #11131b;
      text-shadow:
        -1.5px -1.5px 0 #11131b,
         1.5px -1.5px 0 #11131b,
        -1.5px  1.5px 0 #11131b,
         1.5px  1.5px 0 #11131b,
         0px    2px   4px rgba(0, 0, 0, 0.7);
    }

    .bubble:hover {
      z-index: 10;
    }

    .corner-bar {
      position: absolute;
      top: 8px;
      right: 8px;
      display: flex;
      align-items: center;
      gap: 4px;
      pointer-events: auto;
      z-index: 30;
      opacity: 0;
      transform: translateY(-2px);
      transition: opacity 150ms ease, transform 150ms ease;
    }

    .corner-bar.visible {
      opacity: 1;
      transform: translateY(0);
    }

    .act-btn {
      appearance: none;
      border: 1px solid rgba(255, 255, 255, 0.18);
      background: rgba(17, 19, 28, 0.9);
      backdrop-filter: blur(6px);
      color: #f3f4f8;
      font-family: "Segoe UI", Arial, sans-serif;
      font-size: 12px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 999px;
      cursor: pointer;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.35);
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }

    .act-btn:hover {
      background: #8b74ff;
      color: #0e1017;
      border-color: #a491ff;
    }

    .act-btn[data-state="busy"] {
      background: rgba(45, 38, 84, 0.92);
      color: #d8cfff;
      cursor: wait;
    }

    .act-btn[data-state="done"] {
      background: rgba(20, 46, 38, 0.92);
      color: #6ee7b7;
      border-color: rgba(110, 231, 183, 0.35);
    }

    .act-btn[data-state="error"] {
      background: rgba(68, 24, 30, 0.92);
      color: #fca5a5;
      border-color: rgba(252, 165, 165, 0.35);
    }
  `);

  function isQualifyingElement(el) {
    if (!el || !(el instanceof HTMLElement)) return false;
    const tag = el.tagName;
    if (tag !== 'IMG' && tag !== 'CANVAS') return false;
    if (el.closest('[data-tranlate-ignore="1"]')) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < MIN_IMG_WIDTH || rect.height < MIN_IMG_HEIGHT) return false;
    if (tag === 'IMG') {
      const src = el.currentSrc || el.src || '';
      if (src.startsWith('data:image/svg') || src.endsWith('.svg')) return false;
    }
    return true;
  }

  function getElementSignature(el) {
    if (el.tagName === 'IMG') {
      return `${el.currentSrc || el.src || ''}:${el.naturalWidth}x${el.naturalHeight}`;
    }
    return `canvas:${el.width}x${el.height}`;
  }

  function syncAnchorGeometry(state) {
    const { el, anchor } = state;
    if (!el.isConnected || !anchor.isConnected) return;
    const w = el.clientWidth || el.offsetWidth;
    const h = el.clientHeight || el.offsetHeight;
    anchor.style.left = `${el.offsetLeft}px`;
    anchor.style.top = `${el.offsetTop}px`;
    anchor.style.width = `${w}px`;
    anchor.style.height = `${h}px`;
  }

  function computeBubbleFontSize(block, elWidth, elHeight) {
    const boxW = Math.max(28, block.w * elWidth);
    const boxH = Math.max(18, block.h * elHeight);
    const charCount = Math.max(1, (block.translation || '').length);
    const areaPerChar = (boxW * boxH) / Math.max(4, charCount * 1.38);
    const estimated = Math.sqrt(areaPerChar) * 0.92;
    const scale = Number(settings.fontScale) || 1.0;
    return Math.round(Math.max(11, Math.min(22, estimated)) * scale);
  }

  function renderBlocksInState(state) {
    const { el, layerEl, blocks, hiddenOverlay } = state;
    layerEl.replaceChildren();
    layerEl.hidden = Boolean(hiddenOverlay || globalOverlayHidden || !blocks?.length);
    if (!blocks?.length) return;

    const elW = el.clientWidth || el.offsetWidth || 600;
    const elH = el.clientHeight || el.offsetHeight || 800;

    const frag = document.createDocumentFragment();
    for (const b of blocks) {
      if (!b.translation) continue;
      const div = document.createElement('div');
      div.className = `bubble ${b.isTextured ? 'textured' : b.isDarkBg ? 'dark' : 'light'}`;
      div.lang = 'vi';
      div.style.left = `${(b.x * 100).toFixed(2)}%`;
      div.style.top = `${(b.y * 100).toFixed(2)}%`;
      div.style.width = `${(b.w * 100).toFixed(2)}%`;
      div.style.minHeight = `${(b.h * 100).toFixed(2)}%`;
      div.style.fontSize = `${computeBubbleFontSize(b, elW, elH)}px`;
      if (!b.isTextured && b.bgColor) {
        div.style.background = b.bgColor;
        if (b.fgColor) div.style.color = b.fgColor;
        div.style.border = 'none';
        div.style.boxShadow = 'none';
      }
      div.textContent = String(b.translation).normalize('NFC');
      if (b.source) {
        div.title = `Gốc: ${b.source}`;
      }
      frag.appendChild(div);
    }
    layerEl.appendChild(frag);
  }

  function updateCornerButton(state) {
    const { btnEl, retranslateBtn, cornerBar, status, blocks, hiddenOverlay } = state;
    if (status === 'busy') {
      btnEl.dataset.state = 'busy';
      btnEl.textContent = '⏳ Đang dịch…';
      retranslateBtn.hidden = true;
      cornerBar.classList.add('visible');
      return;
    }
    if (status === 'done') {
      btnEl.dataset.state = 'done';
      if (!blocks?.length) {
        btnEl.textContent = '✓ Không có chữ';
        retranslateBtn.hidden = false;
      } else {
        const isHidden = hiddenOverlay || globalOverlayHidden;
        btnEl.textContent = isHidden ? `👁 Hiện dịch (${blocks.length})` : `✓ Đã dịch (${blocks.length})`;
        retranslateBtn.hidden = false;
      }
      if (activeHoverState !== state) {
        cornerBar.classList.remove('visible');
      }
      return;
    }
    if (status === 'error') {
      btnEl.dataset.state = 'error';
      btnEl.textContent = '⚠ Thử dịch lại';
      retranslateBtn.hidden = true;
      return;
    }
    btnEl.dataset.state = 'idle';
    btnEl.textContent = '🖼️ Dịch ảnh';
    retranslateBtn.hidden = true;
  }

  function ensureImageState(el) {
    let state = trackedStates.get(el);
    if (state && state.anchor.isConnected) {
      syncAnchorGeometry(state);
      return state;
    }

    const parent = el.parentElement;
    if (!parent) return null;
    const parentPos = getComputedStyle(parent).position;
    if (parentPos === 'static') {
      parent.style.position = 'relative';
    }

    const anchor = document.createElement('div');
    anchor.className = 'tranlate-img-anchor';
    anchor.dataset.tranlateImgAnchor = '1';
    anchor.dataset.tranlateIgnore = '1';

    const shadow = anchor.attachShadow({ mode: 'open' });
    shadow.adoptedStyleSheets = [anchorSheet];

    const layerEl = document.createElement('div');
    layerEl.className = 'canvas-layer';
    layerEl.hidden = true;

    const cornerBar = document.createElement('div');
    cornerBar.className = 'corner-bar';

    const btnEl = document.createElement('button');
    btnEl.type = 'button';
    btnEl.className = 'act-btn';
    btnEl.dataset.state = 'idle';
    btnEl.textContent = '🖼️ Dịch ảnh';

    const retranslateBtn = document.createElement('button');
    retranslateBtn.type = 'button';
    retranslateBtn.className = 'act-btn';
    retranslateBtn.textContent = '↻';
    retranslateBtn.title = 'Quét và dịch lại ảnh này';
    retranslateBtn.hidden = true;

    cornerBar.append(btnEl, retranslateBtn);
    shadow.append(layerEl, cornerBar);
    el.insertAdjacentElement('afterend', anchor);

    state = {
      el,
      anchor,
      shadow,
      layerEl,
      cornerBar,
      btnEl,
      retranslateBtn,
      status: 'idle',
      blocks: [],
      hiddenOverlay: false,
      srcSig: getElementSignature(el),
      ro: null,
    };

    btnEl.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (state.status === 'busy') return;
      if (state.status === 'done' && state.blocks.length > 0) {
        state.hiddenOverlay = !state.hiddenOverlay;
        renderBlocksInState(state);
        updateCornerButton(state);
        return;
      }
      enqueueImageTranslation(el, true);
    });

    retranslateBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (state.status === 'busy') return;
      state.status = 'idle';
      enqueueImageTranslation(el, true);
    });

    anchor.addEventListener('mouseenter', () => {
      activeHoverState = state;
      if (settings.imageHoverButton !== false) {
        cornerBar.classList.add('visible');
      }
    });

    anchor.addEventListener('mouseleave', () => {
      if (activeHoverState === state && state.status !== 'busy') {
        cornerBar.classList.remove('visible');
      }
    });

    const ro = new ResizeObserver(() => {
      syncAnchorGeometry(state);
      if (state.blocks.length > 0) {
        renderBlocksInState(state);
      }
    });
    ro.observe(el);
    ro.observe(parent);
    state.ro = ro;

    syncAnchorGeometry(state);
    trackedStates.set(el, state);
    return state;
  }

  async function extractElementPayload(el) {
    if (el.tagName === 'CANVAS') {
      try {
        return {
          imageBase64: el.toDataURL('image/jpeg', 0.88),
          imageUrl: '',
          pageUrl: location.href,
        };
      } catch {
        return { imageBase64: '', imageUrl: '', pageUrl: location.href };
      }
    }

    const src = el.currentSrc || el.src || '';
    if (src.startsWith('data:image/')) {
      return { imageBase64: src, imageUrl: '', pageUrl: location.href };
    }

    // Attempt 1: draw onto offscreen canvas if same-origin / CORS-allowed
    try {
      const nw = el.naturalWidth || el.width;
      const nh = el.naturalHeight || el.height;
      if (nw > 16 && nh > 16) {
        const scale = Math.min(1, 1280 / nw);
        const cw = Math.max(16, Math.round(nw * scale));
        const ch = Math.max(16, Math.min(4800, Math.round(nh * scale)));
        const canvas = document.createElement('canvas');
        canvas.width = cw;
        canvas.height = ch;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(el, 0, 0, cw, ch);
        const dataUrl = canvas.toDataURL('image/jpeg', 0.86);
        if (dataUrl && dataUrl.length > 128) {
          return { imageBase64: dataUrl, imageUrl: src, pageUrl: location.href };
        }
      }
    } catch {
      // Cross-origin canvas tainted; proceed to fetch or URL fallback
    }

    // Attempt 2: fetch with page credentials if CORS permits
    if (src.startsWith('http://') || src.startsWith('https://') || src.startsWith('blob:')) {
      try {
        const res = await fetch(src, { credentials: 'include', mode: 'cors' });
        if (res.ok) {
          const blob = await res.blob();
          const dataUrl = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onloadend = () => resolve(String(reader.result || ''));
            reader.onerror = reject;
            reader.readAsDataURL(blob);
          });
          if (dataUrl) {
            return { imageBase64: dataUrl, imageUrl: src, pageUrl: location.href };
          }
        }
      } catch {
        // Fallback to Python bridge downloading imageUrl with Referer
      }
    }

    return { imageBase64: '', imageUrl: src, pageUrl: location.href };
  }

  function enqueueImageTranslation(el, priority = false) {
    if (!isQualifyingElement(el)) return;
    const state = ensureImageState(el);
    if (!state) return;

    const currentSig = getElementSignature(el);
    if (state.srcSig !== currentSig) {
      state.srcSig = currentSig;
      state.status = 'idle';
      state.blocks = [];
    }

    if (state.status === 'busy' || (state.status === 'done' && !priority)) {
      return;
    }

    state.status = 'busy';
    state.hiddenOverlay = false;
    updateCornerButton(state);

    const existingIdx = translateQueue.indexOf(state);
    if (existingIdx !== -1) {
      translateQueue.splice(existingIdx, 1);
    }
    if (priority) {
      translateQueue.unshift(state);
    } else {
      translateQueue.push(state);
    }
    pumpQueue();
  }

  async function pumpQueue() {
    while (activeWorkers < MAX_CONCURRENT && translateQueue.length > 0) {
      const state = translateQueue.shift();
      if (!state || !state.el.isConnected) continue;
      activeWorkers++;
      processImageState(state).finally(() => {
        activeWorkers--;
        updateFabStatus();
        pumpQueue();
      });
    }
  }

  async function processImageState(state) {
    try {
      const { el } = state;
      if (el.tagName === 'IMG' && !el.complete) {
        await new Promise((resolve) => {
          el.addEventListener('load', resolve, { once: true });
          el.addEventListener('error', resolve, { once: true });
          setTimeout(resolve, 3000);
        });
      }
      syncAnchorGeometry(state);
      const payload = await extractElementPayload(el);
      if (!payload.imageBase64 && !payload.imageUrl) {
        throw new Error('Không đọc được nguồn ảnh');
      }

      const response = await chrome.runtime.sendMessage({
        target: 'background',
        action: 'translate-image',
        imageBase64: payload.imageBase64,
        imageUrl: payload.imageUrl,
        pageUrl: payload.pageUrl,
      });

      if (!response?.ok) {
        throw new Error(response?.error || 'Lỗi dịch ảnh');
      }

      state.blocks = Array.isArray(response.blocks) ? response.blocks : [];
      state.status = 'done';
      syncAnchorGeometry(state);
      renderBlocksInState(state);
      updateCornerButton(state);
    } catch (err) {
      state.status = 'error';
      state.btnEl.title = err?.message || String(err);
      updateCornerButton(state);
    }
  }

  // IntersectionObserver for automatic scroll translation of manga / webtoon chapters
  const scrollObserver = new IntersectionObserver(
    (entries) => {
      if (!autoScrollActive || !settings.enabled) return;
      for (const entry of entries) {
        if (entry.isIntersecting && isQualifyingElement(entry.target)) {
          enqueueImageTranslation(entry.target, false);
        }
      }
    },
    {
      root: null,
      rootMargin: '450px 0px 850px 0px',
      threshold: 0.01,
    }
  );

  function getQualifyingImagesOnPage() {
    return [...document.querySelectorAll('img, canvas')].filter(isQualifyingElement);
  }

  function observeAllPageImages() {
    const candidates = getQualifyingImagesOnPage();
    for (const el of candidates) {
      scrollObserver.observe(el);
    }
    return candidates;
  }

  function translateAllVisibleAndUpcomingImages() {
    const candidates = observeAllPageImages();
    // Sort by distance to current viewport top so currently visible panels translate first
    candidates.sort((a, b) => {
      const ra = a.getBoundingClientRect();
      const rb = b.getBoundingClientRect();
      const da = Math.abs(ra.top);
      const db = Math.abs(rb.top);
      return da - db;
    });
    for (const el of candidates) {
      const r = el.getBoundingClientRect();
      if (r.bottom >= -300 && r.top <= innerHeight + 1200) {
        enqueueImageTranslation(el, false);
      }
    }
    updateFabStatus();
  }

  function createOrUpdateFab() {
    if (fabDismissed || !settings.enabled) {
      if (fabHost) fabHost.hidden = true;
      return;
    }
    const candidates = getQualifyingImagesOnPage();
    if (candidates.length < 2 && !autoScrollActive && trackedStates.size === 0) {
      if (fabHost) fabHost.hidden = true;
      return;
    }

    if (!fabHost) {
      fabHost = document.createElement('div');
      fabHost.id = '__tranlate_manga_fab__';
      fabHost.dataset.tranlateIgnore = '1';
      fabShadow = fabHost.attachShadow({ mode: 'open' });

      const style = new CSSStyleSheet();
      style.replaceSync(`
        :host {
          all: initial;
          position: fixed;
          right: 18px;
          bottom: 20px;
          z-index: 2147483645;
          font-family: "Segoe UI", Arial, sans-serif;
        }
        :host([hidden]) {
          display: none !important;
        }
        .fab-bar {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          padding: 6px 10px;
          border-radius: 999px;
          background: rgba(16, 18, 27, 0.92);
          backdrop-filter: blur(10px);
          border: 1px solid rgba(156, 134, 255, 0.35);
          box-shadow: 0 8px 26px rgba(0, 0, 0, 0.45);
          color: #f3f4f8;
        }
        button {
          appearance: none;
          border: none;
          background: transparent;
          color: #f3f4f8;
          font-family: inherit;
          font-size: 12.5px;
          font-weight: 600;
          padding: 5px 10px;
          border-radius: 999px;
          cursor: pointer;
          display: inline-flex;
          align-items: center;
          gap: 5px;
          transition: background 140ms ease, color 140ms ease;
        }
        button.primary {
          background: #8b74ff;
          color: #0e1017;
          font-weight: 700;
        }
        button.primary:hover {
          background: #a28eff;
        }
        button.primary[data-active="true"] {
          background: #10b981;
          color: #052e16;
        }
        button.secondary {
          background: rgba(255, 255, 255, 0.08);
        }
        button.secondary:hover {
          background: rgba(255, 255, 255, 0.16);
        }
        button.close {
          padding: 4px 7px;
          color: #9ca3af;
          font-size: 14px;
        }
        button.close:hover {
          color: #f87171;
        }
      `);
      fabShadow.adoptedStyleSheets = [style];

      const bar = document.createElement('div');
      bar.className = 'fab-bar';

      const mainBtn = document.createElement('button');
      mainBtn.type = 'button';
      mainBtn.className = 'primary';
      mainBtn.dataset.role = 'main';
      mainBtn.textContent = '📖 Dịch truyện/ảnh';

      const toggleVisBtn = document.createElement('button');
      toggleVisBtn.type = 'button';
      toggleVisBtn.className = 'secondary';
      toggleVisBtn.dataset.role = 'vis';
      toggleVisBtn.textContent = '👁 Ẩn dịch';
      toggleVisBtn.hidden = true;

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'close';
      closeBtn.title = 'Ẩn thanh công cụ dịch truyện trên trang này';
      closeBtn.textContent = '×';

      mainBtn.addEventListener('click', () => {
        autoScrollActive = !autoScrollActive;
        if (autoScrollActive) {
          globalOverlayHidden = false;
          translateAllVisibleAndUpcomingImages();
        }
        updateFabStatus();
      });

      toggleVisBtn.addEventListener('click', () => {
        globalOverlayHidden = !globalOverlayHidden;
        for (const st of trackedStates.values()) {
          renderBlocksInState(st);
          updateCornerButton(st);
        }
        updateFabStatus();
      });

      closeBtn.addEventListener('click', () => {
        fabDismissed = true;
        fabHost.hidden = true;
      });

      bar.append(mainBtn, toggleVisBtn, closeBtn);
      fabShadow.appendChild(bar);
      (document.body || document.documentElement).appendChild(fabHost);
    }

    fabHost.hidden = false;
    updateFabStatus();
  }

  function updateFabStatus() {
    if (!fabShadow) return;
    const mainBtn = fabShadow.querySelector('[data-role="main"]');
    const visBtn = fabShadow.querySelector('[data-role="vis"]');
    if (!mainBtn || !visBtn) return;

    let doneCount = 0;
    let busyCount = 0;
    for (const st of trackedStates.values()) {
      if (st.status === 'done' && st.blocks.length > 0) doneCount++;
      if (st.status === 'busy') busyCount++;
    }

    mainBtn.dataset.active = String(autoScrollActive);
    if (busyCount > 0) {
      mainBtn.textContent = `⏳ Đang dịch (${busyCount})…`;
    } else if (autoScrollActive) {
      mainBtn.textContent = `⚡ Tự dịch khi cuộn (${doneCount} ảnh)`;
    } else {
      mainBtn.textContent = doneCount > 0 ? `📖 Dịch tiếp (${doneCount} ảnh)` : '📖 Dịch truyện/ảnh';
    }

    visBtn.hidden = doneCount === 0;
    visBtn.textContent = globalOverlayHidden ? '👁 Hiện chữ dịch' : '👁 Ẩn chữ dịch';
  }

  // Show hover button when user moves cursor over any qualifying <img> or <canvas>
  function onDocumentPointerOver(e) {
    if (!settings.enabled || settings.imageHoverButton === false) return;
    const target = e.target;
    if (!isQualifyingElement(target)) return;
    const state = ensureImageState(target);
    if (!state) return;
    if (activeHoverState && activeHoverState !== state && activeHoverState.status !== 'busy') {
      activeHoverState.cornerBar.classList.remove('visible');
    }
    activeHoverState = state;
    state.cornerBar.classList.add('visible');
  }

  function onDocumentPointerOut(e) {
    const target = e.target;
    const state = trackedStates.get(target);
    if (!state) return;
    const related = e.relatedTarget;
    if (related && (related === state.anchor || state.anchor.contains(related))) {
      return;
    }
    if (state.status !== 'busy') {
      state.cornerBar.classList.remove('visible');
    }
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.action === 'tranlate-translate-page-images') {
      fabDismissed = false;
      autoScrollActive = message.enableAutoScroll !== false;
      globalOverlayHidden = false;
      createOrUpdateFab();
      translateAllVisibleAndUpcomingImages();
      sendResponse({
        ok: true,
        autoScrollActive,
        candidateCount: getQualifyingImagesOnPage().length,
      });
      return false;
    }

    if (message?.action === 'tranlate-get-image-status') {
      let translatedCount = 0;
      for (const st of trackedStates.values()) {
        if (st.status === 'done' && st.blocks.length > 0) translatedCount++;
      }
      sendResponse({
        ok: true,
        candidateCount: getQualifyingImagesOnPage().length,
        translatedCount,
        autoScrollActive,
      });
      return false;
    }

    return false;
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.tranlateSettings) {
      const next = changes.tranlateSettings.newValue || {};
      settings = { ...settings, ...next };
      autoScrollActive = Boolean(settings.imageAutoScroll);
      if (autoScrollActive && settings.enabled) {
        translateAllVisibleAndUpcomingImages();
      }
      for (const st of trackedStates.values()) {
        renderBlocksInState(st);
      }
      createOrUpdateFab();
    }
  });

  const domMutationObserver = new MutationObserver(() => {
    if (autoScrollActive) {
      observeAllPageImages();
    }
    createOrUpdateFab();
  });

  function onKeyDown(e) {
    if (!settings.enabled || !e.altKey || !e.shiftKey || e.ctrlKey || e.metaKey) return;
    if ((e.key || '').toUpperCase() !== 'G') return;
    const tag = (document.activeElement?.tagName || '').toUpperCase();
    if (tag === 'INPUT' || tag === 'TEXTAREA' || document.activeElement?.isContentEditable) return;
    e.preventDefault();
    if (activeHoverState?.el?.isConnected) {
      enqueueImageTranslation(activeHoverState.el, true);
      return;
    }
    fabDismissed = false;
    globalOverlayHidden = false;
    autoScrollActive = true;
    createOrUpdateFab();
    translateAllVisibleAndUpcomingImages();
  }

  async function init() {
    try {
      const stored = await chrome.storage.local.get('tranlateSettings');
      if (stored?.tranlateSettings) {
        settings = { ...settings, ...stored.tranlateSettings };
      }
    } catch {
      // Ignore storage error
    }

    autoScrollActive = Boolean(settings.imageAutoScroll);
    document.addEventListener('mouseover', onDocumentPointerOver, { passive: true });
    document.addEventListener('mouseout', onDocumentPointerOut, { passive: true });
    document.addEventListener('keydown', onKeyDown);

    observeAllPageImages();
    createOrUpdateFab();
    if (autoScrollActive && settings.enabled) {
      translateAllVisibleAndUpcomingImages();
    }

    if (document.body) {
      domMutationObserver.observe(document.body, { childList: true, subtree: true });
    }
  }

  function destroy() {
    document.removeEventListener('mouseover', onDocumentPointerOver);
    document.removeEventListener('mouseout', onDocumentPointerOut);
    document.removeEventListener('keydown', onKeyDown);
    domMutationObserver.disconnect();
    scrollObserver.disconnect();
    for (const st of trackedStates.values()) {
      st.ro?.disconnect();
      st.anchor?.remove();
    }
    trackedStates.clear();
    fabHost?.remove();
    fabHost = null;
  }

  globalThis.__tranlateImageTranslator = {
    init,
    destroy,
    alive: () => Boolean(chrome?.runtime?.id),
    translateElement: (el) => enqueueImageTranslation(el, true),
    translateAll: translateAllVisibleAndUpcomingImages,
  };

  init();
})();
