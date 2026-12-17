importScripts('translator.js');

const BASE = 'http://127.0.0.1:19876';
const NATIVE_HOST = 'com.tranlate.bridge';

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
  imageAutoScroll: false,
  imageHoverButton: true,
};

async function getSettings() {
  const { tranlateSettings = {} } = await chrome.storage.local.get('tranlateSettings');
  return { ...DEFAULT_SETTINGS, ...tranlateSettings };
}

async function sendOffscreen(message) {
  return await chrome.runtime.sendMessage({ target: 'offscreen', ...message });
}

function normalizeCaptureError(error) {
  const msg = String(error?.message || error || '').trim();
  if (/failed to fetch|networkerror|load failed/i.test(msg)) {
    return 'Không kết nối được dịch vụ OCR/ASR cục bộ (cổng 19876). Hãy tải lại tiện ích hoặc bật Gemini API Key.';
  }
  return msg || 'Không kết nối được video tab';
}

async function ensureContentScriptsOnTab(tabId) {
  if (!tabId) return false;
  try {
    const status = await chrome.tabs.sendMessage(tabId, { action: 'tranlate-get-page-status' });
    if (status?.ok) return true;
  } catch {
    // Content scripts not yet running in this tab (e.g. tab opened prior to extension reload)
  }
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: [
        'content/track-parser.js',
        'content/renderer.js',
        'content/subtitles.js',
        'content/image-translator.js',
      ],
    });
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ['content/page-hook.js'],
      world: 'MAIN',
    });
    return true;
  } catch {
    return false;
  }
}

async function isBridgeHealthy() {
  try {
    const res = await fetch(`${BASE}/health`, {
      method: 'GET',
      signal: AbortSignal.timeout(700),
    });
    return res.ok;
  } catch {
    return false;
  }
}

async function tryAutoPairDesktop() {
  try {
    const res = await fetch(`${BASE}/pair`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Tranlate-Client': 'extension',
      },
      body: '{}',
      signal: AbortSignal.timeout(1200),
    });
    if (!res.ok) return '';
    const data = await res.json();
    return String(data?.token || '').trim();
  } catch {
    return '';
  }
}

async function ensureLocalBridge(manualToken = '') {
  const cleanManual = String(manualToken || '').trim();
  if (cleanManual) {
    if (await isBridgeHealthy()) {
      return cleanManual;
    }
  }

  let paired = await tryAutoPairDesktop();
  if (paired) return paired;

  if (typeof chrome.runtime?.sendNativeMessage === 'function') {
    try {
      await chrome.runtime.sendNativeMessage(NATIVE_HOST, { action: 'ensure_daemon' });
    } catch {
      // Native host may not be registered on another machine; fallback logic handles this
    }
    for (let attempt = 0; attempt < 4; attempt++) {
      paired = await tryAutoPairDesktop();
      if (paired) return paired;
      await new Promise((r) => setTimeout(r, 220));
    }
  }

  return '';
}

async function cleanupCaptureResources() {
  const { tabId } = await chrome.storage.session.get('tabId');
  if (tabId !== undefined) {
    try {
      await chrome.tabs.sendMessage(tabId, { action: 'tranlate-stop' });
    } catch {
      // Tab may have closed or navigated
    }
  }
  if (await chrome.offscreen.hasDocument()) {
    try {
      await sendOffscreen({ action: 'stop' });
    } catch {
      // Ignore if offscreen already closing
    }
    try {
      await chrome.offscreen.closeDocument();
    } catch {
      // Ignore
    }
  }
  await chrome.storage.session.remove(['tabId', 'captureMode']);
  await chrome.action.setBadgeText({ text: '' });
}

async function stop() {
  const { recordingState = 'idle' } = await chrome.storage.session.get('recordingState');
  if (recordingState === 'stopping') return;
  await chrome.storage.session.set({ recordingState: 'stopping' });
  try {
    await cleanupCaptureResources();
  } finally {
    await chrome.storage.session.set({ recordingState: 'idle' });
  }
}

