(() => {
  if (globalThis.__tranlateSubtitlesController?.alive?.()) return;
  try {
    globalThis.__tranlateSubtitlesController?.destroy?.();
  } catch {
    // Ignore stale controller cleanup
  }

  const HOOK_SOURCE = '__tranlate_page_hook__';
  const ISOLATED_SOURCE = '__tranlate_isolated__';

  const DEFAULT_SETTINGS = {
    enabled: true,
    sourceLanguage: 'auto',
    targetLanguage: 'vi',
    provider: 'gtx',
    model: 'gemini-2.5-flash',
    baseUrl: '',
    apiKey: '',
    glossary: '',
    displayMode: 'bilingual',
    fontScale: 1.0,
    bottomPct: 10,
    hideNativeCaptions: true,
  };

  const LIVE_CC_SELECTORS = [
    '.ytp-caption-segment',
    '.bpx-player-subtitle-panel-text',
    '.bilibili-player-video-subtitle-panel-text',
    '.vjs-text-track-cue',
    '.plyr__caption',
    '[data-purpose="captions-cue-text"]',
  ];

  const parser = globalThis.__TranlateTrackParser;
  const OverlayRenderer = globalThis.__TranlateOverlayRenderer;
  if (!parser || !OverlayRenderer) return;

  let settings = { ...DEFAULT_SETTINGS };
  let activeVideo = null;
  let videoSrcKey = '';

  // Tier 1 state (full pre-loaded track)
  let trackCues = [];
  let translations = new Map(); // cue.id -> { text, isDraft }
  let inFlightCueIds = new Set();
  let lastRenderedIdx = -1;

  // Tier 2 & Tier 3 state (rolling live CC or tab-audio/bridge cue)
  let transientCue = null; // { source, translation, startedWall, duration, badge, isPending }
  let noticeCue = null; // { source, translation, badge, isError, expiresWall }
  let noticeTimer = 0;
  let lastLiveCaption = '';
  let liveContext = [];

  let rafPlayheadId = 0;
  let translationGeneration = 0;
  const retryAfter = new Map();
  let hideNativeStyleEl = null;

  function formatSec(sec) {
    const total = Math.max(0, Math.floor(Number(sec) || 0));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, '0')}`;
  }

  function showPlayerNotice({
    source = '',
    translation = '',
    badge = '⚡ Tranlate',
    isError = false,
    durationSec = 3.2,
  }) {
    clearTimeout(noticeTimer);
    noticeCue = {
      source,
      translation,
      badge,
      isError,
      expiresWall: performance.now() / 1000 + durationSec,
    };
    if (!activeVideo) bindVideo(selectPrimaryVideo());
    updateFrame();
    noticeTimer = setTimeout(() => {
      noticeCue = null;
      updateFrame();
    }, Math.round(durationSec * 1000) + 80);
  }

  const renderer = new OverlayRenderer({
    onSettingsPatch: async (patch) => {
      settings = { ...settings, ...patch };
      try {
        const stored = await chrome.storage.local.get('tranlateSettings');
        await chrome.storage.local.set({
          tranlateSettings: { ...(stored.tranlateSettings || {}), ...patch },
        });
      } catch {
        // Ignore storage write errors on unloaded context
      }
    },
  });

  function syncNativeCaptionSuppression(suppress) {
    const shouldHide = Boolean(settings.enabled && settings.hideNativeCaptions && suppress);
    if (shouldHide && !hideNativeStyleEl) {
      hideNativeStyleEl = document.createElement('style');
      hideNativeStyleEl.id = '__tranlate_hide_native_cc__';
      hideNativeStyleEl.textContent = `
        video::cue { opacity: 0 !important; color: transparent !important; background: transparent !important; text-shadow: none !important; }
        .ytp-caption-window-container, .bpx-player-subtitle-wrap, .bilibili-player-video-subtitle { opacity: 0 !important; pointer-events: none !important; }
      `;
      (document.head || document.documentElement).appendChild(hideNativeStyleEl);
    } else if (!shouldHide && hideNativeStyleEl) {
      hideNativeStyleEl.remove();
      hideNativeStyleEl = null;
    }
  }

  function resetVideoSubtitles() {
    trackCues = [];
    translationGeneration++;
    retryAfter.clear();
    translations.clear();
    inFlightCueIds.clear();
    lastRenderedIdx = -1;
    transientCue = null;
    noticeCue = null;
    clearTimeout(noticeTimer);
    lastLiveCaption = '';
    syncNativeCaptionSuppression(false);
    renderer.setClearanceFloor?.(0);
    renderer.clear();
  }

  function selectPrimaryVideo() {
    const allSized = [...document.querySelectorAll('video')].filter((v) => {
      const r = v.getBoundingClientRect();
      return r.width >= 120 && r.height >= 80;
    });
    if (!allSized.length) return null;
    const inViewport = allSized.filter((v) => {
      const r = v.getBoundingClientRect();
      return (
        r.bottom > 20 &&
        r.right > 20 &&
        r.top < innerHeight - 20 &&
        r.left < innerWidth - 20
      );
    });
    const candidates = inViewport.length ? inViewport : allSized;
    candidates.sort(
      (a, b) =>
        Number(a.paused) - Number(b.paused) ||
        b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight
    );
    return candidates[0];
  }

  async function inspectDomTracks(video) {
    if (!video) return;
    // 1. Check <track src="..."> elements for full WebVTT fetch
    const trackEls = [...video.querySelectorAll('track')].filter((el) => {
      const kind = (el.getAttribute('kind') || 'subtitles').toLowerCase();
      return (kind === 'subtitles' || kind === 'captions') && el.src;
    });
    for (const el of trackEls) {
      try {
        const res = await fetch(el.src, { credentials: 'include' });
        if (res.ok) {
          const text = await res.text();
          const parsed = parser.parseSubtitlePayload(text);
          if (parsed.length > trackCues.length) {
            adoptTrackCues(parsed, `track:${el.src}`);
            return;
          }
        }
      } catch {
        // Fallback to TextTrack cues below
      }
    }

    // 2. Check video.textTracks in-memory cues
    const tracks = [...(video.textTracks || [])].filter((t) =>
      ['subtitles', 'captions'].includes(t.kind)
    );
    for (const t of tracks) {
      if (t.mode === 'disabled') {
        try {
          t.mode = 'hidden';
        } catch {
          // Ignore
        }
      }
      const cues = parser.extractCuesFromTextTrack(t);
      if (cues.length > trackCues.length) {
        adoptTrackCues(cues, `textTrack:${t.language || t.label || 'default'}`);
        return;
      }
    }
  }

  function adoptTrackCues(cues, label) {
    if (!Array.isArray(cues) || !cues.length) return;
    // Prefer richer / fuller tracks for the same video
    if (trackCues.length > 0 && cues.length < trackCues.length * 0.6) return;
    const wasEmpty = trackCues.length === 0;
    trackCues = cues;
    translationGeneration++;
    retryAfter.clear();
    translations.clear();
    inFlightCueIds.clear();
    lastRenderedIdx = -1;
    transientCue = null;
    if (settings.enabled) {
      syncNativeCaptionSuppression(true);
      const nowSec = activeVideo?.currentTime || 0;
      scheduleLookaheadTranslation(nowSec, true);
      if (wasEmpty && parser.findActiveCueIndex(trackCues, nowSec) < 0) {
        const nextCue = trackCues.find((c) => c.start >= nowSec);
        const hint =
          nextCue && nextCue.start - nowSec >= 2
            ? `Sẽ tự hiện khi có lời (bắt đầu lúc ${formatSec(nextCue.start)})`
            : 'Phụ đề sẽ tự động hiển thị theo lời thoại';
        showPlayerNotice({
          source: `⚡ Đã tải ${cues.length} câu phụ đề song ngữ`,
          translation: hint,
          badge: '⚡ Sẵn sàng',
          durationSec: 3.2,
        });
      } else {
        updateFrame();
      }
    }
  }

  async function requestBatchTranslation(batchItems, contextBefore, urgent = false) {
    if (!batchItems.length) return;
    const generation = translationGeneration;
    try {
      const response = await chrome.runtime.sendMessage({
        target: 'background',
        action: 'translate-batch',
        items: batchItems,
        contextBefore,
        urgent,
      });
      if (generation !== translationGeneration || !settings.enabled) return;
      if (!response?.ok || !Array.isArray(response.translations)) return;
      const isDraft = Boolean(response.isDraft);
      for (const entry of response.translations) {
        if (!entry?.id || !entry?.translation) continue;
        const existing = translations.get(entry.id);
        if (existing && !existing.isDraft && isDraft) continue;
        translations.set(entry.id, {
          text: entry.translation,
          isDraft,
          providerLabel: response.providerLabel || '⚡ AI',
        });
      }
      updateFrame();
    } catch {
      // Extension reloaded or SW restarting
    }
  }

  function scheduleLookaheadTranslation(currentTime, urgent = false) {
    if (!settings.enabled || !trackCues.length) return;
    let startIdx = parser.findActiveCueIndex(trackCues, currentTime);
    if (startIdx < 0) {
      // Find first upcoming cue after currentTime
      startIdx = trackCues.findIndex((c) => c.end >= currentTime);
      if (startIdx < 0) return;
    }

    const horizonSec = currentTime + 75;
    const needed = [];
    for (let i = startIdx; i < trackCues.length; i++) {
      const cue = trackCues[i];
      if (cue.start > horizonSec) break;
      const done = translations.get(cue.id);
      if (!done && !inFlightCueIds.has(cue.id) && (retryAfter.get(cue.id) || 0) <= Date.now()) {
        needed.push({ index: i, id: cue.id, text: cue.text });
      }
      if (needed.length >= 24) break;
    }
    if (!needed.length) return;

    // Split into immediate priority slice (6 cues) + lookahead slice (up to 18 cues)
    const immediate = needed.slice(0, 6);
    const lookahead = needed.slice(6);

    const runSlice = async (slice, isImmediate) => {
      if (!slice.length) return;
      const generation = translationGeneration;
      for (const item of slice) inFlightCueIds.add(item.id);
      const firstIdx = slice[0].index;
      const contextBefore = trackCues
        .slice(Math.max(0, firstIdx - 3), firstIdx)
        .map((c) => c.text)
        .join(' | ');
      const payload = slice.map(({ id, text }) => ({ id, text }));

      try {
        await requestBatchTranslation(payload, contextBefore, isImmediate);
      } finally {
        if (generation === translationGeneration) {
          for (const item of slice) {
            inFlightCueIds.delete(item.id);
            if (!translations.has(item.id)) retryAfter.set(item.id, Date.now() + 5000);
          }
        }
      }
    };

    runSlice(immediate, true);
    if (lookahead.length) {
      runSlice(lookahead, false);
    }
  }

  async function handleLiveDomCaption(text) {
    if (!settings.enabled || trackCues.length > 0) return;
    const cleaned = parser.cleanCueText(text);
    if (!cleaned || cleaned === lastLiveCaption) return;
    lastLiveCaption = cleaned;

    const estDuration = Math.max(1.8, Math.min(5.5, cleaned.length * 0.075));
    transientCue = {
      source: cleaned,
      translation: '',
      startedWall: performance.now() / 1000,
      duration: estDuration,
      badge: '⚡ CC Live',
      isPending: true,
    };
    syncNativeCaptionSuppression(true);
    updateFrame();

    const pendingCue = transientCue;
    const generation = translationGeneration;
    const contextBefore = liveContext.slice(-3).join(' | ');
    liveContext.push(cleaned);
    if (liveContext.length > 6) liveContext.shift();

    try {
      const response = await chrome.runtime.sendMessage({
        target: 'background',
        action: 'translate-batch',
        items: [{ id: 'live-0', text: cleaned }],
        contextBefore,
        urgent: true,
      });
      const trn = response?.translations?.[0]?.translation || '';
      if (trn && settings.enabled && generation === translationGeneration && transientCue === pendingCue) {
        transientCue.translation = trn;
        transientCue.isPending = false;
        transientCue.badge = response.providerLabel ? `${response.providerLabel} · Live` : '⚡ CC Live';
        updateFrame();
      }
    } catch {
      // Ignore
    }
  }

  function pollLiveDomCaptions() {
    if (!settings.enabled || trackCues.length > 0 || !activeVideo) return;
    // Check activeCues when full track had only dynamic live cues
    const tracks = [...(activeVideo.textTracks || [])].filter(
      (t) => ['captions', 'subtitles'].includes(t.kind) && ['showing', 'hidden'].includes(t.mode)
    );
    const activeText = tracks
      .flatMap((t) => [...(t.activeCues || [])].map((c) => c.text || ''))
      .join(' ')
      .trim();
    if (activeText) {
      if (tracks.some((t) => (t.cues?.length || 0) >= 2)) {
        inspectDomTracks(activeVideo);
        return;
      }
      handleLiveDomCaption(activeText);
      return;
    }

    for (const sel of LIVE_CC_SELECTORS) {
      const nodes = document.querySelectorAll(sel);
      if (!nodes.length) continue;
      const text = [...nodes]
        .filter((el) => !el.closest('[data-tranlate-overlay]') && el.getClientRects().length > 0)
        .map((el) => el.textContent.trim())
        .filter(Boolean)
        .join(' ');
      if (text) {
        handleLiveDomCaption(text);
        return;
      }
    }
  }

  function updateFrame() {
    if (!settings.enabled || !activeVideo) {
      renderer.clear();
      return;
    }

    // Tier 1: Exact video.currentTime synchronized track cues (0ms lag + word karaoke)
    if (trackCues.length > 0) {
      const nowSec = activeVideo.currentTime || 0;
      const idx = parser.findActiveCueIndex(trackCues, nowSec);
      if (idx < 0) {
        if (noticeCue && performance.now() / 1000 < noticeCue.expiresWall) {
          renderer.renderCue({
            source: noticeCue.source,
            translation: noticeCue.translation,
            progress: 1,
            badge: noticeCue.badge,
            isPending: false,
            isError: noticeCue.isError,
            isNotice: true,
          });
          return;
        }
        if (lastRenderedIdx !== -1 || renderer.pill && !renderer.pill.hidden) {
          lastRenderedIdx = -1;
          renderer.clear();
        }
        return;
      }
      noticeCue = null;
      const cue = trackCues[idx];
      const trnEntry = translations.get(cue.id);
      if (!trnEntry && !inFlightCueIds.has(cue.id)) {
        scheduleLookaheadTranslation(nowSec, true);
      } else if (idx + 5 < trackCues.length && !translations.has(trackCues[idx + 5].id)) {
        scheduleLookaheadTranslation(nowSec, false);
      }
      lastRenderedIdx = idx;
      const progress = parser.computeCueProgress(cue, nowSec);
      renderer.renderCue({
        source: cue.text,
        translation: trnEntry?.text || '',
        progress,
        badge: trnEntry?.providerLabel || '⚡ Pre-Sub',
        isPending: !trnEntry,
      });
      return;
    }

    // Tier 2 & Tier 3: Live CC or Tab-Audio / Desktop Bridge subtitle
    if (transientCue) {
      const nowWall = performance.now() / 1000;
      if (activeVideo.paused) {
        if (transientCue.frozenElapsed === undefined) {
          transientCue.frozenElapsed = Math.max(0, nowWall - transientCue.startedWall);
        }
        transientCue.startedWall = nowWall - transientCue.frozenElapsed;
      } else {
        transientCue.frozenElapsed = undefined;
      }
      const elapsed = nowWall - transientCue.startedWall;
      const maxHold = transientCue.isHardsub
        ? Math.max(transientCue.duration + 7.5, 11.5)
        : Math.max(transientCue.duration + 3.8, 7.5);
      if (!activeVideo.paused && elapsed > maxHold) {
        transientCue = null;
        renderer.clear();
        return;
      }
      noticeCue = null;
      const progress = Math.max(0, Math.min(1, elapsed / Math.max(0.5, transientCue.duration)));
      renderer.renderCue({
        source: transientCue.source,
        translation: transientCue.translation,
        progress,
        badge: transientCue.badge || '🎙️ Tab AI',
        isPending: transientCue.isPending,
      });
      return;
    }

    if (noticeCue && performance.now() / 1000 < noticeCue.expiresWall) {
      renderer.renderCue({
        source: noticeCue.source,
        translation: noticeCue.translation,
        progress: 1,
        badge: noticeCue.badge,
        isPending: false,
        isError: noticeCue.isError,
        isNotice: true,
      });
    } else if (noticeCue) {
      noticeCue = null;
      renderer.clear();
    }
  }

  function startAnimationLoop() {
    if (rafPlayheadId) return;
    const step = () => {
      updateFrame();
      if (activeVideo && !activeVideo.paused && settings.enabled) {
        rafPlayheadId = requestAnimationFrame(step);
      } else {
        rafPlayheadId = 0;
      }
    };
    rafPlayheadId = requestAnimationFrame(step);
  }

  function bindVideo(video) {
    if (activeVideo === video) return;
    if (activeVideo) {
      for (const ev of ['play', 'playing', 'pause', 'seeking', 'seeked', 'timeupdate', 'loadedmetadata']) {
        activeVideo.removeEventListener(ev, onVideoEvent);
      }
    }
    activeVideo = video;
    renderer.attachVideo(activeVideo);
    if (!activeVideo) {
      resetVideoSubtitles();
      return;
    }
    for (const ev of ['play', 'playing', 'pause', 'seeking', 'seeked', 'timeupdate', 'loadedmetadata']) {
      activeVideo.addEventListener(ev, onVideoEvent, { passive: true });
    }
    activeVideo.textTracks?.addEventListener?.('addtrack', () => {
      setTimeout(() => inspectDomTracks(activeVideo), 150);
    });
    const nextSrcKey = `${location.href}|${activeVideo.currentSrc || activeVideo.src || ''}`;
    if (nextSrcKey !== videoSrcKey) {
      videoSrcKey = nextSrcKey;
      resetVideoSubtitles();
      window.postMessage(
        { source: ISOLATED_SOURCE, type: 'HOOK_SYNC_REQUEST', sourceLanguage: settings.sourceLanguage },
        '*'
      );
    }
    inspectDomTracks(activeVideo);
    if (!activeVideo.paused) startAnimationLoop();
    else updateFrame();
  }

  function onVideoEvent(e) {
    if (!activeVideo) return;
    const nextSrcKey = `${location.href}|${activeVideo.currentSrc || activeVideo.src || ''}`;
    if (nextSrcKey !== videoSrcKey) {
      videoSrcKey = nextSrcKey;
      resetVideoSubtitles();
      window.postMessage(
        { source: ISOLATED_SOURCE, type: 'HOOK_SYNC_REQUEST', sourceLanguage: settings.sourceLanguage },
        '*'
      );
      inspectDomTracks(activeVideo);
    }
    if (e.type === 'seeked' || e.type === 'loadedmetadata') {
      if (trackCues.length > 0) {
        scheduleLookaheadTranslation(activeVideo.currentTime || 0, true);
      } else {
        transientCue = null;
        renderer.clear();
        inspectDomTracks(activeVideo);
      }
    }
    if (!activeVideo.paused) startAnimationLoop();
    else updateFrame();
  }

  function matchesCurrentVideoKey(videoKey) {
    if (!videoKey || typeof videoKey !== 'string') return true;
    if (videoKey.startsWith('yt:')) {
      const queryV = new URLSearchParams(location.search).get('v');
      const pathMatch = location.pathname.match(/\/(?:shorts|embed|live)\/([A-Za-z0-9_-]{11})/);
      const currentVid = queryV || pathMatch?.[1] || '';
      return !currentVid || videoKey === `yt:${currentVid}`;
    }
    if (/^https?:\/\//.test(videoKey) && location.hostname.includes('youtube.com')) {
      try {
        const u = new URL(videoKey);
        const curV = new URLSearchParams(location.search).get('v');
        const msgV = u.searchParams.get('v');
        if (curV && msgV && curV !== msgV) return false;
      } catch {
        // Ignore malformed URL
      }
    }
    return true;
  }

  // Receive intercepted full-track subtitle payloads from MAIN-world page-hook.js
  window.addEventListener('message', (event) => {
    if (event.source !== window || event.data?.source !== HOOK_SOURCE) return;
    if (event.data.type === 'SUBTITLE_PAYLOAD') {
      const payload = event.data.payload;
      if (!matchesCurrentVideoKey(payload?.videoKey)) return;
      const parsed = parser.parseSubtitlePayload(payload?.text || '');
      if (parsed.length >= 1) {
        if (!activeVideo) bindVideo(selectPrimaryVideo());
        adoptTrackCues(parsed, payload.url);
      }
    }
  });

  // Receive Tier-3 Tab-Audio / Desktop Bridge subtitles & popup commands
  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.action === 'tranlate-notice') {
      showPlayerNotice({
        source: message.source || '',
        translation: message.translation || '',
        badge: message.badge || '⚡ Tranlate',
        isError: Boolean(message.isError),
        durationSec: Number(message.durationSec) || 3.8,
      });
      sendResponse({ ok: true });
      return false;
    }

    if (message?.action === 'tranlate-bridge-subtitles' && Array.isArray(message.subtitles)) {
      if (!activeVideo) bindVideo(selectPrimaryVideo());
      // Only show Tier-3 audio/OCR subtitles when Tier-1 full track is not already driving this video
      if (trackCues.length === 0 && settings.enabled) {
        const latest = message.subtitles[message.subtitles.length - 1];
        if (latest && (latest.source || latest.translation)) {
          const clearance = Number(latest.hardsubClearancePct) || 0;
          if (clearance > 0) {
            renderer.setClearanceFloor?.(clearance);
          }
          const isOcr = clearance > 0 || String(latest.sourceMode || '').includes('OCR');
          const nextSource = String(latest.source || '').normalize('NFC').trim();
          const nextTranslation = String(latest.translation || '').normalize('NFC').trim();
          const nowWall = performance.now() / 1000;

          const isSameContent = transientCue &&
            transientCue.source === nextSource &&
            transientCue.translation === nextTranslation;

          if (isSameContent) {
            transientCue.duration = Math.max(transientCue.duration, Number(latest.duration) || 2.5);
          } else {
            transientCue = {
              source: nextSource,
              translation: nextTranslation,
              startedWall: nowWall,
              duration: Math.max(2.0, Math.min(6.5, Number(latest.duration) || 2.8)),
              badge: latest.sourceMode ? `⚡ ${latest.sourceMode}` : '🎙️ Tab AI',
              isPending: Boolean(latest.isPartial && !nextTranslation),
              isHardsub: isOcr,
            };
          }
          updateFrame();
          startAnimationLoop();
        }
      }
      sendResponse({ ok: true });
      return false;
    }

    if (message?.action === 'tranlate-get-page-status') {
      sendResponse({
        ok: true,
        hasVideo: Boolean(activeVideo),
        tier: trackCues.length > 0 ? 1 : transientCue ? 2 : 0,
        cueCount: trackCues.length,
        translatedCount: translations.size,
      });
      return false;
    }
    return false;
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.tranlateSettings) {
      const next = { ...DEFAULT_SETTINGS, ...(changes.tranlateSettings.newValue || {}) };
      const translationChanged = [
        'sourceLanguage', 'targetLanguage', 'provider', 'model', 'baseUrl', 'apiKey', 'glossary',
      ].some(key => next[key] !== settings[key]);
      settings = next;
      renderer.applySettings(settings);
      if (translationChanged || !settings.enabled) {
        translationGeneration++;
        retryAfter.clear();
        translations.clear();
        inFlightCueIds.clear();
        transientCue = null;
        lastLiveCaption = '';
      }
      if (!settings.enabled) {
        syncNativeCaptionSuppression(false);
        renderer.clear();
        return;
      }
      if (trackCues.length > 0) {
        syncNativeCaptionSuppression(true);
        scheduleLookaheadTranslation(activeVideo?.currentTime || 0, true);
      }
      updateFrame();
    }
  });

  // Periodic lightweight video & live-CC watcher for SPAs (YouTube, Douyin, Bilibili, Coursera)
  const domObserver = new MutationObserver(() => {
    const best = selectPrimaryVideo();
    if (best !== activeVideo) bindVideo(best);
    if (trackCues.length === 0) pollLiveDomCaptions();
  });

  let watchIntervalId = 0;

  async function init() {
    try {
      const stored = await chrome.storage.local.get('tranlateSettings');
      settings = { ...DEFAULT_SETTINGS, ...(stored.tranlateSettings || {}) };
    } catch {
      settings = { ...DEFAULT_SETTINGS };
    }
    renderer.applySettings(settings);
    bindVideo(selectPrimaryVideo());

    if (document.body) {
      domObserver.observe(document.body, {
        childList: true,
        subtree: true,
        characterData: true,
      });
    }

    watchIntervalId = setInterval(() => {
      if (!chrome?.runtime?.id) {
        destroyController();
        return;
      }
      const best = selectPrimaryVideo();
      if (best !== activeVideo) bindVideo(best);
      if (activeVideo && trackCues.length === 0) {
        inspectDomTracks(activeVideo);
        pollLiveDomCaptions();
      }
    }, 650);

    window.postMessage(
      { source: ISOLATED_SOURCE, type: 'HOOK_SYNC_REQUEST', sourceLanguage: settings.sourceLanguage },
      '*'
    );
  }

  function destroyController() {
    clearInterval(watchIntervalId);
    clearTimeout(noticeTimer);
    cancelAnimationFrame(rafPlayheadId);
    domObserver.disconnect();
    syncNativeCaptionSuppression(false);
    renderer.destroy();
  }

  globalThis.__tranlateSubtitlesController = {
    init,
    destroy: destroyController,
    alive: () => Boolean(chrome?.runtime?.id),
  };
  init();
})();
