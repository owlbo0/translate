const DEFAULT_MODELS = {
  gemini: 'gemini-2.5-flash',
  openrouter: 'openrouter/auto',
  deepseek: 'deepseek-chat',
  custom: '',
};

const form = document.querySelector('#settingsForm');
const enabledInput = document.querySelector('#enabled');
const sourceLanguage = document.querySelector('#sourceLanguage');
const targetLanguage = document.querySelector('#targetLanguage');
const fontScale = document.querySelector('#fontScale');
const fontScaleLabel = document.querySelector('#fontScaleLabel');
const providerSelect = document.querySelector('#provider');
const llmFields = document.querySelector('#llmFields');
const baseUrlGroup = document.querySelector('#baseUrlGroup');
const baseUrlInput = document.querySelector('#baseUrl');
const modelInput = document.querySelector('#model');
const apiKeyInput = document.querySelector('#apiKey');
const toggleApiKeyBtn = document.querySelector('#toggleApiKey');
const tokenInput = document.querySelector('#token');
const startBtn = document.querySelector('#start');
const stopBtn = document.querySelector('#stop');
const translateImagesBtn = document.querySelector('#translateImagesBtn');
const imageAutoScrollInput = document.querySelector('#imageAutoScroll');
const statusEl = document.querySelector('#status');
const pageBadge = document.querySelector('#pageBadge');
let tokenManuallyEdited = false;

function showStatus(text, isError = false) {
  statusEl.dataset.error = isError ? 'true' : 'false';
  statusEl.textContent = text ? `${isError ? '⚠ ' : '✓ '}${text}` : '';
}

function updateProviderVisibility() {
  const provider = providerSelect.value;
  const isLlm = provider !== 'gtx';
  llmFields.hidden = !isLlm;
  baseUrlGroup.hidden = provider !== 'custom';
  if (isLlm && !modelInput.value.trim() && DEFAULT_MODELS[provider]) {
    modelInput.value = DEFAULT_MODELS[provider];
  }
}

function getSelectedDisplayMode() {
  const checked = document.querySelector('input[name="displayMode"]:checked');
  return checked ? checked.value : 'bilingual';
}

function setSelectedDisplayMode(mode) {
  const radio = document.querySelector(`input[name="displayMode"][value="${mode}"]`);
  if (radio) radio.checked = true;
}

function validateBaseUrlField() {
  if (providerSelect.value !== 'custom') {
    baseUrlInput.setCustomValidity('');
    return true;
  }
  const val = baseUrlInput.value.trim();
  if (!val) {
    baseUrlInput.setCustomValidity('Nhập Base URL HTTPS của nhà cung cấp OpenAI-compatible.');
    return false;
  }
  try {
    const parsed = new URL(val);
    const isLocal = ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname);
    if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLocal)) {
      baseUrlInput.setCustomValidity('Chỉ chấp nhận HTTPS (hoặc HTTP trên localhost).');
      return false;
    }
    baseUrlInput.setCustomValidity('');
    return true;
  } catch {
    baseUrlInput.setCustomValidity('URL không hợp lệ.');
    return false;
  }
}

async function persistSettingsFromForm() {
  const existing = await chrome.storage.local.get('tranlateSettings');
  const next = {
    ...(existing.tranlateSettings || {}),
    enabled: enabledInput.checked,
    displayMode: getSelectedDisplayMode(),
    sourceLanguage: sourceLanguage.value,
    targetLanguage: targetLanguage.value,
    fontScale: Number(fontScale.value) || 1,
    provider: providerSelect.value,
    baseUrl: baseUrlInput.value.trim(),
    model: modelInput.value.trim() || DEFAULT_MODELS[providerSelect.value] || 'gemini-2.5-flash',
    apiKey: apiKeyInput.value.trim(),
    imageAutoScroll: Boolean(imageAutoScrollInput?.checked),
  };
  await chrome.storage.local.set({ tranlateSettings: next });
  return next;
}

