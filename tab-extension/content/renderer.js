(() => {
  const RENDERER_VERSION = 6;
  if (globalThis.__TranlateOverlayRenderer?.version === RENDERER_VERSION) return;

  const overlayTemplate = document.createElement('template');
  overlayTemplate.innerHTML = `
    <div class="stage" part="stage">
      <div class="pill" part="pill" lang="vi" hidden>
        <div class="toolbar" part="toolbar" lang="vi">
          <span class="badge" data-role="badge">⚡ AI</span>
          <button type="button" data-act="mode" title="Chuyển chế độ hiển thị">Song ngữ</button>
          <button type="button" data-act="smaller" title="Giảm cỡ chữ">A−</button>
          <button type="button" data-act="larger" title="Tăng cỡ chữ">A+</button>
          <button type="button" data-act="copy" title="Sao chép phụ đề">Sao chép</button>
        </div>
        <div class="line source-line" part="source" data-role="source" lang="zh-CN"></div>
        <div class="line target-line" part="target" data-role="target" lang="vi"></div>
      </div>
    </div>
  `;

  const overlaySheet = new CSSStyleSheet();
  overlaySheet.replaceSync(`
    @layer base, interactive;

    @layer base {
      :host {
        display: block;
        container-type: inline-size;
        position: fixed;
        left: 0;
        top: 0;
        width: 0;
        height: 0;
        pointer-events: none;
        z-index: 2147483646;
        overflow: visible;
        font-family: "Segoe UI", Arial, "Helvetica Neue", Roboto, sans-serif !important;
        font-variant-east-asian: normal !important;
        font-feature-settings: normal !important;
        -webkit-font-smoothing: antialiased;
        text-rendering: optimizeLegibility;
        --_pill-bg: var(--tranlate-pill-bg, rgba(12, 14, 18, 0.78));
        --_src-color: var(--tranlate-src-color, #ffffff);
        --_tgt-spoken: var(--tranlate-tgt-spoken, #ffffff);
        --_tgt-upcoming: var(--tranlate-tgt-upcoming, rgba(255, 255, 255, 0.44));
        --_font-scale: var(--tranlate-font-scale, 1);
        --_bottom-pct: var(--tranlate-bottom-pct, 10%);
      }

      :host([hidden]) {
        display: none;
      }

      .stage {
        position: absolute;
        inset: 0;
        pointer-events: none;
        display: flex;
        justify-content: center;
        align-items: flex-end;
      }

      .pill {
        position: absolute;
        bottom: var(--_bottom-pct);
        max-width: min(88cqi, 980px);
        min-width: min(32cqi, 240px);
        background: var(--_pill-bg);
        backdrop-filter: blur(8px);
        -webkit-backdrop-filter: blur(8px);
        border-radius: 10px;
        padding: 10px 22px 11px;
        box-shadow: 0 6px 24px rgba(0, 0, 0, 0.36), inset 0 0 0 1px rgba(255, 255, 255, 0.07);
        text-align: center;
        pointer-events: auto;
        user-select: text;
        cursor: grab;
        font-family: "Segoe UI", Arial, "Helvetica Neue", Roboto, sans-serif;
        font-variant-east-asian: normal;
        transition: box-shadow 140ms ease, background-color 140ms ease;
      }

      .pill[hidden] {
        display: none;
      }

      .pill[data-notice="true"] {
        top: 16px;
        bottom: auto;
        padding: 7px 16px 8px;
      }

      .pill.dragging {
        cursor: grabbing;
        user-select: none;
        box-shadow: 0 10px 30px rgba(0, 0, 0, 0.55), inset 0 0 0 1px rgba(156, 134, 255, 0.45);
      }

      .line {
        margin: 0;
        line-height: 1.42;
        letter-spacing: normal !important;
        word-spacing: normal !important;
        word-break: break-word;
        text-wrap: balance;
        font-variant-east-asian: normal !important;
        font-feature-settings: normal !important;
      }

      .source-line {
        color: var(--_src-color);
        font-weight: 600;
        font-size: calc(clamp(13px, 2.05cqi, 23px) * var(--_font-scale));
        text-shadow: 0 1px 2px rgba(0, 0, 0, 0.55);
        font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Hiragino Sans GB", "WenQuanYi Micro Hei", "Segoe UI", sans-serif;
      }

      .target-line {
        margin-top: 4px;
        font-weight: 600;
        font-size: calc(clamp(13.5px, 2.12cqi, 24px) * var(--_font-scale));
        color: var(--_tgt-upcoming);
        text-shadow: 0 1px 2px rgba(0, 0, 0, 0.5);
        font-family: "Segoe UI", Arial, "Helvetica Neue", Roboto, sans-serif !important;
        font-variant-east-asian: normal !important;
        font-feature-settings: normal !important;
        letter-spacing: normal !important;
      }

      .pill[data-mode="target"] .source-line {
        display: none;
      }

      .pill[data-mode="target"] .target-line {
        margin-top: 0;
      }

      .pill[data-mode="source"] .target-line {
        display: none;
      }

      .tw {
        color: var(--_tgt-upcoming);
        transition: color 85ms linear;
      }

      .tw.spoken {
        color: var(--_tgt-spoken);
      }

      .pending-dots {
        color: var(--_tgt-upcoming);
        opacity: 0.72;
        letter-spacing: 0.14em;
      }

      @container (max-width: 480px) {
        .pill {
          max-width: 94cqi;
          padding: 7px 13px 8px;
          border-radius: 8px;
        }
      }
    }

    @layer interactive {
      .toolbar {
        position: absolute;
        right: 8px;
        top: -30px;
        display: flex;
        align-items: center;
        gap: 4px;
        padding: 3px 6px;
        border-radius: 7px;
        background: rgba(15, 17, 24, 0.92);
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.4);
        font-size: 11.5px;
        color: rgba(255, 255, 255, 0.88);
        opacity: 0;
        pointer-events: none;
        transform: translateY(3px);
        transition: opacity 130ms ease, transform 130ms ease;
      }

      .pill:hover .toolbar,
      .pill:focus-within .toolbar {
        opacity: 1;
        pointer-events: auto;
        transform: translateY(0);
      }

      .badge {
        padding: 1px 6px;
        border-radius: 4px;
        background: rgba(156, 134, 255, 0.22);
        color: #cfc4ff;
        font-weight: 600;
        font-size: 10.5px;
        white-space: nowrap;
      }

      .pill[data-error="true"] {
        box-shadow: 0 6px 24px rgba(0, 0, 0, 0.45), inset 0 0 0 1px rgba(255, 123, 123, 0.55);
      }

      .pill[data-error="true"] .badge {
        background: rgba(255, 123, 123, 0.22);
        color: #ffb4b4;
      }

      button {
        font: inherit;
        color: inherit;
        background: rgba(255, 255, 255, 0.08);
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 5px;
        padding: 2px 7px;
        cursor: pointer;
        line-height: 1.3;
        white-space: nowrap;
      }

      button:hover {
        background: rgba(156, 134, 255, 0.32);
        border-color: rgba(156, 134, 255, 0.55);
      }

      button:focus-visible {
        outline: 2px solid #9c86ff;
        outline-offset: 1px;
      }
    }
  `);

  const MODE_CYCLE = ['bilingual', 'target', 'source'];
  const MODE_LABELS = {
    bilingual: 'Song ngữ',
    target: 'Chỉ dịch',
    source: 'Chỉ gốc',
  };

  class OverlayRenderer {
    constructor({ onSettingsPatch }) {
      this.onSettingsPatch = onSettingsPatch;
      this.video = null;
      for (const stale of document.querySelectorAll('[data-tranlate-overlay]')) {
        stale.remove();
      }
      this.host = document.createElement('div');
      this.host.setAttribute('data-tranlate-overlay', 'true');
      this.host.setAttribute('lang', 'vi');
      this.shadow = this.host.attachShadow({ mode: 'open' });
      this.shadow.adoptedStyleSheets = [overlaySheet];
      this.shadow.append(overlayTemplate.content.cloneNode(true));

      this.pill = this.shadow.querySelector('.pill');
      this.sourceEl = this.shadow.querySelector('[data-role="source"]');
      this.targetEl = this.shadow.querySelector('[data-role="target"]');
      this.badgeEl = this.shadow.querySelector('[data-role="badge"]');
      this.modeBtn = this.shadow.querySelector('[data-act="mode"]');
      this.copyBtn = this.shadow.querySelector('[data-act="copy"]');

      this.displayMode = 'bilingual';
      this.fontScale = 1.0;
      this.bottomPct = 10;
      this.clearanceFloorPct = 0;
      this.enabled = true;

      this.currentKey = '';
      this.currentSource = '';
      this.currentTranslation = '';
      this.wordSpans = [];
      this.pendingProgress = 0;
      this.rafBoxId = 0;
      this.rafCueId = 0;
      this.pendingCueRender = null;

      this.resizeObserver = new ResizeObserver(() => this.scheduleBoxSync());
      this._bindInteractions();
      this._mountHost();

      this._onFullscreen = () => {
        this._mountHost();
        this.scheduleBoxSync();
      };
      this._onViewport = () => this.scheduleBoxSync();
      document.addEventListener('fullscreenchange', this._onFullscreen);
      window.addEventListener('resize', this._onViewport, { passive: true });
      window.addEventListener('scroll', this._onViewport, { passive: true, capture: true });
    }

    _mountHost() {
      const fsEl = document.fullscreenElement;
      const container = fsEl && fsEl.tagName !== 'VIDEO' ? fsEl : document.body || document.documentElement;
      if (container && this.host.parentNode !== container) {
        container.appendChild(this.host);
      }
    }

    _bindInteractions() {
      this.shadow.querySelector('.toolbar').addEventListener('click', async (e) => {
        const btn = e.target.closest('button[data-act]');
        if (!btn) return;
        e.stopPropagation();
        const act = btn.dataset.act;
        if (act === 'mode') {
          const next = MODE_CYCLE[(MODE_CYCLE.indexOf(this.displayMode) + 1) % MODE_CYCLE.length];
          this.applySettings({ displayMode: next });
          this.onSettingsPatch?.({ displayMode: next });
        } else if (act === 'smaller') {
          const next = Math.max(0.7, Number((this.fontScale - 0.1).toFixed(2)));
          this.applySettings({ fontScale: next });
          this.onSettingsPatch?.({ fontScale: next });
        } else if (act === 'larger') {
          const next = Math.min(1.8, Number((this.fontScale + 0.1).toFixed(2)));
          this.applySettings({ fontScale: next });
          this.onSettingsPatch?.({ fontScale: next });
        } else if (act === 'copy') {
          const text = [this.currentSource, this.currentTranslation].filter(Boolean).join('\n');
          if (text) {
            try {
              await navigator.clipboard.writeText(text);
              this.copyBtn.textContent = 'Đã chép ✓';
              setTimeout(() => {
                this.copyBtn.textContent = 'Sao chép';
              }, 1100);
            } catch {
              // Clipboard blocked on insecure context
            }
          }
        }
      });

      // Prevent clicks on pill from pausing the underlying video player
      this.pill.addEventListener('click', (e) => e.stopPropagation());
      this.pill.addEventListener('dblclick', (e) => e.stopPropagation());

      // Vertical drag positioning inside the video frame
      let dragging = false;
      let startY = 0;
      let startBottom = 10;

      this.pill.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || e.target.closest('button')) return;
        const selection = window.getSelection?.();
        if (selection && String(selection).length > 0) return;
        dragging = true;
        startY = e.clientY;
        startBottom = Math.max(this.bottomPct, this.clearanceFloorPct);
        this.pill.classList.add('dragging');
        this.pill.setPointerCapture(e.pointerId);
      });

      this.pill.addEventListener('pointermove', (e) => {
        if (!dragging || !this.video) return;
        const rect = this.video.getBoundingClientRect();
        if (rect.height < 80) return;
        const deltaPct = ((startY - e.clientY) / rect.height) * 100;
        const nextPct = Math.max(4, Math.min(82, Number((startBottom + deltaPct).toFixed(1))));
        this.bottomPct = nextPct;
        this.clearanceFloorPct = Math.min(this.clearanceFloorPct, nextPct);
        requestAnimationFrame(() => {
          this.host.style.setProperty('--tranlate-bottom-pct', `${this._effectiveBottomPct()}%`);
        });
      });

      const finishDrag = (e) => {
        if (!dragging) return;
        dragging = false;
        this.pill.classList.remove('dragging');
        try {
          this.pill.releasePointerCapture(e.pointerId);
        } catch {
          // Ignore
        }
        this.onSettingsPatch?.({ bottomPct: this.bottomPct });
      };
      this.pill.addEventListener('pointerup', finishDrag);
      this.pill.addEventListener('pointercancel', finishDrag);
    }

    attachVideo(video) {
      if (this.video === video) return;
      if (this.video) {
        this.resizeObserver.unobserve(this.video);
      }
      this.video = video || null;
      if (this.video) {
        this.resizeObserver.observe(this.video);
      }
      this._mountHost();
      this.scheduleBoxSync();
    }

    _effectiveBottomPct() {
      return Math.max(this.bottomPct, this.clearanceFloorPct);
    }

    setClearanceFloor(minBottomPct = 0) {
      const clamped = Math.max(0, Math.min(45, Number(minBottomPct) || 0));
      if (clamped === this.clearanceFloorPct) return;
      this.clearanceFloorPct = clamped;
      requestAnimationFrame(() => {
        this.host.style.setProperty('--tranlate-bottom-pct', `${this._effectiveBottomPct()}%`);
      });
    }

    applySettings(settings = {}) {
      if (typeof settings.enabled === 'boolean') {
        this.enabled = settings.enabled;
        this.host.hidden = !this.enabled;
      }
      if (settings.displayMode && MODE_LABELS[settings.displayMode]) {
        this.displayMode = settings.displayMode;
      }
      if (Number.isFinite(Number(settings.fontScale))) {
        this.fontScale = Math.max(0.7, Math.min(1.8, Number(settings.fontScale)));
      }
      if (Number.isFinite(Number(settings.bottomPct))) {
        this.bottomPct = Math.max(4, Math.min(82, Number(settings.bottomPct)));
      }
      if (settings.targetLanguage) {
        this.targetEl.lang = settings.targetLanguage;
      }
      if (settings.sourceLanguage && settings.sourceLanguage !== 'auto') {
        this.sourceEl.lang = settings.sourceLanguage;
      }
      requestAnimationFrame(() => {
        this.pill.dataset.mode = this.displayMode;
        this.modeBtn.textContent = MODE_LABELS[this.displayMode];
        this.host.style.setProperty('--tranlate-font-scale', String(this.fontScale));
        this.host.style.setProperty('--tranlate-bottom-pct', `${this._effectiveBottomPct()}%`);
      });
    }

    scheduleBoxSync() {
      if (this.rafBoxId) return;
      this.rafBoxId = requestAnimationFrame(() => {
        this.rafBoxId = 0;
        if (!this.video || !this.enabled || !this.video.isConnected) {
          this.host.hidden = true;
          return;
        }
        const rect = this.video.getBoundingClientRect();
        if (rect.width < 60 || rect.height < 60) {
          this.host.hidden = true;
          return;
        }
        this.host.hidden = false;
        this.host.style.left = `${Math.round(rect.left)}px`;
        this.host.style.top = `${Math.round(rect.top)}px`;
        this.host.style.width = `${Math.round(rect.width)}px`;
        this.host.style.height = `${Math.round(rect.height)}px`;
      });
    }

    clear() {
      this.pendingCueRender = null;
      this.currentKey = '';
      this.currentSource = '';
      this.currentTranslation = '';
      this.wordSpans = [];
      requestAnimationFrame(() => {
        this.pill.hidden = true;
        this.sourceEl.textContent = '';
        this.targetEl.textContent = '';
      });
    }

    renderCue({
      source = '',
      translation = '',
      progress = 0,
      badge = '⚡ AI',
      isPending = false,
      isError = false,
      isNotice = false,
    }) {
      this.pendingCueRender = { source, translation, progress, badge, isPending, isError, isNotice };
      if (this.rafCueId) return;
      this.rafCueId = requestAnimationFrame(() => {
        this.rafCueId = 0;
        const next = this.pendingCueRender;
        if (!next || !this.enabled) return;
        const srcText = String(next.source || '').normalize('NFC').trim();
        const trnText = String(next.translation || '').normalize('NFC').trim();
        if (!srcText && !trnText) {
          this.pill.hidden = true;
          return;
        }
        this.scheduleBoxSync();
        this.pill.hidden = false;
        this.pill.dataset.error = next.isError ? 'true' : 'false';
        this.pill.dataset.notice = next.isNotice ? 'true' : 'false';
        this.badgeEl.textContent = next.badge || '⚡ AI';

        const key = `${srcText}\u0000${trnText}\u0000${next.isPending ? '1' : '0'}`;
        if (key !== this.currentKey) {
          this.currentKey = key;
          this.currentSource = srcText;
          this.currentTranslation = trnText;
          this.sourceEl.textContent = srcText;
          this._buildTargetSpans(trnText, next.isPending);
        }
        this._applySpokenProgress(next.progress);
      });
    }

    _buildTargetSpans(translation, isPending) {
      this.targetEl.replaceChildren();
      this.wordSpans = [];

      if (!translation) {
        if (isPending) {
          const dots = document.createElement('span');
          dots.className = 'pending-dots';
          dots.textContent = '···';
          this.targetEl.appendChild(dots);
        }
        return;
      }

      const normalizedTranslation = String(translation).normalize('NFC');
      const parts = normalizedTranslation.split(/(\s+)/);
      const wordsOnly = parts.filter((p) => p && !/^\s+$/.test(p));
      const totalWeight = wordsOnly.reduce((sum, w) => sum + Math.max(1, w.length), 0) || 1;
      let accWeight = 0;
      const frag = document.createDocumentFragment();

      for (const part of parts) {
        if (!part) continue;
        if (/^\s+$/.test(part)) {
          frag.appendChild(document.createTextNode(part));
        } else {
          const span = document.createElement('span');
          span.className = 'tw';
          span.textContent = part;
          const weight = Math.max(1, part.length) / totalWeight;
          const threshold = accWeight + weight * 0.28;
          accWeight += weight;
          this.wordSpans.push({ el: span, threshold });
          frag.appendChild(span);
        }
      }
      this.targetEl.appendChild(frag);
    }

    _applySpokenProgress(progress) {
      const clamped = Math.max(0, Math.min(1, Number(progress) || 0));
      for (let i = 0; i < this.wordSpans.length; i++) {
        const item = this.wordSpans[i];
        const spoken = clamped >= item.threshold || clamped >= 0.985;
        item.el.classList.toggle('spoken', spoken);
      }
    }

    destroy() {
      cancelAnimationFrame(this.rafBoxId);
      cancelAnimationFrame(this.rafCueId);
      this.resizeObserver.disconnect();
      document.removeEventListener('fullscreenchange', this._onFullscreen);
      window.removeEventListener('resize', this._onViewport);
      window.removeEventListener('scroll', this._onViewport, { capture: true });
      this.host.remove();
    }
  }

  OverlayRenderer.version = RENDERER_VERSION;
  globalThis.__TranlateOverlayRenderer = OverlayRenderer;
})();