async function start(token, options = {}) {
  const { recordingState = 'idle' } = await chrome.storage.session.get('recordingState');
  if (recordingState === 'starting' || recordingState === 'stopping') {
    throw new Error('Đang chuyển trạng thái thu, hãy thử lại sau giây lát');
  }
  if (recordingState === 'recording') {
    await stop();
  }

  await chrome.storage.session.set({ recordingState: 'starting' });
  try {
    const settings = await getSettings();
    let captureMode = options.mode || 'auto';
    let resolvedToken = '';

    if (captureMode !== 'standalone') {
      resolvedToken = await ensureLocalBridge(token);
      if (resolvedToken) {
        captureMode = 'bridge';
      } else if (
        (captureMode === 'auto' || options.allowStandaloneFallback) &&
        settings.provider === 'gemini' &&
        String(settings.apiKey || '').trim()
      ) {
        captureMode = 'standalone';
      } else {
        throw new Error(
          'Chưa khởi động được bộ OCR/ASR cục bộ (cổng 19876). Hãy tải lại tiện ích ở chrome://extensions hoặc chọn "Google Gemini AI" kèm API Key.'
        );
      }
    } else if (settings.provider !== 'gemini' || !String(settings.apiKey || '').trim()) {
      throw new Error(
        'Để dịch âm thanh trực tiếp bằng Gemini AI, hãy chọn "Google Gemini AI", dán API Key rồi bấm Lưu cấu hình trước.'
      );
    }

    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !/^https?:/.test(tab.url || '')) {
      throw new Error('Mở tab video trên website trước');
    }

    await chrome.storage.session.set({
      token: resolvedToken,
      tabId: tab.id,
      captureMode,
      audioContextTrail: '',
    });

    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
    if (!(await chrome.offscreen.hasDocument())) {
      await chrome.offscreen.createDocument({
        url: 'offscreen.html',
        reasons: ['USER_MEDIA'],
        justification: 'Thu âm và hình video của tab được người dùng chọn để dịch phụ đề',
      });
    }

    let result = await sendOffscreen({
      action: 'start',
      mode: captureMode,
      streamId,
      token: resolvedToken,
      base: BASE,
      settings,
    });
    if (!result?.ok && token && captureMode === 'bridge') {
      const freshToken = await tryAutoPairDesktop();
      if (freshToken && freshToken !== resolvedToken) {
        resolvedToken = freshToken;
        await chrome.storage.session.set({ token: resolvedToken });
        const retryStreamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
        result = await sendOffscreen({
          action: 'start',
          mode: 'bridge',
          streamId: retryStreamId,
          token: resolvedToken,
          base: BASE,
          settings,
        });
      }
    }
    if (!result?.ok) {
      await cleanupCaptureResources();
      await chrome.storage.session.set({ recordingState: 'idle' });
      throw new Error(normalizeCaptureError(result?.error || 'Không mở được tab capture'));
    }

    await ensureContentScriptsOnTab(tab.id);
    await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ['player.js'] });
    await chrome.storage.session.set({ recordingState: 'recording' });
    await chrome.action.setBadgeText({ text: captureMode === 'standalone' ? 'AI' : 'ON' });
    await chrome.action.setBadgeBackgroundColor({ color: '#7c5cff' });
    try {
      await chrome.tabs.sendMessage(tab.id, {
        action: 'tranlate-notice',
        badge: captureMode === 'standalone' ? '🎙️ Gemini Audio' : '⚡ OCR + ASR Tab',
        source:
          captureMode === 'standalone'
            ? '🎙️ Đang thu & dịch âm thanh Tab bằng Gemini AI'
            : '⚡ Đã bật đọc chữ cứng (OCR) & âm thanh Tab',
        translation: 'Phụ đề song ngữ tự động hiện ngay trong khung video',
        durationSec: 2.8,
      });
    } catch {
      // Ignore if tab cannot receive overlay notice
    }
    return { mode: captureMode };
  } catch (error) {
    await cleanupCaptureResources();
    await chrome.storage.session.set({ recordingState: 'idle' });
    throw new Error(normalizeCaptureError(error));
  }
}

