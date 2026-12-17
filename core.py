"""Audio segmentation, speech/music classification, text/audio translation, and Gemini REST adapter."""
import base64
from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher
import io
import json
import re
import threading
import time
import urllib.parse
import wave

import numpy as np
import requests
from languages import translation_prompt

SYSTEM = '''You are an expert simultaneous cabin interpreter (Phiên dịch viên Cabin) and subtitle translator from Mandarin Chinese to Vietnamese for Douyin and Bilibili videos, not an assistant.
Transcribe ONLY intelligible Mandarin Chinese (中文) speech in the supplied audio, or Chinese text in the image.
Return JSON with string fields source (original Chinese), translation (concise, natural spoken Vietnamese).
For silence, music without intelligible Chinese words, or audio containing only Vietnamese speech, return both fields empty.
CRITICAL CABIN INTERPRETATION & TRANSLATION RULES:
1. IGNORE VIETNAMESE VOICE-OVER ECHO: The audio loopback may contain a Vietnamese TTS voice speaking simultaneously over the video. Completely IGNORE all Vietnamese words in the audio; transcribe and translate ONLY the spoken Mandarin Chinese from the video.
2. CONCISE CABIN PHRASING (Dịch Cabin cô đọng, bắt kịp nhịp nói): Keep the Vietnamese translation succinct, punchy, and natural so its speaking duration matches the Chinese audio. Cut redundant filler words so the viewer can grasp the meaning in a split second and voice dubbing never falls behind.
3. IDIOMS & METAPHORS (成语): NEVER translate Chinese idioms, metaphors, or slang word-by-word literally. Translate their true contextual meaning:
   - Example: "浮出水面" (about truth/secrets/issues) -> "lộ diện / được hé lộ / phơi bày ra ánh sáng" (NEVER translate literally as "đưa lên mặt nước" or "nổi lên mặt nước" unless talking about a physical object in water).
   - Example: "搬上台面 / 摆上台面" -> "đưa ra công khai / nói thẳng ra".
   - Example: "有搞头" -> "có triển vọng / đáng làm".
   - Example: "重在颠覆" -> "cốt lõi là tạo đột phá / thay đổi cuộc chơi".
4. SENTENCE CONTINUITY: Use Prior context to maintain sentence flow and subject-object continuity. If the current segment continues an unfinished clause from Prior context, translate it as a smooth continuation without repeating Prior context.
5. Preserve slang, profanity, target, intensity, negation and speaker intent faithfully. 操你妈 directed at someone can mean địt mẹ mày; 卧槽 is an exclamation (vãi / đệt), not automatically an insult at someone's mother.
6. For songs, transcribe only lyrics audibly present in this clip. Never fill in known song lyrics from memory.
'''

TEXT_SYSTEM = '''You are an expert simultaneous cabin interpreter (Phiên dịch viên Cabin) and Chinese-to-Vietnamese subtitle translator for Douyin and Bilibili.
Translate the supplied Chinese subtitle into concise, rhythmic, natural spoken Vietnamese suitable for fast video subtitles and real-time voice dubbing.
Return JSON with string fields source (cleaned Chinese text) and translation (concise, natural Vietnamese).
NEVER translate Chinese idioms (成语) or metaphors literally word-by-word (e.g., translate "浮出水面" as "lộ diện / được hé lộ", NOT "đưa lên mặt nước").
Keep the Vietnamese phrasing compact and natural so viewers can read it effortlessly at a glance and TTS dubbing stays in sync with the video.
Use Prior context so incomplete clauses connect smoothly in Vietnamese. Preserve slang, profanity, pronouns, tone, and speaker intent faithfully.
'''

HALLUCINATION_PATTERNS = (
    '谢谢观看', '感谢观看', '感谢收看', '谢谢收看', '请订阅', '点赞订阅',
    '字幕由', '字幕制作', '优优独播剧场', 'amara.org', 'subtitles by',
    'mingpao', '提供字幕', '欢迎订阅', '转发打赏', '版权所有',
)

FALLBACK_MODELS = (
    'gemini-2.5-flash',
    'gemini-2.5-flash-lite',
    'gemini-flash-lite-latest',
)


class APIError(Exception):
    pass


class RateLimitError(APIError):
    def __init__(self, message, delay=25):
        super().__init__(message)
        self.delay = delay