async function refreshPageStatus() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !/^https?:/.test(tab.url || '')) return;
    let pageInfo = null;
    try {
      pageInfo = await chrome.tabs.sendMessage(tab.id, { action: 'tranlate-get-page-status' });
    } catch {
      await chrome.runtime.sendMessage({
        target: 'background',
        action: 'ensure-content-scripts',
        tabId: tab.id,
      });
      await new Promise((r) => setTimeout(r, 320));
      pageInfo = await chrome.tabs.sendMessage(tab.id, { action: 'tranlate-get-page-status' });
    }
    if (pageInfo?.tier === 1) {
      pageBadge.textContent = `⚡ Đã nạp ${pageInfo.cueCount} câu (trễ 0s)`;
    } else if (pageInfo?.hasVideo) {
      pageBadge.textContent = '🎬 Đã gắn vào khung video';
    }
  } catch {
    // Active tab may be chrome:// or still loading
  }
}

baseUrlInput.addEventListener('blur', () => {
  if (!validateBaseUrlField()) {
    showStatus(baseUrlInput.validationMessage, true);
  }
});

baseUrlInput.addEventListener('input', () => {
  baseUrlInput.setCustomValidity('');
  if (statusEl.dataset.error === 'true') showStatus('');
});

fontScale.addEventListener('input', async () => {
  fontScaleLabel.textContent = `${Math.round(Number(fontScale.value) * 100)}%`;
  await persistSettingsFromForm();
});

fontScale.addEventListener(
  'wheel',
  (e) => {
    e.preventDefault();
  },
  { passive: false }
);

if (imageAutoScrollInput) {
  imageAutoScrollInput.addEventListener('change', async () => {
    await persistSettingsFromForm();
    showStatus(
      imageAutoScrollInput.checked
        ? 'Đã bật tự động dịch truyện/ảnh khi cuộn trang.'
        : 'Đã tắt tự động dịch khi cuộn (vẫn có thể bấm nút Dịch ảnh trên từng hình).'
    );
  });
}

if (translateImagesBtn) {
  translateImagesBtn.addEventListener('click', async () => {
    translateImagesBtn.disabled = true;
    try {
      await persistSettingsFromForm();
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!tab?.id || !/^https?:/.test(tab.url || '')) {
        throw new Error('Mở trang truyện hoặc trang web có ảnh trước');
      }
      await chrome.runtime.sendMessage({
        target: 'background',
        action: 'ensure-content-scripts',
        tabId: tab.id,
      });
      const res = await chrome.tabs.sendMessage(tab.id, {
        action: 'tranlate-translate-page-images',
        enableAutoScroll: true,
      });
      showStatus(
        `Đang dịch ${res?.candidateCount || 'các'} ảnh trên trang · Tự dịch tiếp khi bạn lăn chuột cuộn trang.`
      );
    } catch (error) {
      showStatus(error?.message || String(error), true);
    } finally {
      translateImagesBtn.disabled = false;
    }
  });
}

enabledInput.addEventListener('change', async () => {
  await persistSettingsFromForm();
  showStatus(enabledInput.checked ? 'Đã bật phụ đề song ngữ trong video.' : 'Đã tạm tắt phụ đề trên trang.');
});

sourceLanguage.addEventListener('change', async () => {
  await persistSettingsFromForm();
});

targetLanguage.addEventListener('change', async () => {
  await persistSettingsFromForm();
});

tokenInput.addEventListener('input', () => {
  tokenManuallyEdited = true;
});

for (const radio of document.querySelectorAll('input[name="displayMode"]')) {
  radio.addEventListener('change', async () => {
    await persistSettingsFromForm();
  });
}

providerSelect.addEventListener('change', () => {
  const prev = providerSelect.dataset.prev || 'gtx';
  if (modelInput.value.trim() === (DEFAULT_MODELS[prev] || '')) {
    modelInput.value = DEFAULT_MODELS[providerSelect.value] || '';
  }
  providerSelect.dataset.prev = providerSelect.value;
  updateProviderVisibility();
});

toggleApiKeyBtn.addEventListener('click', () => {
  const showing = apiKeyInput.type === 'text';
  apiKeyInput.type = showing ? 'password' : 'text';
  toggleApiKeyBtn.setAttribute('aria-pressed', String(!showing));
  toggleApiKeyBtn.textContent = showing ? 'Hiện' : 'Ẩn';
});

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!validateBaseUrlField()) {
    baseUrlInput.focus();
    showStatus(baseUrlInput.validationMessage, true);
    return;
  }
  const saveBtn = document.querySelector('#saveSettings');
  saveBtn.disabled = true;
  try {
    await persistSettingsFromForm();
    showStatus('Đã lưu cấu hình! Phụ đề trong video tự động cập nhật.');
  } catch (error) {
    showStatus(error?.message || 'Không lưu được cấu hình', true);
  } finally {
    saveBtn.disabled = false;
  }
});