chrome.runtime.onInstalled.addListener(async (details) => {
  if (details.reason === 'install') {
    const existing = await chrome.storage.local.get('tranlateSettings');
    if (!existing.tranlateSettings) {
      await chrome.storage.local.set({ tranlateSettings: DEFAULT_SETTINGS });
    }
  }
  try {
    const openVideoTabs = await chrome.tabs.query({
      url: [
        'https://www.youtube.com/*',
        'https://m.youtube.com/*',
        'https://www.bilibili.com/*',
        'https://*.douyin.com/*',
        'https://*.tiktok.com/*',
      ],
    });
    for (const tab of openVideoTabs) {
      if (tab?.id) {
        await ensureContentScriptsOnTab(tab.id);
      }
    }
  } catch {
    // Ignore tab query errors on restricted browser profiles
  }
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area === 'local' && changes.tranlateSettings) {
    if (await chrome.offscreen.hasDocument()) {
      try {
        await sendOffscreen({
          action: 'settings',
          settings: { ...DEFAULT_SETTINGS, ...(changes.tranlateSettings.newValue || {}) },
        });
      } catch {
        // Ignore if offscreen closed
      }
    }
  }
});

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message?.target !== 'background') return false;

  (async () => {
    try {
      if (message.action === 'translate-batch') {
        const settings = await getSettings();
        const items = Array.isArray(message.items) ? message.items.slice(0, 30) : [];
        if (!items.length) {
          reply({ ok: true, translations: [] });
          return;
        }
        const out = await globalThis.__TranlateTranslator.translateSubtitleBatch(
          items,
          settings,
          message.contextBefore || ''
        );
        reply({ ok: true, ...out });
        return;
      }

      if (message.action === 'translate-image') {
        const settings = await getSettings();
        let imageBase64 = String(message.imageBase64 || '').trim();
        const imageUrl = String(message.imageUrl || '').trim();
        const pageUrl = String(message.pageUrl || sender.tab?.url || '').trim();

        // Ensure local bridge daemon is awake if possible
        let bridgeReady = await isBridgeHealthy();
        if (!bridgeReady && typeof chrome.runtime?.sendNativeMessage === 'function') {
          try {
            await chrome.runtime.sendNativeMessage(NATIVE_HOST, { action: 'ensure_daemon' });
          } catch {
            // Ignore if native host not registered
          }
          for (let i = 0; i < 4; i++) {
            bridgeReady = await isBridgeHealthy();
            if (bridgeReady) break;
            await new Promise((r) => setTimeout(r, 200));
          }
        }

        if (bridgeReady) {
          const ocrRes = await fetch(`${BASE}/ocr-image`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Tranlate-Client': 'extension',
            },
            body: JSON.stringify({ imageBase64, imageUrl, pageUrl }),
            signal: AbortSignal.timeout(18000),
          });
          const ocrData = await ocrRes.json().catch(() => ({}));
          if (!ocrRes.ok || !ocrData?.ok) {
            throw new Error(ocrData?.error || `OCR trả HTTP ${ocrRes.status}`);
          }
          const rawBlocks = Array.isArray(ocrData.blocks) ? ocrData.blocks : [];
          if (!rawBlocks.length) {
            reply({ ok: true, blocks: [] });
            return;
          }
          const batchItems = rawBlocks.slice(0, 40).map((b) => ({
            id: String(b.id),
            text: String(b.text || '').trim(),
          }));
          const batchOut = await globalThis.__TranlateTranslator.translateSubtitleBatch(
            batchItems,
            settings,
            ''
          );
          const trMap = new Map(
            (batchOut.translations || []).map((t) => [String(t.id), String(t.translation || '').trim()])
          );
          const blocks = rawBlocks
            .slice(0, 40)
            .map((b) => ({
              id: b.id,
              source: b.text,
              translation: (trMap.get(String(b.id)) || '').normalize('NFC'),
              x: Number(b.x) || 0,
              y: Number(b.y) || 0,
              w: Number(b.w) || 0.1,
              h: Number(b.h) || 0.05,
              lineCount: Number(b.lineCount) || 1,
              isDarkBg: Boolean(b.isDarkBg),
              bgColor: typeof b.bgColor === 'string' ? b.bgColor : '',
              fgColor: typeof b.fgColor === 'string' ? b.fgColor : '',
              isTextured: Boolean(b.isTextured),
            }))
            .filter((b) => b.translation);
          reply({
            ok: true,
            blocks,
            providerLabel: batchOut.providerLabel || '⚡ AI',
          });
          return;
        }

        // Fallback to Gemini Vision if bridge is unavailable and Gemini API key is configured
        if (String(settings.apiKey || '').trim() && imageBase64) {
          const blocks = await globalThis.__TranlateTranslator.translateImageBlocksGemini(
            imageBase64,
            'image/jpeg',
            settings
          );
          reply({ ok: true, blocks, providerLabel: '✨ Gemini Vision' });
          return;
        }

        throw new Error(
          'Chưa kết nối được OCR cục bộ (cổng 19876). Hãy mở ứng dụng Tranlate.exe hoặc cấu hình Gemini API Key.'
        );
      }

      if (message.action === 'ensure-content-scripts') {
        const targetId = Number(message.tabId) || sender.tab?.id;
        const ok = await ensureContentScriptsOnTab(targetId);
        reply({ ok });
        return;
      }

      if (message.action === 'translate-audio-chunk') {
        const { tabId } = await chrome.storage.session.get('tabId');
        if (tabId === undefined) {
          reply({ ok: false, error: 'No active tab' });
          return;
        }
        const settings = await getSettings();
        try {
          const res = await globalThis.__TranlateTranslator.translateStandaloneAudioWav(
            message.wavBase64,
            settings
          );
          if (res.source && res.translation) {
            await chrome.tabs.sendMessage(tabId, {
              action: 'tranlate-bridge-subtitles',
              subtitles: [
                {
                  source: res.source,
                  translation: res.translation,
                  isPartial: false,
                  sourceMode: 'Gemini Audio',
                  duration: message.duration || 2.6,
                },
              ],
            });
          }
          reply({ ok: true });
        } catch (audioErr) {
          try {
            await chrome.tabs.sendMessage(tabId, {
              action: 'tranlate-notice',
              badge: '⚠ Lỗi API',
              source: '⚠ Không dịch được đoạn âm thanh',
              translation: audioErr?.message || String(audioErr),
              isError: true,
              durationSec: 4.5,
            });
          } catch {
            // Ignore if tab closed
          }
          reply({ ok: false, error: audioErr?.message || String(audioErr) });
        }
        return;
      }

      if (message.action === 'bridge-subtitles') {
        const { tabId } = await chrome.storage.session.get('tabId');
        if (tabId !== undefined && Array.isArray(message.subtitles) && message.subtitles.length) {
          try {
            await chrome.tabs.sendMessage(tabId, {
              action: 'tranlate-bridge-subtitles',
              subtitles: message.subtitles,
            });
          } catch {
            // Ignore if tab closed
          }
        }
        reply({ ok: true });
        return;
      }

      if (message.action === 'ended') {
        const { tabId } = await chrome.storage.session.get('tabId');
        if (tabId !== undefined) {
          try {
            await chrome.tabs.sendMessage(tabId, { action: 'tranlate-stop' });
          } catch {
            // Ignore
          }
        }
        await chrome.storage.session.remove(['tabId', 'captureMode']);
        await chrome.storage.session.set({ recordingState: 'idle' });
        await chrome.action.setBadgeText({ text: '' });
        reply({ ok: true });
        return;
      }

      if (message.action === 'state') {
        const { tabId } = await chrome.storage.session.get('tabId');
        if (sender.tab?.id === tabId) {
          await sendOffscreen({ action: 'state', state: message.state });
        }
        reply({ ok: true });
        return;
      }

      if (message.action === 'status') {
        const session = await chrome.storage.session.get(['recordingState', 'tabId', 'captureMode', 'token']);
        reply({
          ok: true,
          recordingState: session.recordingState || 'idle',
          tabId: session.tabId ?? null,
          captureMode: session.captureMode || null,
          token: session.token || '',
        });
        return;
      }

      if (message.action === 'start') {
        const info = await start(message.token, {
          mode: message.mode || 'auto',
          allowStandaloneFallback: Boolean(message.allowStandaloneFallback),
        });
        reply({ ok: true, ...info });
        return;
      }

      if (message.action === 'stop') {
        await stop();
        reply({ ok: true });
        return;
      }

      reply({ ok: false, error: 'Hành động không hợp lệ' });
    } catch (error) {
      reply({ ok: false, error: normalizeCaptureError(error) });
    }
  })();

  return true;
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  const current = await chrome.storage.session.get('tabId');
  if (current.tabId === tabId) {
    await stop();
  }
});

chrome.tabs.onUpdated.addListener(async (tabId, info) => {
  const current = await chrome.storage.session.get('tabId');
  if (current.tabId !== tabId) return;
  if (info.status === 'loading') {
    try {
      await sendOffscreen({ action: 'suspend' });
    } catch {
      // Ignore
    }
  }
  if (info.status === 'complete') {
    try {
      await ensureContentScriptsOnTab(tabId);
      await chrome.scripting.executeScript({ target: { tabId }, files: ['player.js'] });
    } catch {
      await stop();
    }
  }
});
