const LANGUAGE_NAMES = {
  auto: 'automatically detected language',
  vi: 'Vietnamese',
  en: 'English',
  'zh-CN': 'Simplified Chinese',
  'zh-TW': 'Traditional Chinese',
  ja: 'Japanese',
  ko: 'Korean',
  fr: 'French',
  de: 'German',
  es: 'Spanish',
  pt: 'Portuguese',
  it: 'Italian',
  ru: 'Russian',
  th: 'Thai',
  id: 'Indonesian',
};

const PROVIDER_ENDPOINTS = {
  openrouter: 'https://openrouter.ai/api/v1',
  deepseek: 'https://api.deepseek.com',
};

const PROVIDER_BADGES = {
  gtx: '⚡ Dịch nhanh',
  gemini: '✨ Gemini AI',
  openrouter: '✨ OpenRouter',
  deepseek: '✨ DeepSeek',
  custom: '✨ OpenAI API',
};

function langLabel(code) {
  return LANGUAGE_NAMES[code] || code || 'English';
}

function gtxLangCode(code, isSource = false) {
  if (!code || code === 'auto') return isSource ? 'auto' : 'vi';
  if (code.toLowerCase() === 'zh-cn') return 'zh-CN';
  if (code.toLowerCase() === 'zh-tw') return 'zh-TW';
  return code;
}

function normalizeCustomBaseUrl(rawUrl) {
  let clean = String(rawUrl || '').trim().replace(/\/+$/, '');
  for (const suffix of ['/chat/completions', '/models']) {
    if (clean.endsWith(suffix)) {
      clean = clean.slice(0, -suffix.length);
      break;
    }
  }
  const parsed = new URL(clean);
  const isLocal = ['localhost', '127.0.0.1', '[::1]'].includes(parsed.hostname);
  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLocal)) {
    throw new Error('Base URL phải dùng HTTPS (hoặc HTTP cho localhost)');
  }
  return clean;
}

function extractJsonObject(rawContent) {
  const text = String(rawContent || '').trim();
  const stripped = text.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/i, '').trim();
  try {
    return JSON.parse(stripped);
  } catch {
    const start = stripped.indexOf('{');
    const end = stripped.lastIndexOf('}');
    if (start >= 0 && end > start) {
      return JSON.parse(stripped.slice(start, end + 1));
    }
    throw new Error('Phản hồi JSON từ model không hợp lệ');
  }
}

async function readCacheEntries(keys) {
  if (!keys.length) return {};
  try {
    const { tranlateBatchCache = {} } = await chrome.storage.session.get('tranlateBatchCache');
    const hits = {};
    for (const k of keys) {
      if (typeof tranlateBatchCache[k] === 'string') {
        hits[k] = tranlateBatchCache[k];
      }
    }
    return hits;
  } catch {
    return {};
  }
}

async function writeCacheEntries(entries) {
  const pairs = Object.entries(entries).filter(([, v]) => typeof v === 'string' && v.trim());
  if (!pairs.length) return;
  try {
    const { tranlateBatchCache = {} } = await chrome.storage.session.get('tranlateBatchCache');
    for (const [k, v] of pairs) {
      tranlateBatchCache[k] = v;
    }
    const allKeys = Object.keys(tranlateBatchCache);
    if (allKeys.length > 900) {
      for (const oldKey of allKeys.slice(0, allKeys.length - 750)) {
        delete tranlateBatchCache[oldKey];
      }
    }
    await chrome.storage.session.set({ tranlateBatchCache });
  } catch {
    // Ignore session quota edge cases
  }
}

async function translateClients5Batch(texts, sl, tl) {
  const params = new URLSearchParams();
  for (const t of texts) {
    params.append('q', t);
  }
  const url =
    `https://clients5.google.com/translate_a/t?client=dict-chrome-ex` +
    `&sl=${encodeURIComponent(sl)}&tl=${encodeURIComponent(tl)}`;
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
    body: params.toString(),
    signal: AbortSignal.timeout(7000),
  });
  if (!res.ok) throw new Error(`Clients5 HTTP ${res.status}`);
  const data = await res.json();
  if (!Array.isArray(data) || data.length !== texts.length) {
    throw new Error('Clients5 batch length mismatch');
  }
  return data.map((entry) => (Array.isArray(entry) ? String(entry[0] || '').trim() : String(entry || '').trim()));
}

