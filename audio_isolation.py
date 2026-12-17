"""
Browser-only audio isolation and Discord/chat crosstalk suppression (Workflow Section 3).
Uses Windows Core Audio Session API (IAudioSessionManager2 + IAudioMeterInformation)
to monitor per-process audio peaks in real time and block non-browser audio (Discord, Teams, TTS).
"""
import os
import threading
import time

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
    HAS_PYCAW = True
except Exception:
    HAS_PYCAW = False

BROWSER_EXES = {
    'chrome.exe', 'msedge.exe', 'brave.exe', 'firefox.exe',
    'opera.exe', 'vivaldi.exe', 'coc_coc_browser.exe', 'arc.exe'
}

EXCLUDED_CHAT_EXES = {
    'discord.exe', 'telegram.exe', 'zalo.exe', 'teams.exe',
    'zoom.exe', 'skype.exe', 'slack.exe', 'steam.exe'
}


def list_audio_sessions():
    """Return list of dicts: {'pid': int, 'name': str, 'is_browser': bool, 'is_excluded': bool}."""
    if not HAS_PYCAW:
        return []
    results = []
    seen = set()
    my_pid = os.getpid()
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    try:
        for session in AudioUtilities.GetAllSessions():
            proc = session.Process
            if not proc:
                continue
            try:
                pid = int(proc.pid)
                name = str(proc.name() or '').lower()
            except Exception:
                continue
            if not name or pid == my_pid or name in seen:
                continue
            seen.add(name)
            results.append({
                'pid': pid,
                'name': name,
                'is_browser': name in BROWSER_EXES,
                'is_excluded': name in EXCLUDED_CHAT_EXES,
            })
    except Exception:
        pass
    return results


class BrowserAudioIsolator:
    """
    Filters system loopback audio so ONLY browser audio passes through,
    rejecting Discord, voice-chat apps, and self-TTS playback.
    """
    def __init__(self, mode='browser_only', target_exe=None):
        """
        mode:
          - 'browser_only': only pass audio when a browser process is actively outputting sound,
                            and suppress whenever Discord/chat dominates.
          - 'specific_process': only pass audio when `target_exe` (e.g. 'chrome.exe') is active.
          - 'system_all': legacy full system loopback (with warning).
        """
        self.mode = mode
        self.target_exe = (target_exe or '').lower() or None
        self.my_pid = os.getpid()
        self._lock = threading.Lock()
        self._last_Refresh = 0.0
        self._browser_meters = []
        self._excluded_meters = []
        self._mock_peaks = None  # Optional (browser_peak, excluded_peak) for deterministic tests
        self.discord_suppressed_count = 0

    def set_mock_peaks(self, browser_peak, excluded_peak):
        with self._lock:
            self._mock_peaks = (float(browser_peak), float(excluded_peak))

    def clear_mock_peaks(self):
        with self._lock:
            self._mock_peaks = None

    def _refresh_sessions_if_needed(self):
        now = time.monotonic()
        if now - self._last_Refresh < 1.5:
            return
        self._last_Refresh = now
        if not HAS_PYCAW:
            return
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        b_meters, e_meters = [], []
        try:
            for session in AudioUtilities.GetAllSessions():
                proc = session.Process
                if not proc:
                    continue
                try:
                    pid = int(proc.pid)
                    name = str(proc.name() or '').lower()
                    meter = session._ctl.QueryInterface(IAudioMeterInformation)
                except Exception:
                    continue
                if pid == self.my_pid or name in EXCLUDED_CHAT_EXES:
                    e_meters.append((name, meter))
                elif self.mode == 'specific_process' and self.target_exe:
                    if name == self.target_exe:
                        b_meters.append((name, meter))
                    else:
                        e_meters.append((name, meter))
                elif name in BROWSER_EXES:
                    b_meters.append((name, meter))
        except Exception:
            pass
        self._browser_meters = b_meters
        self._excluded_meters = e_meters

    def get_peaks(self):
        with self._lock:
            if self._mock_peaks is not None:
                return self._mock_peaks
        self._refresh_sessions_if_needed()
        b_peak = 0.0
        e_peak = 0.0
        for _, m in self._browser_meters:
            try:
                b_peak = max(b_peak, float(m.GetPeakValue()))
            except Exception:
                self._last_Refresh = 0.0
        for _, m in self._excluded_meters:
            try:
                e_peak = max(e_peak, float(m.GetPeakValue()))
            except Exception:
                self._last_Refresh = 0.0
        return b_peak, e_peak

    def allow_frame(self) -> bool:
        """Return True if current audio frame comes from target browser, False if Discord/non-browser."""
        if self.mode == 'system_all':
            return True

        b_peak, e_peak = self.get_peaks()

        # If mock peaks or active session meters exist:
        has_meters = (self._mock_peaks is not None) or bool(self._browser_meters or self._excluded_meters)
        if not has_meters:
            return True

        # Case 1: Excluded app (Discord / Telegram / Self TTS) is producing sound while browser is quiet
        if e_peak > 0.012 and b_peak < 0.004:
            self.discord_suppressed_count += 1
            return False

        # Case 2: Excluded app is significantly louder than browser audio (voice chat talking over muted/quiet tab)
        if e_peak > 0.025 and b_peak < e_peak * 0.55:
            self.discord_suppressed_count += 1
            return False

        # Case 3: Browser sessions are tracked on system, and all browsers are silent (< 0.0015)
        if (self._mock_peaks is not None or self._browser_meters) and b_peak < 0.0015:
            if e_peak > 0.005:
                self.discord_suppressed_count += 1
            return False

        return True
