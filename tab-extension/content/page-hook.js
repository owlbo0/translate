(() => {
  const HOOK_VERSION = 3;
  if (globalThis.__tranlatePageHookVersion === HOOK_VERSION) return;
  if (typeof globalThis.__tranlatePageHookCleanup === 'function') {
    try {
      globalThis.__tranlatePageHookCleanup();
    } catch {
      // Ignore cleanup errors from older hook revision
    }
  }
  globalThis.__tranlatePageHookVersion = HOOK_VERSION;

  const HOOK_SOURCE = '__tranlate_page_hook__';
  const ISOLATED_SOURCE = '__tranlate_isolated__';
  const MAX_BUFFERED = 14;
  const bufferedPayloads = Array.isArray(globalThis.__tranlateBufferedPayloads)
    ? globalThis.__tranlateBufferedPayloads
    : (globalThis.__tranlateBufferedPayloads = []);
  const seenUrls = new Set();
  let preferredLang = 'auto';
  let lastYtVideoId = '';
  let probingYtVideoId = '';
  let lastBiliKey = '';
  let lastHref = location.href;

  const MEDIA_IGNORE_RE = /\.(?:mp4|m4s|m4a|ts|webm|mp3|aac|ogg|wav|jpg|jpeg|png|gif|webp|svg|woff2?|ttf|css|js|wasm)(?:$|[?#])/i;
  const SUBTITLE_URL_RE = /(?:\/api\/timedtext|\.(?:vtt|webvtt|srt|ttml|dfxp|xml)(?:$|[?#])|aisubtitle\.hdslb\.com|subtitle|captions|texttrack)/i;
  const DOUYIN_DETAIL_API_RE = /(?:\/aweme\/v[12]\/web\/(?:aweme\/detail|tab\/feed|general\/search)|\/api\/(?:item_detail|recommend\/item_list)\/)/i;

  function looksLikeSubtitleBody(text) {
    if (!text || typeof text !== 'string' || text.length < 12 || text.length > 5_000_000) return false;
    const sample = text.slice(0, 4200).trim();
    return (
      /^WEBVTT\b/i.test(sample) ||
      /\d{2}:\d{2}[.,]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}/.test(sample) ||
      (sample.includes('"wireMagic"') && sample.includes('"events"')) ||
      (sample.includes('"events"') && (sample.includes('"segs"') || sample.includes('"tStartMs"'))) ||
      (sample.includes('"from"') && sample.includes('"to"') && sample.includes('"content"')) ||
      sample.startsWith('<transcript') ||
      sample.startsWith('<timedtext') ||
      sample.includes('<tt ') ||
      (sample.startsWith('<?xml') &&
        (sample.includes('<transcript') || sample.includes('<timedtext') || sample.includes('<tt')))
    );
  }

  function emitPayload(url, text, meta = {}) {
    if (!looksLikeSubtitleBody(text)) return false;
    const item = {
      url: String(url || ''),
      text,
      lang: meta.lang || '',
      label: meta.label || '',
      videoKey: meta.videoKey || location.href,
      timestamp: Date.now(),
    };
    const existingIdx = bufferedPayloads.findIndex(
      (p) => p.videoKey === item.videoKey && p.text.length === item.text.length
    );
    if (existingIdx >= 0) bufferedPayloads.splice(existingIdx, 1);
    bufferedPayloads.push(item);
    while (bufferedPayloads.length > MAX_BUFFERED) bufferedPayloads.shift();
    window.postMessage({ source: HOOK_SOURCE, type: 'SUBTITLE_PAYLOAD', payload: item }, '*');
    return true;
  }

  function shouldInspectUrl(url) {
    if (!url || typeof url !== 'string') return false;
    if (MEDIA_IGNORE_RE.test(url)) return false;
    return SUBTITLE_URL_RE.test(url) || DOUYIN_DETAIL_API_RE.test(url);
  }

  async function extractDouyinOrTikTokSubtitlesFromJson(rawText) {
    if (!rawText || rawText[0] !== '{' || !nativeFetch) return;
    if (!/(?:douyin\.com|tiktok\.com)/i.test(location.hostname)) return;
    if (!rawText.includes('subtitle') && !rawText.includes('caption')) return;
    try {
      const data = JSON.parse(rawText);
      const modalId = new URLSearchParams(location.search).get('modal_id') || '';
      const pathId = (location.pathname.match(/\/video\/(\d+)/) || [])[1] || '';
      const targetId = modalId || pathId;

      const items = [];
      if (data?.aweme_detail) items.push(data.aweme_detail);
      if (Array.isArray(data?.aweme_list)) items.push(...data.aweme_list);
      if (data?.itemInfo?.itemStruct) items.push(data.itemInfo.itemStruct);
      if (Array.isArray(data?.itemList)) items.push(...data.itemList);

      for (const item of items) {
        const itemId = String(item?.aweme_id || item?.id || '');
        if (targetId && itemId && itemId !== targetId) continue;
        const candidates = [
          ...(Array.isArray(item?.video?.subtitle_infos) ? item.video.subtitle_infos : []),
          ...(Array.isArray(item?.video?.claInfo?.captionInfos) ? item.video.claInfo.captionInfos : []),
          ...(Array.isArray(item?.caption_infos) ? item.caption_infos : []),
        ];
        for (const sub of candidates) {
          const subUrl = String(
            sub?.Url || sub?.url || (Array.isArray(sub?.urlList) ? sub.urlList[0] : '') || ''
          );
          if (!subUrl || seenUrls.has(subUrl)) continue;
          seenUrls.add(subUrl);
          const res = await nativeFetch(subUrl);
          if (!res.ok) continue;
          const body = await res.text();
          if (
            emitPayload(subUrl, body, {
              lang: sub?.LanguageCodeName || sub?.languageCodeName || '',
              videoKey: location.href,
            })
          ) {
            return;
          }
        }
      }
    } catch {
      // Safe no-op for non-JSON or unrelated feeds
    }
  }

  // 1. Passive fetch interceptor (install once using preserved nativeFetch)
  const nativeFetch =
    globalThis.__tranlateNativeFetch ||
    (typeof window.fetch === 'function' ? (globalThis.__tranlateNativeFetch = window.fetch.bind(window)) : null);

  if (nativeFetch && !globalThis.__tranlateFetchWrapped) {
    globalThis.__tranlateFetchWrapped = true;
    window.fetch = async function (...args) {
      const response = await nativeFetch(...args);
      try {
        const reqUrl = typeof args[0] === 'string' ? args[0] : args[0]?.url || '';
        const contentType = response.headers?.get?.('content-type') || '';
        if (
          shouldInspectUrl(reqUrl) ||
          /text\/vtt|application\/ttml\+xml|application\/x-subrip/i.test(contentType)
        ) {
          const cloned = response.clone();
          const bodyText = await cloned.text();
          if (typeof globalThis.__tranlateActiveEmit === 'function') {
            globalThis.__tranlateActiveEmit(reqUrl, bodyText, { videoKey: location.href });
          }
        }
      } catch {
        // Never disrupt page fetch calls
      }
      return response;
    };
  }

  // 2. Passive XMLHttpRequest interceptor (install once using preserved native methods)
  const nativeOpen =
    globalThis.__tranlateNativeXhrOpen ||
    (globalThis.__tranlateNativeXhrOpen = XMLHttpRequest.prototype.open);
  const nativeSend =
    globalThis.__tranlateNativeXhrSend ||
    (globalThis.__tranlateNativeXhrSend = XMLHttpRequest.prototype.send);

  if (!globalThis.__tranlateXhrWrapped) {
    globalThis.__tranlateXhrWrapped = true;
    XMLHttpRequest.prototype.open = function (method, url, ...rest) {
      try {
        this.__tranlateReqUrl = typeof url === 'string' ? url : String(url || '');
      } catch {
        this.__tranlateReqUrl = '';
      }
      return nativeOpen.call(this, method, url, ...rest);
    };
    XMLHttpRequest.prototype.send = function (...args) {
      if (shouldInspectUrl(this.__tranlateReqUrl)) {
        this.addEventListener(
          'load',
          function () {
            try {
              if (typeof globalThis.__tranlateActiveEmit !== 'function') return;
              if (this.responseType === '' || this.responseType === 'text') {
                globalThis.__tranlateActiveEmit(this.__tranlateReqUrl, this.responseText, {
                  videoKey: location.href,
                });
              } else if (this.responseType === 'json' && this.response) {
                globalThis.__tranlateActiveEmit(
                  this.__tranlateReqUrl,
                  JSON.stringify(this.response),
                  { videoKey: location.href }
                );
              }
            } catch {
              // Ignore unreadable XHR responses
            }
          },
          { once: true }
        );
      }
      return nativeSend.apply(this, args);
    };
  }

  globalThis.__tranlateActiveEmit = (url, text, meta) => {
    if (emitPayload(url, text, meta)) return true;
    if (DOUYIN_DETAIL_API_RE.test(String(url || ''))) {
      extractDouyinOrTikTokSubtitlesFromJson(text);
    }
    return false;
  };

  // 3. Proactive YouTube caption track extractor
  function chooseBestTrack(tracks, sourceLang) {
    if (!Array.isArray(tracks) || !tracks.length) return null;
    const norm = String(sourceLang || 'auto').toLowerCase();
    if (norm && norm !== 'auto') {
      const base = norm.split('-')[0];
      const exact = tracks.find(
        (t) => String(t.languageCode || '').toLowerCase() === norm && t.kind !== 'asr'
      );
      if (exact) return exact;
      const prefix = tracks.find(
        (t) => String(t.languageCode || '').toLowerCase().startsWith(base) && t.kind !== 'asr'
      );
      if (prefix) return prefix;
      const asrMatch = tracks.find((t) =>
        String(t.languageCode || '').toLowerCase().startsWith(base)
      );
      if (asrMatch) return asrMatch;
    }
    return tracks.find((t) => t.kind !== 'asr') || tracks[0];
  }

  function toJson3Url(baseUrl) {
    if (!baseUrl) return '';
    return /([?&])fmt=[^&]+/.test(baseUrl)
      ? baseUrl.replace(/([?&])fmt=[^&]+/, '$1fmt=json3')
      : `${baseUrl}${baseUrl.includes('?') ? '&' : '?'}fmt=json3`;
  }

  function extractYouTubeVideoId() {
    const queryV = new URLSearchParams(location.search).get('v');
    if (queryV) return queryV;
    const pathMatch = location.pathname.match(/\/(?:shorts|embed|live)\/([A-Za-z0-9_-]{11})/);
    if (pathMatch?.[1]) return pathMatch[1];
    const player = document.getElementById('movie_player');
    const dataId =
      typeof player?.getVideoData === 'function' ? player.getVideoData()?.video_id : '';
    if (dataId) return dataId;
    const respId =
      (typeof player?.getPlayerResponse === 'function'
        ? player.getPlayerResponse()?.videoDetails?.videoId
        : '') || globalThis.ytInitialPlayerResponse?.videoDetails?.videoId;
    return respId || '';
  }

  async function fetchTimedTextTrack(chosen, videoId, credentialsMode) {
    if (!chosen?.baseUrl || !nativeFetch) return false;
    const json3Url = toJson3Url(chosen.baseUrl);
    if (!json3Url) return false;
    const res = await nativeFetch(json3Url, { credentials: credentialsMode });
    if (!res.ok) return false;
    const text = await res.text();
    return emitPayload(json3Url, text, {
      lang: chosen.languageCode || '',
      label: chosen.name?.simpleText || chosen.name?.runs?.[0]?.text || '',
      videoKey: `yt:${videoId}`,
    });
  }

  async function probeYouTubeCaptions(force = false) {
    if (!location.hostname.includes('youtube.com') || !nativeFetch) return;
    const videoId = extractYouTubeVideoId();
    if (!videoId) return;
    if (!force && videoId === lastYtVideoId) return;
    if (probingYtVideoId === videoId) return;
    probingYtVideoId = videoId;

    try {
      // Strategy A: Direct InnerTube ANDROID player query (bypasses WEB empty-body POToken gate even when CC is OFF)
      try {
        const ytRes = await nativeFetch(
          `${location.origin}/youtubei/v1/player?prettyPrint=false`,
          {
            method: 'POST',
            credentials: 'omit',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              context: {
                client: {
                  clientName: 'ANDROID',
                  clientVersion: '20.10.38',
                  androidSdkVersion: 34,
                  hl: 'en',
                },
              },
              videoId,
            }),
          }
        );
        if (ytRes.ok) {
          const ytData = await ytRes.json();
          const androidTracks =
            ytData?.captions?.playerCaptionsTracklistRenderer?.captionTracks;
          const chosenAndroid = chooseBestTrack(androidTracks, preferredLang);
          if (chosenAndroid && (await fetchTimedTextTrack(chosenAndroid, videoId, 'omit'))) {
            lastYtVideoId = videoId;
            return;
          }
        }
      } catch {
        // Fall through to WEB player response fallback
      }

      // Strategy B: Fallback to WEB player response (for cookie-authenticated / private videos)
      const player = document.getElementById('movie_player');
      const playerResp =
        (typeof player?.getPlayerResponse === 'function' ? player.getPlayerResponse() : null) ||
        globalThis.ytInitialPlayerResponse;
      if (playerResp?.videoDetails?.videoId === videoId) {
        const webTracks =
          playerResp?.captions?.playerCaptionsTracklistRenderer?.captionTracks;
        const chosenWeb = chooseBestTrack(webTracks, preferredLang);
        if (chosenWeb && (await fetchTimedTextTrack(chosenWeb, videoId, 'include'))) {
          lastYtVideoId = videoId;
          return;
        }
      }
    } catch {
      // Safe no-op
    } finally {
      if (probingYtVideoId === videoId) {
        probingYtVideoId = '';
      }
    }
  }

  // 4. Proactive Bilibili subtitle extractor
  async function probeBilibiliSubtitles(force = false) {
    if (!location.hostname.includes('bilibili.com') || !nativeFetch) return;
    try {
      const state = globalThis.__INITIAL_STATE__;
      const bvid = state?.bvid || (location.pathname.match(/BV[0-9A-Za-z]+/) || [])[0] || '';
      const aid = state?.aid || state?.videoData?.aid || '';
      const pageNum = Number(new URLSearchParams(location.search).get('p') || 1);
      const pages = state?.videoData?.pages || [];
      const cid = pages[pageNum - 1]?.cid || state?.cid || state?.videoData?.cid || '';
      if (!cid || (!bvid && !aid)) return;

      const key = `${bvid || aid}:${cid}`;
      if (!force && key === lastBiliKey) return;

      const query = bvid
        ? `bvid=${encodeURIComponent(bvid)}&cid=${encodeURIComponent(cid)}`
        : `aid=${encodeURIComponent(aid)}&cid=${encodeURIComponent(cid)}`;
      const infoRes = await nativeFetch(`https://api.bilibili.com/x/player/wbi/v2?${query}`, {
        credentials: 'include',
      });
      if (!infoRes.ok) return;
      const info = await infoRes.json();
      const subtitles = info?.data?.subtitle?.subtitles;
      if (!Array.isArray(subtitles) || !subtitles.length) return;

      const chosen = subtitles[0];
      let subUrl = chosen?.subtitle_url || '';
      if (!subUrl) return;
      if (subUrl.startsWith('//')) subUrl = `https:${subUrl}`;
      if (!force && seenUrls.has(subUrl)) return;
      seenUrls.add(subUrl);

      const subRes = await nativeFetch(subUrl);
      if (!subRes.ok) return;
      const subText = await subRes.text();
      if (
        emitPayload(subUrl, subText, {
          lang: chosen.lan || '',
          label: chosen.lan_doc || '',
          videoKey: `bili:${key}`,
        })
      ) {
        lastBiliKey = key;
      }
    } catch {
      // Safe no-op
    }
  }

  function runProbes(force = false) {
    probeYouTubeCaptions(force);
    probeBilibiliSubtitles(force);
  }

  const onYtNavigate = () => {
    setTimeout(() => probeYouTubeCaptions(true), 220);
  };
  const onPopState = () => {
    setTimeout(() => runProbes(true), 320);
  };
  const onMessage = (event) => {
    if (event.source !== window || event.data?.source !== ISOLATED_SOURCE) return;
    if (event.data.type === 'HOOK_SYNC_REQUEST') {
      const nextLang = event.data.sourceLanguage || 'auto';
      const langChanged = nextLang !== preferredLang;
      preferredLang = nextLang;
      for (const item of bufferedPayloads) {
        window.postMessage({ source: HOOK_SOURCE, type: 'SUBTITLE_PAYLOAD', payload: item }, '*');
      }
      runProbes(langChanged || !bufferedPayloads.length);
    }
  };

  window.addEventListener('yt-navigate-finish', onYtNavigate);
  window.addEventListener('yt-page-data-updated', onYtNavigate);
  window.addEventListener('popstate', onPopState);
  window.addEventListener('message', onMessage);

  const urlWatchTimer = setInterval(() => {
    if (location.href !== lastHref) {
      lastHref = location.href;
      runProbes(true);
    }
  }, 1000);

  globalThis.__tranlatePageHookCleanup = () => {
    clearInterval(urlWatchTimer);
    window.removeEventListener('yt-navigate-finish', onYtNavigate);
    window.removeEventListener('yt-page-data-updated', onYtNavigate);
    window.removeEventListener('popstate', onPopState);
    window.removeEventListener('message', onMessage);
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => runProbes(false), { once: true });
  } else {
    runProbes(false);
  }
})();
