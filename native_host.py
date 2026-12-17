"""
Chrome Native Messaging auto-launcher for Tranlate Headless Bridge Daemon.
Ensures `bridge_daemon.py` is running on 127.0.0.1:19876 without opening any console window.
"""
import json
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HEALTH_URL = 'http://127.0.0.1:19876/health'


def read_native_message():
    raw_len = sys.stdin.buffer.read(4)
    if len(raw_len) < 4:
        return {}
    msg_len = struct.unpack('<I', raw_len)[0]
    if msg_len <= 0 or msg_len > 1048576:
        return {}
    payload = sys.stdin.buffer.read(msg_len)
    return json.loads(payload.decode('utf-8', errors='replace'))


def write_native_message(obj):
    encoded = json.dumps(obj, ensure_ascii=False).encode('utf-8')
    sys.stdout.buffer.write(struct.pack('<I', len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def is_daemon_healthy(timeout=0.35) -> bool:
    try:
        req = urllib.request.Request(HEALTH_URL, method='GET')
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def spawn_daemon():
    pythonw = ROOT / '.venv' / 'Scripts' / 'pythonw.exe'
    if not pythonw.is_file():
        pythonw = ROOT / '.venv' / 'Scripts' / 'python.exe'
    if not pythonw.is_file():
        pythonw = Path(sys.executable)

    daemon_script = ROOT / 'bridge_daemon.py'
    if sys.platform == 'win32':
        no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        cmd_str = f'"{pythonw}" "{daemon_script}"'
        cwd_str = str(ROOT)
        ps_script = (
            "$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly "
            "-Property @{ ShowWindow = [uint16]0 }; "
            "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ "
            f"CommandLine = '{cmd_str.replace(chr(39), chr(39)*2)}'; "
            f"CurrentDirectory = '{cwd_str.replace(chr(39), chr(39)*2)}'; "
            "ProcessStartupInformation = $si } | Out-Null"
        )
        res = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', ps_script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=no_win,
            timeout=6,
            check=False,
        )
        if res.returncode == 0:
            return

    base_flags = 0
    if sys.platform == 'win32':
        base_flags = (
            getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
            | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
        )
    subprocess.Popen(
        [str(pythonw), str(daemon_script)],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=base_flags,
    )


def main():
    try:
        _msg = read_native_message()
    except Exception:
        _msg = {}

    if is_daemon_healthy():
        write_native_message({'ok': True, 'port': 19876, 'alreadyRunning': True})
        return 0

    try:
        spawn_daemon()
    except Exception as exc:
        write_native_message({'ok': False, 'error': str(exc)})
        return 1

    deadline = time.monotonic() + 7.5
    while time.monotonic() < deadline:
        time.sleep(0.12)
        if is_daemon_healthy(timeout=0.35):
            write_native_message({'ok': True, 'port': 19876, 'spawned': True})
            return 0

    write_native_message({'ok': False, 'error': 'Bridge daemon startup timed out'})
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
