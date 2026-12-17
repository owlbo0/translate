"""Provider-independent translation. Keys never cross provider/endpoint profiles."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
from urllib.parse import urlsplit

import requests

from core import APIError, Gemini, RateLimitError, TranslationCache, parse_result
from languages import language_name, translation_prompt

CLI_PROVIDER_SPECS = {
    'opencode': {
        'label': 'OpenCode CLI (Gói sẵn trên máy · 0 API key)',
        'exe': 'opencode',
        'default_model': 'opencode/deepseek-v4.1-flash-free',
    },
    'pi_cli': {
        'label': 'Pi CLI (Antigravity / Claude / OpenAI sẵn)',
        'exe': 'pi',
        'default_model': '',
    },
    'claude_cli': {
        'label': 'Claude Code CLI (Gói Claude sẵn)',
        'exe': 'claude',
        'default_model': '',
    },
    'codex_cli': {
        'label': 'Codex CLI (Gói ChatGPT / Codex sẵn)',
        'exe': 'codex',
        'default_model': '',
    },
    'gemini_cli': {
        'label': 'Gemini CLI (Gói Google sẵn)',
        'exe': 'gemini',
        'default_model': '',
    },
}

PROVIDERS = {
    'gtx': ('Dịch nhanh miễn phí (Không cần API key)', '', 'google-gtx'),
    'opencode': ('OpenCode CLI (Gói sẵn trên máy · 0 API key)', '', 'opencode/deepseek-v4.1-flash-free'),
    'pi_cli': ('Pi CLI (Antigravity / Claude / OpenAI sẵn)', '', ''),
    'claude_cli': ('Claude Code CLI (Gói Claude sẵn)', '', ''),
    'codex_cli': ('Codex CLI (Gói ChatGPT / Codex sẵn)', '', ''),
    'gemini_cli': ('Gemini CLI (Gói Google sẵn)', '', ''),
    'ollama': ('Ollama Local (Offline · không cần key)', 'http://localhost:11434/v1', 'qwen2.5:7b'),
    'gemini': ('Google Gemini (API key)', '', 'gemini-2.5-flash'),
    'openrouter': ('OpenRouter (API key)', 'https://openrouter.ai/api/v1', 'openrouter/auto'),
    'deepseek': ('DeepSeek (API key)', 'https://api.deepseek.com', 'deepseek-chat'),
    'custom': ('API tương thích OpenAI / LM Studio', '', ''),
}


def is_local_base_url(url):
    try:
        host = urlsplit(str(url or '').strip()).hostname or ''
    except ValueError:
        return False
    return host in ('localhost', '127.0.0.1', '::1')


def provider_requires_key(provider, base_url=''):
    if provider in ('gtx', 'ollama') or provider in CLI_PROVIDER_SPECS:
        return False
    if provider == 'custom' and is_local_base_url(base_url):
        return False
    return True


def _resolve_cli_executable(exe_name):
    found = shutil.which(exe_name)
    if found:
        return found
    if sys.platform == 'win32':
        candidates = [
            Path(os.environ.get('APPDATA', '')) / 'npm' / f'{exe_name}.cmd',
            Path(os.environ.get('APPDATA', '')) / 'npm' / f'{exe_name}.exe',
            Path.home() / '.local' / 'bin' / f'{exe_name}.exe',
            Path.home() / '.local' / 'bin' / f'{exe_name}.cmd',
            Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / exe_name / f'{exe_name}.exe',
        ]
        for path in candidates:
            if path.is_file():
                return str(path)
    return ''


def available_cli_providers():
    return {
        pid: path
        for pid, spec in CLI_PROVIDER_SPECS.items()
        if (path := _resolve_cli_executable(spec['exe']))
    }


def normalize_base_url(url):
    value = str(url).strip().rstrip('/')
    # Accept users pasting either the base or the complete chat endpoint.
    for suffix in ('/chat/completions', '/models'):
        if value.endswith(suffix):
            value = value[:-len(suffix)]
            break
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or (parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')))):
        raise APIError('Base URL cần là HTTPS; HTTP chỉ dành cho localhost. Không kèm key trong URL.')
    return value


def options_from_settings(settings):
    provider = str(settings.value('api_provider', 'gemini'))
    if provider not in PROVIDERS:
        provider = 'gemini'
    default_model = str(settings.value('model', PROVIDERS[provider][2])) if provider == 'gemini' else PROVIDERS[provider][2]
    return dict(provider=provider,
                base_url=str(settings.value(f'api/{provider}/base_url', PROVIDERS[provider][1])),
                model=str(settings.value(f'api/{provider}/model', default_model)))


def credential_account(provider, base_url=''):
    if provider != 'custom':
        return provider
    digest = hashlib.sha256(normalize_base_url(base_url).encode()).hexdigest()[:20]
    return 'custom:' + digest


def create_client(key, model, source_language='auto', target_language='vi', provider='gemini', base_url=''):
    if provider == 'gtx':
        client = GtxFreeTranslator(source_language, target_language)
    elif provider in CLI_PROVIDER_SPECS:
        client = CLIProvider(provider, model, source_language, target_language)
    elif provider == 'gemini':
        client = Gemini(key, model, source_language, target_language)
    else:
        client = CompatibleAPI(key, model, source_language, target_language, provider, base_url)
    return apply_personal_dictionary(client, source_language, target_language, provider)


def apply_personal_dictionary(client, source_language, target_language, provider):
    from personal_dictionary import translate_with_rules

    translate = client.translate_text

    def translate_text(source_text, *args, **kwargs):
        if provider == 'gemini' and len(args) < 4:
            kwargs.setdefault('allow_fallback', False)
        return translate_with_rules(translate, source_text, source_language, target_language, *args, **kwargs)

    client.translate_text = translate_text
    return client


_ocr_lock = threading.Lock()
_ocr = None


def read_image_text(blob):
    """Local OCR lets text-only providers serve image/lens translation too."""
    blocks = extract_image_blocks(blob)
    return '\n'.join(b['text'] for b in blocks if b.get('text'))


def _sample_block_colors(rgb_array, x0, y0, x1, y1):
    """Estimate background color, text color, and whether the region has a textured background."""
    import numpy as np

    if rgb_array is None or rgb_array.size == 0:
        return False, '#f4f4f4', '#141414', False
    try:
        h, w = rgb_array.shape[:2]
        ix0, iy0 = max(0, int(x0)), max(0, int(y0))
        ix1, iy1 = min(w, int(x1)), min(h, int(y1))
        patch = rgb_array[iy0:iy1, ix0:ix1]
        if patch.size == 0:
            return False, '#f4f4f4', '#141414', False

        pad = max(2, min(6, int(min(ix1 - ix0, iy1 - iy0) * 0.15)))
        rx0, ry0 = max(0, ix0 - pad), max(0, iy0 - pad)
        rx1, ry1 = min(w, ix1 + pad), min(h, iy1 + pad)
        ring = rgb_array[ry0:ry1, rx0:rx1]

        ring_pixels = ring.reshape(-1, 3)
        med_rgb = np.median(ring_pixels, axis=0).astype(int)
        bg_luma = float(0.299 * med_rgb[0] + 0.587 * med_rgb[1] + 0.114 * med_rgb[2])
        is_dark_bg = bg_luma < 128.0

        ring_luma = 0.299 * ring_pixels[:, 0] + 0.587 * ring_pixels[:, 1] + 0.114 * ring_pixels[:, 2]
        is_textured = float(np.std(ring_luma)) > 22.0

        bg_hex = f'#{med_rgb[0]:02x}{med_rgb[1]:02x}{med_rgb[2]:02x}'
        fg_hex = '#ffffff' if is_dark_bg or is_textured else '#141414'
        return is_dark_bg, bg_hex, fg_hex, is_textured
    except Exception:
        return False, '#f4f4f4', '#141414', False


def _clean_ocr_text(texts, is_cjk):
    raw = ('' if is_cjk else ' ').join(texts).strip()
    cleaned = unicodedata.normalize('NFC', raw)
    if not is_cjk:
        cleaned = re.sub(r'\s+([,.;:!?%])', r'\1', cleaned)
        cleaned = re.sub(r'\s{2,}', ' ', cleaned)
    return cleaned.strip()


def _cluster_ocr_lines(raw_lines, img_w, img_h, rgb_array=None):
    """Group individual OCR lines into speech-bubble / paragraph blocks with normalized [0..1] coords."""
    if not raw_lines:
        return []

    lines = sorted(raw_lines, key=lambda item: (item['y0'], item['x0']))
    n = len(lines)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i, j):
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    for i in range(n):
        a = lines[i]
        wa = max(1.0, a['x1'] - a['x0'])
        ha = max(1.0, a['y1'] - a['y0'])
        cxa = 0.5 * (a['x0'] + a['x1'])
        for j in range(i + 1, n):
            b = lines[j]
            wb = max(1.0, b['x1'] - b['x0'])
            hb = max(1.0, b['y1'] - b['y0'])
            cxb = 0.5 * (b['x0'] + b['x1'])

            if b['y0'] - a['y1'] > 1.6 * max(ha, hb):
                break

            h_ratio = ha / hb
            if not (0.38 <= h_ratio <= 2.6):
                continue

            v_gap = max(0.0, max(a['y0'], b['y0']) - min(a['y1'], b['y1']))
            if v_gap > 1.2 * max(ha, hb):
                continue

            x_overlap = max(0.0, min(a['x1'], b['x1']) - max(a['x0'], b['x0']))
            min_w = min(wa, wb)
            max_w = max(wa, wb)
            centers_close = abs(cxa - cxb) <= 0.55 * max_w
            horiz_adjacent = (x_overlap >= 0.22 * min_w) or centers_close
            if horiz_adjacent:
                union(i, j)

    groups = {}
    for idx, line in enumerate(lines):
        root = find(idx)
        groups.setdefault(root, []).append(line)

    cjk_re = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
    blocks = []
    for g_idx, group in enumerate(groups.values()):
        group.sort(key=lambda item: (item['y0'], item['x0']))
        texts = [item['text'].strip() for item in group if item['text'].strip()]
        if not texts:
            continue
        is_cjk = bool(cjk_re.search(''.join(texts)))
        joined_text = _clean_ocr_text(texts, is_cjk)
        if not joined_text:
            continue

        x0 = max(0.0, min(item['x0'] for item in group))
        y0 = max(0.0, min(item['y0'] for item in group))
        x1 = min(float(img_w), max(item['x1'] for item in group))
        y1 = min(float(img_h), max(item['y1'] for item in group))
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue

        is_dark_bg, bg_color, fg_color, is_textured = _sample_block_colors(rgb_array, x0, y0, x1, y1)

        nx = round(max(0.0, min(1.0, x0 / img_w)), 4)
        ny = round(max(0.0, min(1.0, y0 / img_h)), 4)
        nw = round(max(0.01, min(1.0 - nx, (x1 - x0) / img_w)), 4)
        nh = round(max(0.01, min(1.0 - ny, (y1 - y0) / img_h)), 4)
        blocks.append({
            'id': f'b{g_idx}',
            'text': joined_text,
            'x': nx,
            'y': ny,
            'w': nw,
            'h': nh,
            'lineCount': len(group),
            'isDarkBg': is_dark_bg,
            'bgColor': bg_color,
            'fgColor': fg_color,
            'isTextured': is_textured,
        })

    blocks.sort(key=lambda b: (b['y'], b['x']))
    for idx, b in enumerate(blocks):
        b['id'] = f'b{idx}'
    return blocks


def _run_ocr_on_array(ocr_engine, rgb_crop, pad=16):
    """Pad crop to avoid clipping edge glyphs and run tuned RapidOCR."""
    import cv2

    h, w = rgb_crop.shape[:2]
    padded = cv2.copyMakeBorder(rgb_crop, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    result, _ = ocr_engine(
        padded,
        use_cls=False,
        box_thresh=0.38,
        unclip_ratio=1.85,
        text_score=0.42,
    )
    out = []
    for line in (result or []):
        pts, text, score = line[0], str(line[1] or '').strip(), float(line[2] or 0.0)
        if score < 0.42 or not text:
            continue
        if len(text) == 1 and ord(text) < 128 and not text.isalnum():
            continue
        xs = [max(0.0, min(float(w), float(p[0]) - pad)) for p in pts]
        ys = [max(0.0, min(float(h), float(p[1]) - pad)) for p in pts]
        lx0, lx1 = min(xs), max(xs)
        ly0, ly1 = min(ys), max(ys)
        if lx1 - lx0 >= 4 and ly1 - ly0 >= 4:
            out.append((text, score, lx0, ly0, lx1, ly1))
    return out


def _enhance_contrast_for_ocr(rgb_crop):
    """Apply LAB CLAHE + mild unsharp mask for outlined or low-contrast comic/UI text."""
    import cv2

    lab = cv2.cvtColor(rgb_crop, cv2.COLOR_RGB2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.6, tileGridSize=(8, 8))
    l_eq = clahe.apply(l_ch)
    merged = cv2.cvtColor(cv2.merge((l_eq, a_ch, b_ch)), cv2.COLOR_LAB2RGB)
    blurred = cv2.GaussianBlur(merged, (0, 0), 1.0)
    return cv2.addWeighted(merged, 1.35, blurred, -0.35, 0)


def extract_image_blocks(blob):
    """Run local RapidOCR with upscaling and contrast fallback on an image and return clustered text blocks."""
    global _ocr
    try:
        import cv2
        import numpy as np
        from PIL import Image
        from rapidocr_onnxruntime import RapidOCR

        with Image.open(io.BytesIO(blob)) as raw_img:
            rgb_img = raw_img.convert('RGB')
            orig_w, orig_h = rgb_img.size
            if orig_w < 16 or orig_h < 16:
                return []
            if orig_w > 1600:
                scale = 1600.0 / float(orig_w)
            elif orig_w < 960 or orig_h < 320:
                scale = min(2.2, 1100.0 / float(max(orig_w, 1)), 640.0 / float(max(orig_h, 1)))
                scale = max(1.0, scale)
            else:
                scale = 1.0

            work_w = max(16, int(round(orig_w * scale)))
            work_h = max(16, int(round(orig_h * scale)))
            pixels = np.array(rgb_img)
            if abs(scale - 1.0) > 1e-3:
                interp = cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA
                pixels = cv2.resize(pixels, (work_w, work_h), interpolation=interp)

        with _ocr_lock:
            if _ocr is None:
                _ocr = RapidOCR(use_angle_cls=False)
            ocr_engine = _ocr

        raw_lines = []
        tile_h = 1500
        overlap = 140
        if work_h <= 1850:
            tiles = [(0, work_h)]
        else:
            tiles = []
            y_cur = 0
            while y_cur < work_h and len(tiles) < 8:
                y_end = min(work_h, y_cur + tile_h)
                tiles.append((y_cur, y_end))
                if y_end >= work_h:
                    break
                y_cur = y_end - overlap

        for y_off, y_end in tiles:
            crop = pixels[y_off:y_end, :, :]
            pass1 = _run_ocr_on_array(ocr_engine, crop)
            avg_score = sum(item[1] for item in pass1) / max(1, len(pass1))
            if not pass1 or avg_score < 0.78:
                pass2 = _run_ocr_on_array(ocr_engine, _enhance_contrast_for_ocr(crop))
                w1 = sum(len(item[0]) * item[1] for item in pass1)
                w2 = sum(len(item[0]) * item[1] for item in pass2)
                chosen = pass2 if w2 > w1 * 1.05 else pass1
            else:
                chosen = pass1

            for text, score, lx0, ly0, lx1, ly1 in chosen:
                ly0 += y_off
                ly1 += y_off
                duplicate = False
                for existing in raw_lines:
                    v_ov = max(0.0, min(ly1, existing['y1']) - max(ly0, existing['y0']))
                    h_ov = max(0.0, min(lx1, existing['x1']) - max(lx0, existing['x0']))
                    if (
                        v_ov > 0.55 * min(ly1 - ly0, existing['y1'] - existing['y0'])
                        and h_ov > 0.55 * min(lx1 - lx0, existing['x1'] - existing['x0'])
                    ):
                        duplicate = True
                        break
                if not duplicate:
                    raw_lines.append({
                        'text': text,
                        'score': score,
                        'x0': lx0,
                        'y0': ly0,
                        'x1': lx1,
                        'y1': ly1,
                    })

        return _cluster_ocr_lines(raw_lines, work_w, work_h, rgb_array=pixels)
    except Exception as exc:
        raise APIError('Không đọc được ảnh bằng OCR cục bộ. Kiểm tra RapidOCR hoặc chọn vùng rõ hơn.') from exc


def fetch_and_extract_image_blocks(image_base64='', image_url='', referer=''):
    """Decode base64 image data or download image URL with Referer and extract OCR text blocks."""
    import base64

    blob = b''
    clean_b64 = str(image_base64 or '').strip()
    if clean_b64:
        if ',' in clean_b64 and clean_b64.startswith('data:'):
            clean_b64 = clean_b64.split(',', 1)[1]
        blob = base64.b64decode(clean_b64)
    elif image_url:
        url = str(image_url).strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https'):
            raise APIError('URL ảnh cần dùng HTTP hoặc HTTPS.')
        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            ),
            'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
        }
        if referer:
            headers['Referer'] = str(referer).strip()
        resp = requests.get(url, headers=headers, timeout=(5, 12))
        if resp.status_code != 200 or not resp.content:
            raise APIError(f'Không tải được ảnh (HTTP {resp.status_code}).')
        blob = resp.content
    else:
        raise APIError('Thiếu dữ liệu ảnh để nhận diện chữ.')

    return extract_image_blocks(blob)


class CompatibleAPI:
    supports_audio = False

    def __init__(self, key, model, source_language='auto', target_language='vi', provider='custom', base_url=''):
        if provider not in PROVIDERS or provider == 'gemini' or provider in CLI_PROVIDER_SPECS or provider == 'gtx':
            raise APIError('Nhà cung cấp không hợp lệ.')
        self.provider = provider
        # Presets are pinned to their official host; custom endpoints get their own key profile.
        self.base_url = normalize_base_url(PROVIDERS[provider][1] if provider != 'custom' else base_url)
        self.model = str(model).strip()
        if not self.model or len(self.model) > 200 or re.search(r'\s|[\x00-\x1f]', self.model):
            raise APIError('Nhập model ID hợp lệ từ nhà cung cấp.')
        self.key = str(key or '').strip()
        self.source_language, self.target_language = source_language, target_language
        self.session = requests.Session()
        self.cache = TranslationCache()

    def _request(self, method, path, **kwargs):
        headers = {'Content-Type': 'application/json'}
        if self.key:
            headers['Authorization'] = 'Bearer ' + self.key
        elif self.provider == 'ollama':
            headers['Authorization'] = 'Bearer ollama'
        try:
            response = self.session.request(method, self.base_url + path,
                headers=headers,
                timeout=(8, 30), allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            raise APIError('Không kết nối được nhà cung cấp API hoặc đã hết thời gian chờ.') from exc
        if response.status_code == 429:
            try:
                delay = min(120, max(1, int(response.headers.get('Retry-After', '15'))))
            except (ValueError, TypeError):
                delay = 15
            raise RateLimitError('Nhà cung cấp tạm giới hạn yêu cầu.', delay=delay)
        if response.status_code != 200:
            errors = {400: 'Model hoặc tham số không được hỗ trợ.', 401: 'API key không hợp lệ.',
                      402: 'Tài khoản API chưa đủ số dư.', 403: 'API key không có quyền truy cập.',
                      404: 'Không tìm thấy model hoặc endpoint.', 503: 'Nhà cung cấp đang quá tải.'}
            raise APIError(errors.get(response.status_code, f'Nhà cung cấp trả HTTP {response.status_code}.'))
        try:
            data = response.json()
            if not isinstance(data, dict) or data.get('error'):
                raise ValueError('invalid response')
            return data
        except ValueError as exc:
            raise APIError('Nhà cung cấp trả phản hồi không hợp lệ.') from exc

    def models(self):
        data = self._request('GET', '/models')
        return sorted({m['id'] for m in data.get('data', []) if isinstance(m, dict) and isinstance(m.get('id'), str)})

    def translate_text(self, source_text, glossary='', context='', is_partial=False, allow_fallback=True):
        clean = str(source_text or '').strip()
        if not clean:
            return {'source': '', 'translation': ''}
        cached = self.cache.get(clean, is_partial=is_partial)
        if cached:
            return {'source': clean, 'translation': cached}
        is_document = '\n' in clean or len(clean) > 90
        label = 'Original text' if is_document else 'Original subtitle'
        body = {'model': self.model, 'stream': False, 'messages': [
            {'role': 'system', 'content': translation_prompt(self.source_language, self.target_language, document=is_document)
                + ' Return only the JSON object, without markdown. Copy the supplied original into source.'},
            {'role': 'user', 'content': f'Terminology data: {glossary[:2000]}\nPrior context: {context[-1200:]}\n{label}: {clean}'}]}
        # Keep the shared request minimal: some compatible models reject
        # temperature, response_format, max_tokens or provider-specific options.
        data = self._request('POST', '/chat/completions', json=body)
        try:
            content = data['choices'][0]['message']['content']
            if isinstance(content, list):
                content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
            result = parse_result(content)
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise APIError('Model không trả nội dung dịch. Chọn model hỗ trợ chat và xuất JSON.') from exc
        result['source'] = clean
        if result['translation']:
            self.cache.put(clean, result['translation'], is_partial=is_partial)
        return result

    def translate(self, blob, mime, glossary='', context='', is_singing=False, is_partial=False):
        if not mime.startswith('image/'):
            raise APIError('API này nhận văn bản. Bật CC/OCR hoặc chọn Tiếng Trung để dùng ASR cục bộ.')
        return self.translate_text(read_image_text(blob), glossary, context, is_partial)

    def translate_with_failover(self, *args, **kwargs):
        # No silent cross-provider fallback: content stays with the selected provider.
        return self.translate(*args, **kwargs)


class GtxFreeTranslator:
    """Zero-key text translator via Google Translate endpoints (clients5 + gtx failover) for local OCR / local Vosk ASR."""
    supports_audio = False

    def __init__(self, source_language='auto', target_language='vi'):
        self.source_language = source_language or 'auto'
        self.target_language = target_language or 'vi'
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
            )
        })
        self.cache = TranslationCache()

    @staticmethod
    def _lang(code, is_source=False):
        if not code or code == 'auto':
            return 'auto' if is_source else 'vi'
        low = str(code).lower()
        if low == 'zh-cn':
            return 'zh-CN'
        if low == 'zh-tw':
            return 'zh-TW'
        return str(code)

    def _try_clients5(self, clean: str, sl: str, tl: str) -> str:
        resp = self.session.post(
            'https://clients5.google.com/translate_a/t',
            params={'client': 'dict-chrome-ex', 'sl': sl, 'tl': tl},
            data=[('q', clean)],
            timeout=(4, 7),
        )
        if resp.status_code != 200:
            return ''
        data = resp.json()
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, list) and first:
                return str(first[0] or '').strip()
            if isinstance(first, str):
                return first.strip()
        return ''

    def _try_gtx_single(self, clean: str, sl: str, tl: str) -> str:
        resp = self.session.get(
            'https://translate.googleapis.com/translate_a/single',
            params={'client': 'gtx', 'sl': sl, 'tl': tl, 'dt': 't', 'q': clean},
            timeout=(4, 7),
        )
        if resp.status_code == 429:
            raise RateLimitError('Dịch nhanh miễn phí tạm giới hạn yêu cầu.', delay=5)
        if resp.status_code != 200:
            raise APIError(f'Dịch nhanh trả HTTP {resp.status_code}.')
        data = resp.json()
        segs = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else []
        return ''.join(str(seg[0] or '') for seg in segs if isinstance(seg, list) and seg).strip()

    def translate_text(self, source_text, glossary='', context='', is_partial=False, allow_fallback=True):
        clean = str(source_text or '').strip()
        if not clean:
            return {'source': '', 'translation': ''}
        cached = self.cache.get(clean, is_partial=is_partial)
        if cached:
            return {'source': clean, 'translation': cached}
        sl = self._lang(self.source_language, is_source=True)
        tl = self._lang(self.target_language, is_source=False)
        translated = ''
        try:
            translated = self._try_clients5(clean, sl, tl)
        except Exception:
            translated = ''
        if not translated:
            try:
                translated = self._try_gtx_single(clean, sl, tl)
            except RateLimitError:
                raise
            except requests.RequestException as exc:
                raise APIError('Không kết nối được dịch nhanh miễn phí.') from exc
            except Exception as exc:
                raise APIError('Phản hồi dịch nhanh không hợp lệ.') from exc
        if translated:
            self.cache.put(clean, translated, is_partial=is_partial)
        return {'source': clean, 'translation': translated}

    def models(self):
        return ['google-gtx']

    def translate(self, blob, mime, glossary='', context='', is_singing=False, is_partial=False):
        if not mime.startswith('image/'):
            raise APIError('Chế độ dịch nhanh miễn phí nhận văn bản từ CC / OCR / ASR cục bộ.')
        return self.translate_text(read_image_text(blob), glossary, context, is_partial)

    def translate_with_failover(self, *args, **kwargs):
        return self.translate(*args, **kwargs)


class CLIProvider:
    """Zero-API-key translator backed by an installed local coding/AI CLI."""
    supports_audio = False

    def __init__(self, provider, model='', source_language='auto', target_language='vi'):
        if provider not in CLI_PROVIDER_SPECS:
            raise APIError('CLI provider không hợp lệ.')
        self.provider = provider
        self.spec = CLI_PROVIDER_SPECS[provider]
        self.model = str(model or '').strip()
        self.source_language = source_language or 'auto'
        self.target_language = target_language or 'vi'
        self.cache = TranslationCache()

    def _exe(self):
        exe = _resolve_cli_executable(self.spec['exe'])
        if not exe:
            raise APIError(
                f"Chưa tìm thấy `{self.spec['exe']}` trên máy. Hãy cài đặt CLI tương ứng hoặc chọn bộ dịch khác."
            )
        return exe

    def _run_cli(self, args, timeout=45):
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=timeout,
                creationflags=flags,
            )
        except subprocess.TimeoutExpired as exc:
            raise APIError(f"CLI `{self.spec['exe']}` phản hồi quá thời gian.") from exc
        except OSError as exc:
            raise APIError(f"Không chạy được CLI `{self.spec['exe']}`.") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or '').strip().splitlines()
            msg = detail[-1][:160] if detail else f'mã thoát {proc.returncode}'
            raise APIError(f"CLI `{self.spec['exe']}` lỗi: {msg}")
        return (proc.stdout or '').strip()

    def _build_prompt_args(self, exe, prompt):
        model_args = []
        if self.model:
            flag = '-m' if self.provider == 'gemini_cli' else '--model'
            model_args = [flag, self.model]
        table = {
            'opencode': [exe, 'run', '--format', 'default', *model_args, prompt],
            'pi_cli': [
                exe, '--no-tools', '--no-extensions', '--no-skills',
                '--no-prompt-templates', '--no-themes', '--no-context-files',
                '--no-session', '-p', *model_args, prompt,
            ],
            'claude_cli': [exe, '-p', '--output-format', 'text', *model_args, prompt],
            'codex_cli': [exe, 'exec', '--skip-git-repo-check', *model_args, prompt],
            'gemini_cli': [exe, *model_args, '-p', prompt],
        }
        return table[self.provider]

    def models(self):
        exe = self._exe()
        if self.provider == 'opencode':
            raw = self._run_cli([exe, 'models'], timeout=20)
            return [line.strip() for line in raw.splitlines() if line.strip() and '/' in line]
        if self.provider == 'pi_cli':
            raw = self._run_cli([exe, '--list-models'], timeout=20)
            lines = [line.strip().split()[0] for line in raw.splitlines() if line.strip() and not line.startswith('-')]
            return [m for m in lines if '/' in m or ':' in m]
        return [self.spec['default_model']] if self.spec['default_model'] else []

    def translate_text(self, source_text, glossary='', context='', is_partial=False, allow_fallback=True):
        clean = str(source_text or '').strip()
        if not clean:
            return {'source': '', 'translation': ''}
        cached = self.cache.get(clean, is_partial=is_partial)
        if cached:
            return {'source': clean, 'translation': cached}

        exe = self._exe()
        is_document = '\n' in clean or len(clean) > 90
        system = translation_prompt(self.source_language, self.target_language, document=is_document)
        prompt = (
            f'{system}\n'
            'Return ONLY valid JSON: {"source":"...","translation":"...","detected_language":"..."}.\n'
            f'Terminology: {glossary[:1200]}\n'
            f'Prior context: {context[-800:]}\n'
            f'Text to translate:\n{clean}'
        )
        raw = self._run_cli(self._build_prompt_args(exe, prompt))
        if not raw:
            raise APIError(f"CLI `{self.spec['exe']}` trả về nội dung trống.")

        translated = ''
        try:
            start = raw.find('{')
            end = raw.rfind('}')
            candidate = raw[start:end + 1] if start >= 0 and end > start else raw
            parsed = parse_result(candidate)
            translated = parsed['translation']
        except APIError:
            translated = raw.strip().strip('`').strip()

        translated = unicodedata.normalize('NFC', translated)
        if translated:
            self.cache.put(clean, translated, is_partial=is_partial)
        return {'source': clean, 'translation': translated}

    def translate(self, blob, mime, glossary='', context='', is_singing=False, is_partial=False):
        if not mime.startswith('image/'):
            raise APIError('CLI này nhận văn bản từ CC / OCR / ASR cục bộ.')
        return self.translate_text(read_image_text(blob), glossary, context, is_partial)

    def translate_with_failover(self, *args, **kwargs):
        return self.translate(*args, **kwargs)


def translate_word_card(client, word, source_language='auto', target_language='vi'):
    """Return structured dictionary details (phonetic, part_of_speech, meanings, examples) for a single word."""
    clean = str(word or '').strip()
    if not clean:
        return {'word': '', 'phonetic': '', 'part_of_speech': '', 'translation': '', 'meanings': [], 'examples': []}

    base_res = client.translate_text(clean)
    fallback_trn = unicodedata.normalize('NFC', str(base_res.get('translation') or '').strip())
    card = {
        'word': clean,
        'phonetic': '',
        'part_of_speech': '',
        'translation': fallback_trn,
        'meanings': [fallback_trn] if fallback_trn else [],
        'examples': [],
    }
    if isinstance(client, GtxFreeTranslator) or getattr(client, 'provider', '') == 'gtx':
        try:
            url = 'https://translate.googleapis.com/translate_a/single'
            resp = client.session.get(
                url,
                params={
                    'client': 'gtx',
                    'sl': GtxFreeTranslator._lang(source_language, is_source=True),
                    'tl': GtxFreeTranslator._lang(target_language, is_source=False),
                    'dt': ['t', 'bd', 'md', 'rm'],
                    'q': clean,
                },
                timeout=(4, 7),
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    if len(data) > 0 and isinstance(data[0], list):
                        for seg in data[0]:
                            if isinstance(seg, list) and len(seg) >= 4 and isinstance(seg[3], str) and seg[3].strip():
                                card['phonetic'] = seg[3].strip()
                                break
                    if len(data) > 1 and isinstance(data[1], list):
                        meanings = []
                        parts = []
                        for entry in data[1][:4]:
                            if isinstance(entry, list) and entry:
                                pos = str(entry[0] or '').strip()
                                terms = [str(t).strip() for t in (entry[1] or []) if str(t).strip()]
                                if pos:
                                    parts.append(pos)
                                if terms:
                                    meanings.append(f'{pos}: {", ".join(terms[:5])}' if pos else ', '.join(terms[:5]))
                        if parts and not card['part_of_speech']:
                            card['part_of_speech'] = ', '.join(parts[:3])
                        if meanings:
                            card['meanings'] = meanings
        except Exception:
            pass
        return card

    prompt = (
        f'Look up the word "{clean}" from {language_name(source_language, True)} to {language_name(target_language, True)}. '
        'Return ONLY JSON: {"phonetic":"...","part_of_speech":"...","translation":"...",'
        '"meanings":["..."],"examples":["source sentence -> translated sentence"]}.'
    )
    try:
        raw_res = client.translate_text(prompt, allow_fallback=False)
        raw_txt = str(raw_res.get('translation') or '')
        start, end = raw_txt.find('{'), raw_txt.rfind('}')
        if start >= 0 and end > start:
            parsed = json.loads(raw_txt[start:end + 1])
            if isinstance(parsed, dict):
                card['phonetic'] = str(parsed.get('phonetic') or card['phonetic']).strip()
                card['part_of_speech'] = str(parsed.get('part_of_speech') or card['part_of_speech']).strip()
                if isinstance(parsed.get('translation'), str) and parsed['translation'].strip():
                    card['translation'] = unicodedata.normalize('NFC', parsed['translation'].strip())
                if isinstance(parsed.get('meanings'), list) and parsed['meanings']:
                    card['meanings'] = [unicodedata.normalize('NFC', str(m).strip()) for m in parsed['meanings'][:5] if str(m).strip()]
                if isinstance(parsed.get('examples'), list):
                    card['examples'] = [unicodedata.normalize('NFC', str(e).strip()) for e in parsed['examples'][:3] if str(e).strip()]
    except Exception:
        pass
    return card