async function translateSingleGtx(text, sl, tl) {
  try {
    const [single] = await translateClients5Batch([text], sl, tl);
    if (single) return single;
  } catch {
    // Fallback to translate.googleapis.com below
  }
  const url =
    `https://translate.googleapis.com/translate_a/single?client=gtx` +
    `&sl=${encodeURIComponent(sl)}&tl=${encodeURIComponent(tl)}&dt=t&q=${encodeURIComponent(text)}`;
  const res = await fetch(url, { signal: AbortSignal.timeout(6000) });
  if (!res.ok) throw new Error(`GTX HTTP ${res.status}`);
  const data = await res.json();
  if (!Array.isArray(data?.[0])) return '';
  return data[0].map((seg) => seg?.[0] || '').join('').trim();
}

async function translateBatchGtx(items, sourceLang, targetLang) {
  const sl = gtxLangCode(sourceLang, true);
  const tl = gtxLangCode(targetLang, false);
  const cleanedTexts = items.map((item) => item.text.replace(/\n+/g, ' ').trim());

  // Primary: clients5 multi-q POST (exact 1-to-1 array alignment, resilient against 429 on gtx)
  try {
    const out = await translateClients5Batch(cleanedTexts, sl, tl);
    if (out.length === items.length && out.every(Boolean)) {
      return items.map((item, idx) => ({ id: item.id, translation: out[idx] }));
    }
  } catch {
    // Fall through to translate.googleapis.com
  }

  const joined = cleanedTexts.join('\n');
  const url =
    `https://translate.googleapis.com/translate_a/single?client=gtx` +
    `&sl=${encodeURIComponent(sl)}&tl=${encodeURIComponent(tl)}&dt=t&q=${encodeURIComponent(joined)}`;

  const res = await fetch(url, { signal: AbortSignal.timeout(7000) });
  if (!res.ok) throw new Error(`Dịch nhanh trả HTTP ${res.status}`);
  const data = await res.json();
  const fullTranslated = Array.isArray(data?.[0])
    ? data[0].map((seg) => seg?.[0] || '').join('')
    : '';
  const lines = fullTranslated.split('\n').map((s) => s.trim());

  if (lines.length === items.length && lines.every(Boolean)) {
    return items.map((item, idx) => ({ id: item.id, translation: lines[idx] }));
  }

  const results = [];
  for (const item of items) {
    const trn = await translateSingleGtx(item.text, sl, tl);
    results.push({ id: item.id, translation: trn });
  }
  return results;
}

function buildBatchSystemPrompt(sourceLang, targetLang) {
  return (
    `You are an expert subtitle translator from ${langLabel(sourceLang)} to ${langLabel(targetLang)}. ` +
    `Translate each subtitle line naturally, concisely, and idiomatically as spoken in real video subtitles. ` +
    `Translate idioms, metaphors, and slang by their contextual meaning (never word-by-word literal translation, e.g. Chinese "浮出水面" -> "lộ diện / được hé lộ"). ` +
    `Keep exact 1-to-1 alignment with each item's "id" so every cue syncs with the speaker's timestamps. ` +
    `Return ONLY valid JSON with shape: {"translations":[{"id":"...","translation":"..."}]}.`
  );
}

function buildBatchUserPrompt(items, contextBefore, glossary) {
  const payload = {
    glossary: String(glossary || '').slice(0, 1200) || undefined,
    prior_context: String(contextBefore || '').slice(-900) || undefined,
    items: items.map((it) => ({ id: it.id, text: it.text })),
  };
  return JSON.stringify(payload);
}

