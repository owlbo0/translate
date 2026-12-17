"""
Player synchronization, Epoch management (seek / pause / clip change),
and Priority-1 native subtitle extraction via Chrome DevTools Protocol (CDP) + Win32 Window Monitor.
"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import os
import re
import subprocess
import threading
import time
import requests
from urllib.parse import urlparse

try:
    import websocket
except ImportError:
    websocket = None

BROWSER_PROCESS_NAMES = {
    'chrome.exe', 'msedge.exe', 'brave.exe', 'firefox.exe', 'vivaldi.exe', 'opera.exe', 'coc_coc_browser.exe'
}


def list_browser_tabs(port=9222):
    response = requests.get(f'http://127.0.0.1:{port}/json', timeout=1)
    response.raise_for_status()
    return [tab for tab in response.json() if tab.get('type') == 'page'
            and tab.get('webSocketDebuggerUrl') and tab.get('url', '').startswith(('https://', 'http://'))]


def site_name(url):
    host = (urlparse(url).hostname or '').lower()
    for domain, name in (('youtube.com', 'YouTube'), ('youtube-nocookie.com', 'YouTube'),
                         ('youtu.be', 'YouTube'), ('bilibili.com', 'Bilibili'),
                         ('douyin.com', 'Douyin'), ('mit.edu', 'MIT')):
        if host == domain or host.endswith('.' + domain):
            return name
    return host or 'Trình phát HTML5'


@dataclass
class SubtitleCue:
    start: float
    end: float
    content: str


class SubtitleTrack:
    """Time-indexed subtitle cues matched against video.currentTime (not wall clock)."""
    def __init__(self, cues=None, source_id=''):
        self.source_id = source_id
        self.cues = sorted(cues or [], key=lambda c: c.start)

    @classmethod
    def from_bilibili_json(cls, body_list, source_id=''):
        cues = []
        for item in (body_list or []):
            try:
                start = float(item.get('from', 0.0))
                end = float(item.get('to', start + 2.5))
                content = str(item.get('content', '')).strip()
                if content:
                    cues.append(SubtitleCue(start=start, end=end, content=content))
            except Exception:
                continue
        return cls(cues=cues, source_id=source_id)

    def cue_at(self, current_time: float):
        if current_time is None or not self.cues:
            return None
        for cue in self.cues:
            if cue.start - 0.08 <= current_time <= cue.end + 0.08:
                return cue
            if cue.start > current_time + 1.0:
                break
        return None


class EpochManager:
    """
    Tracks playback state and increments `epoch` whenever the video seeks, changes clip, or resets.
    Any queued or in-flight job carrying an older `epoch` is immediately discarded.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self.epoch = 1
        self.paused = False
        self.playback_rate = 1.0
        self.current_time = None
        self.last_wall_time = None
        self.video_src = ''
        self.window_title = ''
        self.window_hwnd = None
        self.last_title_bump_time = 0.0
        self._listeners = []

    def add_listener(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def get_epoch(self):
        with self._lock:
            return self.epoch

    def is_valid(self, job_epoch: int) -> bool:
        with self._lock:
            return job_epoch == self.epoch

    def bump_epoch(self, reason='reset') -> int:
        with self._lock:
            self.epoch += 1
            new_epoch = self.epoch
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(new_epoch, reason)
            except Exception:
                pass
        return new_epoch

    @staticmethod
    def _normalize_title(title: str) -> str:
        t = re.sub(r'^\(\d+\)\s*|\^\[\d+\]\s*', '', (title or '').strip())
        t = re.sub(r'\s*[-—|]\s*(Google Chrome|Microsoft\u200b? Edge|Brave|Mozilla Firefox|Opera|Cốc Cốc).*$', '', t, flags=re.IGNORECASE)
        return t.strip()

    def update_window_title(self, title: str, hwnd=None):
        clean = self._normalize_title(title)
        if not clean:
            return False
        now = time.monotonic()
        with self._lock:
            prev = self.window_title
            prev_hwnd = self.window_hwnd
            if not prev:
                self.window_title = clean
                self.window_hwnd = hwnd
                return False
            # If hwnd switched to a different window, update tracking without false clip_change reset
            if hwnd is not None and prev_hwnd is not None and hwnd != prev_hwnd:
                self.window_hwnd = hwnd
                self.window_title = clean
                return False
            if clean != prev:
                # When tracking a live Win32 window (hwnd is not None), debounce rapid tab switches (< 1.2s)
                if hwnd is not None and (now - self.last_title_bump_time) < 1.2:
                    return False
                self.window_title = clean
                self.window_hwnd = hwnd
                self.last_title_bump_time = now
                should_bump = True
            else:
                should_bump = False
        if should_bump:
            self.bump_epoch('clip_change')
            return True
        return False

    def update_player_state(self, current_time=None, paused=False, playback_rate=1.0,
                            src='', seeking=False, emptied=False):
        now = time.monotonic()
        bump_reason = None
        with self._lock:
            if emptied:
                bump_reason = 'emptied'
            elif src and self.video_src and src != self.video_src:
                bump_reason = 'src_change'
            elif seeking:
                bump_reason = 'seeking'
            elif (
                current_time is not None
                and self.current_time is not None
                and self.last_wall_time is not None
            ):
                elapsed = max(0.0, now - self.last_wall_time)
                expected = self.current_time if self.paused else (self.current_time + elapsed * self.playback_rate)
                drift = abs(current_time - expected)
                # Jump > 1.45s from expected position indicates forward/backward seek or clip loop
                if drift > 1.45:
                    bump_reason = f'seek({drift:.1f}s)'

            if src:
                self.video_src = src
            self.paused = bool(paused)
            self.playback_rate = float(playback_rate or 1.0)
            if current_time is not None:
                self.current_time = float(current_time)
                self.last_wall_time = now

        if bump_reason:
            self.bump_epoch(bump_reason)
            return True
        return False


def _get_hwnd_process_name(hwnd) -> str:
    """Return lowercase executable filename (e.g. 'brave.exe', 'chrome.exe') for a Win32 HWND."""
    try:
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ''
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        hproc = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)
        if not hproc:
            return ''
        try:
            buf_len = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(buf_len)):
                full_path = buf.value
                return os.path.basename(full_path).lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(hproc)
    except Exception:
        pass
    return ''