startBtn.addEventListener('click', async () => {
  startBtn.disabled = true;
  try {
    await persistSettingsFromForm();
    const manualToken = tokenManuallyEdited ? tokenInput.value.trim() : '';
    const result = await chrome.runtime.sendMessage({
      target: 'background',
      action: 'start',
      token: manualToken,
      mode: manualToken ? 'bridge' : 'auto',
      allowStandaloneFallback: true,
    });
    if (!result?.ok) {
      throw new Error(result?.error || 'Không kết nối được video tab');
    }
    const modeDesc =
      result.mode === 'standalone'
        ? 'Đang thu & dịch âm thanh Tab trực tiếp bằng Gemini AI (hiển thị ngay trong video).'
        : 'Đang dịch OCR chữ cứng & âm thanh Tab thời gian thực ngay trong khung video.';
    showStatus(modeDesc);
  } catch (error) {
    showStatus(error?.message || String(error), true);
  } finally {
    startBtn.disabled = false;
  }
});

stopBtn.addEventListener('click', async () => {
  try {
    const result = await chrome.runtime.sendMessage({ target: 'background', action: 'stop' });
    if (!result?.ok) throw new Error(result?.error || 'Không dừng được');
    showStatus('Đã dừng dịch video tab.');
  } catch (error) {
    showStatus(error?.message || String(error), true);
  }
});

(async () => {
  const { tranlateSettings = {} } = await chrome.storage.local.get('tranlateSettings');
  enabledInput.checked = tranlateSettings.enabled !== false;
  if (imageAutoScrollInput) {
    imageAutoScrollInput.checked = Boolean(tranlateSettings.imageAutoScroll);
  }
  setSelectedDisplayMode(tranlateSettings.displayMode || 'bilingual');
  if (tranlateSettings.sourceLanguage) sourceLanguage.value = tranlateSettings.sourceLanguage;
  if (tranlateSettings.targetLanguage) targetLanguage.value = tranlateSettings.targetLanguage;
  const scale = Number(tranlateSettings.fontScale) || 1;
  fontScale.value = String(scale);
  fontScaleLabel.textContent = `${Math.round(scale * 100)}%`;
  providerSelect.value = tranlateSettings.provider || 'gtx';
  providerSelect.dataset.prev = providerSelect.value;
  baseUrlInput.value = tranlateSettings.baseUrl || '';
  modelInput.value = tranlateSettings.model || DEFAULT_MODELS[providerSelect.value] || 'gemini-2.5-flash';
  apiKeyInput.value = tranlateSettings.apiKey || '';
  tokenInput.value = '';
  tokenManuallyEdited = false;
  updateProviderVisibility();

  const session = await chrome.runtime.sendMessage({ target: 'background', action: 'status' });
  if (session?.recordingState === 'recording') {
    if (
      session.captureMode === 'standalone' &&
      (providerSelect.value !== 'gemini' || !apiKeyInput.value.trim())
    ) {
      await chrome.runtime.sendMessage({ target: 'background', action: 'stop' });
      showStatus('');
    } else {
      showStatus(
        session.captureMode === 'standalone'
          ? 'Đang dịch âm thanh Tab trực tiếp bằng Gemini AI.'
          : 'Đang dịch OCR chữ cứng & âm thanh Tab ngay trong khung video.'
      );
    }
  }

  await refreshPageStatus();
})();

document.getElementById('translateArticle').addEventListener('click', async () => {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const result = await chrome.tabs.sendMessage(tab.id, { action: 'translate-visible-article' }, { frameId: 0 });
    if (!result?.ok) throw new Error(result?.error || 'Chưa dịch được bài viết');
    showStatus(result.count ? `Đã dịch ${result.count} đoạn.` : 'Không có đoạn mới trong vùng đang xem.');
  } catch (error) {
    showStatus(error.message, true);
  }
});