async function translateBatchGemini(items, settings, contextBefore) {
  const apiKey = String(settings.apiKey || '').trim();
  if (!apiKey) throw new Error('Chưa nhập Gemini API key trong tiện ích');
  const model = String(settings.model || 'gemini-2.5-flash').trim();
  const endpoint =
    `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;

  const body = {
    systemInstruction: {
      parts: [{ text: buildBatchSystemPrompt(settings.sourceLanguage, settings.targetLanguage) }],
    },
    contents: [
      {
        role: 'user',
        parts: [{ text: buildBatchUserPrompt(items, contextBefore, settings.glossary) }],
      },
    ],
    generationConfig: {
      temperature: 0.2,
      responseMimeType: 'application/json',
    },
  };

  const res = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-goog-api-key': apiKey,
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(22000),
  });
  if (!res.ok) {
    throw new Error(`Gemini HTTP ${res.status}`);
  }
  const data = await res.json();
  const rawText =
    data?.candidates?.[0]?.content?.parts
      ?.filter((p) => !p?.thought)
      .map((p) => p?.text || '')
      .join('') || '';
  const parsed = extractJsonObject(rawText);
  const list = Array.isArray(parsed?.translations) ? parsed.translations : [];
  const byId = new Map(list.map((entry) => [String(entry?.id || ''), String(entry?.translation || '').trim()]));
  return items.map((it) => ({ id: it.id, translation: byId.get(it.id) || '' }));
}

async function translateBatchCompatible(items, settings, contextBefore) {
  const apiKey = String(settings.apiKey || '').trim();
  if (!apiKey) throw new Error('Chưa nhập API key cho nhà cung cấp đã chọn');
  const baseUrl =
    settings.provider === 'custom'
      ? normalizeCustomBaseUrl(settings.baseUrl)
      : PROVIDER_ENDPOINTS[settings.provider];
  if (!baseUrl) throw new Error('Nhà cung cấp không hợp lệ');
  const model = String(settings.model || '').trim();
  if (!model) throw new Error('Chưa nhập Model ID');

  const body = {
    model,
    stream: false,
    messages: [
      {
        role: 'system',
        content: buildBatchSystemPrompt(settings.sourceLanguage, settings.targetLanguage),
      },
      {
        role: 'user',
        content: buildBatchUserPrompt(items, contextBefore, settings.glossary),
      },
    ],
  };

  const res = await fetch(`${baseUrl}/chat/completions`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(25000),
  });
  if (!res.ok) {
    throw new Error(`API HTTP ${res.status}`);
  }
  const data = await res.json();
  let content = data?.choices?.[0]?.message?.content || '';
  if (Array.isArray(content)) {
    content = content.map((c) => c?.text || '').join('');
  }
  const parsed = extractJsonObject(content);
  const list = Array.isArray(parsed?.translations) ? parsed.translations : [];
  const byId = new Map(list.map((entry) => [String(entry?.id || ''), String(entry?.translation || '').trim()]));
  return items.map((it) => ({ id: it.id, translation: byId.get(it.id) || '' }));
}

async function translateSubtitleBatch(items, settings, contextBefore = '') {
  const activeProvider = settings.provider || 'gtx';
  if (activeProvider !== 'gtx' && !String(settings.apiKey || '').trim()) {
    throw new Error('Chưa nhập API key cho nhà cung cấp đã chọn');
  }
  const targetLang = settings.targetLanguage || 'vi';
  const cachePrefix = JSON.stringify([
    'context-v3', activeProvider, settings.baseUrl || '', settings.model || '',
    settings.sourceLanguage || 'auto', targetLang, settings.glossary || '',
    activeProvider === 'gtx' ? '' : contextBefore,
  ]) + ':';

  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(cachePrefix));
  const prefix = Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, '0')).join('');
  const cacheKeys = items.map((it) => `${prefix}:${it.text}`);
  const cachedMap = await readCacheEntries(cacheKeys);

  const missing = [];
  const resolved = new Map();
  for (const it of items) {
    const ck = `${prefix}:${it.text}`;
    if (cachedMap[ck]) {
      resolved.set(it.id, cachedMap[ck]);
    } else {
      missing.push(it);
    }
  }

  if (missing.length > 0) {
    let translatedList;
    if (activeProvider === 'gtx') {
      translatedList = await translateBatchGtx(missing, settings.sourceLanguage, targetLang);
    } else if (activeProvider === 'gemini') {
      translatedList = await translateBatchGemini(missing, settings, contextBefore);
    } else {
      translatedList = await translateBatchCompatible(missing, settings, contextBefore);
    }

    const toCache = {};
    for (const entry of translatedList) {
      if (entry.translation) {
        resolved.set(entry.id, entry.translation);
        const orig = missing.find((m) => m.id === entry.id);
        if (orig) {
          toCache[`${prefix}:${orig.text}`] = entry.translation;
        }
      }
    }
    await writeCacheEntries(toCache);
  }

  return {
    isDraft: false,
    providerLabel: PROVIDER_BADGES[activeProvider] || '⚡ AI',
    translations: items.map((it) => ({
      id: it.id,
      translation: resolved.get(it.id) || '',
    })),
  };
}

async function translateStandaloneAudioWav(wavBase64, settings) {
  const apiKey = String(settings.apiKey || '').trim();
  if (!apiKey) {
    throw new Error('Cần nhập Gemini API Key (hoặc mở ứng dụng Tranlate trên máy) để dịch âm thanh video không có phụ đề.');
  }
  const model = String(settings.model || 'gemini-2.5-flash').trim();
  const { audioContextTrail = '' } = await chrome.storage.session.get('audioContextTrail');
  const prompt =
    `Transcribe intelligible speech in ${langLabel(settings.sourceLanguage || 'auto')} and translate it into natural, idiomatic ${langLabel(settings.targetLanguage || 'vi')}. ` +
    `Translate idioms by true meaning, never word-for-word. Return empty strings for silence, noise, or instrumental music. ` +
    `Prior context: ${audioContextTrail.slice(-600)}\n` +
    `Terminology: ${String(settings.glossary || '').slice(0, 600)}\n` +
    `Return ONLY JSON: {"source":"...","translation":"..."}`;

  const endpoint =
    `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
  const res = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-goog-api-key': apiKey,
    },
    body: JSON.stringify({
      contents: [
        {
          role: 'user',
          parts: [
            { text: prompt },
            { inlineData: { mimeType: 'audio/wav', data: wavBase64 } },
          ],
        },
      ],
      generationConfig: {
        temperature: 0.2,
        responseMimeType: 'application/json',
      },
    }),
    signal: AbortSignal.timeout(18000),
  });
  if (!res.ok) throw new Error(`Gemini Audio HTTP ${res.status}`);
  const data = await res.json();
  const rawText =
    data?.candidates?.[0]?.content?.parts
      ?.filter((p) => !p?.thought)
      .map((p) => p?.text || '')
      .join('') || '';
  const parsed = extractJsonObject(rawText);
  const source = String(parsed?.source || '').trim();
  const translation = String(parsed?.translation || '').trim();
  if (source && translation) {
    const lines = audioContextTrail ? audioContextTrail.split('\n').filter(Boolean) : [];
    lines.push(`${source} -> ${translation}`);
    await chrome.storage.session.set({ audioContextTrail: lines.slice(-3).join('\n') });
  }
  return { source, translation };
}

