(() => {
  const PARSER_VERSION = 2;
  if (globalThis.__TranlateTrackParser?.version === PARSER_VERSION) return;

  const ENTITY_MAP = {
    '&amp;': '&',
    '&lt;': '<',
    '&gt;': '>',
    '&quot;': '"',
    '&#39;': "'",
    '&apos;': "'",
    '&nbsp;': ' ',
  };

  const STAGE_NOISE_RE =
    /\[(?:music|singing|music\s+and\s+singing|instrumental|applause|laughter|cheering|sighs?|gasps?|silence|âm\s*nhạc|vỗ\s*tay|tiếng\s*cười|音乐|掌声|笑声)\]/gi;

  function decodeEntities(input) {
    if (!input) return '';
    return String(input)
      .replace(/&(amp|lt|gt|quot|#39|apos|nbsp);/gi, (m) => ENTITY_MAP[m.toLowerCase()] || m)
      .replace(/&#(\d+);/g, (_, dec) => String.fromCodePoint(Number(dec) || 32))
      .replace(/&#x([0-9a-f]+);/gi, (_, hex) => String.fromCodePoint(parseInt(hex, 16) || 32));
  }

  function cleanCueText(raw) {
    if (!raw) return '';
    return decodeEntities(
      String(raw)
        .replace(/<\d{2}:\d{2}(?::\d{2})?\.\d{3}>/g, '')
        .replace(/<\/?[a-zA-Z0-9._-]+(?:\s[^>]*)?>/g, '')
        .replace(/\{\\an?\d+\}/g, '')
        .replace(/\r/g, '')
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean)
        .join(' ')
    )
      .replace(STAGE_NOISE_RE, ' ')
      .replace(/(?:^|\s)>>+\s*/g, ' ')
      .replace(/\s{2,}/g, ' ')
      .trim();
  }

  function isNoiseOnly(text) {
    if (!text) return true;
    const trimmed = text.trim();
    if (!trimmed) return true;
    if (/^(\[[^\]]{1,28}\]|\([^)]{1,28}\)|♪+|♫+|\.{2,}|-+)$/.test(trimmed)) {
      const inner = trimmed.toLowerCase();
      if (/(music|applause|laughter|silence|âm nhạc|vỗ tay|音乐|掌声|笑声)/.test(inner) || /^[♪♫.\-\s]+$/.test(trimmed)) {
        return true;
      }
    }
    return false;
  }

  function parseTimestamp(str) {
    if (typeof str === 'number') return str;
    const s = String(str || '').trim().replace(',', '.');
    if (!s) return NaN;
    if (/^\d+(\.\d+)?s$/.test(s)) return parseFloat(s);
    if (/^\d+(\.\d+)?ms$/.test(s)) return parseFloat(s) / 1000;
    const parts = s.split(':');
    if (parts.length === 3) {
      return Number(parts[0]) * 3600 + Number(parts[1]) * 60 + parseFloat(parts[2]);
    }
    if (parts.length === 2) {
      return Number(parts[0]) * 60 + parseFloat(parts[1]);
    }
    return parseFloat(s);
  }

  function parseVttInlineWords(rawLine, cueStart, cueEnd) {
    if (!/<\d{2}:\d{2}/.test(rawLine)) return null;
    const tokens = [];
    const regex = /<(\d{2}:\d{2}(?::\d{2})?\.\d{3})>|([^<]+)|<[^>]+>/g;
    let currentStamp = cueStart;
    let match;
    while ((match = regex.exec(rawLine)) !== null) {
      if (match[1]) {
        const parsed = parseTimestamp(match[1]);
        if (Number.isFinite(parsed)) currentStamp = parsed;
      } else if (match[2]) {
        const piece = decodeEntities(match[2]);
        if (piece.trim()) {
          tokens.push({ text: piece, start: currentStamp, end: cueEnd });
        }
      }
    }
    if (tokens.length < 2) return null;
    for (let i = 0; i < tokens.length - 1; i++) {
      tokens[i].end = Math.max(tokens[i].start + 0.04, tokens[i + 1].start);
    }
    tokens[tokens.length - 1].end = Math.max(tokens[tokens.length - 1].start + 0.08, cueEnd);
    return tokens;
  }

  function isCJK(text) {
    return /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]/.test(text);
  }

  function endsSentence(text) {
    return /[.!?。？！…；;:"”’)\]]\s*$/.test(text);
  }

  function deduplicateAndCoalesce(rawCues) {
    if (!rawCues.length) return [];
    const sorted = rawCues
      .filter((c) => c && Number.isFinite(c.start) && c.text && !isNoiseOnly(c.text))
      .map((c) => ({
        start: Math.max(0, c.start),
        end: Math.max(c.start + 0.25, Number.isFinite(c.end) ? c.end : c.start + 2.5),
        text: c.text.trim(),
        words: Array.isArray(c.words) ? c.words.map((w) => ({ ...w })) : null,
      }))
      .sort((a, b) => a.start - b.start || a.end - b.end);

    if (!sorted.length) return [];

    // Step 1: Remove rolling-caption overlap duplicates (common in YouTube VTT / json3 ASR)
    const deduped = [];
    for (const cue of sorted) {
      const prev = deduped[deduped.length - 1];
      if (!prev) {
        deduped.push(cue);
        continue;
      }
      if (cue.text === prev.text && Math.abs(cue.start - prev.start) < 4.0) {
        prev.end = Math.max(prev.end, cue.end);
        continue;
      }
      // Roll-up caption where cue.text starts with prev.text
      if (cue.text.length > prev.text.length && cue.text.startsWith(prev.text) && cue.start - prev.start < 3.5) {
        prev.end = Math.min(prev.end, cue.start);
        if (prev.end - prev.start < 0.12) {
          deduped[deduped.length - 1] = cue;
          continue;
        }
      }
      // Trim overlap if previous cue spills past next cue start
      if (prev.end > cue.start && cue.start > prev.start + 0.08) {
        prev.end = cue.start;
      }
      deduped.push(cue);
    }

    // Step 2: Coalesce fragmented sub-clauses into natural full sentences while preserving word timestamps
    const merged = [];
    for (const cue of deduped) {
      const prev = merged[merged.length - 1];
      if (!prev) {
        merged.push(cue);
        continue;
      }
      const gap = cue.start - prev.end;
      const combinedDuration = cue.end - prev.start;
      const cjk = isCJK(prev.text) || isCJK(cue.text);
      const maxChars = cjk ? 44 : 115;
      const joiner = cjk ? '' : ' ';
      const combinedText = (prev.text + joiner + cue.text).replace(/\s{2,}/g, ' ').trim();

      const isTinyTail = cue.text.length <= 14 && gap <= 0.45 && combinedDuration <= 11.0;
      const shouldMerge =
        !endsSentence(prev.text) &&
        combinedText.length <= maxChars + (isTinyTail ? 14 : 0) &&
        ((gap <= 0.65 && combinedDuration <= 7.2) || isTinyTail);

      if (shouldMerge) {
        const prevWords = prev.words || [{ text: prev.text, start: prev.start, end: prev.end }];
        const nextWords = cue.words || [{ text: cue.text, start: cue.start, end: cue.end }];
        prev.text = combinedText;
        prev.end = Math.max(prev.end, cue.end);
        prev.words = [...prevWords, ...nextWords];
      } else {
        merged.push(cue);
      }
    }

    return merged.map((cue, index) => ({
      id: `cue-${index}-${Math.round(cue.start * 1000)}`,
      start: Number(cue.start.toFixed(3)),
      end: Number(cue.end.toFixed(3)),
      text: cue.text,
      words: cue.words && cue.words.length > 1 ? cue.words : null,
    }));
  }

  function parseYouTubeJson3(data) {
    if (!data || !Array.isArray(data.events)) return [];
    const rawCues = [];
    for (const ev of data.events) {
      if (!ev || !Array.isArray(ev.segs) || ev.aAppend === 1 && ev.segs.every((s) => s.utf8 === '\n')) {
        continue;
      }
      const startSec = (Number(ev.tStartMs) || 0) / 1000;
      const durSec = (Number(ev.dDurationMs) || 2400) / 1000;
      let endSec = startSec + durSec;
      const words = [];
      let fullText = '';
      for (const seg of ev.segs) {
        const piece = typeof seg?.utf8 === 'string' ? seg.utf8 : '';
        if (!piece || piece === '\n') {
          if (piece === '\n' && fullText && !fullText.endsWith(' ')) fullText += ' ';
          continue;
        }
        fullText += piece;
        const cleanPiece = cleanCueText(piece);
        if (cleanPiece && !isNoiseOnly(cleanPiece)) {
          const wStart = startSec + (Number(seg.tOffsetMs) || 0) / 1000;
          words.push({ text: cleanPiece, start: wStart, end: endSec });
        }
      }
      const cleaned = cleanCueText(fullText);
      if (!cleaned || isNoiseOnly(cleaned)) continue;
      if (words.length) {
        const lastWordStart = words[words.length - 1].start;
        if (endSec > lastWordStart + 4.5) {
          endSec = Math.min(endSec, Math.max(startSec + 2.4, lastWordStart + 3.4));
        }
      } else if (endSec - startSec > 8.5) {
        endSec = startSec + 5.5;
      }
      for (let i = 0; i < words.length - 1; i++) {
        words[i].end = Math.max(words[i].start + 0.04, words[i + 1].start);
      }
      if (words.length) {
        words[words.length - 1].end = Math.max(words[words.length - 1].start + 0.08, endSec);
      }
      rawCues.push({
        start: startSec,
        end: endSec,
        text: cleaned,
        words: words.length > 1 ? words : null,
      });
    }
    return deduplicateAndCoalesce(rawCues);
  }

  function parseBilibiliJson(data) {
    const list = Array.isArray(data?.body)
      ? data.body
      : Array.isArray(data?.data?.body)
      ? data.data.body
      : null;
    if (!list) return [];
    const rawCues = [];
    for (const item of list) {
      const start = Number(item?.from ?? item?.start);
      const end = Number(item?.to ?? item?.end);
      const text = cleanCueText(item?.content ?? item?.text);
      if (Number.isFinite(start) && text) {
        rawCues.push({
          start,
          end: Number.isFinite(end) && end > start ? end : start + 2.5,
          text,
          words: null,
        });
      }
    }
    return deduplicateAndCoalesce(rawCues);
  }

  function parseVttOrSrt(text) {
    const normalized = String(text || '').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    const blocks = normalized.split(/\n{2,}/);
    const rawCues = [];
    const arrowRegex = /^((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})/;

    for (const block of blocks) {
      const lines = block.split('\n').map((l) => l.trim()).filter(Boolean);
      if (!lines.length) continue;
      if (/^(WEBVTT|NOTE|STYLE|REGION)\b/i.test(lines[0])) continue;

      let timeLineIdx = -1;
      for (let i = 0; i < Math.min(3, lines.length); i++) {
        if (arrowRegex.test(lines[i])) {
          timeLineIdx = i;
          break;
        }
      }
      if (timeLineIdx < 0) continue;

      const match = arrowRegex.exec(lines[timeLineIdx]);
      if (!match) continue;
      const start = parseTimestamp(match[1]);
      const end = parseTimestamp(match[2]);
      if (!Number.isFinite(start) || !Number.isFinite(end)) continue;

      const payloadLines = lines.slice(timeLineIdx + 1);
      if (!payloadLines.length) continue;
      const rawJoined = payloadLines.join(' ');
      const cleaned = cleanCueText(rawJoined);
      if (!cleaned) continue;

      const words = parseVttInlineWords(rawJoined, start, end);
      rawCues.push({ start, end, text: cleaned, words });
    }
    return deduplicateAndCoalesce(rawCues);
  }

  function parseXmlTranscript(text) {
    if (typeof DOMParser === 'undefined') return [];
    const doc = new DOMParser().parseFromString(text, 'text/xml');
    if (doc.querySelector('parsererror')) return [];
    const rawCues = [];

    // YouTube srv3 / timedtext <p t="1200" d="3400"><s>...</s></p> or TTML <p begin="..." end="...">
    const pNodes = [...doc.querySelectorAll('p')];
    if (pNodes.length) {
      for (const p of pNodes) {
        let start = NaN;
        let end = NaN;
        if (p.hasAttribute('t')) {
          start = Number(p.getAttribute('t')) / 1000;
          const dur = Number(p.getAttribute('d') || 2400) / 1000;
          end = start + dur;
        } else if (p.hasAttribute('begin')) {
          start = parseTimestamp(p.getAttribute('begin'));
          if (p.hasAttribute('end')) end = parseTimestamp(p.getAttribute('end'));
          else if (p.hasAttribute('dur')) end = start + parseTimestamp(p.getAttribute('dur'));
          else end = start + 2.5;
        }
        if (!Number.isFinite(start)) continue;

        const sNodes = [...p.querySelectorAll('s')];
        let words = null;
        if (sNodes.length > 1) {
          words = [];
          for (const s of sNodes) {
            const piece = s.textContent || '';
            if (piece.trim()) {
              const offset = Number(s.getAttribute('t') || 0) / 1000;
              words.push({ text: piece, start: start + offset, end });
            }
          }
          for (let i = 0; i < words.length - 1; i++) {
            words[i].end = Math.max(words[i].start + 0.04, words[i + 1].start);
          }
        }
        const cleaned = cleanCueText(p.textContent || '');
        if (cleaned) rawCues.push({ start, end, text: cleaned, words });
      }
      if (rawCues.length) return deduplicateAndCoalesce(rawCues);
    }

    // Classic YouTube <transcript><text start="1.23" dur="3.45">...</text></transcript>
    const textNodes = [...doc.querySelectorAll('text')];
    for (const node of textNodes) {
      const start = Number(node.getAttribute('start'));
      const dur = Number(node.getAttribute('dur') || 2.5);
      const cleaned = cleanCueText(node.textContent || '');
      if (Number.isFinite(start) && cleaned) {
        rawCues.push({ start, end: start + dur, text: cleaned, words: null });
      }
    }
    return deduplicateAndCoalesce(rawCues);
  }

  function parseSubtitlePayload(rawText) {
    if (!rawText || typeof rawText !== 'string') return [];
    const trimmed = rawText.trim();
    if (!trimmed || trimmed.length > 5_000_000) return [];

    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
      try {
        const parsed = JSON.parse(trimmed);
        if (Array.isArray(parsed?.events)) return parseYouTubeJson3(parsed);
        if (Array.isArray(parsed?.body) || Array.isArray(parsed?.data?.body)) return parseBilibiliJson(parsed);
        if (Array.isArray(parsed)) {
          return parseBilibiliJson({ body: parsed });
        }
      } catch {
        return [];
      }
    }

    if (/^WEBVTT\b/i.test(trimmed) || /\d{2}:\d{2}[.,]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}/.test(trimmed)) {
      return parseVttOrSrt(trimmed);
    }

    if (trimmed.startsWith('<')) {
      return parseXmlTranscript(trimmed);
    }

    return [];
  }

  function extractCuesFromTextTrack(track) {
    if (!track || !track.cues || !track.cues.length) return [];
    const rawCues = [];
    for (let i = 0; i < track.cues.length; i++) {
      const cue = track.cues[i];
      const cleaned = cleanCueText(cue.text || '');
      if (cleaned && Number.isFinite(cue.startTime)) {
        rawCues.push({
          start: cue.startTime,
          end: Number.isFinite(cue.endTime) && cue.endTime > cue.startTime ? cue.endTime : cue.startTime + 2.5,
          text: cleaned,
          words: parseVttInlineWords(cue.text || '', cue.startTime, cue.endTime || cue.startTime + 2.5),
        });
      }
    }
    return deduplicateAndCoalesce(rawCues);
  }

  function findActiveCueIndex(cues, timeSec) {
    if (!cues || !cues.length || !Number.isFinite(timeSec)) return -1;
    let lo = 0;
    let hi = cues.length - 1;
    let candidate = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (cues[mid].start <= timeSec + 0.04) {
        candidate = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    if (candidate >= 0 && timeSec <= cues[candidate].end + 0.12) {
      return candidate;
    }
    return -1;
  }

  function computeCueProgress(cue, timeSec) {
    if (!cue || !Number.isFinite(timeSec)) return 0;
    const totalDur = Math.max(0.2, cue.end - cue.start);
    if (!cue.words || cue.words.length < 2) {
      return Math.max(0, Math.min(1, (timeSec - cue.start) / totalDur));
    }
    let totalChars = 0;
    const lengths = cue.words.map((w) => {
      const len = Math.max(1, w.text.trim().length);
      totalChars += len;
      return len;
    });
    let acc = 0;
    for (let i = 0; i < cue.words.length; i++) {
      const w = cue.words[i];
      const weight = lengths[i] / totalChars;
      if (timeSec < w.start) {
        return Math.max(0, Math.min(1, acc));
      }
      if (timeSec <= w.end) {
        const wDur = Math.max(0.05, w.end - w.start);
        const frac = Math.max(0, Math.min(1, (timeSec - w.start) / wDur));
        return Math.max(0, Math.min(1, acc + frac * weight));
      }
      acc += weight;
    }
    return 1;
  }

  globalThis.__TranlateTrackParser = {
    version: PARSER_VERSION,
    cleanCueText,
    parseSubtitlePayload,
    extractCuesFromTextTrack,
    findActiveCueIndex,
    computeCueProgress,
  };
})();