def find_browser_video_window():
    """
    Locate the top-most visible browser window on Windows and return (hwnd, title, rect).
    Prioritizes windows whose title mentions Douyin, Bilibili, or video playback,
    and also detects any visible browser window by process name (chrome.exe, brave.exe, msedge.exe, etc.).
    """
    if os.name != 'nt':
        return None, '', None

    user32 = ctypes.windll.user32
    candidates = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        low = title.lower()
        # Exclude our own app or IDE windows
        if 'tranlate' in low or 'visual studio' in low or 'antigravity' in low or 'obsidian' in low:
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 360 or h < 260:
            return True

        is_video_site = any(k in low for k in (
            'bilibili', '哔哩哔哩', '抖音', 'douyin', 'kuaishou', '快手',
            '小红书', 'youtube', 'iqiyi', 'wetv', 'weibo', 'jingxuan'
        ))
        is_browser_title = any(b in low for b in (
            'google chrome', 'microsoft\u200b edge', 'microsoft edge',
            'brave', 'mozilla firefox', 'opera', 'cốc cốc', 'vivaldi'
        ))
        proc_name = _get_hwnd_process_name(hwnd) if not (is_video_site or is_browser_title) else ''
        is_browser_proc = proc_name in BROWSER_PROCESS_NAMES

        if not (is_video_site or is_browser_title or is_browser_proc):
            return True

        priority = 3 if is_video_site else (2 if is_browser_title else 1)
        candidates.append((priority, hwnd, title, (rect.left, rect.top, w, h)))
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    except Exception:
        return None, '', None

    if not candidates:
        return None, '', None
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, hwnd, title, rect = candidates[0]
    return hwnd, title, rect