async function translateImageBlocksGemini(imageBase64, mimeType, settings) {
  const apiKey = String(settings.apiKey || '').trim();
  if (!apiKey) {
    throw new Error('Chưa nhập Gemini API Key để đọc ảnh trực tiếp');
  }
  let cleanB64 = String(imageBase64 || '').trim();
  let resolvedMime = mimeType || 'image/jpeg';
  if (cleanB64.startsWith('data:')) {
    const comma = cleanB64.indexOf(',');
    const meta = cleanB64.slice(5, comma);
    if (meta.includes(';')) resolvedMime = meta.split(';')[0] || resolvedMime;
    cleanB64 = cleanB64.slice(comma + 1);
  }
  const model = String(settings.model || 'gemini-2.5-flash').trim();
  const prompt =
    `Detect all speech bubbles, captions, and text blocks in this comic/manga/image (${langLabel(settings.sourceLanguage || 'auto')}) ` +
    `and translate each block into natural, idiomatic ${langLabel(settings.targetLanguage || 'vi')}. ` +
    `For each block return box_2d as [ymin, xmin, ymax, xmax] scaled 0..1000, source text, and translation. ` +
    `Return ONLY JSON: {"blocks":[{"box_2d":[ymin,xmin,ymax,xmax],"source":"...","translation":"...","isDarkBg":false}]}`;

  const endpoint =
    `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
  const res = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-goog-api-key': apiKey,
    },
    body: JSON.stringify({
      contents: [
        {
          role: 'user',
          parts: [
            { text: prompt },
            { inlineData: { mimeType: resolvedMime, data: cleanB64 } },
          ],
        },
      ],
      generationConfig: {
        temperature: 0.15,
        responseMimeType: 'application/json',
      },
    }),
    signal: AbortSignal.timeout(25000),
  });
  if (!res.ok) throw new Error(`Gemini Vision HTTP ${res.status}`);
  const data = await res.json();
  const rawText =
    data?.candidates?.[0]?.content?.parts
      ?.filter((p) => !p?.thought)
      .map((p) => p?.text || '')
      .join('') || '';
  const parsed = extractJsonObject(rawText);
  const rawBlocks = Array.isArray(parsed?.blocks) ? parsed.blocks : [];
  return rawBlocks
    .map((b, idx) => {
      const box = Array.isArray(b?.box_2d) && b.box_2d.length === 4 ? b.box_2d.map(Number) : [0, 0, 0, 0];
      const [ymin, xmin, ymax, xmax] = box;
      const x = Math.max(0, Math.min(1, xmin / 1000));
      const y = Math.max(0, Math.min(1, ymin / 1000));
      const w = Math.max(0.02, Math.min(1 - x, (xmax - xmin) / 1000));
      const h = Math.max(0.02, Math.min(1 - y, (ymax - ymin) / 1000));
      return {
        id: `b${idx}`,
        source: String(b?.source || '').trim(),
        translation: String(b?.translation || '').trim(),
        x,
        y,
        w,
        h,
        lineCount: 1,
        isDarkBg: Boolean(b?.isDarkBg),
      };
    })
    .filter((b) => b.translation);
}

globalThis.__TranlateTranslator = {
  translateSubtitleBatch,
  translateStandaloneAudioWav,
  translateImageBlocksGemini,
};