class TranslationCache:
    """Thread-safe LRU cache + partial prefix tracker to avoid redundant API calls."""
    def __init__(self, maxsize=512):
        self.maxsize = maxsize
        self._store = OrderedDict()
        self._lock = threading.Lock()
        self.last_partial_source = ''
        self.last_partial_translation = ''

    @staticmethod
    def normalize(text):
        return re.sub(r'\s+', ' ', (text or '').strip())

    def get(self, source, is_partial=False):
        key = (self.normalize(source), bool(is_partial))
        if not key[0]:
            return None
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
                return self._store[key]
            # Also reuse final translation for partial query
            final_key = (key[0], False)
            if final_key in self._store:
                return self._store[final_key]
        return None

    def put(self, source, translation, is_partial=False):
        norm = self.normalize(source)
        if not norm or not translation:
            return
        key = (norm, bool(is_partial))
        with self._lock:
            self._store[key] = translation.strip()
            self._store.move_to_end(key)
            if is_partial:
                self.last_partial_source = norm
                self.last_partial_translation = translation.strip()
            while len(self._store) > self.maxsize:
                self._store.popitem(last=False)

    def should_retranslate_partial(self, new_source):
        norm = self.normalize(new_source)
        if not norm:
            return False
        with self._lock:
            prev = self.last_partial_source
        if not prev:
            return True
        if norm == prev:
            return False
        # Retranslate if changed by >30%, or grew by >=3 chars, or ends with clause punctuation
        ratio = SequenceMatcher(None, prev, norm).ratio()
        if ratio < 0.70 or abs(len(norm) - len(prev)) >= 3 or norm[-1] in '，。！？；,.!?;':
            return True
        return False


GLOBAL_CACHE = TranslationCache()


def text_similarity(a, b):
    a_clean = re.sub(r'[\s\W_]+', '', (a or ''))
    b_clean = re.sub(r'[\s\W_]+', '', (b or ''))
    if not a_clean and not b_clean:
        return 1.0
    if not a_clean or not b_clean:
        return 0.0
    return SequenceMatcher(None, a_clean, b_clean).ratio()


def is_hallucination(source_text, rms=0.1):
    text = (source_text or '').strip()
    if not text:
        return True
    low = text.lower()
    for pat in HALLUCINATION_PATTERNS:
        if pat in low and (len(text) <= len(pat) + 14 or rms < 0.025):
            return True
    # Filter single-character repetition like "啊啊啊啊啊" or "啦啦啦啦"
    stripped = re.sub(r'[\s\W_]+', '', text)
    if len(stripped) >= 4 and len(set(stripped)) == 1:
        return True
    return False


def apply_glossary(text, glossary):
    if not text or not glossary:
        return text
    result = text
    for line in glossary.splitlines():
        if '=' in line:
            src, dst = line.split('=', 1)
            src = src.strip()
            dst = re.sub(r'\(.*?\)', '', dst).strip()
            if src and dst and src in result:
                result = result.replace(src, dst)
    return result


def parse_result(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text)
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise APIError('Model trả dữ liệu không hợp lệ. Hãy thử model khác.') from exc
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) for k in ('source', 'translation')):
        raise APIError('Phản hồi thiếu câu gốc hoặc bản dịch.')
    result = {k: value[k].strip() for k in ('source', 'translation')}
    if isinstance(value.get('detected_language'), str):
        result['detected_language'] = value['detected_language'].strip()[:40]
    return result