CDP_PROBE_JS = r"""
(() => {
    const roots = [];
    const visit = (doc, depth = 0) => {
        if (!doc || depth > 5 || roots.includes(doc)) return;
        roots.push(doc);
        for (const f of doc.querySelectorAll('iframe')) {
            try { visit(f.contentDocument, depth + 1); } catch (_) {}
        }
    };
    visit(document);
    const videos = roots.flatMap(d => Array.from(d.querySelectorAll('video, audio')));
    const area = el => { const r = el.getBoundingClientRect(); return r.width * r.height; };
    videos.sort((a,b) => Number(!b.paused && b.readyState >= 2) - Number(!a.paused && a.readyState >= 2) || area(b)-area(a));
    const v = videos[0];
    const base = {title: document.title, url: location.href, visible: !document.hidden};
    if (!v) return JSON.stringify({...base, hasVideo:false});
    let domSub = '', subtitleSource = '';
    const tracks = Array.from(v.textTracks || []).filter(t => ['subtitles','captions'].includes(t.kind));
    const track = tracks.find(t => t.mode === 'showing') || tracks.find(t => t.mode === 'hidden');
    if (track && track.activeCues) {
        domSub = Array.from(track.activeCues).map(c => c.text || '').filter(Boolean).join(' ');
        subtitleSource = 'CC HTML5';
    }
    if (!domSub) {
        const selectors = ['.ytp-caption-segment', '.bili-subtitle-x-subtitle-panel-text',
            '.bpx-player-subtitle-panel-text', '.squirtle-subtitle-item-text',
            '.vjs-text-track-cue', '.jw-text-track-cue', '.plyr__captions .plyr__caption',
            '[class*="subtitle-item-text"]', '[class*="caption-text"]'];
        for (const sel of selectors) {
            const nodes = Array.from(v.ownerDocument.querySelectorAll(sel)).filter(n => {
                const r = n.getBoundingClientRect(), style = n.ownerDocument.defaultView.getComputedStyle(n);
                return r.width > 0 && r.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
            });
            domSub = nodes.map(n => n.innerText.trim()).filter(Boolean).join(' ');
            if (domSub) { subtitleSource = 'CC trên trang'; break; }
        }
    }
    return JSON.stringify({...base, hasVideo:true, currentTime:v.currentTime,
        paused:v.paused, playbackRate:v.playbackRate, seeking:v.seeking,
        src:location.href + '|' + (v.currentSrc || v.src || ''), domSub, subtitleSource});
})()
"""