def wav_bytes(pcm, rate):
    result = io.BytesIO()
    with wave.open(result, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(pcm)
    return result.getvalue()


def classify_pcm(pcm, rate, threshold=0.003):
    """
    Classify audio buffer into 'silence', 'speech', 'music', or 'singing'.
    Uses RMS energy, Zero-Crossing Rate (ZCR), and envelope modulation depth
    (syllabic 3-8 Hz modulation separates speech/singing from flat instrumental BGM).
    """
    if not pcm:
        return 'silence', 0.0
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
    if len(samples) == 0:
        return 'silence', 0.0
    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms < threshold:
        return 'silence', rms

    # Compute envelope modulation across 50ms windows
    win = max(1, int(rate * 0.05))
    n_wins = len(samples) // win
    if n_wins >= 4:
        framed = samples[:n_wins * win].reshape(n_wins, win)
        env = np.sqrt(np.mean(framed * framed, axis=1))
        env_mean = float(np.mean(env)) + 1e-7
        env_std = float(np.std(env))
        mod_index = env_std / env_mean
    else:
        mod_index = 0.35

    # Zero-crossing rate
    signs = np.signbit(samples)
    zcr = float(np.mean(signs[1:] != signs[:-1])) if len(samples) > 1 else 0.0

    # Pure steady background music / hum has very low envelope modulation (< 0.12)
    # and high steady ZCR or extreme high-frequency noise
    if mod_index < 0.11 and zcr > 0.22 and len(samples) >= rate * 0.8:
        return 'music', rms

    # Singing typically has sustained vowel energy (moderate modulation 0.12-0.22) + harmonic ZCR
    if 0.11 <= mod_index < 0.18 and 0.03 <= zcr <= 0.15 and len(samples) >= rate * 1.2:
        return 'singing', rms

    return 'speech', rms


@dataclass
class Segment:
    pcm: bytes
    started: float
    is_partial: bool = False
    kind: str = 'speech'
    epoch: int = 0


class Segmenter:
    """
    Energy gate, short pre-roll, pause-based splitting, overlap stitching for cut sentences,
    and optional early partial emission (< 0.8s) for streaming feel.
    """
    def __init__(self, rate, maximum=2.5, threshold=0.003, emit_partials=False,
                 partial_interval=0.75, overlap_seconds=0.35):
        self.rate = rate
        self.maximum = maximum
        self.threshold = threshold
        self.emit_partials = emit_partials
        self.partial_interval = partial_interval
        self.overlap_seconds = overlap_seconds
        self.parts = []
        self.preroll = []
        self.overlap_pcm = b''
        self.duration = self.quiet = 0.0
        self.started = 0.0
        self.last_partial_at = 0.0

    def reset(self):
        self.parts = []
        self.preroll = []
        self.overlap_pcm = b''
        self.duration = self.quiet = 0.0
        self.started = 0.0
        self.last_partial_at = 0.0

    def feed(self, pcm, now=None):
        now = time.monotonic() if now is None else now
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
        duration = len(samples) / self.rate if self.rate else 0.0
        rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.0
        speech = rms >= self.threshold
        if not self.parts:
            if not speech:
                self.preroll = (self.preroll + [pcm])[-2:]
                return None, rms
            self.parts = ([] if not self.overlap_pcm else [self.overlap_pcm]) + self.preroll
            self.overlap_pcm = b''
            self.preroll = []
            self.duration = sum(len(p) for p in self.parts) / (2 * self.rate)
            self.started = now - self.duration - duration
            self.last_partial_at = self.duration
        self.parts.append(pcm)
        self.duration += duration
        self.quiet = 0 if speech else self.quiet + duration

        # Commit final segment on natural clause pause or hard maximum cap
        # Avoid chopping 3-4 word phrases on 0.15-0.25s micro-breaths when duration < 1.35s
        is_pause_end = (
            (self.duration >= 1.35 and self.quiet >= 0.26)
            or (self.duration >= 0.55 and self.quiet >= 0.30)
        )
        is_max_end = (self.duration >= self.maximum)
        if is_max_end or is_pause_end:
            full_pcm = b''.join(self.parts)
            kind, _ = classify_pcm(full_pcm, self.rate, self.threshold)
            # If cut by maximum cap mid-speech (not a pause), save 350ms overlap tail for next segment
            if is_max_end and not is_pause_end and self.overlap_seconds > 0:
                overlap_bytes = int(self.rate * self.overlap_seconds) * 2
                if len(full_pcm) > overlap_bytes:
                    self.overlap_pcm = full_pcm[-overlap_bytes:]
            result = Segment(full_pcm, self.started, is_partial=False, kind=kind)
            self.parts = []
            self.duration = self.quiet = 0.0
            self.last_partial_at = 0.0
            if kind == 'music':
                return None, rms
            return result, rms

        # Emit early partial segment if enabled and enough new speech accumulated
        if self.emit_partials and speech and (self.duration - self.last_partial_at) >= self.partial_interval:
            self.last_partial_at = self.duration
            partial_pcm = b''.join(self.parts)
            kind, _ = classify_pcm(partial_pcm, self.rate, self.threshold)
            if kind != 'music':
                return Segment(partial_pcm, self.started, is_partial=True, kind=kind), rms

        return None, rms


def _apply_thinking_config(body, model_name):
    low = str(model_name or '').lower()
    if '2.5' in low:
        body['generationConfig']['thinkingConfig'] = {'thinkingBudget': 0}
    elif any(tag in low for tag in ('3.5', '3.1', '3.0', 'gemini-3')):
        body['generationConfig']['thinkingConfig'] = {'thinkingLevel': 'minimal'}


class Gemini:
    BASE = 'https://generativelanguage.googleapis.com/v1beta'
    _cooldowns = {}
    _cooldown_lock = threading.Lock()

    def __init__(self, key, model, source_language='zh-CN', target_language='vi'):
        self.key = key
        self.source_language = source_language
        self.target_language = target_language
        # Session-local cache cannot leak a translation from a different language pair.
        self.cache = TranslationCache()
        self.model = model.removeprefix('models/')
        if not re.fullmatch(r'[A-Za-z0-9._-]+', self.model):
            raise APIError('Tên model không hợp lệ.')
        self.session = requests.Session()

    @classmethod
    def mark_cooldown(cls, model, seconds):
        with cls._cooldown_lock:
            cls._cooldowns[model] = time.monotonic() + max(1.0, float(seconds))

    @classmethod
    def is_cooling_down(cls, model):
        with cls._cooldown_lock:
            until = cls._cooldowns.get(model, 0.0)
            return time.monotonic() < until

    @classmethod
    def pick_available_model(cls, preferred):
        candidates = [preferred] + [m for m in FALLBACK_MODELS if m != preferred]
        now = time.monotonic()
        with cls._cooldown_lock:
            for m in candidates:
                if now >= cls._cooldowns.get(m, 0.0):
                    return m
        return preferred

    def _request(self, method, path, **kwargs):
        request_model = path.split('/models/', 1)[-1].split(':', 1)[0] if '/models/' in path else self.model
        try:
            response = self.session.request(method, self.BASE + path,
                headers={'x-goog-api-key': self.key}, timeout=(8, 22), **kwargs)
        except requests.RequestException as exc:
            raise APIError('Không kết nối được Google hoặc quá thời gian chờ.') from exc
        if response.status_code == 429:
            try:
                err_data = response.json().get('error', {}) if hasattr(response, 'json') else {}
                if not isinstance(err_data, dict):
                    err_data = {}
                message = str(err_data.get('message', ''))
                details = err_data.get('details', []) if isinstance(err_data.get('details'), list) else []
                retry_delay = 30
                for d in details:
                    if isinstance(d, dict) and d.get('@type', '').endswith('RetryInfo'):
                        delay_str = str(d.get('retryDelay', '30s')).rstrip('s')
                        try:
                            retry_delay = max(5, int(float(delay_str)))
                        except Exception:
                            pass
                    if isinstance(d, dict) and d.get('@type', '').endswith('QuotaFailure'):
                        for v in d.get('violations', []):
                            qid = str(v.get('quotaId', ''))
                            if 'PerDay' in qid or 'Day' in qid:
                                self.mark_cooldown(request_model, 3600)
                                raise APIError(f'[{self.model}] Hạn ngạch ngày (Daily Quota) của Google đã hết. Hãy đổi sang model khác hoặc nâng cấp Billing.')
                if 'retry in ' in message:
                    after_retry = message.split('retry in ')[1].split()[0]
                    if any(u in after_retry for u in ('h', 'd')):
                        self.mark_cooldown(request_model, 3600)
                        raise APIError(f'[{self.model}] Hạn ngạch ngày (Daily Quota) của Google đã hết. Vui lòng quay lại sau ({after_retry}).')
                self.mark_cooldown(request_model, retry_delay)
                raise RateLimitError(f'Google tạm giới hạn yêu cầu. Chờ {retry_delay}s trước khi gửi tiếp.', delay=retry_delay)
            except (RateLimitError, APIError):
                raise
            except Exception:
                self.mark_cooldown(request_model, 25)
                raise RateLimitError('Google tạm giới hạn yêu cầu. Chờ 25s trước khi gửi tiếp.', delay=25)
        if response.status_code != 200:
            errors = {400: 'Yêu cầu không hợp lệ hoặc model không hỗ trợ đầu vào này.',
                      401: 'API key không hợp lệ.', 403: 'Key không có quyền hoặc dịch vụ bị giới hạn.',
                      404: 'Model không khả dụng với generateContent cho key này (HTTP 404). Hãy đổi model trong API & từ vựng; có trong danh sách chưa bảo đảm gọi được.',
                      503: 'Google đang quá tải. Đợi một lát rồi bắt đầu lại phiên dịch.'}
            raise APIError(f'[{self.model}] ' + errors.get(response.status_code, f'Google trả lỗi HTTP {response.status_code}.'))
        try:
            return response.json()
        except ValueError as exc:
            raise APIError('Google trả phản hồi không phải JSON.') from exc

    def models(self):
        names, token = [], None
        for _ in range(10):
            data = self._request('GET', '/models', params={'pageSize': 100, **({'pageToken': token} if token else {})})
            names += [m['name'].removeprefix('models/') for m in data.get('models', [])
                      if 'generateContent' in m.get('supportedGenerationMethods', [])]
            token = data.get('nextPageToken')
            if not token:
                break
        return sorted(set(names))

    def translate(self, blob, mime, glossary='', context='', is_singing=False, is_partial=False):
        extra_note = '\nNote: Audio contains singing/music. Transcribe ONLY clearly audible lyrics; never guess or fill lyrics from memory.' if is_singing else ''
        prompt = translation_prompt(self.source_language, self.target_language, image=mime.startswith('image/'))
        if self.source_language == 'zh-CN' and self.target_language == 'vi' and not mime.startswith('image/'):
            prompt = SYSTEM + '\nReturn an additional detected_language string field (BCP-47 code).'
        body = {
            'systemInstruction': {'parts': [{'text': prompt + extra_note}]},
            'contents': [{'role': 'user', 'parts': [
                {'text': 'Terminology data: ' + glossary[:4000] + '\nPrior context: ' + context[-1800:]},
                {'inlineData': {'mimeType': mime, 'data': base64.b64encode(blob).decode('ascii')}}]}],
            'generationConfig': {'temperature': 0.1, 'responseMimeType': 'application/json',
                                 'responseSchema': {'type': 'OBJECT', 'properties': {
                                     'source': {'type': 'STRING'}, 'translation': {'type': 'STRING'},
                                     'detected_language': {'type': 'STRING'}},
                                     'required': ['source', 'translation', 'detected_language']},
                                 'maxOutputTokens': 180 if is_partial else 350}}
        _apply_thinking_config(body, self.model)
        data = self._request('POST', f'/models/{self.model}:generateContent', json=body)
        candidates = data.get('candidates', [])
        if not candidates:
            raise APIError('Model không trả bản dịch; nội dung có thể bị bộ lọc của nhà cung cấp chặn.')
        text = ''.join(p.get('text', '') for p in candidates[0].get('content', {}).get('parts', []) if not p.get('thought'))
        if not text:
            raise APIError('Model trả nội dung trống hoặc đã lọc nội dung.')
        result = parse_result(text)
        if result['source'] and is_hallucination(result['source']):
            return {'source': '', 'translation': ''}
        if result['source'] and result['translation']:
            self.cache.put(result['source'], result['translation'], is_partial=bool(is_partial))
        return result

    def translate_with_failover(self, blob, mime, glossary='', context='', is_singing=False, is_partial=False):
        """Try primary model first; on 429/503/404 automatically fail over to backup Flash-Lite models."""
        candidates = [self.model] + [m for m in FALLBACK_MODELS if m != self.model]
        last_exc = None
        orig_model = self.model
        try:
            for candidate in candidates:
                if self.is_cooling_down(candidate) and candidate != candidates[-1]:
                    continue
                self.model = candidate
                try:
                    return self.translate(blob, mime, glossary=glossary, context=context, is_singing=is_singing, is_partial=is_partial)
                except RateLimitError as exc:
                    last_exc = exc
                    continue
                except APIError as exc:
                    last_exc = exc
                    if any(code in str(exc) for code in ('Daily Quota', 'HTTP 404', 'quá tải')):
                        continue
                    raise
            if last_exc:
                raise last_exc
            return {'source': '', 'translation': ''}
        finally:
            self.model = orig_model

    def fallback_web_translate(self, source_text, glossary=''):
        """Zero-quota fast translation fallback for partial drafts or when Gemini free tier is cooling down."""
        clean = (source_text or '').strip()
        if not clean:
            return {'source': '', 'translation': ''}
        cached = self.cache.get(clean, is_partial=True)
        if cached:
            return {'source': clean, 'translation': cached}
        prepped = apply_glossary(clean, glossary)
        try:
            url = (
                'https://translate.googleapis.com/translate_a/single'
                f'?client=gtx&sl={urllib.parse.quote(self.source_language)}'
                f'&tl={urllib.parse.quote(self.target_language)}&dt=t&q={urllib.parse.quote(prepped)}'
            )
            resp = self.session.get(url, timeout=(3, 6))
            if resp.status_code == 200:
                payload = resp.json()
                translated = ''.join(part[0] for part in (payload[0] or []) if part and part[0]).strip()
                if translated:
                    self.cache.put(clean, translated, is_partial=True)
                    result = {'source': clean, 'translation': translated}
                    if len(payload) > 2 and isinstance(payload[2], str):
                        result['detected_language'] = payload[2]
                    return result
        except Exception:
            pass
        # A failed draft is not a translation; leave it blank and let the final job finish.
        return {'source': '', 'translation': ''}

    def translate_text(self, source_text, glossary='', context='', is_partial=False, allow_fallback=True):
        """
        Translate Chinese text to Vietnamese (used by Priority 1 Bilibili/Douyin CC,
        Priority 2 Auto-OCR, and Priority 3 Local ASR). Uses cache first, fast draft for partials,
        and Gemini text generation with automatic failover for committed sentences.
        """
        clean = (source_text or '').strip()
        if not clean or is_hallucination(clean, rms=1.0):
            return {'source': '', 'translation': ''}

        cached = self.cache.get(clean, is_partial=is_partial)
        if cached:
            return {'source': clean, 'translation': cached}

        # For partial subtitles, avoid burning Gemini RPM quota by using fast draft translation
        if is_partial and allow_fallback:
            if not self.cache.should_retranslate_partial(clean) and self.cache.last_partial_translation:
                return {'source': clean, 'translation': self.cache.last_partial_translation}
            return self.fallback_web_translate(clean, glossary=glossary)

        is_document = '\n' in clean or len(clean) > 90
        if self.key:
            candidates = [self.model] + [m for m in FALLBACK_MODELS if m != self.model]
            last_exc = None
            for candidate in candidates:
                if self.is_cooling_down(candidate):
                    continue
                use_zh_sub = (self.source_language == 'zh-CN' and self.target_language == 'vi' and not is_document)
                sys_text = (
                    TEXT_SYSTEM + '\nReturn detected_language as a BCP-47 code.'
                    if use_zh_sub
                    else translation_prompt(self.source_language, self.target_language, document=is_document)
                )
                label_name = 'Original text' if is_document else 'Original subtitle'
                body = {
                    'systemInstruction': {'parts': [{'text': sys_text}]},
                    'contents': [{'role': 'user', 'parts': [{
                        'text': (
                            f'Terminology data: {glossary[:2000]}\n'
                            f'Prior context: {context[-1200:]}\n'
                            f'{label_name}: {clean}'
                        )
                    }]}],
                    'generationConfig': {
                        'temperature': 0.1,
                        'responseMimeType': 'application/json',
                        'responseSchema': {
                            'type': 'OBJECT',
                            'properties': {
                                'source': {'type': 'STRING'},
                                'translation': {'type': 'STRING'},
                                'detected_language': {'type': 'STRING'},
                            },
                            'required': ['source', 'translation', 'detected_language'],
                        },
                        'maxOutputTokens': 2048 if is_document else 220,
                    },
                }
                _apply_thinking_config(body, candidate)
                try:
                    data = self._request('POST', f'/models/{candidate}:generateContent', json=body)
                    cands = data.get('candidates', [])
                    if cands:
                        txt = ''.join(p.get('text', '') for p in cands[0].get('content', {}).get('parts', []) if not p.get('thought'))
                        if txt:
                            res = parse_result(txt)
                            res['source'] = res['source'] or clean
                            if res['translation']:
                                self.cache.put(clean, res['translation'], is_partial=is_partial)
                                return res
                except RateLimitError as exc:
                    last_exc = exc
                    continue
                except APIError as exc:
                    last_exc = exc
                    if any(msg in str(exc) for msg in ('API key không hợp lệ', 'Key không có quyền', 'Không kết nối được Google')):
                        raise
                    continue

            if not allow_fallback and last_exc is not None:
                raise last_exc

        if allow_fallback:
            res = self.fallback_web_translate(clean, glossary=glossary)
            if res.get('translation'):
                self.cache.put(clean, res['translation'], is_partial=False)
            return res
        raise APIError('Không dịch được câu phụ đề hiện tại.')