class PlayerSyncMonitor:
    """
    Polls Chrome DevTools Protocol (if port 9222 is available) AND Win32 Browser Window state
    every 120ms to:
      1. Maintain exact `epoch` on seek / pause / clip change.
      2. Extract Priority-1 native subtitles (Bilibili CC/AI Subtitle & DOM captions).
    """
    def __init__(self, epoch_manager: EpochManager, on_native_subtitle=None, cdp_port=9222, target_id=None):
        self.epoch_manager = epoch_manager
        self.on_native_subtitle = on_native_subtitle
        self.cdp_port = cdp_port
        self.target_id = target_id
        self._ws = None
        self._ws_url = None
        self._request_id = 0
        self._page_url = None
        self._had_video = False
        self.stop_event = threading.Event()
        self._thread = None
        self.session = requests.Session()
        self.active_track: SubtitleTrack | None = None
        self.last_emitted_cue = ''
        self.cdp_connected = False
        self.last_window_rect = None
        self._fetched_bvids = set()
        self._tracks = {}

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.5)

    def _find_cdp_ws_url(self):
        try:
            tabs = list_browser_tabs(self.cdp_port)
            if self.target_id:
                return next((t['webSocketDebuggerUrl'] for t in tabs if t['id'] == self.target_id), None)
            # No site whitelist: prefer a visible playing media tab.
            ranked = []
            for tab in tabs[:12]:
                if websocket is None:
                    break
                try:
                    ws = websocket.create_connection(tab['webSocketDebuggerUrl'], timeout=0.6, suppress_origin=True)
                    try:
                        info = self._evaluate(ws)
                        score = 4 * bool(info.get('hasVideo')) + 2 * bool(info.get('hasVideo') and not info.get('paused')) + bool(info.get('visible'))
                        ranked.append((score, tab['webSocketDebuggerUrl']))
                    finally:
                        ws.close()
                except Exception:
                    continue
            return max(ranked, key=lambda entry: entry[0])[1] if ranked else None
        except Exception:
            return None

    def _command(self, ws, method, params=None):
        self._request_id += 1
        ident = self._request_id
        ws.send(json.dumps({'id': ident, 'method': method, 'params': params or {}}))
        for _ in range(100):
            message = json.loads(ws.recv())
            if message.get('id') == ident:
                if 'error' in message:
                    raise RuntimeError(message['error'].get('message', 'CDP error'))
                return message.get('result', {})
        raise RuntimeError('No matching CDP response')

    def _evaluate(self, ws, context_id=None):
        params = {'expression': CDP_PROBE_JS, 'returnByValue': True}
        if context_id is not None:
            params['contextId'] = context_id
        result = self._command(ws, 'Runtime.evaluate', params)
        value = result.get('result', {}).get('value')
        return json.loads(value) if value else {}

    def _probe_page(self, ws):
        info = self._evaluate(ws)
        if info.get('hasVideo'):
            return info
        # Embedded course players: inspect accessible frame execution contexts.
        tree = self._command(ws, 'Page.getFrameTree').get('frameTree', {})
        queue = list(tree.get('childFrames', []))
        candidates = []
        for _ in range(12):
            if not queue:
                break
            node = queue.pop(0)
            queue.extend(node.get('childFrames', []))
            try:
                context = self._command(ws, 'Page.createIsolatedWorld', {
                    'frameId': node['frame']['id'], 'worldName': 'tranlate-player'})
                frame_info = self._evaluate(ws, context['executionContextId'])
                if frame_info.get('hasVideo'):
                    candidates.append(frame_info)
            except Exception:
                continue
        return next((c for c in candidates if not c.get('paused')), candidates[0] if candidates else info)

    def _close_connection(self):
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        self._ws = None
        self._ws_url = None

    def _try_fetch_bilibili_cc(self, text_or_url: str):
        match = re.search(r'(BV[0-9A-Za-z]{10})', text_or_url or '')
        if not match:
            return
        bvid = match.group(1)
        if bvid in self._tracks:
            self.active_track = self._tracks[bvid]
            return
        if bvid in self._fetched_bvids:
            return
        self._fetched_bvids.add(bvid)
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            view_resp = self.session.get(
                f'https://api.bilibili.com/x/web-interface/view?bvid={bvid}',
                headers=headers, timeout=3.0
            )
            if view_resp.status_code != 200:
                return
            data = view_resp.json().get('data', {})
            cid = data.get('cid')
            aid = data.get('aid')
            sub_list = (data.get('subtitle') or {}).get('list') or []
            if not sub_list and aid and cid:
                p_resp = self.session.get(
                    f'https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}',
                    headers=headers, timeout=3.0
                )
                if p_resp.status_code == 200:
                    sub_list = ((p_resp.json().get('data') or {}).get('subtitle') or {}).get('subtitles') or []
            for item in sub_list:
                sub_url = item.get('subtitle_url', '')
                if sub_url:
                    if sub_url.startswith('//'):
                        sub_url = 'https:' + sub_url
                    s_resp = self.session.get(sub_url, headers=headers, timeout=3.0)
                    if s_resp.status_code == 200:
                        body = s_resp.json().get('body', [])
                        if body:
                            self.active_track = SubtitleTrack.from_bilibili_json(body, source_id=bvid)
                            self._tracks[bvid] = self.active_track
                            return
        except Exception:
            pass

    def _poll_cdp_once(self, ws_url: str):
        if websocket is None:
            return False
        try:
            if self._ws is None or self._ws_url != ws_url:
                self._close_connection()
                self._ws = websocket.create_connection(ws_url, timeout=0.8, suppress_origin=True)
                self._ws_url = ws_url
            info = self._probe_page(self._ws)
            self.cdp_connected = True
            page_url = info.get('url', '')
            if page_url != self._page_url:
                self.active_track = None
                self.last_emitted_cue = ''
                self._page_url = page_url
                self.epoch_manager.update_player_state(src=page_url, emptied=True)
                if site_name(page_url) == 'Bilibili':
                    self._try_fetch_bilibili_cc(page_url)
            if not info.get('hasVideo'):
                if self._had_video:
                    self.epoch_manager.update_player_state(paused=False, emptied=True)
                    self._had_video = False
                return True
            self._had_video = True

            cur_time = info.get('currentTime')
            paused = bool(info.get('paused'))
            rate = float(info.get('playbackRate') or 1.0)
            src = str(info.get('src') or '')
            seeking = bool(info.get('seeking'))

            bumped = self.epoch_manager.update_player_state(
                current_time=cur_time,
                paused=paused,
                playback_rate=rate,
                src=src,
                seeking=seeking,
            )
            if bumped:
                self.last_emitted_cue = ''

            if paused:
                return True

            # Priority 1A: DOM native subtitle text
            dom_sub = str(info.get('domSub') or '').strip()
            if dom_sub and dom_sub != self.last_emitted_cue and self.on_native_subtitle:
                self.last_emitted_cue = dom_sub
                self.on_native_subtitle(dom_sub, self.epoch_manager.get_epoch(), f"{site_name(page_url)} · {info.get('subtitleSource', 'CC')}")
                return True

            # Priority 1B: Bilibili JSON SubtitleTrack synced to currentTime
            if self.active_track and cur_time is not None and self.on_native_subtitle:
                cue = self.active_track.cue_at(float(cur_time))
                if cue and cue.content != self.last_emitted_cue:
                    self.last_emitted_cue = cue.content
                    self.on_native_subtitle(cue.content, self.epoch_manager.get_epoch(), 'Bilibili CC')
            return True
        except Exception:
            self.cdp_connected = False
            self._close_connection()
            self.epoch_manager.update_player_state(paused=False)
            return False

    def _loop(self):
        last_cdp_check = 0.0
        ws_url = None
        while not self.stop_event.is_set():
            now = time.monotonic()
            # 1. Monitor Win32 browser window title & rect
            hwnd, title, rect = find_browser_video_window()
            if rect:
                self.last_window_rect = rect
            if title and not self.cdp_connected and not self.target_id:
                if self.epoch_manager.update_window_title(title, hwnd=hwnd):
                    self.last_emitted_cue = ''

            # 2. Poll CDP if available
            if now - last_cdp_check >= 2.0 or ws_url:
                last_cdp_check = now
                if not ws_url:
                    ws_url = self._find_cdp_ws_url()
                if ws_url:
                    ok = self._poll_cdp_once(ws_url)
                    if not ok:
                        ws_url = None

            self.stop_event.wait(0.12)
        self._close_connection()


def launch_browser_with_cdp(url='https://www.douyin.com', port=9222):
    """Launch Chrome or Edge with --remote-debugging-port=9222 using a dedicated profile folder."""
    if urlparse(url).scheme not in ('https', 'http') or not urlparse(url).hostname:
        return False
    candidates = [
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    ]
    exe = next((p for p in candidates if os.path.exists(p)), None)
    if not exe:
        return False
    profile_dir = os.path.join(os.environ.get('LOCALAPPDATA', '.'), 'TranlateCDPProfile')
    os.makedirs(profile_dir, exist_ok=True)
    subprocess.Popen([
        exe,
        f'--remote-debugging-port={port}',
        f'--user-data-dir={profile_dir}',
        url,
    ])
    return True
