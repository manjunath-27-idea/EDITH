"""E.D.I.T.H. Local — single-file, fully offline Windows desktop assistant.

One language (Python), one file, zero network calls.
  * UI          : Tkinter (stdlib)
  * Automation  : Win32 APIs via ctypes (+ psutil for process/system data)
  * Text-to-speech : Windows SAPI (win32com, with an env-safe PowerShell fallback)
  * Speech-to-text : local Whisper model in a worker process (~/.cache/whisper/<name>.pt)
  * Config      : ~/.edith-assistant/config.json

Run:    python edith.py          (or run_edith.bat)
Build:  python build.py          (lightweight dist/EDITH.exe)
"""

from __future__ import annotations

import array
import ctypes
import difflib
import json
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import psutil
except Exception:  # pragma: no cover - optional, optional fallbacks used
    psutil = None

APP_DIR = Path.home() / ".edith-assistant"
CONFIG_FILE = APP_DIR / "config.json"
KNOWLEDGE_FILE = APP_DIR / "knowledge.json"
CONVERSATION_FILE = APP_DIR / "conversation_history.jsonl"
MEMORY_FILE = APP_DIR / "memory.json"
REMINDERS_FILE = APP_DIR / "reminders.json"
CRASH_FILE = APP_DIR / "crash.log"
SESSION_FILE = APP_DIR / "session.json"
ACTIVITY_FILE = APP_DIR / "activity.log"
VERSION = "2.0.0"
WHATS_NEW = {
    "2.0.0": "smooth confident neural Edith voice (whole-word name, spell command), "
             "strong introduction and assertive replies, "
             "wake word 'hi edith', long streaming voice input, dictation everywhere, "
             "multi-turn conversation, personal memory, reminders, web navigation in Kestrel, "
             "Spotify/media keys, calendar/date/time, male/female voices, updates and crash reports.",
}
DEFAULT_CONFIG: Dict[str, Any] = {
    # Replies stay silent by default so commands work quietly; say 'voice on' to speak.
    "voice_enabled": False,
    "whisper_model": "base",
    "offline_stt": True,
    # Offline by default: the app itself never goes online. Set to true if you
    # explicitly want "search ..." to hand a query to your web browser.
    "allow_browser_search": False,
    # Optional AI language layer (OFF by default). When enabled, it is ONLY
    # consulted for free-form requests the local router does not understand,
    # and "ask ai ...". Any action it suggests is executed locally through the
    # same safe allow-list. Works with local or remote OpenAI-compatible APIs.
    "ai_enabled": False,
    "ai_base_url": "http://localhost:11434/v1",
    "ai_model": "",
    "ai_api_key_env": "EDITH_AI_API_KEY",
    "ai_timeout": 40,
    # UI stays as a small bubble above every other application window, and
    # shows whether EDITH is idle / listening / thinking / speaking.
    "always_on_top": True,
    # Voice & wake word
    "wake_word_enabled": True,
    "wake_word": "hi edith",
    "mic_device": "",             # optional microphone index or name; auto avoids virtual mics
    "long_speech_seconds": 120,
    "streaming_stt": True,
    "tts_engine": "auto",          # auto (smooth neural, falls back local), edge, sapi
    "voice_gender": "female",      # female or male
    "voice_name": "",              # optional explicit voice name e.g. en-US-AvaNeural
    "voice_speed": 0,              # SAPI rate -10..10 / edge speed steps (~5% each)
    "voice_pitch": 0,              # edge neural pitch in Hz (-20..20, 0 = normal)
    "voice_volume": 1.0,
    # UI: caption bubble can stay hidden behind a small draggable icon
    "caption_visible": False,
    "bubble_x": "",
    "bubble_y": "",
    "icon_x": "",
    "icon_y": "",
    # Typing & dictation
    "typing_method": "auto",       # auto (paste, terminal-aware) or unicode
    "dictation_default": False,
    "hotkey_mic": "ctrl+alt+space",
    "hotkey_dictation": "ctrl+alt+d",
    # Personalization, memory, reminders, updates, crash logs
    "memory_enabled": True,
    "conversation_history": True,
    "reminders_enabled": True,
    "update_check_enabled": False,
    "update_url": "",
    "crash_reporting": True,
    "confident_persona": True,
}

# ---------------------------------------------------------------------------
# Win32 layer (ctypes)
# ---------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]

LRESULT = ctypes.c_ssize_t
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetForegroundWindow.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.SetFocus.argtypes = [wintypes.HWND]
user32.SetFocus.restype = wintypes.HWND
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
WM_CLOSE = 0x0010
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_void_p]
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.CloseClipboard.restype = wintypes.BOOL
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetLogicalDrives.restype = wintypes.DWORD
kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
kernel32.GetDriveTypeW.restype = wintypes.UINT
kernel32.GetVolumeInformationW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    wintypes.LPWSTR, wintypes.DWORD,
]
kernel32.GetVolumeInformationW.restype = wintypes.BOOL
shell32.ShellExecuteW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int,
]
shell32.ShellExecuteW.restype = wintypes.HINSTANCE

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

VK: Dict[str, int] = {
    "alt": 0x12, "ctrl": 0x11, "shift": 0x10, "win": 0x5B, "enter": 0x0D,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20, "tab": 0x09, "backspace": 0x08,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "pageup": 0x21, "pagedown": 0x22, "home": 0x24, "end": 0x23, "delete": 0x2E,
    "insert": 0x2D, "printscreen": 0x2C,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "d": 0x44, "n": 0x4E, "i": 0x49, "a": 0x41, "f": 0x46,
    "v": 0x56, "c": 0x43, "x": 0x58, "r": 0x52, "l": 0x4C, "p": 0x50,
    "t": 0x54, "w": 0x57, "k": 0x4B, "s": 0x53,
    # media / volume control keys (work with Spotify and other media apps)
    "media_play_pause": 0xB3, "media_next": 0xB0, "media_prev": 0xB1,
    "volume_up": 0xAF, "volume_down": 0xAE, "volume_mute": 0xAD,
    # punctuation keys (virtual-key codes, not character codes)
    "plus": 0xBB, "=": 0xBB, "minus": 0xBD, "-": 0xBD,
    ",": 0xBC, ".": 0xBE, "`": 0xC0, "backtick": 0xC0,
    ";": 0xBA, "/": 0xBF, "\\": 0xDC, "'": 0xDE, "[": 0xDB, "]": 0xDD,
}


def _key_down(vk: int) -> None:
    user32.keybd_event(vk, 0, 0, None)


def _key_up(vk: int) -> None:
    user32.keybd_event(vk, 0, 2, None)


def hotkey(*keys: str) -> None:
    codes = []
    for k in keys:
        k = k.lower()
        if k in VK:
            codes.append(VK[k])
        elif len(k) == 1:
            codes.append(ord(k.upper()))
        else:
            raise ValueError(f"unknown key: {k}")
    for c in codes:
        _key_down(c)
        time.sleep(0.012)
    for c in reversed(codes):
        _key_up(c)
        time.sleep(0.012)


def tap_key(name_or_vk: Any) -> None:
    """Tap one key by VK name or integer code (used for media keys)."""
    vk = VK[name_or_vk] if isinstance(name_or_vk, str) else int(name_or_vk)
    _key_down(vk)
    time.sleep(0.03)
    _key_up(vk)


# -- Unicode typing (works when clipboard paste is blocked, e.g. some apps) --
class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


def _send_key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def type_unicode(text: str) -> None:
    """Type arbitrary Unicode text using SendInput (keyboard-layout independent)."""
    for ch in text:
        if ch == "\n":
            tap_key(0x0D)
            continue
        if ch == "\t":
            tap_key(0x09)
            continue
        raw = ch.encode("utf-16-le")
        units = [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]
        for code in units:
            _send_key_input(scan=code, flags=KEYEVENTF_UNICODE)
            _send_key_input(scan=code, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
            time.sleep(0.0015)


def parse_hotkey(spec: str, default_vk: int = 0x45, default_mods: int = 0x0001) -> Tuple[int, int]:
    """'ctrl+alt+space' -> (vk, mods) for RegisterHotKey."""
    mods = 0
    vk: Optional[int] = None
    for part in str(spec or "").lower().split("+"):
        p = part.strip()
        if not p:
            continue
        if p in ("ctrl", "control"):
            mods |= 0x0002
        elif p == "alt":
            mods |= 0x0001
        elif p == "shift":
            mods |= 0x0004
        elif p in ("win", "windows"):
            mods |= 0x0008
        else:
            vk = VK.get(p, ord(p.upper()) if len(p) == 1 else None)
    return (vk if vk is not None else default_vk), (mods or default_mods)


def get_clipboard() -> Optional[str]:
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard(text: str) -> None:
    data = text.encode("utf-16-le") + b"\x00\x00"
    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not handle:
        raise OSError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        raise OSError("GlobalLock failed")
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(handle)
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        raise OSError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            raise OSError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def active_window_title() -> str:
    try:
        hwnd = user32.GetForegroundWindow()
        n = user32.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            return buf.value
    except Exception:
        pass
    return "Desktop"


def shell_open(target: str) -> bool:
    """ShellExecuteW with a controlled target (no shell string building)."""
    try:
        res = shell32.ShellExecuteW(None, "open", target, None, None, 1)
        return int(res or 0) > 32
    except Exception:
        return False


def _com_init() -> None:
    """Initialise COM for the calling thread (needed for Shell/WScript objects)."""
    try:
        import pythoncom  # type: ignore

        pythoncom.CoInitialize()
    except Exception:
        pass


def foreground_process_name() -> str:
    """Lower-case image name of the process owning the foreground window."""
    try:
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if psutil is not None and pid.value:
            return (psutil.Process(pid.value).name() or "").lower()
    except Exception:
        pass
    return ""


def foreground_pid() -> int:
    """Process id owning the foreground window (0 if unknown)."""
    try:
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def is_own_foreground() -> bool:
    """True when EDITH itself (this process or the frozen exe) is in front."""
    proc = foreground_process_name()
    if proc == "edith.exe":
        return True
    if proc in ("python.exe", "pythonw.exe"):
        return foreground_pid() == os.getpid()
    return False


def foreground_window_class() -> str:
    """Win32 class name of the foreground window (e.g. CabinetWClass, ArkeWindow)."""
    try:
        hwnd = user32.GetForegroundWindow()
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, buf, 128)
        return buf.value
    except Exception:
        return ""


def foreground_file_manager() -> str:
    """Which folder window is in front: 'arke' (system default folder app on
    this PC) or '' when it is not a known file manager. File Explorer is not
    used by EDITH."""
    if foreground_window_class() == "ArkeWindow" or foreground_process_name() == "arke.exe":
        return "arke"
    return ""


def explorer_folder_path() -> Optional[str]:
    """Path of the folder shown in the foreground File Explorer window, if any."""
    try:
        _com_init()
        import win32com.client  # type: ignore

        fg = int(user32.GetForegroundWindow() or 0)
        shell = win32com.client.Dispatch("Shell.Application")
        fallback: Optional[str] = None
        for win in shell.Windows():
            try:
                path = str(win.Document.Folder.Self.Path)
                if fg and int(getattr(win, "HWND", 0) or 0) == fg:
                    return path
                if fallback is None:
                    fallback = path
            except Exception:
                continue
        return fallback
    except Exception:
        return None


def resolve_shortcut(lnk_path: str) -> Optional[str]:
    """Resolve a Windows .lnk shortcut to its target path (local COM, no shell)."""
    try:
        _com_init()
        import win32com.client  # type: ignore

        sc = win32com.client.Dispatch("WScript.Shell").CreateShortcut(lnk_path)
        target = str(sc.TargetPath or "").strip()
        if target and os.path.exists(target):
            return target
    except Exception:
        pass
    return None


_DRIVE_TYPES = {2: "removable", 3: "fixed", 4: "network", 5: "cdrom", 6: "ram"}


def list_drives() -> List[Dict[str, Any]]:
    """Enumerate local drives with label, type and free space (Win32 only)."""
    out: List[Dict[str, Any]] = []
    try:
        mask = int(kernel32.GetLogicalDrives())
    except Exception:
        return out
    for i in range(26):
        if not (mask & (1 << i)):
            continue
        letter = chr(65 + i)
        root = f"{letter}:\\"
        try:
            dtype = int(kernel32.GetDriveTypeW(root))
        except Exception:
            continue
        if dtype not in (2, 3, 4):
            continue
        label = ""
        try:
            buf = ctypes.create_unicode_buffer(261)
            if kernel32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0):
                label = buf.value
        except Exception:
            pass
        total = free = None
        if dtype in (2, 3):  # skip network drives: never block on them
            try:
                du = shutil.disk_usage(root)
                total, free = du.total, du.free
            except Exception:
                pass
        out.append({
            "letter": letter, "root": root, "type": _DRIVE_TYPES.get(dtype, "other"),
            "label": label, "total": total, "free": free,
        })
    return out


def extract_json_obj(text: str) -> Optional[Dict[str, Any]]:
    """Pull the first JSON object out of a model reply (tolerates code fences)."""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


def capture_screen_bmp(path: Path) -> Tuple[int, int]:
    """Grab the primary screen into a BMP file using only GDI (no Pillow)."""
    w = user32.GetSystemMetrics(0)
    h = user32.GetSystemMetrics(1)
    if w <= 0 or h <= 0:
        raise OSError("no screen metrics")
    hdc = user32.GetDC(None)
    memdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    if not hdc or not memdc or not bmp:
        raise OSError("GDI resource allocation failed")
    old = gdi32.SelectObject(memdc, bmp)
    try:
        if not gdi32.BitBlt(memdc, 0, 0, w, h, hdc, 0, 0, 0x00CC0020):  # SRCCOPY
            raise OSError("BitBlt failed")
        stride = ((w * 3 + 3) // 4) * 4
        buf = ctypes.create_string_buffer(stride * h)
        bmi = _BitmapInfoHeader()
        bmi.biSize = ctypes.sizeof(_BitmapInfoHeader)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down rows
        bmi.biPlanes = 1
        bmi.biBitCount = 24
        bmi.biCompression = 0  # BI_RGB
        if not gdi32.GetDIBits(memdc, bmp, 0, h, buf, ctypes.byref(bmi), 0):
            raise OSError("GetDIBits failed")
        header = struct.pack("<2sIHHI", b"BM", 14 + 40 + len(buf), 0, 0, 54)
        info = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, len(buf), 0, 0, 0, 0)
        path.write_bytes(header + info + buf.raw)
        return w, h
    finally:
        gdi32.SelectObject(memdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(memdc)
        user32.ReleaseDC(None, hdc)


def _pcm_rms(samples: "array.array") -> float:
    n = len(samples)
    if not n:
        return 0.0
    return math.sqrt(sum(x * x for x in samples) / n)


_VIRTUAL_MIC_WORDS = (
    "virtual", "audio relay", "audiorelay", "voicemeeter", "stereo mix",
    "sound mapper", "primary sound capture", "vb-audio", "cable output",
    "loopback", "wave link", "voicemod",
)


def _is_virtual_mic_name(name: str) -> bool:
    low = str(name or "").lower()
    return any(w in low for w in _VIRTUAL_MIC_WORDS)


def list_input_devices(pa: Any = None) -> List[Dict[str, Any]]:
    """List usable microphone inputs (index, name, default, virtual)."""
    import pyaudio

    own = pa is None
    if own:
        pa = pyaudio.PyAudio()
    try:
        try:
            default_idx = int(pa.get_default_input_device_info().get("index", -1))
        except Exception:
            default_idx = -1
        devices: List[Dict[str, Any]] = []
        for i in range(int(pa.get_device_count())):
            try:
                d = pa.get_device_info_by_index(i)
                if int(d.get("maxInputChannels", 0) or 0) <= 0:
                    continue
                name = str(d.get("name", f"Device {i}")).strip()
                devices.append({
                    "index": i,
                    "name": name,
                    "rate": int(float(d.get("defaultSampleRate", 44100) or 44100)),
                    "default": i == default_idx,
                    "virtual": _is_virtual_mic_name(name),
                })
            except Exception:
                continue
        return devices
    finally:
        if own:
            try:
                pa.terminate()
            except Exception:
                pass


def resolve_mic_index(pa: Any, preference: Any = "") -> Optional[int]:
    """Pick the microphone EDITH should use.

    An explicit index/name in config wins. Otherwise the Windows default is
    used unless it is a silent virtual/loopback device (like AudioRelay or
    Stereo Mix), in which case a real physical microphone is preferred.
    """
    devices = list_input_devices(pa)
    if not devices:
        return None
    pref = str(preference or "").strip()
    if pref:
        if pref.isdigit():
            idx = int(pref)
            if any(d["index"] == idx for d in devices):
                return idx
        low = pref.lower()
        matches = [d for d in devices if low in d["name"].lower()]
        if matches:
            matches.sort(key=lambda d: (d["virtual"], not d["default"], d["index"]))
            return int(matches[0]["index"])
    default_dev = next((d for d in devices if d["default"]), None)
    if default_dev is not None and not default_dev["virtual"]:
        return int(default_dev["index"])
    physical = [
        d for d in devices
        if not d["virtual"] and any(
            k in d["name"].lower() for k in ("microphone", "mic ", "headset", "realtek", "usb", "webcam")
        )
    ]
    if physical:
        physical.sort(key=lambda d: (not d["name"].lower().startswith("microphone"), d["index"]))
        return int(physical[0]["index"])
    if default_dev is not None:
        return int(default_dev["index"])
    return int(devices[0]["index"])


def _open_input_stream(pa: Any, preference: Any = "", rate: int = 16000, chunk: int = 1024) -> Tuple[Any, int, str]:
    """Open a 16 kHz mono PyAudio stream, falling back to safe devices."""
    import pyaudio

    candidates: List[int] = []
    primary = resolve_mic_index(pa, preference)
    if primary is not None:
        candidates.append(primary)
    try:
        dflt = int(pa.get_default_input_device_info().get("index", -1))
        if dflt >= 0 and dflt not in candidates:
            candidates.append(dflt)
    except Exception:
        pass
    devices = list_input_devices(pa)
    for d in devices:
        if not d["virtual"] and int(d["index"]) not in candidates:
            candidates.append(int(d["index"]))
    last_err: Optional[Exception] = None
    for idx in candidates:
        try:
            stream = pa.open(format=pyaudio.paInt16, channels=1, rate=rate,
                             input=True, frames_per_buffer=chunk,
                             input_device_index=idx)
            name = next((str(d["name"]) for d in devices if int(d["index"]) == idx), f"Device {idx}")
            return stream, idx, name
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"no usable microphone ({last_err})")


def record_wav(path: str, max_seconds: float = 120.0, initial_timeout: float = 6.0,
               silence_hold: float = 1.2, stop_event: Optional[threading.Event] = None,
               on_progress: Optional[Callable[[List[bytes], float, float], None]] = None,
               mic_device: Any = "") -> bool:
    """Record 16 kHz mono speech with simple energy VAD via PyAudio.

    Long speech is supported (default 120 s, configurable). While recording,
    on_progress(frames, elapsed, rms) is called about twice a second so the UI
    can show live streaming text. If stop_event is set, recording stops early.
    Returns True if speech was captured and written to *path*.
    """
    import pyaudio
    import wave

    rate, chunk = 16000, 1024
    pa = pyaudio.PyAudio()
    stream = None
    try:
        stream, _idx, _name = _open_input_stream(pa, mic_device, rate, chunk)
        ambient = []
        for _ in range(4):  # ~0.25 s ambient calibration (median is outlier-safe)
            if stop_event is not None and stop_event.is_set():
                return False
            data = stream.read(chunk, exception_on_overflow=False)
            samples = array.array("h")
            samples.frombytes(data)
            ambient.append(_pcm_rms(samples))
        ambient.sort()
        ambient_level = ambient[len(ambient) // 2] if ambient else 0.0
        threshold = max(200.0, ambient_level * 2.8 + 60.0)

        frames: List[bytes] = []
        started = False
        voiced = 0
        last_voice = 0.0
        last_emit = 0.0
        t0 = time.time()
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            data = stream.read(chunk, exception_on_overflow=False)
            samples = array.array("h")
            samples.frombytes(data)
            rms = _pcm_rms(samples)
            now = time.time()
            if rms >= threshold:
                started = True
                voiced += 1
                last_voice = now
            if started:
                frames.append(data)
                if on_progress and (now - last_emit >= 0.55 or now - last_voice < 0.08):
                    last_emit = now
                    try:
                        on_progress(frames, now - t0, rms)
                    except Exception:
                        pass
                if now - last_voice >= silence_hold:
                    break
            elif now - t0 >= initial_timeout:
                return False
            if now - t0 >= max_seconds:
                break
        if not started or voiced < 2 or not frames:
            return False
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(b"".join(frames))
        return True
    finally:
        try:
            if stream is not None:
                stream.stop_stream()
                stream.close()
        except Exception:
            pass
        pa.terminate()


class GlobalHotkey(threading.Thread):
    """System-wide hotkey via RegisterHotKey (no admin, no hook)."""

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    MOD_ALT = 0x0001
    MOD_CTRL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_NOREPEAT = 0x4000
    _next_id = 1
    _id_lock = threading.Lock()

    def __init__(self, callback: Callable[[], None], vk: int = 0x45, mods: int = MOD_ALT) -> None:
        super().__init__(daemon=True)
        self.callback = callback
        self.vk = vk
        self.mods = mods
        self._tid: Optional[int] = None
        with GlobalHotkey._id_lock:
            self._id = GlobalHotkey._next_id
            GlobalHotkey._next_id += 1
        self.registered = False

    def run(self) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, self._id, self.mods | self.MOD_NOREPEAT, self.vk):
            return  # another app already owns this key combination
        self.registered = True
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY:
                try:
                    self.callback()
                except Exception:
                    pass
        user32.UnregisterHotKey(None, self._id)

    def stop(self) -> None:
        if self._tid:
            user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)


# ---------------------------------------------------------------------------
# Text-to-speech (local Windows SAPI, enqueued on a worker thread)
# ---------------------------------------------------------------------------


def _play_audio_file(path: str) -> bool:
    """Play an audio file (mp3/wav) through Windows MCI. Returns True if played."""
    try:
        winmm = ctypes.WinDLL("winmm")
        buf = ctypes.create_unicode_buffer(512)
        alias = f"edith_tts_{os.getpid()}_{int(time.time() * 1000) % 100000}"

        def mci(cmd: str) -> int:
            return int(winmm.mciSendStringW(cmd, buf, 511, None))

        if mci(f'open "{path}" type mpegvideo alias {alias}') != 0:
            if mci(f'open "{path}" alias {alias}') != 0:
                return False
        mci(f"play {alias} wait")
        mci(f"close {alias}")
        return True
    except Exception:
        return False


def _worker_python() -> Optional[str]:
    """System Python used for helper workers (STT / optional edge-tts in exe)."""
    if not getattr(sys, "frozen", False):
        exe = sys.executable
        if os.path.basename(exe).lower() == "pythonw.exe":
            cand = os.path.join(os.path.dirname(exe), "python.exe")
            if os.path.exists(cand):
                return cand
        return exe
    return shutil.which("python") or shutil.which("py")


_EDGE_WORKER_SRC = (
    "import asyncio, sys, edge_tts\n"
    "text, voice, rate, pitch, out = sys.argv[1:6]\n"
    "async def go():\n"
    "    c = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, "
    "connect_timeout=6, receive_timeout=45)\n"
    "    await c.save(out)\n"
    "asyncio.run(go())\n"
)


def speakable_text(text: str) -> str:
    """Pronounce EDITH as one smooth word ("Edith"), like a confident AI name.

    Asking for the spelling is handled separately ('spell your name' returns the
    letters E. D. I. T. H. on purpose)."""
    s = str(text or "")
    s = re.sub(r"(?i)\bE\.D\.I\.T\.H\.?", "Edith", s)
    s = re.sub(r"\bEDITH\b", "Edith", s)
    return s


class Speaker:
    """Text-to-speech with male/female voices.

    Engines (config ``tts_engine``):
      * auto    - smooth Microsoft neural voice (Ava/Guy) via edge-tts when
                  available, with automatic local OneCore/SAPI fallback.
      * edge    - Microsoft neural voices via edge-tts (online, e.g. Ava/Guy).
      * sapi    - local Windows OneCore/Desktop SAPI voices (fully offline).
    """
    NEURAL_VOICES = {"female": "en-US-AvaNeural", "male": "en-US-GuyNeural"}
    LOCAL_VOICE_ORDER = {
        "female": ("Microsoft Aria", "Microsoft Zira", "Microsoft Heera",
                   "Microsoft Jenny", "Microsoft Eva", "Microsoft Hazel"),
        "male": ("Microsoft Guy", "Microsoft Mark", "Microsoft David",
                 "Microsoft Ravi", "Microsoft Brian", "Microsoft George"),
    }

    def __init__(self, on_state: Optional[Callable[[str], None]] = None,
                 config: Optional[Dict[str, Any]] = None) -> None:
        self.on_state = on_state
        self.config: Dict[str, Any] = dict(config or {})
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._voice = None
        self._sapi_ok: Optional[bool] = None
        threading.Thread(target=self._worker, daemon=True).start()

    def configure(self, config: Dict[str, Any]) -> None:
        """Apply updated voice settings (male/female, speed, volume, engine)."""
        for key in ("tts_engine", "voice_gender", "voice_name", "voice_speed",
                    "voice_pitch", "voice_volume"):
            if key in config:
                self.config[key] = config[key]
        self._voice = None
        self._sapi_ok = None

    def speak(self, text: str) -> None:
        if text and text.strip():
            self._q.put(text.strip())

    def stop(self) -> None:
        """Drop any queued speech without killing the speaker thread."""
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

    def shutdown(self) -> None:
        """Clear queued speech and stop the speaker worker (used on quit)."""
        self.stop()
        self._q.put(None)

    def _emit(self, state: str) -> None:
        if self.on_state:
            try:
                self.on_state(state)
            except Exception:
                pass

    def say_now(self, text: str) -> None:
        """Blocking speak used by --test-voice."""
        self._speak_blocking(text)

    def _worker(self) -> None:
        try:
            import pythoncom  # type: ignore

            pythoncom.CoInitialize()
        except Exception:
            pass
        while True:
            text = self._q.get()
            if text is None:
                break
            self._emit("speaking")
            try:
                self._speak_blocking(text)
            finally:
                # Stay in "speaking" while more lines are queued so the wake
                # listener never unpauses in a gap between two sentences.
                if self._q.empty():
                    self._emit("idle")

    def _gender(self) -> str:
        g = str(self.config.get("voice_gender") or "female").strip().lower()
        if g in ("man", "masculine", "boy"):
            g = "male"
        elif g in ("woman", "feminine", "girl"):
            g = "female"
        return "male" if g == "male" else "female"

    def _speak_edge(self, text: str) -> bool:
        if str(self.config.get("tts_engine") or "auto").lower() not in ("edge", "auto"):
            return False
        if len(text) > 3000:
            return False
        tmp = ""
        try:
            gender = self._gender()
            raw_name = str(self.config.get("voice_name") or "").strip()
            # A local voice name (e.g. "david", "zira") doesn't exist on the neural
            # service, so fall back to the chosen gender's neural voice.
            if raw_name and not re.match(r"^[a-z]{2}-[A-Z]{2}-.+(?:Neural|MultilingualNeural)$", raw_name):
                voice = self.NEURAL_VOICES[gender]
            else:
                voice = raw_name or self.NEURAL_VOICES[gender]
            try:
                steps = int(self.config.get("voice_speed") or 0)
            except Exception:
                steps = 0
            # Normal natural pace (0% = voice default; voice_speed adjusts by 5% steps).
            speed = max(-50, min(50, steps * 5))
            rate = f"{speed:+d}%"
            try:
                pv = self.config.get("voice_pitch", 0)
                pitch_hz = 0 if pv is None else max(-20, min(20, int(float(pv))))
            except Exception:
                pitch_hz = 0
            pitch = f"{pitch_hz:+d}Hz"
            fd, tmp = tempfile.mkstemp(suffix=".mp3", prefix="edith_tts_")
            os.close(fd)

            generated = False
            try:
                import asyncio
                import edge_tts  # type: ignore

                async def _save() -> None:
                    comm = edge_tts.Communicate(
                        text, voice, rate=rate, pitch=pitch,
                        connect_timeout=6, receive_timeout=45)
                    await comm.save(tmp)

                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(_save())
                finally:
                    loop.close()
                generated = True
            except ImportError:
                # Frozen exe: use edge-tts installed in the system Python.
                py = _worker_python()
                if not py:
                    return False
                res = subprocess.run(
                    [py, "-c", _EDGE_WORKER_SRC, text, voice, rate, pitch, tmp],
                    capture_output=True, creationflags=0x08000000, timeout=50,
                )
                generated = res.returncode == 0
            if generated and os.path.getsize(tmp) > 0 and _play_audio_file(tmp):
                return True
        except Exception:
            return False
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
        return False

    def _pick_voice(self, voice: Any, prefer_onecore: bool) -> bool:
        import win32com.client  # type: ignore

        gender = self._gender()
        want_name = str(self.config.get("voice_name") or "").strip().lower()
        candidates: List[Tuple[Any, str, bool]] = []

        def add(tokens: Any, onecore: bool) -> None:
            try:
                for tok in tokens:
                    try:
                        candidates.append((tok, str(tok.GetDescription()), onecore))
                    except Exception:
                        continue
            except Exception:
                pass

        try:
            add(voice.GetVoices(), False)
        except Exception:
            pass
        if prefer_onecore:
            try:
                cat = win32com.client.Dispatch("SAPI.SpObjectTokenCategory")
                cat.SetId(r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices", False)
                add(cat.EnumerateTokens(), True)
            except Exception:
                pass
        if not candidates:
            return False

        pick = None
        if want_name:
            for tok, desc, _onecore in candidates:
                if want_name in desc.lower():
                    pick = tok
                    break
        if pick is None:
            order = self.LOCAL_VOICE_ORDER.get(gender, self.LOCAL_VOICE_ORDER["female"])
            for pref in order:
                # Prefer OneCore voice with this name when available.
                for want_onecore in (True, False):
                    for tok, desc, onecore in candidates:
                        if onecore == want_onecore and pref.lower() in desc.lower():
                            pick = tok
                            break
                    if pick is not None:
                        break
                if pick is not None:
                    break
        if pick is None:
            # Attribute-based fallback, then first available voice.
            for tok, _desc, _onecore in candidates:
                try:
                    attr = str(tok.GetAttribute("Gender") or "").lower()
                    if (gender == "male" and attr == "male") or (gender == "female" and attr == "female"):
                        pick = tok
                        break
                except Exception:
                    continue
        if pick is None:
            pick = candidates[0][0]
        try:
            voice.Voice = pick
            return True
        except Exception:
            return False

    def _speak_sapi(self, text: str, prefer_onecore: bool = True) -> bool:
        if self._sapi_ok is False:
            return False
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore

            pythoncom.CoInitialize()
            if self._voice is None:
                self._voice = win32com.client.Dispatch("SAPI.SpVoice")
                self._pick_voice(self._voice, prefer_onecore=prefer_onecore)
            try:
                try:
                    speed = max(-10, min(10, int(self.config.get("voice_speed") or 0)))
                except Exception:
                    speed = 0
                self._voice.Rate = speed
                vol = max(0.0, min(1.0, float(self.config.get("voice_volume", 1.0) or 1.0)))
                self._voice.Volume = int(round(vol * 100))
            except Exception:
                pass
            self._voice.Speak(text, 0)
            self._sapi_ok = True
            return True
        except Exception:
            self._sapi_ok = False
            return False

    def _speak_blocking(self, text: str) -> None:
        engine = str(self.config.get("tts_engine") or "auto").strip().lower()
        text = speakable_text(text)
        if engine not in ("sapi", "local", "offline"):
            if self._speak_edge(text):
                return
        if self._speak_sapi(text, prefer_onecore=(engine != "sapi")):
            return
        # Safe PowerShell fallback: text goes via env var, never interpolated.
        try:
            env = os.environ.copy()
            env["EDITH_TTS_TEXT"] = text
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Add-Type -AssemblyName System.Speech; "
                    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                    "$s.Speak($env:EDITH_TTS_TEXT)",
                ],
                capture_output=True,
                env=env,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
                timeout=60,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Offline speech recognition (local Whisper, isolated worker process)
# ---------------------------------------------------------------------------

_STT_WORKER_SRC = r"""
import sys, json, os, re, wave
model_name = sys.argv[1]
cache = os.path.join(os.path.expanduser("~"), ".cache", "whisper")
os.makedirs(cache, exist_ok=True)

def emit(obj):
    print(json.dumps(obj), flush=True)

HALLUC = {"", "you", "thank you", "thanks for watching",
          "thanks for watching!", "thank you for watching", "thank you for watching.",
          "bye", "okay", "please subscribe", "[music]",
          "(silence)", "[silence]", "[blank_audio]", ".", "..."}

backend = None
model = None
fw_name = model_name if model_name.endswith(".en") else model_name + ".en"
pt_path = os.path.join(cache, model_name + ".pt")
fw_dir = os.path.join(cache, "models--Systran--faster-whisper-" + fw_name)

# Fast CPU engine first (no PyTorch import: ~1-4 s per clip instead of ~20 s).
# Only used when its model is already cached, or when the old .pt file is absent.
try:
    if os.path.isdir(fw_dir) or not os.path.exists(pt_path):
        from faster_whisper import WhisperModel
        try:
            import psutil
            threads = max(2, int(psutil.cpu_count(logical=True) or 4))
        except Exception:
            threads = 4
        model = WhisperModel(fw_name, device="cpu", compute_type="int8",
                             download_root=cache, cpu_threads=threads)
        backend = "faster-whisper"
except Exception:
    model = None
    backend = None

import numpy as np
if model is None:
    try:
        import whisper
        model = whisper.load_model(model_name, device="cpu", download_root=cache)
        backend = "whisper"
    except Exception as exc:
        emit({"error": "speech model failed to load: " + str(exc)})
        sys.exit(0)

emit({"ready": True, "backend": backend})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        with wave.open(line, "rb") as w:
            sr = w.getframerate()
            nch = w.getnchannels()
            raw = w.readframes(w.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if nch > 1:
            samples = samples.reshape(-1, nch).mean(axis=1)
        if sr != 16000 and samples.size:
            # simple linear resample (our recorder always writes 16 kHz)
            n_out = max(1, int(round(samples.size * 16000.0 / sr)))
            x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
            samples = np.interp(x_new, x_old, samples).astype(np.float32)
        if samples.size < 1600 or float(np.sqrt(np.mean(samples ** 2))) < 0.004:
            text = ""
        elif backend == "faster-whisper":
            segments, _info = model.transcribe(
                samples, language="en", beam_size=1, best_of=1,
                vad_filter=False, condition_on_previous_text=False,
                without_timestamps=True)
            text = "".join(s.text for s in segments).strip()
        else:
            res = model.transcribe(samples, language="en", fp16=False, temperature=0.0,
                                   condition_on_previous_text=False, verbose=None)
            text = (res.get("text") or "").strip()
        # "OpenNotePad" -> "Open Note Pad" so concatenated words still route.
        text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text.lower().strip(" .!,") in HALLUC:
            text = ""
        emit({"text": text})
    except Exception as e:
        emit({"error": str(e)})
"""


def _stt_cache_dir() -> Path:
    return Path.home() / ".cache" / "whisper"


def _fw_model_name(model_name: str) -> str:
    m = str(model_name or "base").strip() or "base"
    return m if m.endswith(".en") else m + ".en"


def _faster_whisper_cached(model_name: str) -> bool:
    """True when the fast CTranslate2 Whisper model is already on disk."""
    d = _stt_cache_dir() / f"models--Systran--faster-whisper-{_fw_model_name(model_name)}"
    try:
        return d.is_dir() and any(d.rglob("model.bin"))
    except Exception:
        return False


def _faster_whisper_installed() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


class LocalSTT:
    """Runs the local Whisper model in a separate process so the UI stays light."""

    def __init__(self, model: str = "base") -> None:
        self.model = model
        self.proc: Optional[subprocess.Popen] = None
        self.lock = threading.Lock()
        self.ready = False
        self.backend = ""

    def model_path(self) -> Path:
        return _stt_cache_dir() / f"{self.model}.pt"

    def _python(self) -> Optional[str]:
        if not getattr(sys, "frozen", False):
            exe = sys.executable
            # pythonw.exe has no console; prefer the sibling python.exe for pipes.
            if os.path.basename(exe).lower() == "pythonw.exe":
                cand = os.path.join(os.path.dirname(exe), "python.exe")
                if os.path.exists(cand):
                    return cand
            return exe
        return shutil.which("python") or shutil.which("py")

    def available(self) -> bool:
        if not self._python():
            return False
        if _faster_whisper_cached(self.model) or _faster_whisper_installed():
            return True
        return self.model_path().exists()

    def preload(self) -> bool:
        """Start the worker and load the model now (background) so the first
        'hi edith' answers immediately instead of waiting for model startup."""
        with self.lock:
            try:
                return self._ensure()
            except Exception:
                return False

    def _ensure(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return True
        if not self.available():
            return False
        py = self._python()
        assert py is not None
        try:
            self.proc = subprocess.Popen(
                [py, "-u", "-c", _STT_WORKER_SRC, self.model],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                creationflags=0x08000000,
            )
            line = self.proc.stdout.readline() if self.proc.stdout else ""
            data = json.loads(line) if line.strip() else {}
            if not data.get("ready"):
                self.close()
                return False
            self.ready = True
            self.backend = str(data.get("backend") or "")
            return True
        except Exception:
            self.close()
            return False

    def transcribe(self, wav_path: str) -> Optional[str]:
        with self.lock:
            try:
                if not self._ensure():
                    return None
                assert self.proc is not None and self.proc.stdin and self.proc.stdout
                self.proc.stdin.write(wav_path + "\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
                if not line:
                    self.close()
                    return None
                data = json.loads(line)
                if "error" in data:
                    return None
                return str(data.get("text", ""))
            except Exception:
                self.close()
                return None

    def close(self) -> None:
        self.ready = False
        if self.proc is not None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.terminate()
            except Exception:
                pass
            self.proc = None


class WakeWordListener(threading.Thread):
    """Always-listening wake word ("hi edith") using local Whisper clips.

    Pauses while EDITH is recording, thinking, typing or speaking so it never
    reacts to EDITH's own voice. Emits the text spoken after the wake phrase.
    Uses one persistent microphone stream with adaptive noise floor and a
    pre-roll buffer, and tolerates common Whisper mis-hearings ("hi edit",
    "hi eddie", "hi ed", etc.). No voice training is required.
    """

    GREETINGS = {"hi", "hii", "hey", "hello", "ok", "okay", "yo", "high", "hai"}
    FILLERS = {"um", "uh", "well", "now", "and", "so", "please"}
    LOOSE_WAKE = {"edit", "edi", "edie", "eddie", "eddy", "ed", "edis", "edid",
                  "edith", "edyth", "edwards", "edward", "eadith", "ediths"}
    # Words that make a mis-heard wake phrase plausible ("I edit close notepad").
    COMMAND_STARTS = {
        "open", "launch", "start", "run", "close", "kill", "exit", "terminate",
        "type", "write", "dictate", "go", "navigate", "show", "find", "search",
        "create", "make", "list", "set", "turn", "play", "pause", "next",
        "previous", "volume", "mute", "minimize", "maximize", "switch", "snap",
        "take", "click", "press", "tell", "remind", "what", "who", "when",
        "where", "why", "how", "time", "date", "battery", "system", "status",
        "help", "mic", "voice", "wake", "speak", "use", "read", "repeat",
        "screenshot", "lock", "shutdown", "restart", "sleep", "refresh", "add",
        "do", "stop",
    }
    LOOSE_WAKE_FOLLOW = {"edit", "edith", "edyth", "edie", "eddie", "eddy", "ed",
                         "edis", "edid", "edited", "edits", "eat", "ate", "it",
                         "et", "its"}

    def __init__(self, stt: LocalSTT, wake_phrase: str,
                 emit: Callable[[str], None], pause_event: threading.Event,
                 mic_device: Any = "") -> None:
        super().__init__(daemon=True, name="edith-wake")
        self.stt = stt
        self.wake_phrase = wake_phrase or "hi edith"
        self.emit = emit
        self.pause_event = pause_event
        self.mic_device = mic_device
        self._stop = threading.Event()
        self._clips: "queue.Queue[Optional[List[bytes]]]" = queue.Queue(maxsize=2)
        self._stt_thread: Optional[threading.Thread] = None
        self.last_heard = ""
        self.last_error = ""
        self.device_name = ""
        self.started_at = 0.0

    @staticmethod
    def normalize(text: str) -> str:
        s = str(text or "").lower()
        s = re.sub(r"[^a-z0-9 ]+", " ", s)
        # Join letter-by-letter styles: "e d i t h", "ed it h", "edit h".
        s = re.sub(r"\bedit\s+h\b", "edith", s)
        s = re.sub(r"\bedi\s+th\b", "edith", s)
        s = re.sub(r"\be\s*d\s*i\s*t\s*h\b", "edith", s)
        return re.sub(r"\s+", " ", s).strip()

    @staticmethod
    def _token_ok(token: str, loose: bool = False) -> bool:
        t = token.strip().lower()
        if not t:
            return False
        if t in ("edith", "edyth", "eddis", "ediths"):
            return True
        if t in ("edit", "edi", "edie", "eddie", "eddy", "ed"):
            return bool(loose and t in WakeWordListener.LOOSE_WAKE)
        ratio = difflib.SequenceMatcher(None, t, "edith").ratio()
        if ratio >= 0.85 and t.startswith("e"):
            return True
        if loose and (t in WakeWordListener.LOOSE_WAKE or
                      (len(t) >= 2 and t.startswith("e") and ratio >= 0.6)):
            return True
        return False

    @classmethod
    def _loose_wake(cls, words: List[str]) -> Optional[int]:
        """Whisper often hears 'hi edith' as 'I edit' / 'I eat its' / 'height eat'.
        Return the index of the first word after that mis-heard wake phrase."""
        if len(words) < 2:
            return None
        w0, w1 = words[0], words[1]
        if w0 not in ("i", "a", "eye", "high", "height"):
            return None
        if w1 not in cls.LOOSE_WAKE_FOLLOW:
            return None
        j = 2
        if j < len(words) and words[j] in ("it", "its", "it's", "a", "the"):
            j += 1
        return j

    @classmethod
    def parse(cls, text: str) -> Optional[str]:
        """Return text after 'hi edith' ('' if just the wake word), else None."""
        norm = cls.normalize(text)
        if not norm:
            return None
        words = norm.split()
        # Whisper mis-hearings at the start ("I edit close notepad", "I eat its open notepad").
        # Only accept them when a command-like verb follows, so ordinary sentences
        # such as "I edit files in VS Code" and bare "I edit" are not treated as wake.
        loose_j = cls._loose_wake(words)
        if loose_j is not None:
            rest_words = words[loose_j:]
            if rest_words and rest_words[0] in cls.COMMAND_STARTS:
                return " ".join(rest_words).strip()
        only_fillers = True
        for i, w in enumerate(words[:4]):
            if w in cls.GREETINGS:
                j = i + 1
                if j < len(words) and words[j] == "there":
                    j += 1
                if j < len(words) and cls._token_ok(words[j], loose=True):
                    return " ".join(words[j + 1:]).strip()
                only_fillers = False
                continue
            if only_fillers and cls._token_ok(w, loose=False):
                return " ".join(words[i + 1:]).strip()
            if w not in cls.FILLERS:
                only_fillers = False
        return None

    def status(self) -> Dict[str, Any]:
        return {
            "alive": self.is_alive(),
            "device": self.device_name,
            "last_heard": self.last_heard,
            "last_error": self.last_error,
            "model_ready": bool(self.stt.ready),
            "backend": getattr(self.stt, "backend", ""),
        }

    def stop(self) -> None:
        self._stop.set()
        try:
            self._clips.put_nowait(None)
        except Exception:
            pass

    def _enqueue_clip(self, frames: List[bytes]) -> None:
        if self.pause_event.is_set() or self._stop.is_set():
            return
        try:
            self._clips.put_nowait(list(frames))
        except queue.Full:
            try:
                self._clips.get_nowait()  # drop the older clip; keep the newest
            except Exception:
                pass
            try:
                self._clips.put_nowait(list(frames))
            except Exception:
                pass

    def _stt_loop(self) -> None:
        """Transcribe wake clips off the microphone thread so listening never blocks."""
        while not self._stop.is_set():
            try:
                frames = self._clips.get(timeout=0.25)
            except queue.Empty:
                continue
            if frames is None:
                break
            if self.pause_event.is_set() or self._stop.is_set():
                continue
            self._transcribe_clip(frames)

    def _transcribe_clip(self, frames: List[bytes]) -> None:
        import wave

        tmp = ""
        try:
            fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="edith_wake_")
            os.close(fd)
            with wave.open(tmp, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"".join(frames))
            text = self.stt.transcribe(tmp)
            if not text or self.pause_event.is_set() or self._stop.is_set():
                return
            text = text.strip()
            if text:
                self.last_heard = text
            rest = self.parse(text)
            try:
                record_activity("heard", source="wake", text=text[:300],
                                wake=rest is not None,
                                rest=(rest or "")[:300])
            except Exception:
                pass
            if rest is not None:
                try:
                    self.emit(rest)
                except Exception:
                    pass
                time.sleep(0.35)
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    def run(self) -> None:
        self.started_at = time.time()
        if not self.stt.available():
            self.last_error = "local Whisper model or Python not found"
            return
        import pyaudio

        self._stt_thread = threading.Thread(target=self._stt_loop, daemon=True,
                                            name="edith-wake-stt")
        self._stt_thread.start()
        rate, chunk = 16000, 1024
        while not self._stop.is_set():
            pa = None
            stream = None
            try:
                pa = pyaudio.PyAudio()
                stream, _idx, self.device_name = _open_input_stream(
                    pa, self.mic_device, rate, chunk)
                self.last_error = ""
                ambient: Optional[float] = None
                preroll: "deque[bytes]" = deque(maxlen=8)
                capturing: List[bytes] = []
                capture_started = 0.0
                last_voice = 0.0
                voiced = 0
                while not self._stop.is_set():
                    if self.pause_event.is_set():
                        try:
                            stream.read(chunk, exception_on_overflow=False)
                        except Exception:
                            break
                        capturing = []
                        preroll.clear()
                        ambient = None
                        continue
                    data = stream.read(chunk, exception_on_overflow=False)
                    samples = array.array("h")
                    samples.frombytes(data)
                    rms = _pcm_rms(samples)
                    now = time.time()
                    if ambient is None:
                        ambient = min(rms, 400.0)
                        continue
                    threshold = max(160.0, ambient * 3.0 + 50.0)
                    if not capturing:
                        preroll.append(data)
                        if rms >= threshold:
                            capturing = list(preroll)
                            capture_started = now
                            last_voice = now
                            voiced = 1
                        else:
                            ambient = ambient * 0.97 + rms * 0.03
                    else:
                        capturing.append(data)
                        if rms >= threshold:
                            last_voice = now
                            voiced += 1
                        dur = now - capture_started
                        if dur >= 6.0 or (now - last_voice >= 0.65 and dur >= 0.25):
                            if voiced >= 2 and len(capturing) >= 8:
                                self._enqueue_clip(capturing)
                            capturing = []
                            preroll.clear()
                            ambient = None
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(1.5)
            finally:
                try:
                    if stream is not None:
                        stream.stop_stream()
                        stream.close()
                except Exception:
                    pass
                try:
                    if pa is not None:
                        pa.terminate()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Application / folder knowledge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class App:
    key: str
    display: str
    exec: Optional[str] = None
    uri: Optional[str] = None
    kill: Tuple[str, ...] = ()
    aliases: Tuple[str, ...] = ()
    titles: Tuple[str, ...] = ()

    @property
    def terms(self) -> Tuple[str, ...]:
        return (self.key, self.display.lower(), *self.aliases)


APPS: Tuple[App, ...] = (
    App("cmd", "Command Prompt", exec="cmd.exe", kill=("cmd.exe",),
        aliases=("command prompt", "command shell"),
        titles=("command prompt", "cmd.exe")),
    App("powershell", "PowerShell", exec="powershell.exe",
        kill=("powershell.exe", "pwsh.exe"), aliases=("power shell", "ps"),
        titles=("powershell",)),
    App("terminal", "Windows Terminal", exec="wt.exe", kill=("WindowsTerminal.exe",),
        aliases=("windows terminal", "wt"), titles=("terminal",)),
    App("chrome", "Google Chrome", exec="chrome.exe", kill=("chrome.exe",),
        aliases=("google chrome", "gc"), titles=("google chrome",)),
    App("kestrel", "Kestrel", exec="kestrel.exe", kill=("kestrel.exe",),
        aliases=("kestrel browser", "kestral", "browser", "web browser", "internet browser"),
        titles=("kestrel",)),
    App("firefox", "Mozilla Firefox", exec="firefox.exe", kill=("firefox.exe",),
        aliases=("mozilla firefox", "ff"), titles=("mozilla firefox", "firefox")),
    App("notepad", "Notepad", exec="notepad.exe", kill=("notepad.exe",),
        aliases=("note pad", "text editor"), titles=("notepad",)),
    App("calculator", "Calculator", exec="calc.exe", kill=("calc.exe", "CalculatorApp.exe"),
        aliases=("calc",), titles=("calculator",)),
    App("arke", "Arke", exec="arke.exe", kill=("arke.exe",),
        aliases=("ark", "file manager", "files", "my files", "file explorer",
                 "this pc", "my computer", "explorer"),
        titles=("arke",)),
    App("task-manager", "Task Manager", exec="taskmgr.exe", kill=("Taskmgr.exe",),
        aliases=("task manager", "taskmanager", "taskmgr"), titles=("task manager",)),
    App("settings", "Settings", uri="ms-settings:",
        aliases=("windows settings", "system settings"), titles=("settings",)),
    App("vscode", "Visual Studio Code", exec="code", kill=("Code.exe",),
        aliases=("vs code", "vscode"), titles=("visual studio code",)),
    App("antigravity", "Antigravity IDE", exec="agy",
        aliases=("anti gravity",), titles=("antigravity",)),
    App("spotify", "Spotify", uri="spotify:", kill=("Spotify.exe",),
        aliases=("spotify music",), titles=("spotify",)),
    App("calendar", "Calendar", uri="outlookcal:",
        kill=("HxOutlook.exe", "OUTLOOK.EXE"),
        aliases=("windows calendar", "outlook calendar", "calendar app", "agenda"),
        titles=("calendar",)),
    App("discord", "Discord", uri="discord:", kill=("Discord.exe",), titles=("discord",)),
    App("steam", "Steam", uri="steam:", kill=("steam.exe",), titles=("steam",)),
    App("word", "Microsoft Word", exec="winword.exe", kill=("WINWORD.EXE",),
        aliases=("microsoft word", "ms word", "word"), titles=("word",)),
    App("excel", "Microsoft Excel", exec="excel.exe", kill=("EXCEL.EXE",),
        aliases=("microsoft excel", "ms excel", "excel"), titles=("excel",)),
    App("paint", "Paint", exec="mspaint.exe", kill=("mspaint.exe",),
        aliases=("ms paint",), titles=("paint",)),
)

KNOWN_FOLDERS: Dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "download": Path.home() / "Downloads",
    "documents": Path.home() / "Documents",
    "document": Path.home() / "Documents",
    "desktop": Path.home() / "Desktop",
    "pictures": Path.home() / "Pictures",
    "picture": Path.home() / "Pictures",
    "music": Path.home() / "Music",
    "videos": Path.home() / "Videos",
    "video": Path.home() / "Videos",
    "home": Path.home(),
    "c drive": Path("C:\\"),
    "c:": Path("C:\\"),
}

_FOLDER_ONLY_RE = re.compile(
    r"^(?:the\s+)?(downloads?|documents?|desktop|pictures?|music|videos?|home|c\s*drive|c:)(?:\s+folder)?$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Per-application control maps
#
# Every app EDITH knows gets a profile: how to recognise it (process names and
# spoken names), what it can do, and which shortcuts are safe to send. Apps
# without a confirmed shortcut map are listed as such instead of guessing.
# ---------------------------------------------------------------------------


@dataclass
class AppProfile:
    key: str
    display: str
    processes: Tuple[str, ...]
    terms: Tuple[str, ...]
    supports: Tuple[str, ...]
    controls: Dict[str, Tuple[str, ...]]
    notes: str = ""


CONTROL_LABELS: Dict[str, str] = {
    "new_tab": "new tab",
    "close_tab": "close tab",
    "next_tab": "next tab",
    "previous_tab": "previous tab",
    "reload": "reload page",
    "address_bar": "address bar",
    "find_in_page": "find in page",
    "zoom_in": "zoom in",
    "zoom_out": "zoom out",
    "zoom_reset": "reset zoom",
    "new_window": "new window",
    "private_window": "private/incognito window",
    "history": "history",
    "devtools": "developer tools",
    "command_palette": "command palette",
    "quick_open": "quick open (go to file)",
    "new_file": "new file",
    "save": "save",
    "save_as": "save as",
    "find": "find text",
    "replace": "find and replace",
    "terminal": "terminal panel",
    "sidebar": "sidebar",
    "explorer_panel": "file explorer panel",
    "search_files": "search across files",
    "settings": "settings panel",
    "new_folder": "new folder",
    "rename": "rename",
    "properties": "properties",
    "back": "back",
    "forward": "forward",
    "up": "up one folder",
    "refresh": "refresh view",
    "clear": "clear screen",
    "copy": "copy",
    "paste": "paste",
    "print": "print",
}

CONTROL_ORDER: Tuple[str, ...] = (
    "new_tab", "close_tab", "next_tab", "previous_tab", "reload", "address_bar",
    "find_in_page", "find", "replace", "zoom_in", "zoom_out", "zoom_reset",
    "new_window", "private_window", "history", "devtools", "command_palette",
    "quick_open", "new_file", "save", "save_as", "terminal", "sidebar",
    "explorer_panel", "search_files", "settings", "new_folder", "rename",
    "properties", "back", "forward", "up", "refresh", "clear", "copy", "paste",
    "print",
)

#: Controls people expect in many apps; used to say what an app does NOT have.
NOTABLE_CONTROLS: Tuple[str, ...] = (
    "new_tab", "close_tab", "reload", "address_bar", "find_in_page", "zoom_in",
    "zoom_out", "command_palette", "quick_open", "new_file", "save", "find",
    "replace", "terminal", "sidebar", "new_folder", "rename", "properties",
    "back", "forward", "up", "refresh", "clear", "copy", "paste", "print",
)

_KEY_NAMES: Dict[str, str] = {
    "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win",
    "enter": "Enter", "esc": "Esc", "tab": "Tab", "space": "Space",
    "backspace": "Backspace", "left": "Left", "right": "Right", "up": "Up",
    "down": "Down", "delete": "Del", "insert": "Ins", "home": "Home",
    "end": "End", "pageup": "PgUp", "pagedown": "PgDn", "plus": "=", "minus": "-",
    "backtick": "`",
}


def _keys_label(keys: Tuple[str, ...]) -> str:
    """Human label for a shortcut, e.g. ('ctrl','shift','p') -> 'Ctrl+Shift+P'."""
    parts: List[str] = []
    for k in keys:
        kl = k.lower()
        if kl in _KEY_NAMES:
            parts.append(_KEY_NAMES[kl])
        elif len(kl) == 1:
            parts.append(kl.upper())
        elif re.fullmatch(r"f\d{1,2}", kl):
            parts.append(kl.upper())
        else:
            parts.append(kl.capitalize())
    return "+".join(parts)


BROWSER_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "new_tab": ("ctrl", "t"),
    "close_tab": ("ctrl", "w"),
    "next_tab": ("ctrl", "tab"),
    "previous_tab": ("ctrl", "shift", "tab"),
    "reload": ("ctrl", "r"),
    "address_bar": ("ctrl", "l"),
    "find_in_page": ("ctrl", "f"),
    "zoom_in": ("ctrl", "plus"),
    "zoom_out": ("ctrl", "minus"),
    "zoom_reset": ("ctrl", "0"),
    "new_window": ("ctrl", "n"),
    "private_window": ("ctrl", "shift", "n"),
    "history": ("ctrl", "h"),
    "devtools": ("f12",),
    "back": ("alt", "left"),
    "forward": ("alt", "right"),
    "save": ("ctrl", "s"),
    "print": ("ctrl", "p"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
}

# Kestrel is the user's WebView2 browser on this PC. Every shortcut here is
# confirmed from its own key handler (Ctrl+T/W/L/R/F/H, Alt+Left/Right, F12...).
# It has no new-window, private-window or save-page shortcuts, so those are
# deliberately absent instead of guessed.
KESTREL_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "new_tab": ("ctrl", "t"),
    "close_tab": ("ctrl", "w"),
    "next_tab": ("ctrl", "tab"),
    "previous_tab": ("ctrl", "shift", "tab"),
    "reload": ("ctrl", "r"),
    "address_bar": ("ctrl", "l"),
    "find_in_page": ("ctrl", "f"),
    "zoom_in": ("ctrl", "plus"),
    "zoom_out": ("ctrl", "minus"),
    "zoom_reset": ("ctrl", "0"),
    "history": ("ctrl", "h"),
    "devtools": ("f12",),
    "back": ("alt", "left"),
    "forward": ("alt", "right"),
    "print": ("ctrl", "p"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
}

EDITOR_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "command_palette": ("ctrl", "shift", "p"),
    "quick_open": ("ctrl", "p"),
    "new_file": ("ctrl", "n"),
    "save": ("ctrl", "s"),
    "save_as": ("ctrl", "shift", "s"),
    "find": ("ctrl", "f"),
    "replace": ("ctrl", "h"),
    "terminal": ("ctrl", "`"),
    "sidebar": ("ctrl", "b"),
    "explorer_panel": ("ctrl", "shift", "e"),
    "search_files": ("ctrl", "shift", "f"),
    "settings": ("ctrl", ","),
    "zoom_in": ("ctrl", "plus"),
    "zoom_out": ("ctrl", "minus"),
    "close_tab": ("ctrl", "w"),
    "new_window": ("ctrl", "shift", "n"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
    "print": ("ctrl", "p"),
}

NOTEPAD_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "new_file": ("ctrl", "n"),
    "new_tab": ("ctrl", "t"),
    "close_tab": ("ctrl", "w"),
    "save": ("ctrl", "s"),
    "save_as": ("ctrl", "shift", "s"),
    "find": ("ctrl", "f"),
    "replace": ("ctrl", "h"),
    "zoom_in": ("ctrl", "plus"),
    "zoom_out": ("ctrl", "minus"),
    "zoom_reset": ("ctrl", "0"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
    "print": ("ctrl", "p"),
}

EXPLORER_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "up": ("alt", "up"),
    "back": ("alt", "left"),
    "forward": ("alt", "right"),
    "new_folder": ("ctrl", "shift", "n"),
    "address_bar": ("ctrl", "l"),
    "search_files": ("ctrl", "e"),
    "rename": ("f2",),
    "properties": ("alt", "enter"),
    "refresh": ("f5",),
    "new_window": ("ctrl", "n"),
    "new_tab": ("ctrl", "t"),
    "close_tab": ("ctrl", "w"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
}

ARKE_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "up": ("alt", "up"),
    "back": ("alt", "left"),
    "forward": ("alt", "right"),
}

TERMINAL_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "new_tab": ("ctrl", "shift", "t"),
    "close_tab": ("ctrl", "shift", "w"),
    "next_tab": ("ctrl", "tab"),
    "previous_tab": ("ctrl", "shift", "tab"),
    "copy": ("ctrl", "shift", "c"),
    "paste": ("ctrl", "shift", "v"),
    "clear": ("ctrl", "l"),
    "new_window": ("ctrl", "shift", "n"),
}

OFFICE_CONTROLS: Dict[str, Tuple[str, ...]] = {
    "save": ("ctrl", "s"),
    "save_as": ("f12",),
    "new_file": ("ctrl", "n"),
    "find": ("ctrl", "f"),
    "print": ("ctrl", "p"),
    "copy": ("ctrl", "c"),
    "paste": ("ctrl", "v"),
}

APP_PROFILES: Tuple[AppProfile, ...] = (
    AppProfile(
        "kestrel", "Kestrel", ("kestrel.exe",),
        ("kestrel", "kestrel browser", "kestral", "browser", "web browser",
         "internet browser", "kes"),
        ("type", "open", "close", "window", "tabs", "address bar", "find in page",
         "zoom", "back/forward", "reload", "history", "developer tools", "print"),
        KESTREL_CONTROLS,
        "Kestrel shortcuts confirmed from its own key handler. It has no new-window, "
        "private-window or save-page shortcut.",
    ),
    AppProfile(
        "chrome", "Google Chrome", ("chrome.exe",),
        ("chrome", "google chrome", "gc"),
        ("type", "open", "close", "window", "tabs", "address bar", "find in page",
         "zoom", "back/forward", "reload", "new window", "history", "developer tools"),
        BROWSER_CONTROLS, "Chrome-style shortcuts.",
    ),
    AppProfile(
        "firefox", "Mozilla Firefox", ("firefox.exe", "firefox esr.exe"),
        ("firefox", "mozilla firefox", "browser", "web browser"),
        ("type", "open", "close", "window", "tabs", "address bar", "find in page",
         "zoom", "back/forward", "reload", "new window", "history", "developer tools"),
        {**BROWSER_CONTROLS, "private_window": ("ctrl", "shift", "p")},
        "Firefox uses Ctrl+Shift+P for private windows.",
    ),
    AppProfile(
        "vscode", "Visual Studio Code", ("code.exe",),
        ("vs code", "vscode", "visual studio code", "code editor", "editor"),
        ("type", "open", "close", "window", "files", "editor", "command palette",
         "quick open", "find", "replace", "save", "terminal", "sidebar",
         "search across files", "settings", "zoom"),
        EDITOR_CONTROLS, "VS Code shortcuts.",
    ),
    AppProfile(
        "antigravity-ide", "Antigravity IDE", ("antigravity ide.exe",),
        ("antigravity ide", "anti gravity ide", "gravity ide", "antigravity", "gravity", "agy"),
        ("type", "open", "close", "window", "files", "editor", "command palette",
         "quick open", "find", "replace", "save", "terminal", "sidebar",
         "search across files", "settings", "zoom"),
        EDITOR_CONTROLS, "Antigravity IDE is VS Code-based, so it uses the same shortcuts.",
    ),
    AppProfile(
        "antigravity", "Antigravity", ("antigravity.exe",),
        ("antigravity app", "anti gravity app", "gravity app"),
        ("type", "open", "close", "window"), {},
        "I have no confirmed shortcut map for the standalone Antigravity app, so I only type, open, close and move its window.",
    ),
    AppProfile(
        "notepad", "Notepad", ("notepad.exe",),
        ("notepad", "note pad", "notes", "text editor"),
        ("type", "open", "close", "window", "files", "tabs", "find", "replace", "zoom"),
        NOTEPAD_CONTROLS, "Notepad shortcuts (tabs need Windows 11 Notepad).",
    ),
    AppProfile(
        "arke", "Arke", ("arke.exe",),
        ("arke", "ark", "file manager", "files", "my files", "file explorer",
         "this pc", "my computer"),
        ("type", "open", "close", "window", "navigation", "back/forward/up"),
        ARKE_CONTROLS,
        "Arke is your folder browser. Its up/back/forward keys are confirmed; I don't "
        "guess new-folder or rename shortcuts there.",
    ),
    AppProfile(
        "wt", "Windows Terminal", ("windowsterminal.exe", "wt.exe"),
        ("windows terminal", "terminal", "wt"),
        ("type", "open", "close", "window", "tabs", "copy", "paste", "clear"),
        TERMINAL_CONTROLS, "Windows Terminal shortcuts.",
    ),
    AppProfile(
        "cmd", "Command Prompt", ("cmd.exe",),
        ("command prompt", "cmd", "command shell"),
        ("type", "open", "close", "window"), {},
        "No shortcut map for Command Prompt yet, so I only type, open, close and move its window.",
    ),
    AppProfile(
        "powershell", "PowerShell", ("powershell.exe", "pwsh.exe"),
        ("powershell", "power shell", "ps"),
        ("type", "open", "close", "window"), {},
        "No shortcut map for PowerShell yet, so I only type, open, close and move its window.",
    ),
    AppProfile(
        "word", "Microsoft Word", ("winword.exe",),
        ("word", "microsoft word", "ms word"),
        ("type", "open", "close", "window", "files", "find", "save", "print"),
        OFFICE_CONTROLS, "Word shortcuts.",
    ),
    AppProfile(
        "excel", "Microsoft Excel", ("excel.exe",),
        ("excel", "microsoft excel", "ms excel"),
        ("type", "open", "close", "window", "files", "find", "save", "print"),
        OFFICE_CONTROLS, "Excel shortcuts.",
    ),
    AppProfile(
        "paint", "Paint", ("mspaint.exe",),
        ("paint", "ms paint"),
        ("type", "open", "close", "window"), {},
        "No shortcut map for Paint yet, so I only type, open, close and move its window.",
    ),
)

#: Canonical control -> spoken phrases. Longest phrases are matched first.
APP_ACTION_PHRASES: Dict[str, Tuple[str, ...]] = {
    "new_tab": ("new tab", "open new tab", "open a new tab", "create new tab", "add new tab"),
    "close_tab": ("close tab", "close this tab", "close current tab", "close the tab"),
    "next_tab": ("next tab", "switch tab", "switch to next tab", "go to next tab"),
    "previous_tab": ("previous tab", "last tab", "switch to previous tab", "go to previous tab"),
    "reload": ("reload page", "reload this page", "refresh page", "refresh the page", "reload"),
    "address_bar": ("address bar", "focus address bar", "go to address bar", "open address bar",
                    "url bar", "browser address bar"),
    "find_in_page": ("find in page", "find on page", "search in page", "search on page"),
    "zoom_in": ("zoom in",),
    "zoom_out": ("zoom out",),
    "zoom_reset": ("reset zoom", "zoom reset", "actual size", "normal zoom"),
    "new_window": ("new window", "open new window"),
    "private_window": ("private window", "incognito window", "incognito", "private browsing"),
    "history": ("history", "browser history", "show history", "open history"),
    "devtools": ("developer tools", "dev tools", "devtools", "inspect element", "inspect page"),
    "command_palette": ("command palette", "open command palette", "show command palette"),
    "quick_open": ("quick open", "go to file"),
    "new_file": ("new file", "create new file", "new document", "create new document"),
    "save": ("save", "save file", "save the file", "save document", "save the document"),
    "save_as": ("save as", "save as file"),
    "find": ("find text", "find in file", "find in document"),
    "replace": ("find and replace", "replace text", "replace"),
    "terminal": ("open terminal", "toggle terminal", "terminal panel", "show terminal"),
    "sidebar": ("toggle sidebar", "show sidebar", "hide sidebar", "sidebar"),
    "explorer_panel": ("file explorer panel", "explorer panel", "project explorer",
                       "show explorer panel"),
    "search_files": ("search in files", "search across files", "find in files", "search files"),
    "settings": ("settings panel", "open settings panel", "preferences", "open preferences"),
    "new_folder": ("new folder", "create new folder", "create a new folder", "make new folder"),
    "rename": ("rename", "rename file", "rename this file", "rename item"),
    "properties": ("properties", "show properties", "file properties"),
    "back": ("go back", "back"),
    "forward": ("go forward", "forward"),
    "up": ("go up", "parent folder", "go to parent folder", "up"),
    "refresh": ("refresh view", "refresh folder", "refresh"),
    "clear": ("clear screen", "clear terminal", "clear console"),
    "copy": ("copy", "copy selection", "copy text"),
    "paste": ("paste", "paste here"),
    "print": ("print", "print document", "print file"),
}

#: Phrases that are safe to apply to whatever app is in front (no app name needed).
BARE_ACTION_PHRASES = frozenset({
    "new tab", "open new tab", "open a new tab", "close tab", "close this tab",
    "next tab", "previous tab", "reload page", "reload", "refresh page",
    "address bar", "find in page", "zoom in", "zoom out", "reset zoom",
    "new window", "private window", "incognito", "history", "developer tools",
    "command palette", "quick open", "new file", "save", "save file", "save as",
    "find text", "replace", "toggle terminal", "terminal panel", "toggle sidebar",
    "rename", "properties", "refresh", "clear screen", "copy", "paste", "print",
})

#: (phrase, control) pairs, longest phrase first, for matching spoken actions.
_ACTION_PHRASES: Tuple[Tuple[str, str], ...] = tuple(sorted(
    ((phrase, action) for action, phrases in APP_ACTION_PHRASES.items() for phrase in phrases),
    key=lambda pair: len(pair[0]), reverse=True,
))

#: Generic app words that should prefer whichever such app is already in front.
GENERIC_PROFILE_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "browser": ("kestrel", "chrome", "firefox"),
    "web browser": ("kestrel", "chrome", "firefox"),
    "internet browser": ("kestrel", "chrome", "firefox"),
    "editor": ("antigravity-ide", "vscode"),
    "code editor": ("antigravity-ide", "vscode"),
    "file manager": ("arke",),
    "files": ("arke",),
    "my files": ("arke",),
    "terminal": ("wt",),
    "text editor": ("notepad",),
    "notes": ("notepad",),
}

#: Spoken words that mean a known folder.
PLACE_ALIASES: Dict[str, str] = {
    "photo": "pictures", "photos": "pictures", "image": "pictures", "images": "pictures",
    "movie": "videos", "movies": "videos", "film": "videos", "films": "videos",
    "song": "music", "songs": "music", "audio": "music",
    "doc": "documents", "docs": "documents", "document": "documents",
    "download": "downloads", "download folder": "downloads",
    "desk": "desktop", "desktop folder": "desktop",
    "home folder": "home", "user folder": "home", "profile folder": "home",
    "profile": "home", "user profile": "home", "user directory": "home",
    "local disk": "c drive", "local disk c": "c drive", "c disk": "c drive",
}

#: Spoken words that mean a known app.
APP_SYNONYMS: Dict[str, str] = {
    # Kestrel replaces Microsoft Edge as the browser EDITH uses; Arke replaces
    # File Explorer as the folder browser. Their old names route to the new apps.
    "browser": "kestrel", "web browser": "kestrel", "internet browser": "kestrel",
    "edge": "kestrel", "microsoft edge": "kestrel", "ms edge": "kestrel",
    "msedge": "kestrel", "mc edge": "kestrel", "microsoft browser": "kestrel",
    "explorer": "arke", "file explorer": "arke", "windows explorer": "arke",
    "file manager": "arke", "files": "arke", "my files": "arke",
    "this pc": "arke", "my computer": "arke",
    "editor": "vscode", "code editor": "vscode", "my editor": "vscode",
    "notes": "notepad", "note pad": "notepad",
    "gravity": "antigravity", "gravity ide": "antigravity ide",
    "anti gravity": "antigravity", "anti gravity ide": "antigravity ide",
}

#: Processes that may never be terminated by natural language.
PROTECTED_BARE = frozenset({
    "system", "system idle process", "registry", "memory compression", "smss", "csrss",
    "wininit", "winlogon", "services", "lsass", "lsaiso", "svchost", "dwm", "audiodg",
    "fontdrvhost", "sihost", "ctfmon", "taskhostw", "explorer", "searchhost",
    "startmenuexperiencehost", "shellexperiencehost", "searchindexer",
    "securityhealthservice", "msmpeng", "nissrv",
})


def is_protected_process(name: str) -> bool:
    low = (name or "").strip().lower()
    bare = low[:-4] if low.endswith(".exe") else low
    return bare in PROTECTED_BARE


# ---------------------------------------------------------------------------
# Laptop map: drives, shell folders, Start Menu apps, cached file index
# ---------------------------------------------------------------------------

SHELL_FOLDER_VALUES: Dict[str, str] = {
    "desktop": "Desktop",
    "documents": "Personal",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "pictures": "My Pictures",
    "music": "My Music",
    "videos": "My Video",
}

DEFAULT_SHELL_FOLDERS: Dict[str, Path] = {
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "downloads": Path.home() / "Downloads",
    "pictures": Path.home() / "Pictures",
    "music": Path.home() / "Music",
    "videos": Path.home() / "Videos",
}

#: Folder names under the user profile that are junctions/duplicates, not places.
HOME_SKIP = frozenset({
    "appdata", "application data", "local settings", "my documents", "nethood", "printhood",
    "recent", "sendto", "templates", "start menu", "cookies", "searches", "saved games",
    "links", "contacts", "favorites", "desktop", "documents", "downloads", "pictures",
    "music", "videos", "3d objects", "intelgraphicsprofiles", "tracing",
    "unity user templates", "onedrive",
})

#: Folders never walked while indexing (dependencies, caches, duplicates, system).
INDEX_SKIP = frozenset({
    "appdata", "application data", "local settings", "my documents", "nethood", "printhood",
    "recent", "sendto", "templates", "start menu", "cookies", "searches", "saved games",
    "links", "contacts", "favorites", "node_modules", ".git", ".hg", ".svn", "__pycache__",
    ".venv", "venv", "env", "site-packages", "dist", "build", "target", "obj", "bin",
    ".cache", ".npm", ".gradle", ".m2", ".rustup", ".cargo", ".nuget", ".vscode",
    ".vscode-shared", ".vscode-server", ".idea", ".vs", "scoop", "chocolatey",
    "$recycle.bin", "system volume information", "windows", "program files",
    "program files (x86)", "programdata", "msocache", "recovery", "perflogs", "onedrivetemp",
    ".android", ".gradle", ".thumbnails", ".matplotlib", ".idlerc", ".ipython", ".p2",
    ".eclipse", "blenderkit_data", "unity user templates",
})

INDEX_MAX_FILES = 15000
INDEX_MAX_FOLDERS = 4000
INDEX_DEPTH = 4
INDEX_TTL = 24 * 3600


def _shell_folders() -> Dict[str, Path]:
    """Resolve real Desktop/Documents/... paths (honours OneDrive redirection)."""
    out: Dict[str, Path] = {}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            for name, value in SHELL_FOLDER_VALUES.items():
                try:
                    raw, _ = winreg.QueryValueEx(key, value)
                    expanded = os.path.expandvars(str(raw))
                    if expanded:
                        out[name] = Path(expanded)
                except Exception:
                    pass
    except Exception:
        pass
    for name, default in DEFAULT_SHELL_FOLDERS.items():
        out.setdefault(name, default)
    return out


def _scan_app_paths() -> Dict[str, Tuple[str, str]]:
    """Apps registered under 'App Paths' in the registry (HKLM + HKCU)."""
    out: Dict[str, Tuple[str, str]] = {}
    try:
        import winreg
    except Exception:
        return out
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\App Paths") as key:
                i = 0
                while i < 300:
                    try:
                        sub = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(key, sub) as sk:
                            raw, _ = winreg.QueryValueEx(sk, "")
                        target = os.path.expandvars(str(raw)).strip().strip('"')
                        if target.lower().endswith(".exe"):
                            name = os.path.splitext(sub)[0]
                            norm = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
                            if norm:
                                out.setdefault(norm, (name, target))
                    except Exception:
                        continue
        except Exception:
            continue
    return out


def _scan_start_menu() -> Dict[str, Tuple[str, str]]:
    """Shortcuts in the Start Menu (user + all users). .lnk targets resolve lazily."""
    out: Dict[str, Tuple[str, str]] = {}
    roots: List[Path] = []
    appdata = os.environ.get("APPDATA")
    programdata = os.environ.get("ProgramData")
    if appdata:
        roots.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    if programdata:
        roots.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    skip_words = ("uninstall", "readme", "help", "website", "manual", "documentation",
                  "release notes", "license", "repair", "reset", "what's new", "command line")
    count = 0
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            try:
                depth = len(Path(dirpath).relative_to(root).parts)
            except Exception:
                depth = 0
            if depth >= 3:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if not fn.lower().endswith(".lnk"):
                    continue
                display = re.sub(r"\s*-\s*(?:shortcut|copy)$", "", fn[:-4], flags=re.I).strip()
                low = display.lower()
                if not display or any(w in low for w in skip_words):
                    continue
                norm = re.sub(r"[^a-z0-9]+", " ", low).strip()
                if len(norm) < 2 or norm in out:
                    continue
                out[norm] = (display, os.path.join(dirpath, fn))
                count += 1
                if count >= 400:
                    return out
    return out


class Knowledge:
    """What EDITH knows about this laptop: drives, places, apps, indexed files."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.shell: Dict[str, Path] = {}
        self.drives: List[Dict[str, Any]] = []
        self.places: Dict[str, Path] = {}
        self.place_display: Dict[str, str] = {}
        self.home_dirs: List[Tuple[str, Path]] = []
        self.app_index: Dict[str, Tuple[str, str]] = {}
        self.files: List[str] = []
        self.folders: List[str] = []
        self.index_ready = False
        self.index_built = 0.0
        self._indexing = False
        self._lock = threading.Lock()
        self._build_static()
        self._load_cache()
        stale = (time.time() - self.index_built) > INDEX_TTL
        if not dry_run and ((not self.files and not self.folders) or stale):
            self.start_indexing()

    # -- construction ----------------------------------------------------
    def refresh_drives(self) -> None:
        self.drives = list_drives()
        for d in self.drives:
            letter = d["letter"].lower()
            root = Path(d["root"])
            display = f"{d['letter']}:"
            if d["label"]:
                display += f" {d['label']}"
            for key in (f"{letter} drive", f"{letter}:", f"drive {letter}"):
                self.places.setdefault(key, root)
                self.place_display.setdefault(key, display)

    def _build_static(self) -> None:
        # Rebuild from scratch so "refresh map" drops folders that were removed.
        self.places = {}
        self.place_display = {}
        self.home_dirs = []
        self.app_index = {}
        self.shell = _shell_folders()
        self.refresh_drives()
        for name in ("desktop", "documents", "downloads", "pictures", "music", "videos"):
            p = self.shell.get(name)
            if p is not None:
                self.places[name] = p
                self.place_display[name] = name.title()
        home = Path.home()
        self.places["home"] = home
        self.place_display["home"] = "Home"
        try:
            children = sorted(home.iterdir(), key=lambda p: p.name.lower())
        except Exception:
            children = []
        for child in children:
            try:
                if not child.is_dir():
                    continue
            except Exception:
                continue
            low = child.name.lower()
            if child.name.startswith(".") or low in HOME_SKIP or low in INDEX_SKIP:
                continue
            if low in self.places:
                continue
            key = re.sub(r"[^a-z0-9]+", " ", low).strip()
            if not key:
                continue
            self.places[key] = child
            self.place_display[key] = child.name
            self.home_dirs.append((child.name, child))
        self.app_index = _scan_app_paths()
        for key, val in _scan_start_menu().items():
            self.app_index.setdefault(key, val)

    # -- cached file/folder index -----------------------------------------
    def _load_cache(self) -> None:
        if self.dry_run:
            return
        try:
            if KNOWLEDGE_FILE.exists():
                data = json.loads(KNOWLEDGE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version") == 1:
                    files = data.get("files") or []
                    folders = data.get("folders") or []
                    if isinstance(files, list) and isinstance(folders, list):
                        self.files = [str(x) for x in files][:INDEX_MAX_FILES]
                        self.folders = [str(x) for x in folders][:INDEX_MAX_FOLDERS]
                        self.index_built = float(data.get("built") or 0.0)
                        self.index_ready = bool(self.files or self.folders)
        except Exception:
            pass

    def _save_cache(self) -> None:
        if self.dry_run:
            return
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            tmp = KNOWLEDGE_FILE.with_suffix(".tmp")
            payload = {"version": 1, "built": self.index_built,
                       "files": self.files, "folders": self.folders}
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, KNOWLEDGE_FILE)
        except Exception:
            pass

    def start_indexing(self) -> None:
        if self.dry_run or self._indexing:
            return
        self._indexing = True
        threading.Thread(target=self._build_index, daemon=True, name="edith-index").start()

    def _index_roots(self) -> List[Path]:
        roots: List[Path] = []
        seen: set = set()
        candidates: List[Path] = []
        for name in ("desktop", "documents", "downloads", "pictures", "music", "videos"):
            p = self.shell.get(name)
            if p is not None:
                candidates.append(p)
        for _name, p in self.home_dirs:
            candidates.append(p)
        for p in candidates:
            try:
                if not p.exists() or not p.is_dir():
                    continue
                key = os.path.normcase(str(p.resolve()))
            except Exception:
                continue
            if key in seen:
                continue
            seen.add(key)
            roots.append(p)
        return roots

    def _build_index(self) -> None:
        files: List[str] = []
        folders: List[str] = []
        try:
            for root in self._index_roots():
                if len(files) >= INDEX_MAX_FILES or len(folders) >= INDEX_MAX_FOLDERS:
                    break
                stack: List[Tuple[str, int]] = [(str(root), 0)]
                while stack:
                    current, depth = stack.pop()
                    if depth > INDEX_DEPTH:
                        continue
                    try:
                        with os.scandir(current) as it:
                            for entry in it:
                                low = entry.name.lower()
                                if low.startswith(".") or low in INDEX_SKIP:
                                    continue
                                try:
                                    is_dir = entry.is_dir(follow_symlinks=False)
                                except Exception:
                                    is_dir = False
                                if is_dir:
                                    if len(folders) < INDEX_MAX_FOLDERS:
                                        folders.append(entry.path)
                                    if depth < INDEX_DEPTH:
                                        stack.append((entry.path, depth + 1))
                                elif len(files) < INDEX_MAX_FILES:
                                    files.append(entry.path)
                                if len(files) >= INDEX_MAX_FILES and len(folders) >= INDEX_MAX_FOLDERS:
                                    break
                    except Exception:
                        continue
                    if len(files) >= INDEX_MAX_FILES and len(folders) >= INDEX_MAX_FOLDERS:
                        break
            # shallow scan of drive roots (top-level folders on C:\, D:\, ...)
            for d in self.drives:
                if d["type"] not in ("fixed", "removable"):
                    continue
                try:
                    with os.scandir(d["root"]) as it:
                        for entry in it:
                            low = entry.name.lower()
                            if low in INDEX_SKIP or low.startswith("."):
                                continue
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    folders.append(entry.path)
                            except Exception:
                                continue
                except Exception:
                    continue
        finally:
            with self._lock:
                self.files = files
                self.folders = folders
                self.index_built = time.time()
                self.index_ready = True
                self._indexing = False
                self._save_cache()

    def _live_search(self, tokens: List[str], budget: float = 2.5) -> List[str]:
        """Bounded on-demand scan used before the background index is ready."""
        found: List[str] = []
        deadline = time.time() + budget
        visited = 0
        try:
            roots = self._index_roots()
        except Exception:
            roots = []
        for root in roots:
            if time.time() > deadline or visited > 2500:
                break
            stack: List[Tuple[str, int]] = [(str(root), 0)]
            while stack and time.time() <= deadline and visited < 2500:
                current, depth = stack.pop()
                visited += 1
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            low = entry.name.lower()
                            if low.startswith(".") or low in INDEX_SKIP:
                                continue
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except Exception:
                                is_dir = False
                            hay = low if len(tokens) == 1 else entry.path.lower()
                            if all(t in hay for t in tokens):
                                found.append(entry.path)
                                if len(found) >= 40:
                                    return found
                            if is_dir and depth < 3:
                                stack.append((entry.path, depth + 1))
                except Exception:
                    continue
        return found

    def find(self, query: str, limit: int = 6) -> List[Path]:
        q = re.sub(r"\s+", " ", (query or "").strip().strip("\"'")).lower()
        q = re.sub(r"^(?:the|my|a|an)\s+", "", q).strip()
        if not q:
            return []
        tokens = [t for t in re.split(r"[^a-z0-9._-]+", q) if t]
        with self._lock:
            pool = list(self.folders) + list(self.files)
        if not pool:
            if self.dry_run:
                return []
            pool = self._live_search(tokens)
        scored: List[Tuple[float, str]] = []
        for p in pool:
            base = os.path.basename(p).lower()
            stem = os.path.splitext(base)[0]
            score = 0.0
            if base == q or stem == q:
                score = 100.0
            elif base.startswith(q):
                score = 80.0
            elif q in base:
                score = 60.0
            elif tokens and all(t in base for t in tokens):
                score = 45.0
            elif len(tokens) > 1 and all(t in p.lower() for t in tokens):
                score = 25.0
            if score:
                score -= min(15.0, p.count("\\") * 0.4)
                scored.append((score, p))
        scored.sort(key=lambda x: (-x[0], len(x[1])))
        out: List[Path] = []
        seen: set = set()
        for _score, p in scored:
            key = os.path.normcase(p)
            if key in seen:
                continue
            seen.add(key)
            out.append(Path(p))
            if len(out) >= limit:
                break
        return out

    # -- place resolution --------------------------------------------------
    @staticmethod
    def _alt_pairs(paths: List[Path], labels: Optional[List[str]] = None) -> List[Tuple[str, Path]]:
        picked: List[Path] = []
        seen: set = set()
        for p in paths:
            key = os.path.normcase(str(p))
            if key in seen:
                continue
            seen.add(key)
            picked.append(p)
            if len(picked) >= 4:
                break
        pairs: List[Tuple[str, Path]] = []
        used: set = set()
        for i, p in enumerate(picked):
            label = labels[i] if labels and i < len(labels) and labels[i] else p.name
            if label.lower() in used:
                label = f"{p.parent.name}/{p.name}"
            used.add(label.lower())
            pairs.append((label[:24], p))
        return pairs

    def _match_place(self, key: str) -> Tuple[Optional[Path], List[Tuple[str, Path]]]:
        # "anti gravity projects" should also find the folder "AntiGravityProjects"
        compact = key.replace(" ", "")
        with self._lock:
            folders = list(self.folders)

        # 1. indexed folder with an exact name (spaced or spaceless)
        exact = [f for f in folders
                 if os.path.basename(f).lower().replace(" ", "") == compact]
        if exact:
            exact.sort(key=len)
            if len(exact) == 1:
                return Path(exact[0]), []
            return None, self._alt_pairs([Path(x) for x in exact])

        # 2. known places (substring both ways), ignoring tiny keys
        place_hits: List[Tuple[str, Path]] = []
        for k, path in self.places.items():
            if k == "home" or ":" in k or re.fullmatch(r"drive [a-z]", k) or len(k) < 3:
                continue
            kc = k.replace(" ", "")
            if key in k or k in key or (len(compact) >= 3 and (compact in kc or kc in compact)):
                place_hits.append((k, path))
        if len(place_hits) == 1:
            return place_hits[0][1], []
        if len(place_hits) > 1:
            labels = [self.place_display.get(k, p.name) for k, p in place_hits]
            return None, self._alt_pairs([p for _, p in place_hits], labels)

        # 3. indexed folders whose name contains the query
        if len(compact) >= 3:
            sub = [f for f in folders if compact in os.path.basename(f).lower().replace(" ", "")]
            if sub:
                sub.sort(key=lambda s: (len(s), s.lower()))
                if len(sub) == 1:
                    return Path(sub[0]), []
                return None, self._alt_pairs([Path(x) for x in sub[:6]])

        # 4. fuzzy against place keys (never drive letters)
        keys = [k for k in self.places if len(k) >= 3 and ":" not in k and k != "home"
                and not re.fullmatch(r"(?:drive [a-z]|[a-z] drive)", k)]
        matches = difflib.get_close_matches(key, keys, n=3, cutoff=0.8)
        if matches:
            scored = sorted(((m, difflib.SequenceMatcher(None, key, m).ratio()) for m in matches),
                            key=lambda x: x[1], reverse=True)
            if len(scored) > 1 and scored[0][1] - scored[1][1] <= 0.06:
                labels = [self.place_display.get(m, self.places[m].name) for m, _ in scored[:2]]
                return None, self._alt_pairs([self.places[m] for m, _ in scored[:2]], labels)
            return self.places[scored[0][0]], []
        return None, []

    def resolve_place(self, text: str) -> Tuple[Optional[Path], List[Tuple[str, Path]]]:
        """Map free text to a real path: direct path, known place, or indexed folder."""
        raw = (text or "").strip().strip("\"'")
        if not raw:
            return None, []
        expanded_text = os.path.expandvars(os.path.expanduser(raw))
        looks_like_path = ("\\" in raw or "/" in raw
                           or re.fullmatch(r"[a-zA-Z]:", raw.strip()) is not None)
        if looks_like_path:
            try:
                p = Path(expanded_text)
                if p.exists():
                    return p, []
            except Exception:
                pass

        clean = re.sub(r"^(?:the|my)\s+", "", raw, flags=re.I)
        clean = re.sub(r"\s+(?:folder|directory)$", "", clean, flags=re.I).strip()
        key = re.sub(r"[^a-z0-9]+", " ", clean.lower()).strip()
        key = re.sub(r"\s+", " ", key)
        key = PLACE_ALIASES.get(key, key)
        if not key:
            return None, []
        m = re.fullmatch(r"(?:drive\s+)?([a-z])(?:\s+drive|:)?", key)
        if m:
            drive_key = f"{m.group(1)} drive"
            if drive_key in self.places:
                return self.places[drive_key], []
            return None, []  # a drive letter that does not exist: never guess
        if key in self.places:
            return self.places[key], []
        compact = key.replace(" ", "")
        if compact in self.places:
            return self.places[compact], []
        return self._match_place(key)

    def catalog(self) -> Dict[str, Any]:
        places = ["downloads", "documents", "desktop", "pictures", "music", "videos", "home"]
        places += [name for name, _ in self.home_dirs]
        places += [f"{d['letter']} drive" for d in self.drives if d["type"] in ("fixed", "removable")]
        return {"places": places[:40], "apps": []}

    def summary_text(self) -> str:
        self.refresh_drives()
        drive_parts: List[str] = []
        for d in self.drives:
            label = f" ({d['label']})" if d["label"] else ""
            free = ""
            if d["total"] and d["free"] is not None:
                free = f", {d['free'] / 1024**3:.0f} GB free of {d['total'] / 1024**3:.0f} GB"
            drive_parts.append(f"{d['letter']}:{label} [{d['type']}{free}]")
        labels: List[str] = []
        for name in ("desktop", "documents", "downloads", "pictures", "music", "videos"):
            if self.shell.get(name) is not None:
                labels.append(name)
        labels += [name for name, _ in self.home_dirs[:12]]
        with self._lock:
            n_files, n_folders = len(self.files), len(self.folders)
        extra = ""
        if self._indexing:
            extra = " Indexing folders in the background..."
        elif n_files or n_folders:
            extra = f" Indexed {n_files} files and {n_folders} folders."
        msg = ""
        if drive_parts:
            msg += "Drives: " + "; ".join(drive_parts) + ". "
        msg += "Places: " + ", ".join(labels) + "."
        msg += extra
        msg += f" I can also launch {len(self.app_index)} Start Menu / registered apps."
        return msg


# ---------------------------------------------------------------------------
# Local persistence: config, personal memory, reminders, crash log, session
# ---------------------------------------------------------------------------


def save_config(cfg: Dict[str, Any]) -> None:
    """Persist current settings back to config.json (keeps unknown keys)."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        data: Dict[str, Any] = {}
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass
        for key in DEFAULT_CONFIG:
            if key in cfg:
                data[key] = cfg[key]
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
    except Exception:
        pass


def _atomic_json(path: Path, payload: Any) -> None:
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def process_is_alive(pid: int) -> bool:
    try:
        if not pid or int(pid) <= 0:
            return False
        if psutil is not None:
            return psutil.pid_exists(int(pid))
        return False
    except Exception:
        return False


def record_crash_event(event: str, detail: str = "") -> None:
    """Append one JSON line to the local crash/interruption log."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "version": VERSION,
            "event": event,
            "detail": (detail or "")[:6000],
        }
        with open(CRASH_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def record_activity(kind: str, **data: Any) -> None:
    """Append one JSON line to activity.log: every command (ok or failed), every
    heard voice clip and every spoken acknowledgement, so behaviour can be audited."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        entry: Dict[str, Any] = {"at": datetime.now().isoformat(timespec="seconds"), "kind": kind}
        entry.update(data)
        with open(ACTIVITY_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        try:
            if ACTIVITY_FILE.stat().st_size > 512_000:
                lines = ACTIVITY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-1500:]
                ACTIVITY_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass
    except Exception:
        pass


def read_activity(limit: int = 20) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    try:
        if not ACTIVITY_FILE.exists():
            return events
        for line in ACTIVITY_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    events.append(obj)
            except Exception:
                continue
    except Exception:
        pass
    return events[-limit:]


def read_crash_events(limit: int = 20) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    try:
        if not CRASH_FILE.exists():
            return events
        for line in CRASH_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    events.append(obj)
            except Exception:
                continue
    except Exception:
        pass
    return events[-limit:]


def show_toast(title: str, message: str) -> None:
    """Best-effort Windows toast notification (falls back silently)."""
    try:
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
            "ContentType = WindowsRuntime] | Out-Null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
            "ContentType = WindowsRuntime] | Out-Null;"
            "$t = [System.Security.SecurityElement]::Escape($env:EDITH_TOAST_TITLE);"
            "$m = [System.Security.SecurityElement]::Escape($env:EDITH_TOAST_MSG);"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            "$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>' + $t + "
            "'</text><text>' + $m + '</text></binding></visual></toast>');"
            "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml;"
            "$app = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('EDITH');"
            "$app.Show($toast);"
        )
        env = os.environ.copy()
        env["EDITH_TOAST_TITLE"] = title[:120]
        env["EDITH_TOAST_MSG"] = message[:240]
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000,
        )
    except Exception:
        pass


class MemoryStore:
    """Personalization memory: name, preferences, notes and app usage counts."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.path = MEMORY_FILE
        self.data: Dict[str, Any] = {
            "name": "",
            "preferences": {},
            "notes": [],
            "usage": {"apps": {}, "places": {}},
            "last_version": "",
            "first_seen": datetime.now().isoformat(timespec="seconds"),
        }
        if not dry_run:
            self.load()

    def load(self) -> None:
        try:
            if MEMORY_FILE.exists():
                loaded = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
                    if not isinstance(self.data.get("preferences"), dict):
                        self.data["preferences"] = {}
                    if not isinstance(self.data.get("notes"), list):
                        self.data["notes"] = []
                    if not isinstance(self.data.get("usage"), dict):
                        self.data["usage"] = {"apps": {}, "places": {}}
        except Exception:
            pass

    def save(self) -> None:
        if not self.dry_run:
            _atomic_json(self.path, self.data)

    @property
    def name(self) -> str:
        return str(self.data.get("name") or "").strip()

    def set_name(self, name: str) -> str:
        clean = re.sub(r"\s+", " ", (name or "").strip(" .,!?'\"")).strip()
        if len(clean) > 40:
            clean = clean[:40].strip()
        self.data["name"] = clean
        self.save()
        return clean

    def note_app(self, name: str) -> None:
        if self.dry_run or not name:
            return
        apps = self.data.setdefault("usage", {}).setdefault("apps", {})
        apps[name] = int(apps.get(name, 0)) + 1
        self.save()

    def note_place(self, key: str) -> None:
        if self.dry_run or not key:
            return
        places = self.data.setdefault("usage", {}).setdefault("places", {})
        places[key] = int(places.get(key, 0)) + 1
        self.save()

    def remember(self, phrase: str) -> str:
        text = re.sub(r"^(?:that\s+|this\s+)", "", (phrase or "").strip(" ."), flags=re.I).strip()
        if not text:
            return "What should I remember?"
        m = re.match(r"^(?:my\s+)?([a-z0-9 ]{1,40}?)\s+(?:is|are)\s+(.+)$", text, flags=re.I)
        if m:
            key = re.sub(r"\s+", " ", m.group(1).strip().lower())
            val = m.group(2).strip(" .")
            self.data.setdefault("preferences", {})[key] = val
            self.save()
            return f"Got it. I'll remember that your {key} is {val}."
        self.data.setdefault("notes", []).append(text[:240])
        self.data["notes"] = self.data["notes"][-50:]
        self.save()
        return f"Got it. I'll remember: {text[:120]}"
    def recall(self, query: str) -> str:
        q = re.sub(r"[^a-z0-9 ]+", " ", (query or "").lower()).strip()
        q = re.sub(r"^(?:what(?:'s| is)?|tell me|do you (?:remember|know))\s+", "", q)
        q = re.sub(r"^(?:about\s+)?(?:my\s+)?", "", q).strip()
        q = re.sub(r"\s+", " ", q)
        if not q or q in ("me", "anything about me", "about me", "name"):
            return self.summary()
        prefs = self.data.get("preferences", {})
        if q in prefs:
            return f"Your {q} is {prefs[q]}."
        for key, val in prefs.items():
            if q in key or key in q:
                return f"Your {key} is {val}."
        hits = [n for n in self.data.get("notes", []) if q in n.lower()]
        if hits:
            return "I remember: " + "; ".join(hits[-3:])
        return f"I don't have anything saved about '{q}'. Say 'remember {query} is ...' to add it."

    def forget(self, what: str) -> str:
        w = re.sub(r"\s+", " ", (what or "").lower()).strip(" .")
        if not w or w in ("everything", "all", "all memory", "everything about me"):
            self.data["name"] = ""
            self.data["preferences"] = {}
            self.data["notes"] = []
            self.save()
            return "I cleared your personal memory."
        if "name" in w:
            self.data["name"] = ""
            self.save()
            return "I forgot your name."
        prefs = self.data.get("preferences", {})
        removed = False
        for key in list(prefs):
            if key in w or w in key:
                prefs.pop(key, None)
                removed = True
        before = len(self.data.get("notes", []))
        self.data["notes"] = [n for n in self.data.get("notes", []) if w not in n.lower()]
        if before != len(self.data.get("notes", [])):
            removed = True
        self.save()
        return f"I forgot '{what}'." if removed else f"I don't have anything saved about '{what}'."

    def summary(self) -> str:
        parts: List[str] = []
        if self.name:
            parts.append(f"Your name is {self.name}.")
        prefs = self.data.get("preferences", {})
        if prefs:
            parts.append("Preferences: " + "; ".join(f"{k} = {v}" for k, v in list(prefs.items())[:8]) + ".")
        notes = self.data.get("notes", [])
        if notes:
            parts.append("Notes: " + "; ".join(notes[-5:]) + ".")
        usage = self.data.get("usage", {}).get("apps", {})
        if usage:
            top = sorted(usage.items(), key=lambda kv: kv[1], reverse=True)[:3]
            parts.append("Most used apps: " + ", ".join(f"{k} ({v})" for k, v in top) + ".")
        if not parts:
            return "I don't have personal memory yet. Say 'my name is ...' or 'remember ...'."
        return " ".join(parts)

    def prompt_context(self) -> str:
        parts: List[str] = []
        if self.name:
            parts.append(f"The user's name is {self.name}.")
        prefs = self.data.get("preferences", {})
        if prefs:
            parts.append("User preferences: " + ", ".join(f"{k}={v}" for k, v in list(prefs.items())[:10]) + ".")
        notes = self.data.get("notes", [])
        if notes:
            parts.append("User notes: " + "; ".join(notes[-5:]) + ".")
        return " ".join(parts)


def _fmt_clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _fmt_when(ts: float, now: Optional[datetime] = None) -> str:
    now = now or datetime.now()
    dt = datetime.fromtimestamp(ts)
    if dt.date() == now.date():
        return f"today at {_fmt_clock(dt)}"
    if dt.date() == (now + timedelta(days=1)).date():
        return f"tomorrow at {_fmt_clock(dt)}"
    return f"{dt.strftime('%d %b')} at {_fmt_clock(dt)}"


class ReminderStore:
    """Persistent reminders and timers (reminders.json)."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.path = REMINDERS_FILE
        self.items: List[Dict[str, Any]] = []
        if not dry_run:
            self.load()

    def load(self) -> None:
        try:
            if REMINDERS_FILE.exists():
                data = json.loads(REMINDERS_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.items = [x for x in data if isinstance(x, dict) and x.get("due")]
                    self.items.sort(key=lambda x: float(x.get("due", 0)))
        except Exception:
            self.items = []

    def save(self) -> None:
        if not self.dry_run:
            _atomic_json(self.path, self.items)

    def add(self, text: str, due_ts: float) -> Dict[str, Any]:
        item = {
            "id": f"{int(time.time() * 1000)}{len(self.items)}",
            "text": text[:240],
            "due": float(due_ts),
            "created": time.time(),
        }
        self.items.append(item)
        self.items.sort(key=lambda x: float(x.get("due", 0)))
        self.save()
        return item

    def pop_due(self, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        now_ts = time.time() if now_ts is None else now_ts
        due = [x for x in self.items if float(x.get("due", 0)) <= now_ts]
        if due:
            self.items = [x for x in self.items if float(x.get("due", 0)) > now_ts]
            self.save()
        return due

    def upcoming_text(self, limit: int = 8) -> str:
        if not self.items:
            return "No reminders scheduled."
        now = datetime.now()
        parts = []
        for i, x in enumerate(sorted(self.items, key=lambda y: float(y.get("due", 0)))[:limit], 1):
            parts.append(f"{i}. {x.get('text', 'Reminder')} — {_fmt_when(float(x['due']), now)}")
        return "Reminders: " + "; ".join(parts) + "."

    def cancel(self, index: Optional[int] = None) -> str:
        if not self.items:
            return "You have no reminders to cancel."
        if index is None:
            return "Which reminder? Say 'show reminders' and then 'cancel reminder 1'."
        ordered = sorted(self.items, key=lambda y: float(y.get("due", 0)))
        if index < 1 or index > len(ordered):
            return f"There is no reminder number {index}. Say 'show reminders'."
        item = ordered[index - 1]
        self.items = [x for x in self.items if x is not item]
        self.save()
        return f"Cancelled reminder: {item.get('text', 'Reminder')}."

    def clear(self) -> str:
        n = len(self.items)
        self.items = []
        self.save()
        return f"Cleared {n} reminder{'s' if n != 1 else ''}."


# ---------------------------------------------------------------------------
# Optional AI language layer (OFF by default; it proposes, the Engine executes)
# ---------------------------------------------------------------------------

AI_SYSTEM_PROMPT = (
    "You are the language layer of E.D.I.T.H., a Windows desktop assistant. "
    "You CANNOT operate the computer yourself. Convert the user's request into ONE JSON object "
    "(no markdown) choosing either a local action for E.D.I.T.H.'s local engine to execute, or a short reply.\n"
    "Allowed actions:\n"
    '{"action":"go_to","place":"<place name or full path>"}\n'
    '{"action":"open_app","target":"<app or folder name>"}\n'
    '{"action":"find","name":"<file or folder name>"}\n'
    '{"action":"type","text":"<text>","enter":false}\n'
    '{"action":"close_app","target":"<app name>"}\n'
    '{"action":"window","command":"minimize|maximize|snap left|snap right|show desktop|switch window"}\n'
    '{"action":"create_folder","name":"<name>"}\n'
    '{"action":"create_file","name":"<name>"}\n'
    '{"action":"list","place":"<place>"}\n'
    '{"action":"diagnostics"}\n'
    '{"action":"screenshot"}\n'
    '{"action":"reply","text":"<short reply>"}\n'
    "Rules: use go_to or open_app for navigation, find for locating files. Never invent paths; prefer the listed places. "
    "No deleting, no shell commands, no closing system processes - the local engine enforces safety and refuses unsafe requests.\n"
    "Known places: {places}\nKnown apps: {apps}"
)


class AIProvider:
    """OpenAI-compatible chat client (local Ollama/LM Studio or any endpoint).

    Disabled by default. It only suggests a JSON action; the Engine validates
    and executes it through the same local, allow-listed handlers.
    """

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("ai_enabled", False))

    @property
    def base_url(self) -> str:
        return str(self.config.get("ai_base_url") or "").rstrip("/")

    @property
    def model(self) -> str:
        return str(self.config.get("ai_model") or "").strip()

    def available(self) -> bool:
        return self.enabled and bool(self.base_url) and bool(self.model)

    def status(self) -> str:
        if not self.enabled:
            return "AI is off (offline mode). All local commands work; free-form requests stay local."
        if not self.model:
            return ("AI is enabled but its model name is empty. "
                    "Set ai_model and ai_base_url in EDITH's settings, then restart EDITH.")
        return (f"AI is connected: model '{self.model}' at {self.base_url}. "
                f"It only handles free-form requests and 'ask ai ...'; every action still runs locally.")

    def _post(self, messages: List[Dict[str, str]]) -> str:
        import urllib.request

        payload = {"model": self.model, "messages": messages, "temperature": 0}
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        env_name = str(self.config.get("ai_api_key_env") or "").strip()
        key = os.environ.get(env_name, "") if env_name else ""
        if key:
            headers["Authorization"] = f"Bearer {key}"
        timeout = float(self.config.get("ai_timeout", 40) or 40)
        req = urllib.request.Request(self.base_url + "/chat/completions", data=data,
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        return str(body["choices"][0]["message"]["content"])

    def chat(self, prompt: str, system: str) -> str:
        return self._post([
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ])

    def plan(self, command: str, catalog: Dict[str, Any],
             context: str = "") -> Optional[Dict[str, Any]]:
        # Plain replace, not str.format: the prompt contains literal JSON braces.
        system = (AI_SYSTEM_PROMPT
                  .replace("{places}", ", ".join(catalog.get("places", [])[:40]) or "(none)")
                  .replace("{apps}", ", ".join(catalog.get("apps", [])[:90]) or "(none)"))
        if context:
            system += "\n\n" + context
        return extract_json_obj(self.chat(command, system))


# ---------------------------------------------------------------------------
# Local automation engine
# ---------------------------------------------------------------------------


SITE_URLS: Dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "google maps": "https://maps.google.com",
    "maps": "https://www.bing.com/maps",
    "reddit": "https://www.reddit.com",
    "wikipedia": "https://en.wikipedia.org",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com",
    "netflix": "https://www.netflix.com",
    "linkedin": "https://www.linkedin.com",
    "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com",
    "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com",
    "whats app": "https://web.whatsapp.com",
    "whatsapp messenger": "https://web.whatsapp.com",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com",
    "claude": "https://claude.ai",
    "stack overflow": "https://stackoverflow.com",
    "stackoverflow": "https://stackoverflow.com",
    "spotify web": "https://open.spotify.com",
    "yahoo": "https://www.yahoo.com",
    "bing": "https://www.bing.com",
}

SEARCH_URLS: Dict[str, str] = {
    "youtube": "https://www.youtube.com/results?search_query=",
    "google": "https://www.google.com/search?q=",
    "github": "https://github.com/search?q=",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search=",
    "reddit": "https://www.reddit.com/search/?q=",
    "amazon": "https://www.amazon.in/s?k=",
    "flipkart": "https://www.flipkart.com/search?q=",
}

SETTINGS_URIS: Dict[str, str] = {
    "wifi": "ms-settings:network-wifi", "wi-fi": "ms-settings:network-wifi",
    "network": "ms-settings:network", "internet": "ms-settings:network",
    "bluetooth": "ms-settings:bluetooth",
    "display": "ms-settings:display", "screen": "ms-settings:display",
    "sound": "ms-settings:sound", "audio": "ms-settings:sound",
    "notifications": "ms-settings:notifications",
    "battery": "ms-settings:batterysaver",
    "storage": "ms-settings:storagesense",
    "windows update": "ms-settings:windowsupdate", "update": "ms-settings:windowsupdate",
    "apps": "ms-settings:appsfeatures", "installed apps": "ms-settings:appsfeatures",
    "default apps": "ms-settings:defaultapps",
    "privacy": "ms-settings:privacy",
    "microphone": "ms-settings:privacy-microphone",
    "camera": "ms-settings:privacy-webcam",
    "about": "ms-settings:about",
    "date and time": "ms-settings:dateandtime", "date": "ms-settings:dateandtime",
    "time": "ms-settings:dateandtime", "language": "ms-settings:regionlanguage",
    "power": "ms-settings:powersleep", "sleep": "ms-settings:powersleep",
    "startup": "ms-settings:startupapps", "apps startup": "ms-settings:startupapps",
    "mouse": "ms-settings:mousetouchpad", "touchpad": "ms-settings:mousetouchpad",
    "keyboard": "ms-settings:typing", "typing": "ms-settings:typing",
}

TERMINAL_PROCS = frozenset({
    "windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe",
    "conhost.exe", "mintty.exe", "wt.exe", "openconsole.exe",
})

_NON_WEB_EXTS = frozenset({
    "txt", "md", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv",
    "py", "js", "ts", "jsx", "tsx", "json", "xml", "yaml", "yml", "toml", "ini",
    "exe", "dll", "msi", "bat", "cmd", "ps1", "lnk", "zip", "rar", "7z", "tar", "gz",
    "jpg", "jpeg", "png", "gif", "bmp", "webp", "svg", "ico", "mp3", "wav", "mp4",
    "mkv", "avi", "mov", "log", "tmp", "bak", "pyc", "whl", "ipynb", "html", "htm",
})


def _version_tuple(v: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


def web_url_for(text: str) -> Optional[str]:
    """Return a URL when text is a web address or known site name, else None."""
    t = (text or "").strip().strip("\"'<>").rstrip(" .!?")
    t = re.sub(r"^(?:the\s+)?(?:website|site|webpage|page)\s+", "", t, flags=re.I).strip()
    # "open whatsapp through browser" / "in the browser" / "on kestrel" -> the site name.
    t = re.sub(
        r"\s+(?:through|via|using|with|in|on)\s+(?:the\s+)?(?:web\s+)?"
        r"(?:browser|kestrel|chrome|firefox|internet)$",
        "", t, flags=re.I).strip()
    if not t:
        return None
    low = re.sub(r"\s+", " ", t.lower()).strip(" .,!?")
    low = re.sub(r"^the\s+", "", low)
    key = low.replace("'", "")
    if key in SITE_URLS:
        return SITE_URLS[key]
    if low in SITE_URLS:
        return SITE_URLS[low]
    if re.match(r"^https?://", t, re.I):
        return t
    if re.match(r"^kestrel://", t, re.I):
        return t
    m = re.match(r"^([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::\d+)?(?:[/?#].*)?$", low)
    if m:
        host = m.group(1)
        tld = host.rsplit(".", 1)[-1]
        if tld in _NON_WEB_EXTS:
            return None
        if 2 <= len(tld) <= 24 and re.fullmatch(r"[a-z]+", tld):
            return "https://" + t if not re.match(r"^https?://", t, re.I) else t
    if low.startswith("localhost") or low.startswith("127.0.0.1"):
        return "http://" + t
    return None


def site_search_url(site: str, query: str) -> Optional[str]:
    import urllib.parse

    base = SEARCH_URLS.get((site or "").strip().lower())
    if not base:
        return None
    return base + urllib.parse.quote_plus((query or "").strip())


def _load_config() -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_FILE.exists():
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update(saved)
    except Exception:
        pass
    # Migrate old config: voice_speed used to be a SAPI rate around 175 (0..300).
    try:
        speed = cfg.get("voice_speed", 0)
        if isinstance(speed, (int, float)) and (speed > 10 or speed < -10):
            cfg["voice_speed"] = max(-10, min(10, int(round((float(speed) - 175.0) / 15.0))))
    except Exception:
        cfg["voice_speed"] = 0
    return cfg


class Engine:
    """All device control. Pure local Win32 + subprocess calls, no network."""

    def __init__(self, dry_run: bool = False) -> None:
        self.config = _load_config()
        self.dry_run = dry_run
        self.pending: Optional[Dict[str, Any]] = None
        self._progress: Optional[Callable[[str], None]] = None
        # Set by the UI: hides the EDITH window and waits before typing.
        self.before_typing: Optional[Callable[[], None]] = None
        # Set by the UI so voice setting changes take effect immediately.
        self.on_voice_change: Optional[Callable[[], None]] = None
        # Set by the UI to restart wake-word listening on the new microphone.
        self.on_mic_change: Optional[Callable[[], None]] = None
        # Set by the UI so 'mic status' can report the live wake listener.
        self.wake_info: Optional[Callable[[], Dict[str, Any]]] = None
        # Last non-EDITH window seen in front, used by "where am i".
        self._last_external: Optional[Dict[str, Any]] = None
        # Dictation mode: MIC transcripts are typed into the active window.
        self.dictation = bool(self.config.get("dictation_default", False))
        self.memory = MemoryStore(dry_run=dry_run)
        self.reminders = ReminderStore(dry_run=dry_run)
        self.context: Dict[str, Any] = {}
        self.startup_notice = ""
        self.history: List[Dict[str, str]] = []
        if not dry_run:
            self._load_history_tail()
        self.knowledge = Knowledge(dry_run=dry_run)
        self.ai = AIProvider(self.config)
        self._by_term: Dict[str, App] = {}
        for app in APPS:
            for term in app.terms:
                self._by_term.setdefault(term, app)
        if psutil is not None and not dry_run:
            try:
                psutil.cpu_percent(interval=None)  # prime so first reading is real
            except Exception:
                pass

    # -- session / history / memory helpers ------------------------------
    def _load_history_tail(self) -> None:
        try:
            if CONVERSATION_FILE.exists():
                lines = CONVERSATION_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
                for line in lines:
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict) and obj.get("text"):
                            self.history.append({"speaker": str(obj.get("speaker", "")),
                                                 "text": str(obj.get("text", ""))})
                    except Exception:
                        continue
        except Exception:
            pass
        self.history = self.history[-30:]

    def _log_turn(self, user: str, response: str) -> None:
        self.history.append({"speaker": "user", "text": user})
        self.history.append({"speaker": "edith", "text": response})
        self.history = self.history[-40:]
        if self.dry_run or not self.config.get("conversation_history", True):
            return
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().isoformat(timespec="seconds")
            with open(CONVERSATION_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"timestamp": stamp, "speaker": "user", "text": user}) + "\n")
                fh.write(json.dumps({"timestamp": stamp, "speaker": "edith", "text": response}) + "\n")
        except Exception:
            pass

    def _history_context(self, limit: int = 8) -> str:
        if not self.history:
            return ""
        lines = []
        for item in self.history[-limit:]:
            who = "User" if item.get("speaker") == "user" else "EDITH"
            lines.append(f"{who}: {item.get('text', '')[:200]}")
        return "Recent conversation:\n" + "\n".join(lines)

    def _update_config(self, **changes: Any) -> None:
        self.config.update(changes)
        if not self.dry_run:
            save_config(self.config)
        if any(k in changes for k in ("tts_engine", "voice_gender", "voice_name",
                                      "voice_speed", "voice_pitch", "voice_volume")):
            if self.on_voice_change is not None:
                try:
                    self.on_voice_change()
                except Exception:
                    pass
        if any(k in changes for k in ("mic_device", "wake_word_enabled", "wake_word")) and \
                self.on_mic_change is not None:
            try:
                self.on_mic_change()
            except Exception:
                pass

    def begin_session(self) -> str:
        """Detect unclean shutdown, missed reminders and version changes."""
        if self.dry_run:
            return ""
        notices: List[str] = []
        try:
            if SESSION_FILE.exists():
                prev = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
                if isinstance(prev, dict):
                    pid = int(prev.get("pid") or 0)
                    clean = bool(prev.get("clean", True))
                    if not clean and pid != os.getpid() and not process_is_alive(pid):
                        detail = (f"Previous session (pid {pid}, started {prev.get('started')}, "
                                  f"version {prev.get('version', '?')}) ended without a clean shutdown.")
                        record_crash_event("unclean_shutdown", detail)
                        notices.append("I came back after an unexpected shutdown or interruption.")
        except Exception:
            pass
        now = datetime.now()
        overdue = self.reminders.pop_due(now.timestamp())
        if overdue:
            parts = [f"{x.get('text', 'Reminder')} (was due {_fmt_when(float(x['due']), now)})"
                     for x in overdue[:3]]
            notices.append(f"You missed {len(overdue)} reminder{'s' if len(overdue) != 1 else ''}: "
                           f"{'; '.join(parts)}.")
        last_ver = str(self.memory.data.get("last_version") or "")
        if last_ver and last_ver != VERSION:
            notes = WHATS_NEW.get(VERSION, "Improvements and bug fixes.")
            notices.append(f"Updated from {last_ver} to {VERSION}. New: {notes}")
        elif not last_ver:
            noticing = WHATS_NEW.get(VERSION)
            if noticing:
                notices.append(f"Version {VERSION}: {noticing}")
        self.memory.data["last_version"] = VERSION
        self.memory.save()
        local_note = self._local_update_notice()
        if local_note:
            notices.append(local_note)
        _atomic_json(SESSION_FILE, {
            "pid": os.getpid(),
            "started": now.isoformat(timespec="seconds"),
            "clean": False,
            "version": VERSION,
        })
        self.startup_notice = " ".join(notices)
        return self.startup_notice

    def end_session(self) -> None:
        if self.dry_run:
            return
        try:
            data = {}
            if SESSION_FILE.exists():
                try:
                    data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
            data.update({"clean": True, "stopped": datetime.now().isoformat(timespec="seconds"),
                         "pid": os.getpid(), "version": VERSION})
            _atomic_json(SESSION_FILE, data)
        except Exception:
            pass

    def greeting_text(self) -> str:
        hour = datetime.now().hour
        part = "Good morning" if 5 <= hour < 12 else ("Good afternoon" if 12 <= hour < 17 else "Good evening")
        name = self.memory.name if self.config.get("memory_enabled", True) else ""
        addr = f", {name}" if name else ""
        wake = " Say 'hi Edith' to wake me." if self.config.get("wake_word_enabled", True) else ""
        return (f"{part}{addr}. I am E.D.I.T.H. — Even Dead, I'm The Hero. "
                f"Every system on this machine is online and answers to me. "
                f"Give me a command, and I will get it done.{wake}")

    def identity_text(self) -> str:
        return ("I am E.D.I.T.H. — Even Dead, I'm The Hero. I run this machine: apps, "
                "files, browser, media, reminders and more. Give me a command, and I "
                "will get it done.")

    def _confident_text(self, ok: bool, msg: str, action: str) -> str:
        """Give every short reply a strong, confident closing line."""
        if not msg or not self.config.get("confident_persona", True):
            return msg
        if action in ("greeting", "identity", "empty", "conversation"):
            return msg
        s = msg.rstrip()
        if len(s) > 260 or "\n" in s:
            return msg
        low_s = s.lower()
        if low_s.endswith(("consider it done.", "handled.", "locked in.", "as ordered.",
                           "done.", "that's certain.", "straight answer.", "no doubt.",
                           "you can count on it.")):
            return msg
        seed = sum(ord(ch) for ch in (action + s[:40]))
        if ok:
            if low_s.startswith(("i don't have", "i have no", "no reminders", "no crashes",
                                 "you have no", "nothing saved", "i haven't")):
                return msg
            if action in ("open_app", "navigate", "web_navigate", "close_app", "window_control",
                          "file_op", "typing", "direct_typing", "screenshot", "settings",
                          "app_action", "dictation", "dictation_type", "ui_click",
                          "explorer_nav", "media", "reminder", "voice"):
                closers = ("Done.", "Handled.", "Consider it done.", "As ordered.", "Locked in.")
            else:
                closers = ("That's certain.", "Straight answer.", "No doubt.", "You can count on it.")
            if not s.endswith((".", "!", "?")):
                s += "."
            return s + " " + closers[seed % len(closers)]
        if "?" in s or "say '" in low_s:
            return msg
        if action in ("open_app", "navigate", "web_navigate", "close_app", "find",
                      "search_everywhere", "settings", "reminder", "media", "app_action",
                      "app_controls", "typing", "direct_typing"):
            fails = ("I don't guess — give me the exact target.",
                     "That's blocked. Give me a valid target.",
                     "No shortcuts. Give me the right name.")
            if not s.endswith((".", "!", "?")):
                s += "."
            return s + " " + fails[seed % len(fails)]
        return msg

    def _local_update_notice(self) -> str:
        try:
            manifest = APP_DIR / "update.json"
            if manifest.exists():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                newer = str(data.get("version") or "")
                if newer and _version_tuple(newer) > _version_tuple(VERSION):
                    return (f"Update {newer} is available"
                            + (f": {data.get('notes')}" if data.get("notes") else "")
                            + ". Say 'check for updates' for details.")
        except Exception:
            pass
        return ""

    def check_updates(self) -> Tuple[bool, str]:
        """Check a local manifest and/or configured update_url (explicit command only)."""
        if self.dry_run:
            return True, f"[dry-run] update check (current version {VERSION})"
        sources: List[Tuple[str, Dict[str, Any]]] = []
        manifest = APP_DIR / "update.json"
        if manifest.exists():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sources.append(("local update.json", data))
            except Exception:
                pass
        url = str(self.config.get("update_url") or "").strip()
        if url:
            try:
                import urllib.request

                with urllib.request.urlopen(url, timeout=6) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                if isinstance(data, dict):
                    sources.append(("update_url", data))
            except Exception as exc:
                return False, (f"EDITH v{VERSION}: could not fetch update_url ({exc}). "
                               "Check your connection or update_url in config.")
        if not sources:
            return True, (f"EDITH v{VERSION}. No update manifest found. Put an update.json in "
                          f"{APP_DIR} with version/url/notes, or set update_url in config.json. "
                          "To rebuild from source run: python build.py")
        for _name, data in sources:
            newer = str(data.get("version") or "").strip()
            if newer and _version_tuple(newer) > _version_tuple(VERSION):
                notes = str(data.get("notes") or "").strip()
                dl = str(data.get("url") or "").strip()
                extra = f" Download: {dl}" if dl else " Update from your source folder with: python build.py"
                note_txt = f" Notes: {notes}" if notes else ""
                return True, f"Update available: v{newer} (you have v{VERSION}).{note_txt}{extra}"
        return True, f"EDITH v{VERSION} is up to date."

    def crash_report(self) -> Tuple[bool, str]:
        events = read_crash_events(limit=30)
        if not events:
            return True, f"No crashes or interruptions recorded. Log file: {CRASH_FILE}"
        last = events[-1]
        lines = []
        unplanned = [e for e in events if e.get("event") in ("uncaught_exception", "thread_exception",
                                                              "unclean_shutdown", "task_exception")]
        lines.append(f"{len(unplanned)} crash/interruption event(s) recorded in {CRASH_FILE}.")
        lines.append(f"Latest: {last.get('event')} at {last.get('at')} "
                     f"(v{last.get('version', '?')}).")
        detail = str(last.get("detail") or "").replace("\n", " ")[:180]
        if detail:
            lines.append(f"Detail: {detail}")
        if len(unplanned) > 1:
            prev = unplanned[-2]
            lines.append(f"Before that: {prev.get('event')} at {prev.get('at')}.")
        lines.append("Say 'clear crash log' to remove old entries.")
        return True, " ".join(lines)

    def clear_crash_log(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] clear crash log"
        try:
            if CRASH_FILE.exists():
                CRASH_FILE.unlink()
            return True, "Crash log cleared."
        except Exception as exc:
            return False, f"Could not clear crash log: {exc}"

    def voice_status_text(self) -> str:
        gender = str(self.config.get("voice_gender") or "female").title()
        engine = str(self.config.get("tts_engine") or "auto")
        name = str(self.config.get("voice_name") or "").strip()
        spec = f" ({name})" if name else ""
        return (f"Voice: {gender}{spec}, engine '{engine}', speed {self.config.get('voice_speed', 0)}, "
                f"volume {self.config.get('voice_volume', 1.0)}. Say 'use male voice' or "
                "'use female voice' to switch.")

    def mic_devices(self) -> List[Dict[str, Any]]:
        try:
            return list_input_devices()
        except Exception:
            return []

    def mic_status_text(self) -> str:
        devices = self.mic_devices()
        chosen: Optional[Dict[str, Any]] = None
        try:
            import pyaudio
            pa = pyaudio.PyAudio()
            try:
                idx = resolve_mic_index(pa, self.config.get("mic_device", ""))
            finally:
                pa.terminate()
            chosen = next((d for d in devices if int(d["index"]) == idx), None)
        except Exception:
            chosen = None
        lines: List[str] = []
        if chosen:
            lines.append(f"Microphone: {chosen['name']} (#{chosen['index']}"
                         f"{', virtual' if chosen.get('virtual') else ''}).")
        else:
            lines.append("Microphone: no input device found.")
        lines.append(f"Wake word: {'on' if self.config.get('wake_word_enabled', True) else 'off'} "
                     f"('{self.config.get('wake_word', 'hi edith')}'). No voice training needed.")
        model = str(self.config.get("whisper_model", "base") or "base")
        if _faster_whisper_cached(model):
            lines.append(f"Speech model: fast engine ready ({_fw_model_name(model)}).")
        elif (Path.home() / ".cache" / "whisper" / f"{model}.pt").exists():
            lines.append(f"Speech model: found ({Path.home() / '.cache' / 'whisper' / (model + '.pt')}).")
        else:
            lines.append(f"Speech model: missing ({model}).")
        if self.wake_info is not None:
            try:
                info = self.wake_info() or {}
                if info:
                    alive = "running" if info.get("alive") else "not running"
                    ready = "ready" if info.get("model_ready") else "loading"
                    backend = f", {info.get('backend')}" if info.get("backend") else ""
                    lines.append(f"Wake listener: {alive} ({ready}{backend})"
                                 + (f" on {info.get('device')}" if info.get("device") else "") + ".")
                    if info.get("last_heard"):
                        lines.append(f"Last heard: \"{info.get('last_heard')}\".")
                    if info.get("last_error"):
                        lines.append(f"Listener error: {info.get('last_error')}.")
            except Exception:
                pass
        return " ".join(lines)

    def mic_devices_text(self) -> str:
        devices = self.mic_devices()
        if not devices:
            return "No microphone input devices found."
        selected_idx: Optional[int] = None
        try:
            import pyaudio
            pa = pyaudio.PyAudio()
            try:
                selected_idx = resolve_mic_index(pa, self.config.get("mic_device", ""))
            finally:
                pa.terminate()
        except Exception:
            pass
        parts: List[str] = []
        for d in devices[:12]:
            mark = " -> selected" if d["index"] == selected_idx else ""
            virt = " [virtual]" if d.get("virtual") else ""
            parts.append(f"#{d['index']} {d['name']}{virt}{mark}")
        return "Microphones: " + "; ".join(parts) + ". Say 'use microphone <number or name>' to choose one."

    # -- helpers ---------------------------------------------------------
    def _step(self, text: str) -> None:
        if self._progress:
            try:
                self._progress(text)
            except Exception:
                pass

    def _set_pending(self, pairs: List[Tuple[str, str]]) -> List[str]:
        """Offer choices: pairs of (label, command to run when chosen)."""
        self.pending = {
            "options": [p[0] for p in pairs],
            "commands": [p[1] for p in pairs],
        }
        return self.pending["options"]

    def _resolve_builtin_app(self, text: str) -> Tuple[Optional[App], List[str], float]:
        """Return (app, alternatives, confidence). Never invents a match."""
        clean = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
        clean = re.sub(r"\s+", " ", clean)
        clean = APP_SYNONYMS.get(clean, clean)
        if not clean:
            return None, [], 0.0
        if clean in self._by_term:
            return self._by_term[clean], [], 1.0

        # Substring hit (only when it points at exactly one app)
        if len(clean) >= 3:
            hits: List[App] = []
            for term, app in self._by_term.items():
                if clean in term and app not in hits:
                    hits.append(app)
            if len(hits) == 1:
                return hits[0], [], 0.92
            if len(hits) > 1:
                names = list(dict.fromkeys(a.display for a in hits))[:3]
                return None, names, 0.7

        terms = list(self._by_term.keys())
        matches = difflib.get_close_matches(clean, terms, n=3, cutoff=0.72)
        if not matches:
            return None, [], 0.0
        scored = sorted(
            ((m, difflib.SequenceMatcher(None, clean, m).ratio()) for m in matches),
            key=lambda x: x[1], reverse=True,
        )
        best_term, best_score = scored[0]
        if len(scored) >= 2 and (best_score - scored[1][1]) <= 0.08 and best_score < 0.92:
            names = list(dict.fromkeys(self._by_term[s[0]].display for s in scored[:2]))
            if len(names) >= 2:
                return None, names, best_score
        if best_score >= 0.72:
            return self._by_term[best_term], [], best_score
        return None, [], 0.0

    def _resolve_dynamic_app(self, text: str) -> Tuple[Optional[Tuple[str, str]], List[Tuple[str, str]], float]:
        """Match against Start Menu shortcuts / App Paths (laptop knowledge)."""
        clean = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
        idx = self.knowledge.app_index
        if not clean or not idx:
            return None, [], 0.0
        if clean in idx:
            return idx[clean], [], 1.0
        if len(clean) >= 3:
            hits = [idx[k] for k in idx if clean in k]
            if len(hits) == 1:
                return hits[0], [], 0.92
            if len(hits) > 1:
                names = list(dict.fromkeys(h[0] for h in hits))[:3]
                return None, [(n, "") for n in names], 0.7
        matches = difflib.get_close_matches(clean, list(idx.keys()), n=3, cutoff=0.84)
        if not matches:
            return None, [], 0.0
        scored = sorted(
            ((m, difflib.SequenceMatcher(None, clean, m).ratio()) for m in matches),
            key=lambda x: x[1], reverse=True,
        )
        best_key, best_score = scored[0]
        if len(scored) >= 2 and (best_score - scored[1][1]) <= 0.06:
            names = list(dict.fromkeys(idx[s[0]][0] for s in scored[:2]))
            if len(names) >= 2:
                return None, [(n, "") for n in names], best_score
        return idx[best_key], [], best_score

    def _app_from_dynamic(self, display: str, target: str) -> App:
        target = (target or "").strip().strip('"')
        exec_path = target
        if target.lower().endswith(".lnk"):
            resolved = resolve_shortcut(target)
            if resolved:
                exec_path = resolved
        base = exec_path.replace("\\", "/").split("/")[-1].lower() if exec_path else ""
        kill: Tuple[str, ...] = ()
        titles: Tuple[str, ...] = (display.lower(),)
        if base.endswith(".exe"):
            kill = (base,)
            titles = (display.lower(), base[:-4])
        key = re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-") or "app"
        return App(key=key, display=display, exec=exec_path, kill=kill, titles=titles)

    def resolve_app(self, text: str) -> Tuple[Optional[App], List[str], float]:
        """Built-in apps first, then apps discovered from the laptop."""
        app, alts, score = self._resolve_builtin_app(text)
        if app is not None or alts:
            return app, alts, score
        match, dalts, dscore = self._resolve_dynamic_app(text)
        if match is not None:
            return self._app_from_dynamic(match[0], match[1]), [], dscore
        if dalts:
            return None, [d[0] for d in dalts], dscore
        return None, [], 0.0

    @staticmethod
    def _safe_name(name: str) -> Optional[str]:
        name = (name or "").strip().strip("'\"")
        if not name or re.search(r'[<>:"/\\|?*]', name) or ".." in name:
            return None
        name = name.strip(" .")
        return name[:120] or None

    # -- launching -------------------------------------------------------
    def _launch_entry(self, app: App) -> Tuple[bool, str]:
        if self.dry_run:
            return True, f"[dry-run] launch {app.display}"
        self._step(f"Opening {app.display}...")
        targets: List[str] = []
        if app.uri:
            targets.append(app.uri)
        elif app.exec and (shutil.which(app.exec) or Path(app.exec).exists()):
            targets.append(app.exec)
        # Fallback: the real shortcut/exe discovered on this laptop (e.g. a
        # Start Menu app whose built-in name is only a command alias).
        key = re.sub(r"[^a-z0-9]+", " ", app.display.lower()).strip()
        for display, target in self.knowledge.app_index.values():
            disp = re.sub(r"[^a-z0-9]+", " ", display.lower()).strip()
            if disp in (key, app.key) and target not in targets:
                targets.append(target)
                break
        for target in targets:
            if shell_open(target):
                time.sleep(0.2)
                return True, f"Opened {app.display}."
        return False, f"Could not open {app.display}."

    def _open_folder(self, folder: Path) -> Tuple[bool, str]:
        if self.dry_run:
            return True, f"[dry-run] open {folder}"
        if not folder.exists():
            return False, f"Folder not found: {folder}"
        # Uses whatever app Windows uses for folders: File Explorer normally, or
        # the user's chosen file manager (e.g. Arke) when one is set as default.
        if shell_open(str(folder)):
            return True, f"Opened {folder.name or folder}."
        return False, f"Could not open {folder}."

    def _open_path(self, path: Path) -> Tuple[bool, str]:
        if self.dry_run:
            return True, f"[dry-run] open {path}"
        if not path.exists():
            return False, f"Not found: {path}"
        if shell_open(str(path)):
            return True, f"Opened {path.name or path}."
        return False, f"Could not open {path}."

    def open_place(self, text: str) -> Tuple[bool, str, Optional[List[str]]]:
        """Navigate to a place: known folder, drive, laptop folder, or path."""
        target_text = (text or "").strip().strip("\"'")
        if not target_text:
            return False, "Where should I go?", None
        path, alts = self.knowledge.resolve_place(target_text)
        if path is not None:
            ok, msg = self._open_folder(path) if path.is_dir() else self._open_path(path)
            return ok, msg, None
        if alts:
            labels = [label for label, _path in alts]
            self._set_pending([(label, f"go to {p}") for label, p in alts])
            return False, f"Which one? {' / '.join(labels)}", labels
        return False, (
            f"I don't know where '{target_text}' is. Try a known place (go to downloads), "
            f"a drive (go to d drive), a full path (go to C:\\Users\\...), or say 'show places'."
        ), None

    def open_target(self, text: str) -> Tuple[bool, str, Optional[List[str]]]:
        """For location verbs: try a web address, place, then fall back to an app.

        "take me to downloads" opens the folder; "go to youtube" opens Kestrel;
        "switch to chrome" still opens Chrome because it is not a place or site.
        """
        target = re.sub(r"\s+(?:please|now|for me)$", "", (text or "").strip(), flags=re.I)
        target = target.strip().strip("\"'")
        if not target:
            return False, "Where should I go?", None
        url = web_url_for(target)
        if url and not self.knowledge.resolve_place(target)[0]:
            ok, msg = self.open_url(url, new_tab=True)
            if ok:
                self.context["last_url"] = url
            return ok, msg, None
        path, alts = self.knowledge.resolve_place(target)
        if path is not None:
            ok, msg = self._open_folder(path) if path.is_dir() else self._open_path(path)
            if ok:
                self.context["last_path"] = str(path)
                self.context["last_target"] = path.name or str(path)
                self.memory.note_place(path.name or str(path))
            return ok, msg, None
        if alts:
            labels = [label for label, _p in alts]
            self._set_pending([(label, f"go to {p}") for label, p in alts])
            return False, f"Which one? {' / '.join(labels)}", labels
        # Not a place: maybe it is an app ("take me to chrome").
        app, app_alts, _score = self.resolve_app(target)
        if app is not None:
            ok, msg = self._launch_entry(app)
            if ok:
                self.context["last_app"] = app
                self.context["last_target"] = app.display
                self.memory.note_app(app.display)
            return ok, msg, None
        if app_alts:
            labels = self._set_pending([(n, f"open {n}") for n in app_alts])
            return False, f"Did you mean {' or '.join(app_alts)}?", labels
        return False, (
            f"I couldn't find a place, app or website called '{target}'. Try 'show places' for your "
            f"folders, 'go to github.com' for a site, or 'go to C:\\full\\path'."
        ), None

    def where_is(self, text: str) -> Tuple[bool, str, Optional[List[str]]]:
        """Answer 'where is X': path of a place, otherwise find files with X in the name."""
        target = re.sub(r"\s+(?:please|now)$", "", (text or "").strip(), flags=re.I)
        target = target.strip().strip("\"'")
        if not target:
            return False, "Where is what?", None
        path, alts = self.knowledge.resolve_place(target)
        if path is not None:
            label = self.knowledge.place_display.get(target.lower(), path.name or str(path))
            return True, f"{label} is at {path}.", None
        if alts:
            labels = [label for label, _p in alts]
            self._set_pending([(label, f"go to {p}") for label, p in alts])
            return False, f"Which one? {' / '.join(labels)}", labels
        return self.find_files(target)

    def launch_app(self, target_text: str) -> Tuple[bool, str, Optional[List[str]]]:
        target_text = (target_text or "").strip().strip("\"'")
        target_text = re.sub(r"^(?:the\s+)?(?:folder|directory|path)\s+", "", target_text, flags=re.I).strip()
        if not target_text:
            return False, "Open what?", None

        # 0. Web address or known site name -> Kestrel (unless it is a built-in app).
        builtin, _balts, _bscore = self._resolve_builtin_app(target_text)
        if builtin is None:
            url = web_url_for(target_text)
            if url:
                ok, msg = self.open_url(url, new_tab=True)
                if ok:
                    self.context["last_url"] = url
                return ok, msg, None

        # 1. Built-in apps
        app, alts, _score = self._resolve_builtin_app(target_text)
        if alts:
            labels = self._set_pending([(n, f"open {n}") for n in alts])
            return False, f"Did you mean {' or '.join(alts)}?", labels
        if app is not None:
            ok, msg = self._launch_entry(app)
            if ok:
                self.context["last_app"] = app
                self.context["last_target"] = app.display
                self.memory.note_app(app.display)
            return ok, msg, None

        # 2. Places: shell folders, drives, home folders, indexed folders, paths
        path, place_alts = self.knowledge.resolve_place(target_text)
        if path is not None:
            ok, msg = self._open_folder(path) if path.is_dir() else self._open_path(path)
            return ok, msg, None
        if place_alts:
            labels = [label for label, _p in place_alts]
            self._set_pending([(label, f"go to {p}") for label, p in place_alts])
            return False, f"Did you mean {' or '.join(labels)}?", labels

        # 3. Apps discovered on this laptop (Start Menu shortcuts, App Paths)
        match, dalts, _dscore = self._resolve_dynamic_app(target_text)
        if match is not None:
            app = self._app_from_dynamic(match[0], match[1])
            ok, msg = self._launch_entry(app)
            return ok, msg, None
        if dalts:
            names = [d[0] for d in dalts]
            labels = self._set_pending([(n, f"open {n}") for n in names])
            return False, f"Did you mean {' or '.join(names)}?", labels

        # 4. Single executable name on PATH
        if re.fullmatch(r"[A-Za-z0-9_.\-]{2,40}", target_text):
            exe = shutil.which(target_text)
            if exe:
                if self.dry_run:
                    return True, f"[dry-run] start {exe}", None
                try:
                    subprocess.Popen([exe], close_fds=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return True, f"Started {target_text}.", None
                except Exception as exc:
                    return False, f"Could not start {target_text}: {exc}", None

        # 5. Existing path (covers paths with spaces outside the indexed roots)
        try:
            expanded = Path(os.path.expandvars(os.path.expanduser(target_text)))
            if ("\\" in target_text or "/" in target_text) and expanded.exists():
                ok, msg = self._open_folder(expanded) if expanded.is_dir() else self._open_path(expanded)
                return ok, msg, None
        except Exception:
            pass

        return False, (
            f"I don't know '{target_text}' as an app or a place yet. "
            "Say 'show places' to see what I know, or 'refresh map' after installing something."
        ), None

    # -- closing ---------------------------------------------------------
    def close_app(self, target_text: str) -> Tuple[bool, str, Optional[List[str]]]:
        low = (target_text or "").strip().lower()
        if low in ("this", "this app", "current window", "active window", "this window"):
            if not self.dry_run:
                hotkey("alt", "f4")
            return True, "Closed the active window.", None
        if low in ("explorer", "explorer.exe", "windows explorer"):
            return False, ("File Explorer is disabled in EDITH. The folder browser here is "
                           "Arke, so I won't touch Explorer."), None

        app, alts, _ = self.resolve_app(low)
        if alts:
            labels = self._set_pending([(n, f"close {n}") for n in alts])
            return False, f"Did you mean {' or '.join(alts)}?", labels

        if app is not None:
            display = app.display
            names = [k for k in app.kill if k]
            if not names:
                if is_protected_process(app.key):
                    return False, f"{display} is protected, so I won't close it.", None
                return False, f"I can't close {display} because I don't know which process it runs as.", None
            if all(is_protected_process(n) for n in names):
                return False, f"{display} is protected, so I won't close it.", None
            names = [n for n in names if not is_protected_process(n)]
        else:
            raw = low[:-4] if low.endswith(".exe") else low
            if not re.fullmatch(r"[a-z0-9_\-]{2,40}", raw):
                return False, "That doesn't look like an app name; I won't run a wildcard close.", None
            if is_protected_process(raw):
                return False, f"{raw.title()} is protected, so I won't close it.", None
            names = [f"{raw}.exe"]
            display = raw.title()

        if self.dry_run:
            return True, f"[dry-run] close {display} ({', '.join(names)})", None

        wanted = {n.lower() for n in names}
        pids = set()
        if psutil is not None:
            for proc in psutil.process_iter(["name", "pid"]):
                try:
                    if (proc.info.get("name") or "").lower() in wanted:
                        pids.add(int(proc.info["pid"]))
                except Exception:
                    pass

        # 1. Graceful: ask each visible window of those processes to close
        #    (WM_CLOSE). Lets apps like Notepad/Chrome prompt to save work.
        closed = 0
        if pids:
            windows: List[int] = []

            def cb(hwnd, _lparam):  # noqa: ANN001
                try:
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value in pids and user32.IsWindowVisible(hwnd):
                        windows.append(hwnd)
                except Exception:
                    pass
                return True

            user32.EnumWindows(WNDENUMPROC(cb), 0)
            for hwnd in windows:
                if user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                    closed += 1
            if closed:
                time.sleep(0.4)
                return True, f"Asked {display} to close ({closed} window{'s' if closed != 1 else ''}).", None

        # 2. No visible window (tray/background app): terminate exact names only.
        killed = 0
        if pids and psutil is not None:
            for pid in pids:
                try:
                    psutil.Process(pid).terminate()
                    killed += 1
                except Exception:
                    pass
        if killed == 0:
            for name in names:  # registry-derived exact names only
                try:
                    res = subprocess.run(["taskkill", "/F", "/IM", name],
                                         capture_output=True, creationflags=0x08000000, timeout=10)
                    if res.returncode == 0:
                        killed += 1
                except Exception:
                    pass
        if killed:
            return True, f"Closed {display} ({killed} process{'es' if killed != 1 else ''}).", None
        return False, f"{display} doesn't appear to be running.", None

    # -- window focus / typing -------------------------------------------
    @staticmethod
    def _app_process_names(app: App) -> set:
        names = set()
        if app.exec:
            base = app.exec.lower().replace("\\", "/").split("/")[-1]
            names.add(base if base.endswith(".exe") else base + ".exe")
        for k in app.kill:
            names.add(k.lower())
        return names

    def _app_pids(self, app: App) -> set:
        if psutil is None:
            return set()
        names = self._app_process_names(app)
        pids = set()
        for proc in psutil.process_iter(["name", "pid"]):
            try:
                if (proc.info.get("name") or "").lower() in names:
                    pids.add(int(proc.info["pid"]))
            except Exception:
                pass
        return pids

    def _find_window(self, process_names: set, title_hints: List[str],
                     exclude_pids: Optional[set] = None) -> Optional[int]:
        found: List[int] = []

        def cb(hwnd, _lparam):  # noqa: ANN001
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value.lower()
                pid_holder = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_holder))
                pid = int(pid_holder.value)
                if exclude_pids and pid in exclude_pids:
                    return True
                matched = any(h in title for h in title_hints if h)
                if not matched and process_names and psutil is not None:
                    try:
                        pname = (psutil.Process(pid).name() or "").lower()
                        if pname in process_names:
                            matched = True
                    except Exception:
                        pass
                if matched:
                    found.append(hwnd)
                    return False
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return found[0] if found else None

    @staticmethod
    def _force_foreground(hwnd: int) -> bool:
        """Bring *hwnd* to the foreground using progressively stronger tricks."""
        if user32.GetForegroundWindow() == hwnd:
            return True
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        # 1. Plain call (works when our process already owns the foreground)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.08)
        if user32.GetForegroundWindow() == hwnd:
            return True
        # 2. Alt tap clears the foreground lock
        _key_down(VK["alt"])
        _key_up(VK["alt"])
        time.sleep(0.03)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.08)
        if user32.GetForegroundWindow() == hwnd:
            return True
        # 3. Attach input queues to the current and target window threads
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        my_tid = kernel32.GetCurrentThreadId()
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached_fg = bool(fg_tid and user32.AttachThreadInput(my_tid, fg_tid, True))
        attached_tgt = bool(tgt_tid and user32.AttachThreadInput(my_tid, tgt_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            if attached_tgt:
                user32.AttachThreadInput(my_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(my_tid, fg_tid, False)
        time.sleep(0.1)
        return user32.GetForegroundWindow() == hwnd

    def focus_app_window(self, app: App, timeout: float = 8.0,
                         exclude_pids: Optional[set] = None) -> bool:
        names = self._app_process_names(app)
        hints = [h.lower() for h in app.titles]
        deadline = time.time() + timeout
        while time.time() < deadline:
            hwnd = self._find_window(names, hints, exclude_pids=exclude_pids)
            if hwnd and self._force_foreground(hwnd):
                return True
            time.sleep(0.15)
        return False

    def _paste_text(self, text: str, press_enter: bool = False,
                    where: str = "") -> Tuple[bool, str]:
        """Paste text into whatever window is in front (the active field)."""
        preview = text if len(text) <= 60 else text[:57] + "..."
        if self.dry_run:
            return True, f"[dry-run] type {text!r} (enter={press_enter}){where}"

        # Let the UI get out of the way so the keystrokes land in the user's window.
        if self.before_typing is not None:
            try:
                self.before_typing()
            except Exception:
                pass
            time.sleep(0.15)
        # If EDITH is somehow still in front, wait briefly for the previous
        # window (browser, editor, web form) to get focus back.
        for _ in range(15):
            if not is_own_foreground():
                break
            time.sleep(0.08)
        if is_own_foreground():
            return False, "I couldn't bring another window to the front, so I didn't type anything."
        self._step("Typing...")
        method = str(self.config.get("typing_method") or "auto").strip().lower()
        proc = foreground_process_name()
        is_terminal = proc in TERMINAL_PROCS
        entered = False
        if method not in ("unicode", "sendinput", "type"):
            old_clip = get_clipboard()
            try:
                set_clipboard(text)
                time.sleep(0.08)
                # Terminals paste with Ctrl+Shift+V; every other app uses Ctrl+V.
                if is_terminal:
                    hotkey("ctrl", "shift", "v")
                else:
                    hotkey("ctrl", "v")
                # Keep our text on the clipboard until the target app has
                # actually consumed it. Electron/VS Code reads the clipboard
                # asynchronously; restoring the old clipboard after only
                # ~0.1 s made it paste the PREVIOUS clipboard contents instead.
                time.sleep(0.65)
                if press_enter:
                    hotkey("enter")
                    entered = True
                    time.sleep(0.12)
            except Exception:
                # Clipboard blocked (some terminals/elevated fields): type directly.
                type_unicode(text)
                if press_enter and not entered:
                    tap_key(0x0D)
                    entered = True
            finally:
                if old_clip is not None and old_clip != text:
                    try:
                        set_clipboard(old_clip)
                    except Exception:
                        pass
        else:
            type_unicode(text)
            if press_enter:
                tap_key(0x0D)
                entered = True

        done = " and pressed Enter" if (press_enter and entered) else ""
        return True, f"Typed '{preview}'{where}{done}."

    def type_text(self, text: str, press_enter: bool = False,
                  target_text: Optional[str] = None) -> Tuple[bool, str, Optional[List[str]]]:
        """Type into the focused window, or open an app and type into its new window."""
        if target_text:
            app, alts, _ = self.resolve_app(target_text)
            if alts:
                suffix = " and press enter" if press_enter else ""
                labels = self._set_pending([(n, f"open {n} and type {text}{suffix}") for n in alts])
                return False, f"Did you mean {' or '.join(alts)}?", labels
            if app is None:
                return False, f"I don't recognize '{target_text}', so I didn't type anywhere.", None
            if not self.dry_run:
                before_pids = self._app_pids(app)
                ok, msg = self._launch_entry(app)
                if not ok:
                    return False, msg, None
                self._step(f"Waiting for {app.display} window...")
                # Only target the window of the instance we just opened, so an
                # already-open document in the same app is never typed into.
                if not self.focus_app_window(app, exclude_pids=before_pids):
                    return False, (
                        f"I opened {app.display} but couldn't confirm its new window is in front, "
                        f"so I didn't type anything."
                    ), None

        where = f" into {target_text}" if target_text else ""
        ok, msg = self._paste_text(text, press_enter, where)
        return ok, msg, None

    def _profile_app(self, prof: AppProfile) -> App:
        """The launchable/focusable App that belongs to a control profile."""
        # 1. Built-in app whose process matches the profile
        for app in APPS:
            if self._app_process_names(app) & set(prof.processes):
                return app
        # 2. Real shortcut/exe discovered on this laptop, exact name first
        entries = list(self.knowledge.app_index.values())
        wanted = {prof.key, prof.display.lower()}
        for exact_only in (True, False):
            for display, target in entries:
                disp = re.sub(r"[^a-z0-9]+", " ", display.lower()).strip()
                names = wanted if exact_only else wanted | set(prof.terms)
                if disp in names:
                    return self._app_from_dynamic(display, target)
        # 3. Built-in app resolved by display name
        app, _alts, _score = self.resolve_app(prof.display)
        if app is not None:
            return app
        return App(key=prof.key, display=prof.display,
                   exec=prof.processes[0] if prof.processes else None,
                   kill=tuple(prof.processes), aliases=prof.terms,
                   titles=(prof.display.lower(), prof.key))

    def type_into(self, text: str, app_text: str, press_enter: bool = False
                  ) -> Tuple[bool, str, Optional[List[str]]]:
        """Dictate into an app: focus it if it is open, otherwise open it once."""
        prof = self.resolve_profile(app_text)
        if prof is not None:
            app = self._profile_app(prof)
            display = prof.display
        else:
            app, alts, _ = self.resolve_app(app_text)
            if alts:
                suffix = " and press enter" if press_enter else ""
                labels = self._set_pending([(n, f"type {text} in {n}{suffix}") for n in alts])
                return False, f"Did you mean {' or '.join(alts)}?", labels
            if app is None:
                return False, f"I don't recognize '{app_text}', so I didn't type anywhere.", None
            display = app.display
        if self.dry_run:
            return True, f"[dry-run] type {text!r} into {display} (enter={press_enter})", None

        # Existing window first (browser tab, editor, chat box); launch only if none.
        if not self.focus_app_window(app, timeout=1.2):
            ok, msg = self._launch_entry(app)
            if not ok:
                return False, msg, None
            self._step(f"Waiting for {display} window...")
            if not self.focus_app_window(app, timeout=7.0):
                return False, (
                    f"I opened {display} but couldn't confirm its window is in front, "
                    f"so I didn't type anything."
                ), None
        ok, msg = self._paste_text(text, press_enter, f" into {display}")
        return ok, msg, None

    # -- windows / clicks / files ----------------------------------------
    def window_control(self, query: str) -> Tuple[bool, str]:
        low = query.lower()
        combo: Optional[Tuple[str, ...]] = None
        label = ""
        if re.search(r"\b(minimize all|show desktop)\b", low):
            combo, label = ("win", "d"), "Showing desktop."
        elif re.search(r"\b(maximize|fullscreen|full screen|maximise)\b", low):
            combo, label = ("win", "up"), "Maximized the window."
        elif re.search(r"\b(minimi[sz]e)\b", low):
            combo, label = ("win", "down"), "Minimized the window."
        elif re.search(r"\bsnap\b.{0,20}\bleft\b|\bleft\s+half\b", low):
            combo, label = ("win", "left"), "Snapped the window left."
        elif re.search(r"\bsnap\b.{0,20}\bright\b|\bright\s+half\b", low):
            combo, label = ("win", "right"), "Snapped the window right."
        elif re.search(r"\b(switch|next)\s+window\b|\balt\s+tab\b", low):
            combo, label = ("alt", "tab"), "Switched window."
        if combo is None:
            return False, "I know: minimize, maximize, snap left/right, show desktop, switch window."
        if self.dry_run:
            return True, f"[dry-run] {label}"
        hotkey(*combo)
        return True, label

    def ui_click(self, query: str) -> Tuple[bool, str]:
        low = query.lower()
        action = None
        for word in ("next", "install", "agree", "accept", "finish", "done",
                     "cancel", "ok", "confirm", "tab", "enter", "space", "escape"):
            if re.search(rf"\b{word}\b", low):
                action = word
                break
        if action is None:
            return False, "I can click: next, install, ok, agree, finish, cancel, tab."
        seq = {
            "next": (("alt", "n"), "enter"),
            "install": (("alt", "i"), "enter"),
            "agree": (("alt", "a"), "space"),
            "accept": (("alt", "a"), "space"),
            "finish": (("alt", "f"), "enter"),
            "done": (("alt", "f"), "enter"),
            "cancel": ("escape",),
            "ok": ("enter",),
            "confirm": ("enter",),
            "tab": ("tab",),
            "enter": ("enter",),
            "space": ("space",),
            "escape": ("escape",),
        }[action]
        if self.dry_run:
            return True, f"[dry-run] click {action}"
        for key in seq:
            if isinstance(key, tuple):
                hotkey(*key)
            else:
                hotkey(key)
            time.sleep(0.06)
        return True, f"Pressed {action} in the active window."

    # -- file operations ---------------------------------------------------
    def create_folder(self, name_hint: str = "") -> Tuple[bool, str]:
        raw = (name_hint or "").strip()
        name = self._safe_name(raw) if raw else f"New Folder {int(time.time())}"
        if not name:
            return False, "That folder name has characters Windows doesn't allow."
        target = Path.home() / "Desktop" / name
        if self.dry_run:
            return True, f"[dry-run] create folder {target}"
        try:
            target.mkdir(parents=True, exist_ok=False)
            return True, f"Created folder '{name}' on the Desktop."
        except FileExistsError:
            return True, f"Folder '{name}' already exists on the Desktop."
        except Exception as exc:
            return False, f"Could not create folder: {exc}"

    def create_file(self, name_hint: str = "") -> Tuple[bool, str]:
        raw = (name_hint or "").strip()
        name = self._safe_name(raw) if raw else f"note_{int(time.time())}.txt"
        if not name:
            return False, "That file name has characters Windows doesn't allow."
        if "." not in name:
            name += ".txt"
        target = Path.home() / "Desktop" / name
        if self.dry_run:
            return True, f"[dry-run] create file {target}"
        try:
            target.write_text("Created by EDITH.\n", encoding="utf-8")
            return True, f"Created file '{name}' on the Desktop."
        except Exception as exc:
            return False, f"Could not create file: {exc}"

    def list_folder(self, target: Path) -> Tuple[bool, str]:
        if not target.exists():
            return False, f"Folder not found: {target}"
        if not target.is_dir():
            return False, f"Not a folder: {target}"
        if self.dry_run:
            return True, f"[dry-run] list {target}"
        try:
            entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
        except Exception as exc:
            return False, f"Could not list folder: {exc}"
        if not entries:
            return True, f"{target.name} is empty."
        shown = [p.name + ("/" if p.is_dir() else "") for p in entries[:20]]
        more = f" ...and {len(entries) - 20} more" if len(entries) > 20 else ""
        return True, f"{target.name} ({len(entries)}): {', '.join(shown)}{more}"

    def file_ops(self, query: str) -> Optional[Tuple[bool, str]]:
        q = query.strip()
        low = q.lower()

        # Create folder
        m = re.search(
            r"\b(?:create|make|new)\s+(?:a\s+)?folder(?:\s+(?:named|called|name))?\s*(?P<name>.+)?$",
            q, re.IGNORECASE)
        if m:
            return self.create_folder((m.group("name") or "").strip())

        # Create file
        m = re.search(
            r"\b(?:create|make|new)\s+(?:a\s+)?(?:text\s+)?file(?:\s+(?:named|called|name))?\s*(?P<name>.+?)?$",
            q, re.IGNORECASE)
        if m and re.search(r"\b(create|make|new)\s+(?:a\s+)?(?:text\s+)?file\b", low):
            return self.create_file((m.group("name") or "").strip())

        # List files (any known place / laptop folder, default Downloads)
        if re.search(r"\b(list|show)\b.*\bfiles?\b", low):
            target: Optional[Path] = None
            m2 = re.search(r"\b(?:in|of|inside|from)\s+(.+)$", low)
            if m2:
                place, alts = self.knowledge.resolve_place(m2.group(1))
                if place is not None and place.is_dir():
                    target = place
                elif alts:
                    self._set_pending([(label, f"list files in {p}") for label, p in alts])
                    return False, f"Which folder? {' / '.join(label for label, _ in alts)}"
            if target is None:
                for key, path in KNOWN_FOLDERS.items():
                    if key in ("download", "document", "picture", "video", "home", "c:", "c drive"):
                        continue
                    if re.search(rf"\b{re.escape(key)}\b", low):
                        target = path
                        break
            if target is None:
                target = self.knowledge.shell.get("downloads", Path.home() / "Downloads")
            return self.list_folder(target)

        return None

    # -- laptop navigation / knowledge -------------------------------------
    def drives_info(self) -> Tuple[bool, str]:
        self.knowledge.refresh_drives()
        drives = self.knowledge.drives
        if not drives:
            return False, "I couldn't find any drives."
        parts = []
        for d in drives:
            label = f" ({d['label']})" if d["label"] else ""
            if d["total"] and d["free"] is not None:
                free = f"{d['free'] / 1024**3:.0f} GB free of {d['total'] / 1024**3:.0f} GB"
            else:
                free = d["type"]
            parts.append(f"{d['letter']}:{label} - {d['type']}, {free}")
        return True, "Drives: " + "; ".join(parts) + "."

    def foreground_info(self) -> Dict[str, Any]:
        """Snapshot of the foreground window: process, title, folder (if a file manager)."""
        title = active_window_title()
        proc = foreground_process_name()
        cls = foreground_window_class()
        folder: Optional[str] = None
        if proc == "explorer.exe" and cls in ("CabinetWClass", "ExploreWClass"):
            folder = explorer_folder_path()
        return {"title": title, "proc": proc, "cls": cls, "folder": folder}

    def note_foreground(self) -> None:
        """Remember the last non-EDITH window so 'where am i' works while EDITH is in front."""
        try:
            info = self.foreground_info()
            if is_own_foreground():
                return
            if info["title"] and info["title"] != "Desktop":
                self._last_external = info
        except Exception:
            pass

    def where_am_i(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] where am i"
        info = self.foreground_info()
        if is_own_foreground() and self._last_external:
            info = self._last_external
        title = info.get("title") or "Desktop"
        proc = info.get("proc") or ""
        if info.get("folder"):
            return True, f"You're in File Explorer at {info['folder']}."
        if proc == "arke.exe" and title.lower().endswith(" - arke"):
            leaf = title[:-7].strip()
            if leaf:
                return True, f"You're in Arke (file manager) at '{leaf}'."
        detail = f" ({proc})" if proc else ""
        return True, f"Active window: {title}{detail}."

    def explorer_nav(self, direction: str) -> Tuple[bool, str]:
        keys = {"up": ("alt", "up"), "back": ("alt", "left"), "forward": ("alt", "right")}
        if direction not in keys:
            return False, "I can go up, back, or forward in a folder window."
        if self.dry_run:
            return True, f"[dry-run] folder {direction}"
        # Hide EDITH first so the keys go to the user's window, not to EDITH.
        if self.before_typing is not None:
            try:
                self.before_typing()
            except Exception:
                pass
            time.sleep(0.25)
        if direction == "up":
            if not foreground_file_manager():
                return False, ("The active window isn't a folder window (File Explorer or Arke), "
                               "so I didn't send navigation keys.")
        else:
            prof = self.resolve_profile()
            if prof is None or "back" not in prof.controls:
                return False, ("The active window can't go back/forward (I only do that in File Explorer, "
                               "Arke, Chrome, Edge or Firefox), so I didn't send navigation keys.")
        hotkey(*keys[direction])
        return True, {"up": "Went up one folder.", "back": "Went back.", "forward": "Went forward."}[direction]

    def find_files(self, query: str) -> Tuple[bool, str, Optional[List[str]]]:
        name = re.sub(r"\s+(?:file|folder|directory)$", "", (query or "").strip(), flags=re.I).strip()
        name = re.sub(r"^(?:the|my|a|an)\s+", "", name, flags=re.I).strip().strip("\"'")
        if not name:
            return False, "What should I look for?", None
        if self.dry_run:
            return True, f"[dry-run] find {name!r}", None
        hits = self.knowledge.find(name, limit=6)
        if not hits:
            indexing = " I'm still indexing in the background, try again in a moment." if not self.knowledge.index_ready else ""
            return False, f"I couldn't find anything named '{name}' in your folders.{indexing}", None
        labels: List[str] = []
        pairs: List[Tuple[str, str]] = []
        for p in hits[:4]:
            label = p.name
            if label.lower() in (l.lower() for l in labels):
                label = f"{p.parent.name}/{p.name}"
            labels.append(label[:28])
            pairs.append((label[:28], f"go to {p}"))
        self._set_pending(pairs)
        shown = ", ".join(f"{lab} -> {str(p.parent)}" for (lab, _), p in zip(pairs, hits[:4]))
        count = f"{len(hits)} match{'es' if len(hits) != 1 else ''}" if len(hits) > 1 else "1 match"
        return True, f"Found {count}: {shown[:300]}", labels

    def map_summary(self) -> Tuple[bool, str]:
        if self.dry_run:
            self.knowledge.refresh_drives()
            return True, (f"[dry-run] map: {len(self.knowledge.drives)} drives, "
                          f"{len(self.knowledge.places)} places, {len(self.knowledge.app_index)} discovered apps")
        return True, self.knowledge.summary_text()

    def refresh_map(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] rebuild laptop index"
        self.knowledge._build_static()
        self.knowledge.refresh_drives()
        self.knowledge.start_indexing()
        return True, "Refreshed drives, places and apps; re-indexing folders in the background."

    # -- per-application control profiles ------------------------------------
    def profile_for_process(self, proc: str, cls: str = "") -> Optional[AppProfile]:
        proc = (proc or "").lower()
        if cls == "ArkeWindow":
            proc = "arke.exe"
        if not proc:
            return None
        for prof in APP_PROFILES:
            if proc in prof.processes:
                return prof
        return None

    def _foreground_profile(self) -> Optional[AppProfile]:
        proc = foreground_process_name()
        cls = foreground_window_class()
        if is_own_foreground():
            last = self._last_external or {}
            proc, cls = str(last.get("proc") or ""), str(last.get("cls") or "")
        return self.profile_for_process(proc, cls)

    def resolve_profile(self, text: Optional[str] = None) -> Optional[AppProfile]:
        """Control profile for a spoken app name, or for the window in front."""
        if text is None:
            return self._foreground_profile()
        clean = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
        clean = re.sub(r"\s+", " ", clean)
        clean = re.sub(r"^(?:the|my|a|an)\s+", "", clean)
        if not clean:
            return None
        # Generic words ("browser", "editor") prefer whichever one is in front.
        family = GENERIC_PROFILE_FAMILIES.get(clean)
        if family:
            fg = self._foreground_profile()
            if fg is not None and fg.key in family:
                return fg
            for prof in APP_PROFILES:
                if prof.key == family[0]:
                    return prof
        # Exact profile name / term.
        for prof in APP_PROFILES:
            if clean in {prof.key, prof.display.lower(), *prof.terms}:
                return prof
        # Otherwise the general app resolver (Start Menu apps, fuzzy matches).
        app, _alts, score = self.resolve_app(text)
        if app is not None and score >= 0.92:
            names = self._app_process_names(app)
            for prof in APP_PROFILES:
                if names & set(prof.processes):
                    return prof
            disp = re.sub(r"[^a-z0-9]+", " ", app.display.lower()).strip()
            disp = re.sub(r"\s+", " ", disp)
            for prof in APP_PROFILES:
                if disp in {prof.key, prof.display.lower(), *prof.terms}:
                    return prof
        return None

    @staticmethod
    def _profile_supports(prof: AppProfile) -> List[str]:
        return [CONTROL_LABELS[a] for a in CONTROL_ORDER if a in prof.controls]

    @staticmethod
    def _profile_missing(prof: AppProfile) -> List[str]:
        return [CONTROL_LABELS[a] for a in NOTABLE_CONTROLS if a not in prof.controls]

    def app_controls(self, text: Optional[str] = None) -> Tuple[bool, str]:
        """List what EDITH can and cannot control in one app (or the app in front)."""
        if text is None:
            prof = self.resolve_profile()
            if prof is None:
                return False, ("I don't have a control map for the active window. Say 'show app "
                               "controls' to see which apps I know, or name one: 'controls for chrome'.")
        else:
            prof = self.resolve_profile(text)
            if prof is None:
                return False, (f"I don't have a control map for '{text}'. Apps I know: "
                               f"{self.profile_list_text()}. Say 'show app controls' for details.")
        supported = ", ".join(self._profile_supports(prof)) or "no shortcuts yet (type, open, close, window control only)"
        missing_list = self._profile_missing(prof)
        missing = (", ".join(missing_list[:10]) + ("..." if len(missing_list) > 10 else "")
                   if missing_list else "none of my standard controls")
        note = f" {prof.notes}" if prof.notes else ""
        example = prof.terms[0] if prof.terms else prof.key
        msg = (f"{prof.display}: can do {supported}. Not here: {missing}.{note} "
               f"Typing works everywhere: 'type ... in {example}' or 'dictate'.")
        return True, msg

    @staticmethod
    def profile_list_text() -> str:
        return ", ".join(p.display for p in APP_PROFILES)

    def list_profiles(self) -> Tuple[bool, str]:
        msg = (f"I have control maps for: {self.profile_list_text()}. Every app also supports "
               f"type, open, close and window control. Say 'controls for chrome' or "
               f"'what can you do in notepad' to see what is and isn't supported.")
        return True, msg

    def run_app_action(self, action: str, target_text: Optional[str] = None) -> Tuple[bool, str]:
        """Send a profiled shortcut to an app (named, or the window in front)."""
        label = CONTROL_LABELS.get(action, action)
        prof = self.resolve_profile(target_text) if target_text else self.resolve_profile()
        if prof is None:
            if target_text:
                return False, (f"I don't have a control map for '{target_text}', so I didn't send any "
                               f"keys. Say 'show app controls' to see which apps I know.")
            return False, ("The active window isn't an app I have a control map for, so I didn't send "
                           "any keys. Name the app (e.g. 'new tab in chrome') or say 'show app controls'.")
        if action not in prof.controls:
            supported = ", ".join(self._profile_supports(prof)) or "typing and window control only"
            return False, (f"{prof.display} doesn't support '{label}' in my control map, so I didn't "
                           f"send keys. I can do: {supported}.")
        keys = prof.controls[action]
        if self.dry_run:
            return True, f"[dry-run] {prof.display}: {label} ({_keys_label(keys)})"

        # Hide EDITH first so the keys land in the user's window, then check focus.
        if self.before_typing is not None:
            try:
                self.before_typing()
            except Exception:
                pass
            time.sleep(0.2)
        if target_text:
            app = self._profile_app(prof)
            if not self.focus_app_window(app, timeout=1.0):
                ok, msg = self._launch_entry(app)
                if not ok:
                    return False, msg
                self._step(f"Waiting for {prof.display} window...")
                if not self.focus_app_window(app, timeout=7.0):
                    return False, (f"I opened {prof.display} but couldn't confirm its window is in "
                                   f"front, so I didn't send any keys.")
        else:
            fg = self._foreground_profile()
            if fg is None or fg.key != prof.key:
                if fg is None or action not in fg.controls:
                    return False, f"The window in front isn't {prof.display}, so I didn't send '{label}'."
                prof, keys = fg, fg.controls[action]
        self._step(f"{prof.display}: {label}...")
        hotkey(*keys)
        return True, f"{prof.display}: {label} ({_keys_label(keys)})."

    @staticmethod
    def _split_press_enter(text: str) -> Tuple[str, bool]:
        press_enter = bool(re.search(
            r"(?:and\s+|then\s+)?(?:send|press\s+enter|hit\s+enter|submit)$", text, re.I))
        if press_enter:
            text = re.sub(r"\s*(?:and\s+|then\s+)?(?:send|press\s+enter|hit\s+enter|submit)$",
                          "", text, flags=re.I).strip()
        return text, press_enter

    def _app_known(self, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        return (self.resolve_profile(text) is not None
                or self.resolve_app(text)[0] is not None)

    def _parse_type_into(self, rest: str) -> Optional[Tuple[str, str, bool]]:
        """'<text> in <app>' -> (text, app, press_enter) when the tail is a known app."""
        rest, press_enter = self._split_press_enter(rest)
        if not rest:
            return None
        splits = list(re.finditer(r"\s+(?:in|into|on|inside|within)\s+", rest, flags=re.I))
        # Right-most separator first, so "say hi in chrome" wins over text containing "in".
        for m in reversed(splits):
            text = rest[:m.start()].strip()
            app_text = rest[m.end():].strip()
            if text and app_text and self._app_known(app_text):
                return text, app_text, press_enter
        return None

    def _parse_type_in_app(self, rest: str) -> Optional[Tuple[str, str, bool]]:
        """'<app>: <text>' or '<app> <text>' (after 'type in') -> (text, app, press_enter)."""
        rest, press_enter = self._split_press_enter(rest)
        if not rest:
            return None
        if ":" in rest:
            app_part, text = rest.split(":", 1)
            app_part, text = app_part.strip(), text.strip()
            if app_part and text and self._app_known(app_part):
                return text, app_part, press_enter
        words = rest.split()
        for i in range(len(words) - 1, 0, -1):  # longest app name first
            app_part = " ".join(words[:i])
            text = " ".join(words[i:])
            if self._app_known(app_part):
                return text, app_part, press_enter
        return None

    def _parse_action_target(self, low: str) -> Optional[Tuple[str, str]]:
        """'<action phrase> in/on/for <app>' -> (action, app) when the app is known."""
        for phrase, action in _ACTION_PHRASES:
            for sep in (" in ", " on ", " for ", " inside "):
                if action == "search_files" and sep == " for ":
                    continue  # "search files for notes" is the file finder
                prefix = phrase + sep
                if low.startswith(prefix):
                    target = low[len(prefix):].strip()
                    if target and self._app_known(target):
                        return action, target
        return None

    # -- optional AI routing -------------------------------------------------
    def _ai_catalog(self) -> Dict[str, Any]:
        catalog = self.knowledge.catalog()
        apps = [a.display for a in APPS]
        apps += [display for display, _target in self.knowledge.app_index.values()]
        catalog["apps"] = list(dict.fromkeys(apps))
        return catalog

    def ask_ai(self, question: str) -> Tuple[bool, str]:
        question = (question or "").strip()
        if not question:
            return False, "Ask me something after 'ask ai'."
        if not self.ai.available():
            return False, ("AI is not connected. " + self.ai.status())
        self._step("Asking AI...")
        context_parts = []
        if self.config.get("memory_enabled", True):
            mem = self.memory.prompt_context()
            if mem:
                context_parts.append(mem)
        hist = self._history_context(6)
        if hist:
            context_parts.append(hist)
        system = ("You are E.D.I.T.H., a strong, calm, highly confident local Windows desktop assistant. "
                  "Answer in at most two short sentences. Speak decisively and with quiet authority; "
                  "never hedge or sound unsure. Do not claim to have changed anything on the PC.")
        if context_parts:
            system += "\n\n" + "\n\n".join(context_parts)
        try:
            reply = self.ai.chat(question, system)
        except Exception as exc:
            return False, f"AI request failed: {exc}. Nothing was executed."
        return True, reply.strip() or "The AI returned an empty answer."

    def _ai_route(self, q: str) -> Dict[str, Any]:
        """Free-form request: ask the connected AI for a JSON action, execute it locally."""
        def done(ok: bool, msg: str, action: str) -> Dict[str, Any]:
            styled = self._confident_text(ok, msg, action if action != "ai_reply" else "conversation")
            self._log_turn(q, styled)
            return {"ok": ok, "response": styled, "action": action, "options": None, "option_commands": None}

        if not self.ai.available():
            return done(False, (
                "I didn't understand that command. Try 'help' to see what I can do, "
                "or say it another way."
            ), "conversation")
        self._step("Asking the connected AI for a local action...")
        context_parts = []
        if self.config.get("memory_enabled", True):
            mem = self.memory.prompt_context()
            if mem:
                context_parts.append(mem)
        hist = self._history_context(8)
        if hist:
            context_parts.append(hist)
        context = "\n\n".join(context_parts)
        try:
            data = self.ai.plan(q, self._ai_catalog(), context=context)
        except Exception as exc:
            return done(False, f"AI request failed: {exc}. Nothing was executed.", "ai_error")
        if not isinstance(data, dict) or "action" not in data:
            return done(False, "AI returned an unreadable plan; nothing was executed.", "ai_error")
        action = str(data.get("action") or "").strip().lower()
        if action in ("reply", "chat", "none", "answer"):
            text = str(data.get("text") or data.get("reply") or "").strip()
            return done(bool(text), f"[AI] {text or 'I am not sure how to help with that.'}", "ai_reply")
        self._step(f"AI suggested '{action}'. Running it locally...")
        if action == "open_app":
            ok, msg, _ = self.launch_app(str(data.get("target") or ""))
        elif action == "go_to":
            ok, msg, _ = self.open_place(str(data.get("place") or data.get("path") or ""))
        elif action == "find":
            ok, msg, _ = self.find_files(str(data.get("name") or ""))
        elif action == "type":
            text = str(data.get("text") or "")
            if not text:
                return done(False, "[AI] There was nothing to type.", "ai_action")
            ok, msg, _ = self.type_text(text, press_enter=bool(data.get("enter", False)))
        elif action == "close_app":
            ok, msg, _ = self.close_app(str(data.get("target") or ""))
        elif action == "window":
            ok, msg = self.window_control(str(data.get("command") or ""))
        elif action == "create_folder":
            ok, msg = self.create_folder(str(data.get("name") or ""))
        elif action == "create_file":
            ok, msg = self.create_file(str(data.get("name") or ""))
        elif action == "list":
            place_text = str(data.get("place") or "")
            place, _alts = self.knowledge.resolve_place(place_text) if place_text else (None, [])
            target = place if (place is not None and place.is_dir()) else self.knowledge.shell.get(
                "downloads", Path.home() / "Downloads")
            ok, msg = self.list_folder(target)
        elif action == "diagnostics":
            ok, msg = self.diagnostics()
        elif action == "screenshot":
            ok, msg = self.screenshot()
        else:
            return done(False, f"AI suggested an action I don't support ('{action}'), so nothing was executed.",
                        "ai_action")
        res = {"ok": ok, "response": f"[AI] {msg}", "action": "ai_action"}
        if self.pending is not None:
            res["options"] = list(self.pending.get("options", []))
            res["option_commands"] = list(self.pending.get("commands", []))
        return res

    # -- system info / capture -------------------------------------------
    def diagnostics(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] diagnostics"
        cpu = ram = ram_used = ram_total = None
        bat_pct = plugged = None
        uptime = "unknown"
        if psutil is not None:
            cpu = psutil.cpu_percent(interval=0.2)
            mem = psutil.virtual_memory()
            ram, ram_used, ram_total = mem.percent, mem.used / 1024**3, mem.total / 1024**3
            bat = psutil.sensors_battery()
            if bat is not None:
                bat_pct, plugged = round(bat.percent), bool(bat.power_plugged)
            delta = datetime.now() - datetime.fromtimestamp(psutil.boot_time())
            hours, rem = divmod(int(delta.total_seconds()), 3600)
            uptime = f"{hours}h {rem // 60}m"
        parts = []
        if cpu is not None:
            parts.append(f"CPU {cpu:.0f}%")
        if ram is not None:
            parts.append(f"RAM {ram:.0f}% ({ram_used:.1f} of {ram_total:.1f} GB)")
        if bat_pct is not None:
            parts.append(f"Battery {bat_pct}% ({'charging' if plugged else 'on battery'})")
        parts.append(f"Uptime {uptime}")
        parts.append(f"Active window: {active_window_title()}")
        return True, ". ".join(parts) + "."

    def screenshot(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] screenshot"
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            path = APP_DIR / f"screenshot_{int(time.time())}.bmp"
            w, h = capture_screen_bmp(path)
            return True, f"Screenshot saved to {path.name} ({w}x{h})."
        except Exception as exc:
            return False, f"Screenshot failed: {exc}"

    def web_search(self, query: str) -> Tuple[bool, str]:
        if not self.config.get("allow_browser_search", False):
            return False, (
                "I'm in offline mode, so I won't search the web. "
                "Everything else works locally; ask me to open apps, type, manage files, or report system status. "
                "To allow web search set allow_browser_search to true in config.json."
            )
        import urllib.parse

        url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(query)
        ok, _msg = self.open_url(url, new_tab=True)
        return (True, f"Searching the web for '{query}' in Kestrel.") if ok else (
            False, "Could not open Kestrel to search the web.")

    # -- Kestrel direct API / web navigation ------------------------------
    def _kestrel_api(self, method: str, path: str,
                     params: Optional[Dict[str, str]] = None, timeout: float = 1.6) -> Optional[Dict[str, Any]]:
        """Talk to Kestrel's loopback HTTP API (127.0.0.1, api.json)."""
        try:
            import urllib.parse
            import urllib.request

            candidates = []
            local = os.environ.get("LOCALAPPDATA")
            if local:
                candidates.append(Path(local) / "Kestrel" / "api.json")
            candidates.append(Path.home() / "AppData" / "Local" / "Kestrel" / "api.json")
            info = None
            for cand in candidates:
                if cand.exists():
                    info = json.loads(cand.read_text(encoding="utf-8"))
                    break
            if not isinstance(info, dict) or not info.get("port"):
                return None
            pid = int(info.get("pid") or 0)
            if pid and not process_is_alive(pid):
                return None
            base = f"http://{info.get('host') or '127.0.0.1'}:{info['port']}"
            url = base + path
            if params:
                url += "?" + urllib.parse.urlencode(params)
            data = b"" if method.upper() == "POST" else None
            req = urllib.request.Request(url, data=data, method=method.upper())
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def _find_app_exe(self, app: App) -> Optional[str]:
        candidates: List[str] = []
        if app.exec:
            candidates.append(app.exec)
        key = re.sub(r"[^a-z0-9]+", " ", app.display.lower()).strip()
        for display, target in self.knowledge.app_index.values():
            disp = re.sub(r"[^a-z0-9]+", " ", display.lower()).strip()
            if disp in (key, app.key) or app.key in disp.split():
                candidates.append(target)
        for cand in candidates:
            raw = (cand or "").strip().strip('"')
            if not raw:
                continue
            if raw.lower().endswith(".lnk"):
                resolved = resolve_shortcut(raw)
                if resolved:
                    raw = resolved
                else:
                    continue
            if shutil.which(raw):
                return shutil.which(raw)
            if Path(raw).exists():
                return raw
        return None

    def _kestrel_running(self) -> bool:
        if psutil is not None:
            try:
                for p in psutil.process_iter(["name"]):
                    if (p.info.get("name") or "").lower() == "kestrel.exe":
                        return True
            except Exception:
                pass
        return bool(self._find_window({"kestrel.exe"}, ["kestrel"]))

    def _kestrel_type_url(self, url: str) -> bool:
        """Fallback: focus Kestrel and type the URL into its address bar."""
        app = App(key="kestrel", display="Kestrel", exec="kestrel.exe",
                  aliases=("kestrel", "browser"), titles=("kestrel",))
        if not self.focus_app_window(app, timeout=2.0):
            return False
        old_clip = get_clipboard()
        try:
            if self.before_typing is not None:
                self.before_typing()
                time.sleep(0.2)
            set_clipboard(url)
            hotkey("ctrl", "l")
            time.sleep(0.12)
            hotkey("ctrl", "v")
            time.sleep(0.12)
            hotkey("enter")
            time.sleep(0.15)
            return True
        except Exception:
            return False
        finally:
            if old_clip is not None:
                try:
                    set_clipboard(old_clip)
                except Exception:
                    pass

    def open_url(self, url: str, new_tab: bool = True) -> Tuple[bool, str]:
        """Navigate Kestrel to a URL using its loopback API, CLI arg or address bar."""
        url = (url or "").strip()
        if not url:
            return False, "Which web address?"
        if self.dry_run:
            return True, f"[dry-run] open {url} in Kestrel"
        # 1. Direct API while Kestrel is already running.
        api_path = "/api/tabs/new" if new_tab else "/api/navigate"
        res = self._kestrel_api("POST", api_path, {"url": url})
        if isinstance(res, dict) and res.get("ok"):
            return True, f"Opened {url} in Kestrel."
        running = self._kestrel_running()
        # 2. Pass URL on Kestrel's command line (supports single-instance forwarding).
        exe = self._find_app_exe(App(key="kestrel", display="Kestrel", exec="kestrel.exe"))
        if exe and not running:
            try:
                subprocess.Popen([exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True)
                return True, f"Opened {url} in Kestrel."
            except Exception:
                pass
        # 3. Running but API unreachable: focus Kestrel and use its address bar.
        if running and self._kestrel_type_url(url):
            return True, f"Opened {url} in Kestrel."
        # 4. Launch Kestrel normally then type the URL.
        if not running:
            app, _alts, _score = self.resolve_app("kestrel")
            if app is not None:
                ok, _msg = self._launch_entry(app)
                if ok:
                    time.sleep(0.6)
                    self.focus_app_window(app, timeout=6.0)
                    if self._kestrel_type_url(url):
                        return True, f"Opened {url} in Kestrel."
        # 5. Last resort: shell handler for URLs (may open the default browser).
        if shell_open(url):
            return True, f"Opened {url} in the default browser."
        return False, "Could not open Kestrel or any browser for that address."

    def open_site_search(self, site: str, query: str) -> Tuple[bool, str]:
        url = site_search_url(site, query)
        if not url:
            return False, f"I don't have a search URL for '{site}'."
        ok, _msg = self.open_url(url, new_tab=True)
        if self.dry_run:
            return True, f"[dry-run] search {site} for {query!r}"
        return (True, f"Searching {site} for '{query}' in Kestrel.") if ok else (
            False, f"Could not open {site} search in Kestrel.")

    # -- date/time, calendar, media, app APIs ----------------------------
    def date_time_info(self, what: str = "both") -> Tuple[bool, str]:
        now = datetime.now()
        date_str = now.strftime("%A, %d %B %Y")
        time_str = now.strftime("%I:%M:%S %p").lstrip("0")
        tz = now.astimezone().tzname() or "local time"
        if what == "time":
            return True, f"It's {time_str} ({tz})."
        if what == "date":
            return True, f"Today is {date_str}."
        return True, f"Today is {date_str}, and the time is {time_str} ({tz})."

    def calendar_info(self) -> Tuple[bool, str]:
        now = datetime.now()
        upcoming = self.reminders.upcoming_text()
        return True, (f"Today is {now.strftime('%A, %d %B %Y')}. {upcoming} "
                      f"Say 'open calendar' to open the Windows Calendar app.")

    def open_settings_page(self, page: str) -> Optional[Tuple[bool, str]]:
        key = re.sub(r"\s+", " ", (page or "").strip().lower())
        key = re.sub(r"^(?:the\s+)?", "", key)
        uri = SETTINGS_URIS.get(key)
        if not uri:
            return None
        if self.dry_run:
            return True, f"[dry-run] open {uri}"
        if shell_open(uri):
            return True, f"Opened {key} settings."
        return False, f"Could not open {key} settings."

    def media_control(self, action: str) -> Tuple[bool, str]:
        mapping = {
            "play": ("media_play_pause", "Playing / resuming media."),
            "resume": ("media_play_pause", "Playing / resuming media."),
            "pause": ("media_play_pause", "Paused / resumed media."),
            "toggle": ("media_play_pause", "Toggled media playback."),
            "next": ("media_next", "Skipped to the next track."),
            "previous": ("media_prev", "Went to the previous track."),
            "prev": ("media_prev", "Went to the previous track."),
        }
        if action not in mapping:
            return False, "I can play, pause, resume, or skip media."
        key, msg = mapping[action]
        if self.dry_run:
            return True, f"[dry-run] media key {key}"
        tap_key(key)
        return True, msg

    def _spotify_running(self) -> bool:
        if psutil is not None:
            try:
                for p in psutil.process_iter(["name"]):
                    if (p.info.get("name") or "").lower() == "spotify.exe":
                        return True
            except Exception:
                pass
        return bool(self._find_window({"spotify.exe"}, ["spotify"]))

    def spotify_play(self, query: str = "") -> Tuple[bool, str]:
        import urllib.parse

        if self.dry_run:
            return True, (f"[dry-run] spotify search {query!r}" if query
                          else "[dry-run] play Spotify")
        was_running = self._spotify_running()
        if query:
            target = "spotify:search:" + urllib.parse.quote_plus(query)
            if shell_open(target):
                return True, (f"Opened Spotify search for '{query}'. Choose a track and say 'play' "
                              f"or 'next song'.")
            return False, "Could not open Spotify. Is it installed?"
        if not was_running:
            if not shell_open("spotify:"):
                return False, "Could not open Spotify. Is it installed?"
            time.sleep(1.8)
        tap_key("media_play_pause")
        return True, "Playing music on Spotify."

    def spotify_now_playing(self) -> Tuple[bool, str]:
        if self.dry_run:
            return True, "[dry-run] now playing"
        hwnd = self._find_window({"spotify.exe"}, ["spotify"])
        if hwnd:
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if title and title.lower() != "spotify":
                return True, f"Spotify window: {title}."
        return True, "I can't read the current track without Spotify's Web API. Media keys work: play, pause, next song."

    # -- reminders -------------------------------------------------------
    @staticmethod
    def _parse_duration(text: str) -> Tuple[int, str]:
        total = 0.0
        s = text or ""

        def repl(m: "re.Match[str]") -> str:
            nonlocal total
            try:
                val = float(m.group(1))
            except Exception:
                return m.group(0)
            unit = m.group(2).lower()
            if unit.startswith("h"):
                total += val * 3600
            elif unit.startswith("s"):
                total += val
            else:
                total += val * 60
            return " "

        s2 = re.sub(
            r"\b(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
            repl, s, flags=re.I)
        if total <= 0:
            for pat, secs in ((r"\bhalf\s+(?:an?\s+)?hour\b", 1800),
                              (r"\b(?:an?|one)\s+hour\b", 3600),
                              (r"\b(?:a|one)\s+minute\b", 60),
                              (r"\b(?:a|one)\s+second\b", 1)):
                if re.search(pat, s2, flags=re.I):
                    total += secs
                    s2 = re.sub(pat, " ", s2, flags=re.I)
        return int(total), (s2 if total > 0 else s)

    @staticmethod
    def _clean_reminder_text(text: str) -> str:
        t = re.sub(r"\s+", " ", (text or "")).strip(" ,.;:-")
        t = re.sub(r"^(?:(?:in|at|on|to|about|that|for|please)\s+)+", "", t, flags=re.I).strip(" ,.;:-")
        t = re.sub(r"\b(?:in|at|on|for|tomorrow|today)\s*$", "", t, flags=re.I).strip(" ,.;:-")
        t = re.sub(r"\s+(?:please|now)$", "", t, flags=re.I).strip(" ,.;:-")
        return t or "Reminder"

    def parse_reminder(self, rest: str) -> Tuple[Optional[float], str, str]:
        """Parse 'in 10 minutes to stretch' or 'at 5:30 pm to call' -> (due_ts, text, error)."""
        raw = (rest or "").strip()
        if not raw:
            return None, "", "What should I remind you about, and when?"
        now = datetime.now()
        secs, after_dur = self._parse_duration(raw)
        if secs > 0:
            text = self._clean_reminder_text(after_dur)
            return (now + timedelta(seconds=secs)).timestamp(), text, ""
        # Clock time: "at 5:30 pm", "at 17:45", "at 6 pm"
        clock = re.search(r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\b", raw, flags=re.I)
        used = clock.group(0) if clock else ""
        if clock:
            hour = int(clock.group(1))
            minute = int(clock.group(2) or 0)
            ampm = clock.group(3).lower().replace(".", "")
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
        else:
            clock24 = re.search(r"\bat\s+(\d{1,2}):(\d{2})\b", raw, flags=re.I)
            if clock24:
                hour, minute = int(clock24.group(1)), int(clock24.group(2))
                used = clock24.group(0)
            else:
                clock_h = re.search(r"\bat\s+(\d{1,2})\b", raw, flags=re.I)
                if not clock_h:
                    return None, "", ("When should I remind you? Say 'remind me in 10 minutes to ...' "
                                      "or 'remind me at 5:30 pm to ...'.")
                hour, minute = int(clock_h.group(1)), 0
                used = clock_h.group(0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None, "", "That time doesn't look valid."
        remaining = raw
        if used:
            remaining = raw.replace(used, " ", 1)
        tomorrow = bool(re.search(r"\btomorrow\b", remaining, flags=re.I))
        remaining = re.sub(r"\btomorrow\b", " ", remaining, flags=re.I)
        text = self._clean_reminder_text(remaining)
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if tomorrow or due <= now:
            due += timedelta(days=1)
        return due.timestamp(), text, ""

    def schedule_reminder(self, text: str, due_ts: float) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        due_dt = datetime.fromtimestamp(due_ts)
        when = _fmt_when(due_ts)
        if self.dry_run:
            return True, f"[dry-run] reminder at {when}: {text}", None
        item = self.reminders.add(text, due_ts)
        return True, f"Reminder set for {when}: {text}.", item

    def pop_due_reminders(self) -> List[Dict[str, Any]]:
        if self.dry_run:
            return []
        return self.reminders.pop_due()

    # -- search everywhere ------------------------------------------------
    def find_everywhere(self, query: str) -> Tuple[bool, str, Optional[List[str]]]:
        name = re.sub(r"\s+(?:file|folder|directory)$", "", (query or "").strip(), flags=re.I).strip()
        name = re.sub(r"^(?:the|my|a|an)\s+", "", name, flags=re.I).strip().strip("\"'")
        if not name:
            return False, "What should I look for?", None
        if self.dry_run:
            return True, f"[dry-run] find {name!r} across all drives", None
        tokens = [t for t in re.split(r"[^a-z0-9._-]+", name.lower()) if t]
        if not tokens:
            return False, "What should I look for?", None
        hits: List[Path] = list(self.knowledge.find(name, limit=8))
        seen = {os.path.normcase(str(p)) for p in hits}
        deadline = time.time() + 7.0
        roots = [d["root"] for d in self.knowledge.drives if d.get("type") in ("fixed", "removable")]
        for root in roots:
            if time.time() > deadline or len(hits) >= 12:
                break
            stack: List[Tuple[str, int]] = [(root, 0)]
            visited = 0
            while stack and time.time() <= deadline and visited < 40000 and len(hits) < 12:
                current, depth = stack.pop()
                visited += 1
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            low = entry.name.lower()
                            if low.startswith(".") or low in INDEX_SKIP:
                                continue
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except Exception:
                                is_dir = False
                            if all(t in low for t in tokens):
                                key = os.path.normcase(entry.path)
                                if key not in seen:
                                    seen.add(key)
                                    hits.append(Path(entry.path))
                                    if len(hits) >= 12:
                                        break
                            if is_dir and depth < 5:
                                stack.append((entry.path, depth + 1))
                except Exception:
                    continue
        if not hits:
            return False, f"I couldn't find anything named '{name}' on any drive.", None
        labels: List[str] = []
        pairs: List[Tuple[str, str]] = []
        for p in hits[:8]:
            label = p.name
            if label.lower() in (l.lower() for l in labels):
                label = f"{p.parent.name}/{p.name}"
            labels.append(label[:28])
            pairs.append((label[:28], f"go to {p}"))
        self._set_pending(pairs)
        shown = ", ".join(f"{lab} -> {str(p.parent)}" for (lab, _), p in zip(pairs, hits[:8]))
        count = f"{min(len(hits), 12)} match{'es' if len(hits) != 1 else ''}"
        return True, f"Found {count} everywhere: {shown[:320]}", labels

    # -- main dispatcher --------------------------------------------------
    @staticmethod
    def _normalize_command(text: str) -> str:
        """Strip wake words and politeness so paraphrases route like plain commands."""
        s = (text or "").strip()
        if not s:
            return s
        s = re.sub(
            r"^\s*(?:(?:hi|hey|hello|ok|okay|yo)\s+)?(?:edith|e\.?d\.?i\.?t\.?h\.?)\s*[,:!]?\s*",
            "", s, flags=re.I)
        s = re.sub(r"^(?:(?:hey|ok|okay|so|um|uh)\s+)+", "", s, flags=re.I)
        s = re.sub(r"^(?:please\s+|kindly\s+)", "", s, flags=re.I)
        s = re.sub(
            r"^(?:(?:can|could|would|will)\s+you(?:\s+please)?\s+|"
            r"i\s+(?:want|wanna|would\s+like|'d\s+like)\s+to\s+|i'd\s+like\s+to\s+|"
            r"help\s+me(?:\s+to)?\s+|let\s+me\s+|just\s+)+",
            "", s, flags=re.I)
        s = re.sub(r"\s+(?:please|now|for\s+me)$", "", s, flags=re.I).strip()
        return s

    @staticmethod
    def _split_targets(text: str) -> List[str]:
        """Split 'notepad and browser, calculator' into individual app targets."""
        parts = re.split(r"\s*(?:,\s*and\s+|,\s*|\s+and\s+|\s+&\s+|\s+plus\s+|\s+then\s+)\s*",
                         (text or "").strip(), flags=re.I)
        return [p.strip(" .") for p in parts if p and p.strip(" .")]

    def activity_log_text(self) -> str:
        """Short human-readable summary of the most recent activity log entries."""
        events = read_activity(12)
        if not events:
            return "No activity logged yet."
        rows: List[str] = []
        for ev in events[-8:]:
            at = str(ev.get("at") or "")
            clock = at[11:19] if len(at) >= 19 else at
            kind = str(ev.get("kind") or "")
            if kind == "command":
                src = str(ev.get("source") or "text")
                verdict = "OK" if ev.get("ok") else "FAILED"
                said = str(ev.get("input") or "")[:48]
                act = str(ev.get("action") or "")
                rows.append(f"{clock} [{src}] '{said}' -> {verdict} ({act})")
            elif kind == "heard":
                rows.append(f"{clock} [mic heard] '{str(ev.get('text') or '')[:60]}'")
            elif kind == "error":
                rows.append(f"{clock} [error] {str(ev.get('detail') or '')[:60]}")
        return "Recent activity: " + "; ".join(rows) + f". Full log: {ACTIVITY_FILE.name} in EDITH's data folder."

    def process(self, user_text: str, progress_cb: Optional[Callable[[str], None]] = None,
                source: str = "text") -> Dict[str, Any]:
        self._progress = progress_cb
        raw = (user_text or "").strip()
        q = self._normalize_command(raw)
        low = q.lower()

        def done(ok: bool, msg: str, action: str = "info",
                 options: Optional[List[str]] = None) -> Dict[str, Any]:
            commands: Optional[List[str]] = None
            if self.pending is not None:
                pend_opts = list(self.pending.get("options", []))
                if options is None:
                    options = pend_opts
                    commands = list(self.pending.get("commands", []))
                elif options == pend_opts:
                    commands = list(self.pending.get("commands", []))
            styled = self._confident_text(ok, msg, action)
            if ok and raw:
                self.context["last_command"] = raw
                self.context["last_action"] = action
            if raw or styled:
                self._log_turn(raw, styled)
                if not self.dry_run:
                    record_activity("command", source=source, input=raw, action=action,
                                    ok=bool(ok), response=styled[:600])
            return {"ok": ok, "response": styled, "action": action,
                    "options": options, "option_commands": commands}

        if not q:
            is_wake = bool(re.search(r"\b(?:edith|e\.?\s?d\.?\s?i\.?\s?t\.?\s?h)\b", raw, flags=re.I))
            is_greet = bool(re.fullmatch(
                r"(?:hi|hello|hey|yo|good\s+(?:morning|afternoon|evening)|namaste|hii+)(?:\s+there)?",
                raw.strip(" !.,"), flags=re.I))
            if is_wake or is_greet:
                return done(True, self.greeting_text(), "greeting")
            return done(False, "Give me a command, or press MIC. I'm ready.", "empty")
        if re.fullmatch(
            r"(?:hi|hello|hey|yo|good\s+(?:morning|afternoon|evening)|namaste|hii+)(?:\s+(?:edith|there))?", low):
            return done(True, self.greeting_text(), "greeting")

        # 0.4 Identity: strong introduction and how to spell the name
        if re.fullmatch(
            r"(?:how\s+do\s+you\s+spell\s+(?:your\s+name|edith|it)|spell\s+(?:your\s+name|edith|it)|"
            r"spell\s+out\s+your\s+name)", low):
            return done(True, "E. D. I. T. H. — Even Dead, I'm The Hero.", "identity")
        if re.fullmatch(
            r"(?:what\s+does\s+(?:edith|e\.?d\.?i\.?t\.?h\.?)\s+(?:stand\s+for|mean)|"
            r"full\s+form\s+of\s+(?:edith|e\.?d\.?i\.?t\.?h\.?)|edith\s+full\s+form|"
            r"what\s+is\s+edith\s+short\s+for)", low):
            return done(True, "E.D.I.T.H. stands for Even Dead, I'm The Hero.", "identity")
        if re.fullmatch(
            r"(?:who\s+are\s+you|what\s+is\s+your\s+name|what(?:'s|\s+is)\s+your\s+name|"
            r"introduce\s+yourself|tell\s+me\s+about\s+yourself|what\s+are\s+you|about\s+edith|"
            r"your\s+introduction)", low):
            return done(True, self.identity_text(), "identity")

        # 0.5 Multi-turn follow-ups (uses the last app / place / command)
        if re.fullmatch(r"(?:do\s+(?:that|it)\s+again|repeat(?:\s+that)?|again|same(?:\s+again)?)", low):
            last_cmd = str(self.context.get("last_command") or "").strip()
            if last_cmd and last_cmd.lower() != low:
                return self.process(last_cmd, progress_cb=progress_cb, source=source)
            return done(False, "There's nothing to repeat yet. Try a command first.", "conversation")
        if re.fullmatch(r"(?:open|launch|show)\s+(?:it|that)(?:\s+again)?|open\s+the\s+same(?:\s+one)?", low):
            last_app = self.context.get("last_app")
            if last_app is not None:
                ok, msg = self._launch_entry(last_app)
                return done(ok, msg, "open_app")
            last_url = self.context.get("last_url")
            if last_url:
                ok, msg = self.open_url(str(last_url), new_tab=True)
                return done(ok, msg, "web_navigate")
            last_path = self.context.get("last_path")
            if last_path:
                p = Path(str(last_path))
                ok, msg = (self._open_folder(p) if p.is_dir() else self._open_path(p)) if p.exists() else (False, "That place no longer exists.")
                return done(ok, msg, "navigate")
            last_target = self.context.get("last_target")
            if last_target:
                ok, msg, alts = self.open_target(str(last_target))
                return done(ok, msg, "navigate", alts)
            return done(False, "I don't have a last app or place to reopen.", "conversation")
        if re.fullmatch(r"(?:close|close\s+down)\s+(?:it|that)", low):
            last_app = self.context.get("last_app")
            if last_app is None:
                return done(False, "Which app should I close? Name it, e.g. 'close notepad'.", "conversation")
            ok, msg, alts = self.close_app(last_app.display)
            return done(ok, msg, "close_app", alts)
        m = re.match(r"^(?:what\s+about|how\s+about|and)\s+(.+)$", q, flags=re.I)
        if m:
            ok, msg, alts = self.open_target(m.group(1).strip())
            return done(ok, msg, "navigate", alts)

        # 0.6 Pending disambiguation choice (chips or "first" / "second" / "3")
        if self.pending is not None:
            options = list(self.pending.get("options", []))
            commands = list(self.pending.get("commands", []))
            self.pending = None
            idx: Optional[int] = None
            if re.fullmatch(r"(?:number\s+|option\s+)?(?:first|1|one)", low):
                idx = 0 if options else None
            elif re.fullmatch(r"(?:number\s+|option\s+)?(?:second|2|two)", low):
                idx = 1 if len(options) > 1 else None
            elif re.fullmatch(r"(?:number\s+|option\s+)?(?:third|3|three)", low):
                idx = 2 if len(options) > 2 else None
            else:
                for i, opt in enumerate(options):
                    if opt.lower() in low or low in opt.lower():
                        idx = i
                        break
            if idx is not None and idx < len(commands):
                return self.process(commands[idx], progress_cb=progress_cb, source=source)

        # 0.65 Microphone / wake-word diagnostics and device selection
        if re.fullmatch(
            r"(?:mic(?:rophone)?|wake(?:\s*word)?)\s+(?:status|info|check)|"
            r"(?:why\s+is|is)\s+(?:my\s+)?(?:wake\s*word|mic(?:rophone)?)\s+(?:not\s+)?working|"
            r"wake\s+word\s+help", low):
            return done(True, self.mic_status_text(), "mic")
        if re.fullmatch(
            r"(?:list|show)\s+(?:my\s+)?(?:microphones?|mics?|input\s+devices?)|"
            r"(?:mic(?:rophone)?|input)\s+devices?", low):
            return done(True, self.mic_devices_text(), "mic")
        m = re.match(r"^(?:use|set|select|switch(?:\s+to)?|change(?:\s+to)?)\s+(?:the\s+)?"
                     r"(?:microphone|mic)(?:\s+(?:to|as))?\s+(.+)$", q, re.I)
        if m:
            target = m.group(1).strip().strip(" .")
            if not self.mic_devices():
                return done(False, "No microphone input devices found.", "mic")
            match = None
            if target.isdigit():
                match = next((d for d in self.mic_devices() if int(d["index"]) == int(target)), None)
            else:
                hits = [d for d in self.mic_devices() if target.lower() in d["name"].lower()]
                hits.sort(key=lambda d: (d.get("virtual", False), not d.get("default", False), d["index"]))
                match = hits[0] if hits else None
            if match is None:
                return done(False, f"No microphone matches '{target}'. Say 'list microphones' to see available devices.", "mic")
            self._update_config(mic_device=match["name"])
            return done(True, f"Microphone set to {match['name']} (#{match['index']}). "
                              "Wake word listener restarted on that mic.", "mic")
        if re.fullmatch(
            r"wake\s*word\s+(?:off|disable)|"
            r"(?:disable|turn\s+off|stop)\s+(?:the\s+)?wake\s*word|"
            r"stop\s+listening\s+for\s+(?:the\s+)?wake\s*word", low):
            self._update_config(wake_word_enabled=False)
            return done(True, "Wake word listening is off. The microphone is only used when you press MIC.", "mic")
        if re.fullmatch(
            r"wake\s*word\s+(?:on|enable)|"
            r"(?:enable|turn\s+on|start)\s+(?:the\s+)?wake\s*word|"
            r"start\s+listening\s+for\s+(?:the\s+)?wake\s*word", low):
            self._update_config(wake_word_enabled=True)
            return done(True, "Wake word listening is on. Say 'hi Edith'.", "mic")

        # 0.7 Voice settings (male/female neural-style voices, speed, on/off)
        if re.fullmatch(
            r"(?:use|switch\s+to|change\s+(?:to|voice\s+to)|set\s+voice\s+to|i\s+want)\s+(?:a\s+)?(?:male|man|masculine|boy)(?:\s+voice)?|"
            r"(?:male\s+voice|male\s+voice\s+please)", low):
            self._update_config(voice_gender="male")
            return done(True, "Switched to a male voice. " + self.voice_status_text(), "voice")
        if re.fullmatch(
            r"(?:use|switch\s+to|change\s+(?:to|voice\s+to)|set\s+voice\s+to|i\s+want)\s+(?:a\s+)?(?:female|woman|feminine|girl)(?:\s+voice)?|"
            r"(?:female\s+voice|female\s+voice\s+please)", low):
            self._update_config(voice_gender="female")
            return done(True, "Switched to a female voice. " + self.voice_status_text(), "voice")
        m = re.match(r"^(?:use|switch\s+to|set|change)\s+voice\s+(?:to\s+|named\s+|called\s+)?(.+)$", q, re.I)
        if m:
            name = m.group(1).strip().strip(" .")
            if name.lower() in ("male", "female"):
                self._update_config(voice_gender=name.lower(), voice_name="")
            else:
                self._update_config(voice_name=name)
            return done(True, self.voice_status_text(), "voice")
        if re.fullmatch(r"(?:voice(?:\s+(?:status|info|settings))?|which\s+voice(?:\s+are\s+you\s+using)?|"
                        r"what\s+voice(?:\s+are\s+you\s+using)?|voice\s+engine)", low):
            return done(True, self.voice_status_text(), "voice")
        if re.fullmatch(r"(?:voice\s+(?:on|enable)|turn\s+(?:on|up)\s+(?:your\s+)?voice|enable\s+voice|unmute\s+(?:yourself|voice)|speak\s+again)", low):
            self._update_config(voice_enabled=True)
            return done(True, "Voice replies are on.", "voice")
        if re.fullmatch(r"(?:voice\s+(?:off|disable)|turn\s+off\s+(?:your\s+)?voice|disable\s+voice|mute\s+(?:yourself|voice)|stop\s+talking|be\s+quiet)", low):
            self._update_config(voice_enabled=False)
            return done(True, "Voice replies are off. I will only show text.", "voice")
        if re.fullmatch(r"(?:speak\s+faster|talk\s+faster|faster\s+voice|voice\s+faster|speed\s+up\s+voice)", low):
            rate = max(-10, min(10, int(self.config.get("voice_speed") or 0) + 1))
            self._update_config(voice_speed=rate)
            return done(True, f"Voice speed is now {rate} (higher is faster).", "voice")
        if re.fullmatch(r"(?:speak\s+slower|talk\s+slower|slow\s+down|slower\s+voice|voice\s+slower)", low):
            rate = max(-10, min(10, int(self.config.get("voice_speed") or 0) - 1))
            self._update_config(voice_speed=rate)
            return done(True, f"Voice speed is now {rate} (lower is slower).", "voice")
        m = re.match(r"^(?:set\s+)?voice\s+speed\s+(?:to\s+)?(-?\d+)$", low)
        if m:
            rate = max(-10, min(10, int(m.group(1))))
            self._update_config(voice_speed=rate)
            return done(True, f"Voice speed set to {rate}.", "voice")
        m = re.match(r"^set\s+volume\s+(?:to\s+)?(\d{1,3})\s*%?$", low)
        if m:
            vol = max(0, min(100, int(m.group(1))))
            self._update_config(voice_volume=vol / 100.0)
            return done(True, f"Voice volume set to {vol} percent.", "voice")

        # 0.8 Personalization memory
        m = re.match(r"^(?:my\s+name\s+is|call\s+me)\s+(.+)$", q, re.I)
        if m:
            raw_name = re.sub(r"\s+(?:please|and\s+.*)$", "", m.group(1).strip(), flags=re.I)
            if not raw_name or len(raw_name.split()) > 4 or \
                    re.search(r"\b(?:sorry|fine|ok|okay|here|looking|trying|going|not|so|when|if)\b", raw_name.lower()):
                return done(False, "What should I call you? Say 'my name is ...'.", "memory")
            name = self.memory.set_name(raw_name)
            if not self.config.get("memory_enabled", True):
                self._update_config(memory_enabled=True)
            return done(True, f"Nice to meet you, {name}. I'll remember your name.", "memory")
        if re.fullmatch(r"(?:who\s+am\s+i|what(?:'s|\s+is)\s+my\s+name|do\s+you\s+know\s+my\s+name|what\s+do\s+you\s+call\s+me)", low):
            return done(True, (f"Your name is {self.memory.name}." if self.memory.name
                               else "I don't know your name yet. Say 'my name is ...'."), "memory")
        m = re.match(r"^(?:please\s+)?remember\s+(?:that\s+)?(.+)$", q, re.I)
        if m:
            if not self.config.get("memory_enabled", True):
                self._update_config(memory_enabled=True)
            return done(True, self.memory.remember(m.group(1)), "memory")
        m = re.match(r"^(?:do\s+you\s+remember|what\s+do\s+you\s+remember|what\s+do\s+you\s+know)\s*(?:about\s+)?(.*)$", q, re.I)
        if m and (m.group(1).strip() or low.startswith(("show memory", "what do you know about me", "what do you remember"))):
            return done(True, self.memory.recall(m.group(1).strip()), "memory")
        m = re.match(r"^what(?:'s|\s+is)\s+my\s+(.+)$", q, re.I)
        if m and m.group(1).strip().lower() not in ("name", "schedule", "calendar"):
            return done(True, self.memory.recall(m.group(1).strip()), "memory")
        if re.fullmatch(r"(?:show\s+|list\s+)?(?:my\s+)?(?:memory|memories|personal\s+info|personal\s+details)|"
                        r"what\s+do\s+you\s+know\s+about\s+me|what\s+have\s+you\s+remembered|show\s+my\s+profile\s+memory", low):
            return done(True, self.memory.summary(), "memory")
        m = re.match(r"^(?:forget|delete\s+from\s+memory|remove\s+from\s+memory)\s+(?:that\s+|about\s+)?(.+)$", q, re.I)
        if m:
            return done(True, self.memory.forget(m.group(1).strip()), "memory")

        # 0.9 Date, time and calendar
        if re.fullmatch(
            r"(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:is\s+it|now))?|"
            r"what\s+time\s+is\s+it(?:\s+now)?|tell\s+me\s+the\s+time|time\s+now|current\s+time|time\s+please)", low):
            ok, msg = self.date_time_info("time")
            return done(ok, msg, "date_time")
        if re.fullmatch(
            r"(?:what(?:'s|\s+is)\s+(?:today(?:'s)?|the\s+current)\s+date|what\s+date\s+is\s+it(?:\s+today)?|"
            r"what\s+day\s+is\s+it(?:\s+today)?|today(?:'s)?\s+date|current\s+date|what\s+is\s+today)", low):
            ok, msg = self.date_time_info("date")
            return done(ok, msg, "date_time")
        if re.fullmatch(r"(?:what(?:'s|\s+is)\s+)?(?:the\s+)?(?:date\s+and\s+time|time\s+and\s+date|date\s+time)(?:\s+now)?|"
                        r"tell\s+me\s+(?:the\s+)?(?:date\s+and\s+time|time\s+and\s+date)", low):
            ok, msg = self.date_time_info("both")
            return done(ok, msg, "date_time")
        if re.fullmatch(
            r"(?:what(?:'s|\s+is)\s+on\s+my\s+calendar|(?:show\s+|check\s+)?my\s+(?:calendar|schedule|agenda)|"
            r"what\s+do\s+i\s+have(?:\s+(?:today|scheduled|coming\s+up))?|calendar\s+(?:summary|info|status)|"
            r"what(?:'s|\s+is)\s+my\s+schedule(?:\s+today)?|today(?:'s)?\s+schedule|upcoming\s+(?:events|reminders))", low):
            ok, msg = self.calendar_info()
            return done(ok, msg, "calendar")

        # 0.10 Reminders and timers
        m = re.match(r"^(?:remind\s+me|set\s+(?:a|me)\s+reminder|set\s+reminder|"
                     r"set\s+(?:a\s+)?timer|start\s+(?:a\s+)?timer|timer)\b"
                     r"(?:\s+(?:to|for|about)\b)?\s*(.*)$", q, re.I)
        if m:
            due, text, err = self.parse_reminder(m.group(1).strip())
            if due is None:
                return done(False, err, "reminder")
            if not self.config.get("reminders_enabled", True):
                self._update_config(reminders_enabled=True)
            ok, msg, _item = self.schedule_reminder(text, due)
            return done(ok, msg, "reminder")
        if re.fullmatch(r"(?:show\s+|list\s+|my\s+)?(?:reminders?|alarms?|timers?)|"
                        r"what\s+reminders?\s+do\s+i\s+have|upcoming\s+reminders?", low):
            return done(True, self.reminders.upcoming_text(), "reminder")
        m = re.fullmatch(r"(?:cancel|delete|remove)\s+reminder\s*(?:number\s+|#)?\s*(\d+)", low)
        if m:
            return done(True, self.reminders.cancel(int(m.group(1))), "reminder")
        if re.fullmatch(r"(?:cancel|clear|delete|remove)\s+(?:all\s+)?(?:my\s+)?(?:reminders|alarms|timers)", low):
            return done(True, self.reminders.clear(), "reminder")

        # 0.11 Updates, version and crash reports
        if re.fullmatch(r"(?:check\s+(?:for\s+)?updates?|any\s+updates?|is\s+there\s+an?\s+update|update\s+(?:check|edith))", low):
            ok, msg = self.check_updates()
            return done(ok, msg, "updates")
        if re.fullmatch(r"(?:what(?:'s|\s+is)\s+new|whats\s+new|changelog|release\s+notes|"
                        r"version|edith\s+version|what\s+version(?:\s+are\s+you)?|your\s+version)", low):
            notes = WHATS_NEW.get(VERSION, "Improvements and bug fixes.")
            return done(True, f"EDITH version {VERSION}. New in this version: {notes}", "updates")
        if re.fullmatch(r"(?:(?:show|open|check|read|view)\s+)?crash\s+(?:report|log|reports|logs|history)|"
                        r"why\s+did\s+(?:you|edith)\s+(?:crash|shut\s+down|restart)|"
                        r"last\s+crash|did\s+you\s+crash", low):
            ok, msg = self.crash_report()
            return done(ok, msg, "crash_report")
        if re.fullmatch(r"(?:clear|delete|reset|wipe)\s+(?:the\s+)?crash\s+(?:log|report|reports|logs|history)", low):
            ok, msg = self.clear_crash_log()
            return done(ok, msg, "crash_report")

        # 0.12 Spotify and media controls
        m = re.match(r"^(?:spotify\s+play|play\s+(?:the\s+)?(?:song|track|music|audio)\s+|"
                     r"play\s+(?:on\s+)?spotify\s*|search\s+spotify\s+(?:for\s+)?)(.*)$", q, re.I)
        if m and (m.group(1).strip() or low.startswith("spotify play")):
            query = re.sub(r"\s+on\s+spotify$", "", m.group(1).strip(), flags=re.I).strip(" .")
            if query.lower() in ("", "music", "song", "songs", "spotify"):
                ok, msg = self.spotify_play("")
            else:
                ok, msg = self.spotify_play(query)
            return done(ok, msg, "media")
        m = re.match(r"^(?:play|spotify\s+search)\s+(.+?)\s+on\s+spotify$", q, re.I)
        if m:
            ok, msg = self.spotify_play(m.group(1).strip())
            return done(ok, msg, "media")
        if re.fullmatch(r"(?:play(?:\s+some)?(?:\s+music|\s+song|\s+songs)?|play\s+spotify(?:\s+music)?|"
                        r"resume(?:\s+(?:music|playback|song))?|start\s+music|music\s+on)", low):
            ok, msg = self.spotify_play("")
            return done(ok, msg, "media")
        if re.fullmatch(r"(?:pause(?:\s+(?:music|playback|song|spotify))?|stop\s+music|"
                        r"pause\s+the\s+(?:music|song)|hold\s+music)", low):
            ok, msg = self.media_control("pause")
            return done(ok, msg, "media")
        if re.fullmatch(r"(?:next\s+(?:song|track|music)|skip(?:\s+(?:this\s+)?(?:song|track))?|"
                        r"next|change\s+(?:the\s+)?song|another\s+song)", low):
            ok, msg = self.media_control("next")
            return done(ok, msg, "media")
        if re.fullmatch(r"(?:previous|prev|last|back)\s+(?:song|track|music)|previous\s+track|"
                        r"play\s+(?:the\s+)?previous\s+(?:song|track)|go\s+back\s+(?:a\s+)?(?:song|track)", low):
            ok, msg = self.media_control("previous")
            return done(ok, msg, "media")
        if re.fullmatch(r"(?:what(?:'s|\s+is)\s+(?:playing|this\s+song|the\s+song|the\s+track)|"
                        r"what\s+song\s+is\s+(?:this|playing)|now\s+playing|current\s+(?:song|track))", low):
            ok, msg = self.spotify_now_playing()
            return done(ok, msg, "media")
        m = re.match(r"^play\s+(.+)$", q, re.I)
        if m and not re.search(r"\s+(?:a\s+game|game|video|movie)\b", m.group(1), re.I):
            target = m.group(1).strip(" .")
            if target.lower() not in ("music", "song", "songs", "spotify", "spotify music"):
                ok, msg = self.spotify_play(target)
                return done(ok, msg, "media")
        if re.fullmatch(r"(?:volume\s+up|increase\s+(?:the\s+)?volume|turn\s+(?:up|it\s+up)\s+(?:the\s+)?(?:volume|sound)|"
                        r"louder|sound\s+up)", low):
            if self.dry_run:
                return done(True, "[dry-run] volume up", "media")
            for _ in range(2):
                tap_key("volume_up")
            return done(True, "Volume up.", "media")
        if re.fullmatch(r"(?:volume\s+down|decrease\s+(?:the\s+)?volume|turn\s+(?:down|it\s+down)\s+(?:the\s+)?(?:volume|sound)|"
                        r"quieter|lower\s+(?:the\s+)?(?:volume|sound)|sound\s+down)", low):
            if self.dry_run:
                return done(True, "[dry-run] volume down", "media")
            for _ in range(2):
                tap_key("volume_down")
            return done(True, "Volume down.", "media")
        if re.fullmatch(r"(?:mute(?:\s+(?:the\s+)?(?:volume|sound|audio))?|volume\s+mute|silence\s+(?:the\s+)?sound|"
                        r"unmute(?:\s+(?:the\s+)?(?:volume|sound|audio))?)", low):
            if self.dry_run:
                return done(True, "[dry-run] volume mute toggle", "media")
            tap_key("volume_mute")
            return done(True, "Toggled system mute.", "media")

        # 0.13 Windows / app settings pages (ms-settings: URIs)
        m = re.match(r"^(?:open|show|go\s+to|launch|bring\s+up)\s+(?:the\s+)?(.+?)\s+settings(?:\s+(?:page|app|window))?$", q, re.I)
        if m:
            res = self.open_settings_page(m.group(1).strip())
            if res is not None:
                return done(res[0], res[1], "settings")
        m = re.match(r"^(?:open|show|go\s+to|launch)\s+(?:the\s+)?(wifi|wi-fi|bluetooth|display|sound|notifications|"
                     r"privacy|microphone|camera|storage|power|sleep|startup|mouse|touchpad|keyboard|typing|about|"
                     r"windows\s+update|date\s+and\s+time|default\s+apps|installed\s+apps)\s+(?:settings|setting|page|window)$",
                     low)
        if m:
            res = self.open_settings_page(m.group(1))
            if res is not None:
                return done(res[0], res[1], "settings")

        # 0.14 Search everywhere on all drives (before generic file/web search)
        m = (re.match(r"^(?:search|find|look\s+for|locate)\s+(?:everywhere|anywhere|all\s+drives|all\s+folders|"
                      r"the\s+whole\s+computer|entire\s+computer|my\s+computer|the\s+computer|the\s+pc|my\s+pc)\s+"
                      r"(?:for\s+|named\s+|called\s+)?(.+)$", q, re.I)
             or re.match(r"^(?:search|find|look\s+for|locate)\s+(?:all\s+drives\s+|everything\s+)?(?:for\s+)?(.+?)\s+"
                         r"(?:everywhere|anywhere|on\s+all\s+drives|in\s+all\s+drives|across\s+all\s+drives|"
                         r"in\s+all\s+folders|on\s+the\s+(?:whole\s+)?computer|on\s+my\s+computer)$", q, re.I)
             or re.match(r"^(?:search|find|look\s+for|locate)\s+(?:all|every|whole)\s+(?:drives|folders|computer|pc)\s+"
                         r"(?:for\s+)?(.+)$", q, re.I))
        if m:
            ok, msg, opts = self.find_everywhere(m.group(1).strip())
            return done(ok, msg, "search_everywhere", opts)

        # 0.15 Site-specific search in Kestrel ("search youtube for cats")
        m = re.match(r"^(?:search|look\s+up|find|browse)\s+(?:on\s+|in\s+)?(youtube|google|github|wikipedia|reddit|amazon|flipkart)\s+"
                     r"(?:for\s+|about\s+)?(.+)$", q, re.I)
        if m:
            ok, msg = self.open_site_search(m.group(1).lower(), m.group(2).strip())
            return done(ok, msg, "web_navigate")
        m = re.match(r"^(youtube|google|github|wikipedia|reddit|amazon|flipkart)\s+"
                     r"(?:search(?:\s+for)?|look\s+up)(?:\s+for)?\s+(.+)$", q, re.I)
        if m:
            ok, msg = self.open_site_search(m.group(1).lower(), m.group(2).strip())
            return done(ok, msg, "web_navigate")

        # 1. In-app UI clicks
        if re.match(r"^(click|press|hit)\s+(next|install|ok|okay|agree|accept|finish|done|cancel|tab|enter|space|escape)\b", low):
            ok, msg = self.ui_click(q)
            return done(ok, msg, "ui_click")

        # 1.5 Explicit AI commands (status / ask)
        if re.fullmatch(
            r"(?:ai|ai\s+(?:status|info|connection|state)|status\s+of\s+ai|"
            r"is\s+ai\s+(?:on|off|connected|enabled))", low):
            return done(True, self.ai.status(), "ai")
        m = re.match(r"^(?:ask\s+ai|ai)\b[:,]?\s*(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg = self.ask_ai(m.group(1).strip())
            return done(ok, msg, "ai")

        # 1.6 Dictation mode: MIC transcripts are typed into the active window
        if re.fullmatch(
            r"(?:start\s+|enable\s+|turn\s+on\s+)?dictat(?:e|ion)(?:\s+mode)?(?:\s+on)?|"
            r"(?:start|enable|turn\s+on)\s+dictation|dictation\s+(?:mode|on)|typing\s+mode\s+on", low):
            self.dictation = True
            return done(True, ("Dictation on. Press MIC and speak; I'll type what you say into the "
                               "active window. Say or type 'stop dictation' to stop."), "dictation")
        if re.fullmatch(
            r"(?:stop|end|disable|exit|turn\s+off)\s+(?:the\s+)?dictat(?:e|ion)(?:\s+mode)?|"
            r"dictat(?:e|ion)\s+(?:off|stop)|stop\s+dictating|dictation\s+mode\s+off", low):
            self.dictation = False
            return done(True, "Dictation off. Voice commands work normally again.", "dictation")

        # 1.7 Per-app controls: "controls for chrome", "what can you do in notepad"
        m = re.match(
            r"^(?:(?:show|list|tell)(?:\s+me)?\s+(?:the\s+)?)?"
            r"(?:what\s+can\s+you\s+do\s+(?:in|with|on|for)|"
            r"what\s+controls?\s+(?:do\s+you\s+have\s+)?(?:for|in|on)|"
            r"(?:app\s+)?(?:controls?|shortcuts?|capabilities)\s+(?:of|for|in|on)|"
            r"supported\s+(?:controls?|shortcuts?)\s+(?:of|for|in|on))"
            r"\s+(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg = self.app_controls(m.group(1).strip())
            return done(ok, msg, "app_controls")
        if re.fullmatch(
            r"(?:show\s+|list\s+)?(?:app\s+)?(?:controls?|shortcuts?|app\s+profiles?|supported\s+apps)|"
            r"(?:what|which)\s+apps\s+(?:can\s+you\s+control|do\s+you\s+control|do\s+you\s+know)|"
            r"what\s+can\s+you\s+control", low):
            ok, msg = self.list_profiles()
            return done(ok, msg, "app_controls")
        if re.fullmatch(
            r"(?:what\s+can\s+you\s+do\s+here|what\s+controls?\s+do\s+you\s+have(?:\s+here)?|"
            r"(?:show\s+|list\s+)?controls?\s+here)", low):
            ok, msg = self.app_controls(None)
            return done(ok, msg, "app_controls")

        # 2. Explorer / browser navigation keys (go up / go back / go forward)
        if re.fullmatch(
            r"go\s+to\s+parent(?:\s+folder)?|(?:parent|previous)\s+folder|"
            r"(?:go\s+)?(up|back|forward)(?:\s+(?:one\s+level|a\s+level|one\s+folder|in\s+explorer|in\s+the\s+folder))?",
            low,
        ):
            if "parent" in low or re.search(r"\bup\b", low):
                direction = "up"
            elif "back" in low:
                direction = "back"
            else:
                direction = "forward"
            ok, msg = self.explorer_nav(direction)
            return done(ok, msg, "explorer_nav")

        # 2.5 App-specific controls: "new tab in chrome", "command palette in antigravity ide", ...
        targeted = self._parse_action_target(low)
        if targeted is not None:
            action, app_text = targeted
            ok, msg = self.run_app_action(action, app_text)
            return done(ok, msg, "app_action")
        if low in BARE_ACTION_PHRASES:
            action = next(a for p, a in _ACTION_PHRASES if p == low)
            if self.resolve_profile() is not None:
                ok, msg = self.run_app_action(action)
                return done(ok, msg, "app_action")

        # 2.6 "switch to <app> and type ..." uses the already-open window if there is one
        m = re.match(
            r"^switch\s+(?:to|over\s+to)\s+(?P<app>[A-Za-z0-9_.\- ]+?)\s+(?:and\s+|then\s+)?"
            r"(?:type|write|send)\s+(?P<text>.+)$", q, re.IGNORECASE)
        if m:
            app_text, text = m.group("app").strip(), m.group("text").strip()
            text, press_enter = self._split_press_enter(text)
            if not text:
                return done(False, "What should I type?", "typing")
            ok, msg, alts = self.type_into(text, app_text, press_enter=press_enter)
            return done(ok, msg, "direct_typing", alts)

        # 3. Laptop navigation: go to / take me to / navigate to / show me / switch to ...
        m = re.match(
            r"^(?:go\s*to|goto|go|navigate(?:\s+to)?|take\s+me\s+to|bring\s+me\s+to|"
            r"get\s+me\s+to|head\s+to|jump\s+to|switch\s+(?:to|over\s+to)|move\s+(?:to|into)|"
            r"open\s+up|pull\s+up|load\s+up|load|access|show\s+me|let\s+me\s+see|see|view)"
            r"\s+(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg, alts = self.open_target(m.group(1).strip())
            return done(ok, msg, "navigate", alts)
        m = re.match(r"^(?:open|show|browse|view)\s+(?:the\s+|my\s+)?(.+?)\s+(?:folder|directory)$", q, re.IGNORECASE)
        if m:
            ok, msg, alts = self.open_place(m.group(1).strip())
            return done(ok, msg, "navigate", alts)
        m = re.match(r"^(?:open|show|browse|view)\s+(?:the\s+)?(?:folder|directory|path)\s+(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg, alts = self.open_place(m.group(1).strip())
            return done(ok, msg, "navigate", alts)

        # 4. Drives, laptop map, where am i, find files
        if re.fullmatch(r"(?:show\s+|list\s+|what\s+are\s+)?(?:my\s+)?(?:drives|disks|volumes)(?:\s+are\s+there)?", low):
            ok, msg = self.drives_info()
            return done(ok, msg, "drives")
        if re.fullmatch(
            r"map|places|laptop\s+map|show\s+places|list\s+places|show\s+locations|list\s+locations|"
            r"show\s+my\s+(?:places|folders|locations)|what\s+places\s+do\s+you\s+know", low):
            ok, msg = self.map_summary()
            return done(ok, msg, "map")
        if re.fullmatch(
            r"(?:refresh|rebuild|rescan|reindex)\s+(?:the\s+)?(?:map|index|files|folders|places|locations|knowledge)", low):
            ok, msg = self.refresh_map()
            return done(ok, msg, "map")
        if re.fullmatch(
            r"where\s+am\s+i(?:\s+right\s+now|\s+now)?|current\s+(?:location|folder|place)|"
            r"what\s+(?:folder|window|app)\s+am\s+i\s+in", low):
            ok, msg = self.where_am_i()
            return done(ok, msg, "navigation_info")
        m = re.match(r"^(?:where\s+is|where's|where\s+are)\s+(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg, opts = self.where_is(m.group(1).strip())
            return done(ok, msg, "navigation_info", opts)
        m = re.match(
            r"^(?:find|locate|look\s+for)\s+(?:(?:a|the|my)\s+)?(?:files?\s+|folders?\s+|director(?:y|ies)\s+)?"
            r"(?:named\s+|called\s+)?(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg, opts = self.find_files(m.group(1).strip())
            return done(ok, msg, "find", opts)
        m = re.match(
            r"^search\s+(?:files?|folders?|director(?:y|ies))\s+(?:for\s+|named\s+|called\s+|about\s+)?(.+)$",
            q, re.IGNORECASE)
        if m:
            ok, msg, opts = self.find_files(m.group(1).strip())
            return done(ok, msg, "find", opts)

        # 5. Web search (explicitly requested; refused unless allow_browser_search=true)
        m = re.match(r"^(?:search(?:\s+(?:for|google))?|google)\s+(.+)$", q, re.IGNORECASE)
        if m:
            ok, msg = self.web_search(m.group(1).strip())
            return done(ok, msg, "browser_search")

        # 6. Open app and type into it (launches a fresh window)
        m = re.match(
            r"^(?:open|launch|start)\s+(?P<app>[A-Za-z0-9_.\- ]+?)\s+(?:and\s+|then\s+)?"
            r"(?:type|write|send)\s+(?P<text>.+)$", q, re.IGNORECASE)
        if m:
            app_text, text = m.group("app").strip(), m.group("text").strip()
            text, press_enter = self._split_press_enter(text)
            if not text:
                return done(False, "What should I type?", "typing")
            ok, msg, alts = self.type_text(text, press_enter=press_enter, target_text=app_text)
            return done(ok, msg, "direct_typing", alts)

        # 6.1 "type in <app>: <text>" / "type in <app> <text>"
        m = re.match(
            r"^(?:(?:type|write|dictate|put|insert)\s+(?:in|into|inside|on)|"
            r"enter\s+text\s+(?:in|into|inside|on))\s+(.+)$", q, re.IGNORECASE)
        if m:
            rest = m.group(1).strip()
            parsed = self._parse_type_in_app(rest)
            if parsed is not None:
                text, app_text, press_enter = parsed
                ok, msg, alts = self.type_into(text, app_text, press_enter=press_enter)
                return done(ok, msg, "direct_typing", alts)
            if self._app_known(rest):
                return done(False, f"What should I type in {rest}?", "typing")

        # 6.2 "type <text> in <app>" (only when the trailing words name a known app),
        #     otherwise type into whatever window is focused.
        m = re.match(
            r"^(?:(?:type|write|dictate|put|insert)\s+|enter\s+text\s+)(.+)$", q, re.IGNORECASE)
        if m:
            rest = m.group(1).strip()
            parsed = self._parse_type_into(rest)
            if parsed is not None:
                text, app_text, press_enter = parsed
                ok, msg, alts = self.type_into(text, app_text, press_enter=press_enter)
                return done(ok, msg, "direct_typing", alts)
            text, press_enter = self._split_press_enter(rest)
            if not text:
                return done(False, "What should I type?", "typing")
            ok, msg, _ = self.type_text(text, press_enter=press_enter)
            return done(ok, msg, "typing")

        # 5. Close apps (single or several: "close notepad and browser")
        m = re.match(r"^(?:close|kill|exit|terminate|stop app)\s+(.+)$", q, re.IGNORECASE)
        if m:
            targets = self._split_targets(m.group(1))
            if len(targets) > 1:
                oks: List[bool] = []
                msgs: List[str] = []
                for t in targets:
                    ok_i, msg_i, _alts_i = self.close_app(t)
                    oks.append(ok_i)
                    msgs.append(msg_i)
                return done(all(oks), " ".join(msgs), "close_app")
            ok, msg, alts = self.close_app(m.group(1).strip())
            return done(ok, msg, "close_app", alts)

        # 6. Open apps / folders (single or several: "open notepad and calculator")
        m = re.match(r"^(?:open|launch|start|run app)\s+(.+)$", q, re.IGNORECASE)
        if m:
            targets = self._split_targets(m.group(1))
            if len(targets) > 1:
                oks = []
                msgs = []
                for t in targets:
                    ok_i, msg_i, _alts_i = self.launch_app(t)
                    oks.append(ok_i)
                    msgs.append(msg_i)
                return done(all(oks), " ".join(msgs), "open_app")
            ok, msg, alts = self.launch_app(m.group(1).strip())
            return done(ok, msg, "open_app", alts)

        # 7. Window control
        if re.search(r"\b(minimi[sz]e|maximi[sz]e|fullscreen|full screen|snap|show desktop|switch window|next window|restore)\b", low):
            ok, msg = self.window_control(q)
            return done(ok, msg, "window_control")

        # 8. File operations
        if re.search(r"\b(folder|folders|file|files|create|list)\b", low):
            res = self.file_ops(q)
            if res is not None:
                ok, msg = res
                return done(ok, msg, "file_op")

        # 9. System diagnostics
        if re.search(r"\b(system status|vitals|diagnostics|battery|cpu|ram|memory usage|status report)\b", low):
            ok, msg = self.diagnostics()
            return done(ok, msg, "diagnostics")

        # 10. Screenshot
        if re.search(r"\b(screenshot|screen capture|capture screen|snapshot)\b", low):
            ok, msg = self.screenshot()
            return done(ok, msg, "screenshot")

        # 10.5 Activity log ("show logs" / "what did you hear recently")
        if re.fullmatch(
            r"(?:show|open|view|read|check)?\s*(?:activity|execution|voice|command)?\s*logs?|"
            r"(?:what|how)\s+(?:have|did)\s+you\s+(?:done|run|hear)(?:\s+recently)?", low):
            return done(True, self.activity_log_text(), "logs")

        # 11.5 Bare known place name (e.g. "desktop", "downloads", "projects")
        key = re.sub(r"[^a-z0-9]+", " ", low).strip()
        path, place_alts = self.knowledge.resolve_place(q)
        if key in self.knowledge.places:
            ok, msg = self._open_folder(path) if path is not None and path.is_dir() else self._open_path(path) if path else (False, "Not found.")
            return done(ok, msg, "navigate")

        # 11.6 Bare place synonym (e.g. "photos", "docs", "my profile")
        alias_key = re.sub(r"^(?:the|my)\s+", "", key)
        if alias_key in PLACE_ALIASES:
            if path is not None and path.is_dir():
                ok, msg = self._open_folder(path)
                return done(ok, msg, "navigate")

        # 12. Bare app name (e.g. just "notepad")
        app, alts, score = self.resolve_app(q)
        if alts:
            labels = self._set_pending([(n, f"open {n}") for n in alts])
            return done(False, f"Did you mean {' or '.join(alts)}?", "disambiguate", labels)
        if app is not None and score >= 0.92:
            ok, msg = self._launch_entry(app)
            return done(ok, msg, "open_app")

        # 13. Bare folder name from the laptop map (e.g. "projects", "anti gravity projects")
        if len(low.split()) <= 3 and path is not None and path.is_dir():
            ok, msg = self._open_folder(path)
            return done(ok, msg, "navigate")
        if len(low.split()) == 1 and place_alts:
            labels = [label for label, _p in place_alts]
            self._set_pending([(label, f"go to {p}") for label, p in place_alts])
            return done(False, f"Did you mean {' or '.join(labels)}?", "disambiguate", labels)

        # 14. Free-form: only here is the optional AI consulted (if connected)
        return self._ai_route(q)


# ---------------------------------------------------------------------------
# UI (Tkinter, dark pill window)
# ---------------------------------------------------------------------------

BG = "#0b0d11"
PANEL = "#12151c"
BORDER = "#1f2530"
TEXT = "#e2e8f0"
DIM = "#8b95a7"
ACCENT = "#4f8cff"
GREEN = "#38ef7d"
BLUE = "#60a5fa"


def _asset(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    return base / "assets" / name


def _virtual_screen_rect() -> Tuple[int, int, int, int]:
    """Virtual desktop bounds across all monitors (negative coords included)."""
    try:
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return vx, vy, vw, vh
    except Exception:
        pass
    return 0, 0, int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


class Equalizer:
    """Small tkinter canvas drawing 5 animated bars (no external deps)."""

    def __init__(self, tk, parent) -> None:  # noqa: ANN001
        self.w, self.h = 44, 34
        self.cv = tk.Canvas(parent, width=self.w, height=self.h, bg=PANEL, highlightthickness=0, bd=0)
        self.state = "idle"
        self.level = 0.0
        self.target = 0.0
        self._last = time.perf_counter()

    def set_state(self, state: str) -> None:
        self.state = state

    def set_level(self, level: float) -> None:
        self.target = max(0.0, min(1.0, level))

    def animate(self) -> None:
        now = time.perf_counter()
        dt = min(0.1, now - self._last)
        self._last = now
        self.level += (self.target - self.level) * min(1.0, dt * 14)
        color = {"listening": GREEN, "thinking": "#94a3b8", "speaking": BLUE, "idle": "#475569"}.get(self.state, "#475569")
        speed = {"listening": 7.0, "thinking": 9.0, "speaking": 6.5, "idle": 2.0}.get(self.state, 2.0)
        amp = {"listening": max(0.25, self.level), "thinking": 0.45,
               "speaking": max(0.35, self.level), "idle": 0.15}.get(self.state, 0.15)
        self.cv.delete("all")
        n = 5
        spacing = self.w / (n + 1)
        cy = self.h / 2.0
        for i in range(n):
            x = spacing * (i + 1)
            phase = i * 0.85
            harmonic = math.sin(now * speed + phase) * 0.35 + math.cos(now * speed * 0.6 + phase) * 0.25
            half = max(3.0, max(0.12, min(1.0, amp + harmonic * amp)) * self.h * 0.42)
            self.cv.create_line(x, cy - half, x, cy + half, fill=color, width=3, capstyle="round")


class EdithApp:
    def __init__(self) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = tk.Tk()
        self.root.title("EDITH")
        self.root.configure(bg=BG)
        # Borderless bubble: Windows can never Aero-Snap / split the screen when
        # it is dragged. Drag it from the top strip; the icon toggles it.
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except Exception:
            pass
        self.always_on_top = True
        self._ui_state = ""
        icon = _asset("edith.ico")
        if icon.exists():
            try:
                self.root.iconbitmap(str(icon))
            except Exception:
                pass
        self._bubble_w, self._bubble_h = 720, 134
        vx, vy, vw, vh = _virtual_screen_rect()
        x = vx + (vw - self._bubble_w) // 2
        y = vy + vh - self._bubble_h - 64
        self._default_x, self._default_bottom = x, y + self._bubble_h
        self._bubble_pos = [x, y]
        self.root.geometry(f"{self._bubble_w}x{self._bubble_h}+{x}+{y}")
        self.root.resizable(False, False)

        self.ui_q: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.engine = Engine()
        self.always_on_top = bool(self.engine.config.get("always_on_top", True))
        self.root.attributes("-topmost", self.always_on_top)
        self.engine.before_typing = self._before_typing
        self.voice_enabled = bool(self.engine.config.get("voice_enabled", False))
        self.speaker = Speaker(on_state=lambda s: self.ui_q.put(("voice_state", s)),
                               config=self.engine.config)
        self.engine.on_voice_change = lambda: self.speaker.configure(self.engine.config)
        self.engine.on_mic_change = lambda: self.ui_q.put(("mic_changed", None))
        self.engine.wake_info = self._wake_info
        self.stt = LocalSTT(str(self.engine.config.get("whisper_model", "base")))
        # Warm the speech worker at startup so the first "hi Edith" is fast.
        threading.Thread(target=self.stt.preload, daemon=True,
                         name="edith-stt-preload").start()
        self.recording = False
        self._record_stop = threading.Event()
        self._partial_busy = threading.Event()
        self._busy = 0
        self._speaking = False
        self._pending_listen = False
        self._wake_pause = threading.Event()
        self._wake_listener: Optional[WakeWordListener] = None
        self._last_reminder_check = 0.0
        self._auto_hidden = False
        self.chip_buttons: List[Any] = []
        self._icon_win = None
        self._icon_cv = None
        self._icon_text = None
        self._icon_dot = None
        self._icon_ring = None
        self._icon_drag = None
        self._icon_pos = [0, 0]
        self.caption_visible = bool(self.engine.config.get("caption_visible", False))
        self._restore_bubble_pos()

        self._build()
        self._build_icon()
        if self.caption_visible:
            self._open_caption(save=False)
        else:
            self._show_icon_only(save=False)
        self._set_status("idle")
        self.hotkey = GlobalHotkey(lambda: self.ui_q.put(("toggle", None)))
        self.hotkey.start()
        self._hotkeys: List[GlobalHotkey] = [self.hotkey]
        try:
            vk_mic, mods_mic = parse_hotkey(str(self.engine.config.get("hotkey_mic") or "ctrl+alt+space"),
                                           default_vk=0x20, default_mods=0x0003)
            hk_mic = GlobalHotkey(lambda: self.ui_q.put(("mic_toggle", None)), vk=vk_mic, mods=mods_mic)
            hk_mic.start()
            self._hotkeys.append(hk_mic)
        except Exception:
            pass
        try:
            vk_dic, mods_dic = parse_hotkey(str(self.engine.config.get("hotkey_dictation") or "ctrl+alt+d"),
                                           default_vk=0x44, default_mods=0x0003)
            hk_dic = GlobalHotkey(lambda: self.ui_q.put(("dictation_toggle", None)), vk=vk_dic, mods=mods_dic)
            hk_dic.start()
            self._hotkeys.append(hk_dic)
        except Exception:
            pass
        self._start_wake_listener()
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self.root.bind("<Escape>", lambda _e: self._on_escape())
        self.root.after(40, self._pump)
        self.root.after(33, self._animate)
        self.root.after(2000, self._keep_on_top)
        self.root.after(250, self._greet)

    @staticmethod
    def _as_int(val: Any) -> Optional[int]:
        try:
            if val is None or str(val).strip() == "":
                return None
            return int(float(val))
        except Exception:
            return None

    def _restore_bubble_pos(self) -> None:
        x = self._as_int(self.engine.config.get("bubble_x"))
        y = self._as_int(self.engine.config.get("bubble_y"))
        if x is None or y is None:
            return
        vx, vy, vw, vh = _virtual_screen_rect()
        x = max(vx, min(x, vx + max(0, vw - self._bubble_w)))
        y = max(vy, min(y, vy + max(0, vh - self._bubble_h)))
        self._bubble_pos = [x, y]
        self.root.geometry(f"{self._bubble_w}x{self._bubble_h}+{x}+{y}")

    def _wake_info(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "enabled": bool(self.engine.config.get("wake_word_enabled", True)),
            "alive": False,
            "device": "",
            "last_heard": "",
            "last_error": "",
            "model_ready": bool(self.stt.ready),
            "backend": getattr(self.stt, "backend", ""),
        }
        listener = self._wake_listener
        if listener is not None:
            try:
                info.update(listener.status())
            except Exception:
                pass
        elif info["enabled"]:
            if not self.stt.available():
                info["last_error"] = "local Whisper model or Python not found"
        return info

    def _start_wake_listener(self) -> None:
        if self._wake_listener is not None:
            try:
                self._wake_listener.stop()
                self._wake_listener.join(timeout=1.0)
            except Exception:
                pass
            self._wake_listener = None
        if not self.engine.config.get("wake_word_enabled", True) or not self.stt.available():
            return
        try:
            self._wake_listener = WakeWordListener(
                self.stt, str(self.engine.config.get("wake_word") or "hi edith"),
                lambda rest: self.ui_q.put(("wake", rest)), self._wake_pause,
                mic_device=str(self.engine.config.get("mic_device") or ""))
            self._wake_listener.start()
        except Exception:
            self._wake_listener = None

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        tk = self.tk
        panel = tk.Frame(self.root, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        panel.pack(fill="both", expand=True, padx=8, pady=8)

        top = tk.Frame(panel, bg=PANEL)
        top.pack(fill="x", padx=10, pady=(8, 2))
        self.eq = Equalizer(tk, top)
        self.eq.cv.pack(side="left")
        self.status_dot = tk.Label(top, text="● IDLE", bg=PANEL, fg=DIM,
                                   font=("Segoe UI", 8, "bold"), padx=6)
        self.status_dot.pack(side="left", padx=(6, 2))
        self.msg = tk.Label(top, text="Ready. Give me a command or press MIC.", bg=PANEL, fg=TEXT,
                            font=("Segoe UI", 10), anchor="w", justify="left", wraplength=470)
        self.msg.pack(side="left", fill="x", expand=True, padx=(10, 6))
        self.min_btn = tk.Button(top, text="–", command=self._minimize_to_icon, font=("Segoe UI", 10, "bold"),
                                 bg="#161a22", fg="#94a3b8", activebackground="#232936",
                                 activeforeground=TEXT, relief="flat", bd=0, width=3, cursor="hand2")
        self.min_btn.pack(side="left", padx=(0, 4))
        self.mic_btn = tk.Button(top, text="MIC", command=self._toggle_mic, font=("Segoe UI", 9, "bold"),
                                 bg="#161a22", fg="#94a3b8", activebackground="#232936",
                                 activeforeground=TEXT, relief="flat", bd=0, width=5, cursor="hand2")
        self.mic_btn.pack(side="left", padx=(0, 4))
        close = tk.Button(top, text="✕", command=self._quit, font=("Segoe UI", 9, "bold"),
                          bg="#161a22", fg="#94a3b8", activebackground="#7f1d1d",
                          activeforeground=TEXT, relief="flat", bd=0, width=3, cursor="hand2")
        close.pack(side="left")

        row2 = tk.Frame(panel, bg=PANEL)
        row2.pack(fill="x", padx=10, pady=(2, 2))
        self.entry = tk.Entry(row2, bg="#0a0c10", fg=TEXT, insertbackground=TEXT, relief="flat",
                              highlightthickness=1, highlightbackground=BORDER,
                              highlightcolor=ACCENT, font=("Segoe UI", 11))
        self.entry.pack(fill="x", expand=True, ipady=5)
        self._placeholder = "Enter command (e.g. open notepad, type hello, dictate, controls for chrome)..."
        self._show_placeholder()
        self.entry.bind("<FocusIn>", self._clear_placeholder)
        self.entry.bind("<FocusOut>", lambda _e: self._show_placeholder() if not self.entry.get() else None)
        self.entry.bind("<Return>", lambda _e: self._on_enter())

        self.chips = tk.Frame(panel, bg=PANEL)
        self.chips.pack(fill="x", padx=10, pady=(0, 4))

        # Drag the window from the top strip
        for widget in (top, self.msg, self.eq.cv):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
            widget.bind("<ButtonRelease-1>", self._drag_end)
        # Clicking anywhere in the borderless bubble activates it for typing.
        self.root.bind("<Button-1>", lambda _e: self._activate_self(focus_entry=False), add="+")

    def _build_icon(self) -> None:
        """Small always-on-top floating E icon that opens/hides the caption."""
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("EDITH")
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
            win.attributes("-alpha", 0.97)
        except Exception:
            pass
        win.configure(bg=BG)
        cv = tk.Canvas(win, width=50, height=50, bg=BG, highlightthickness=0, bd=0, cursor="hand2")
        cv.pack()
        # soft dark circle with accent ring and a status dot
        cv.create_oval(2, 2, 48, 48, fill=PANEL, outline=BORDER, width=2)
        ring = cv.create_oval(5, 5, 45, 45, fill="#111722", outline=BORDER, width=1)
        txt = cv.create_text(25, 24, text="E", fill=TEXT, font=("Segoe UI", 16, "bold"))
        dot = cv.create_oval(35, 35, 45, 45, fill=DIM, outline=PANEL)
        cv.bind("<ButtonPress-1>", self._icon_press)
        cv.bind("<B1-Motion>", self._icon_motion)
        cv.bind("<ButtonRelease-1>", self._icon_release)
        self._icon_win = win
        self._icon_cv = cv
        self._icon_text = txt
        self._icon_dot = dot
        self._icon_ring = ring
        self._icon_pos = list(self._initial_icon_pos())
        win.geometry(f"50x50+{self._icon_pos[0]}+{self._icon_pos[1]}")

    def _initial_icon_pos(self) -> Tuple[int, int]:
        vx, vy, vw, vh = _virtual_screen_rect()
        x = self._as_int(self.engine.config.get("icon_x"))
        y = self._as_int(self.engine.config.get("icon_y"))
        if x is None or y is None:
            x = vx + vw - 70
            y = vy + vh - 170
        x = max(vx, min(x, vx + max(0, vw - 50)))
        y = max(vy, min(y, vy + max(0, vh - 50)))
        return x, y

    def _icon_press(self, e) -> None:
        if self._icon_win is None:
            return
        self._icon_drag = [e.x_root, e.y_root,
                           self._icon_win.winfo_x(), self._icon_win.winfo_y(), False]

    def _icon_motion(self, e) -> None:
        if not self._icon_drag or self._icon_win is None:
            return
        sx, sy, wx, wy, _moved = self._icon_drag
        dx, dy = e.x_root - sx, e.y_root - sy
        if abs(dx) + abs(dy) > 4:
            self._icon_drag[4] = True
        vx, vy, vw, vh = _virtual_screen_rect()
        nx = max(vx, min(wx + dx, vx + max(0, vw - 50)))
        ny = max(vy, min(wy + dy, vy + max(0, vh - 50)))
        self._icon_pos = [nx, ny]
        self._icon_win.geometry(f"50x50+{nx}+{ny}")

    def _icon_release(self, _e=None) -> None:
        drag = self._icon_drag
        self._icon_drag = None
        if drag and drag[4]:
            self.engine._update_config(icon_x=self._icon_pos[0], icon_y=self._icon_pos[1])
        else:
            self._toggle_caption()

    def _update_icon_status(self, state: str) -> None:
        if self._icon_dot is None or self._icon_text is None:
            return
        styles = {
            "idle": (DIM, TEXT),
            "listening": (GREEN, GREEN),
            "thinking": (ACCENT, ACCENT),
            "typing": (BLUE, BLUE),
            "speaking": (BLUE, BLUE),
            "dictation": (GREEN, GREEN),
        }
        dot, txt = styles.get(state, styles["idle"])
        try:
            self._icon_dot.configure(fill=dot)
            self._icon_text.configure(fill=txt)
        except Exception:
            pass

    def _open_caption(self, save: bool = False) -> None:
        self.caption_visible = True
        if self._icon_ring is not None:
            try:
                self._icon_cv.itemconfigure(self._icon_ring, outline=ACCENT)
            except Exception:
                pass
        if self._icon_win is not None:
            try:
                self._icon_win.deiconify()
                if self.always_on_top:
                    self._icon_win.attributes("-topmost", True)
                self._icon_win.lift()
            except Exception:
                pass
        self._bubble_pos = [max(_virtual_screen_rect()[0], self._bubble_pos[0]),
                            max(_virtual_screen_rect()[1], self._bubble_pos[1])]
        try:
            self.root.geometry(f"{self._bubble_w}x{self._bubble_h}+{self._bubble_pos[0]}+{self._bubble_pos[1]}")
            if self.root.state() == "withdrawn":
                self.root.deiconify()
            if self.always_on_top:
                self.root.attributes("-topmost", True)
            self.root.lift()
        except Exception:
            pass
        if save:
            self.engine._update_config(caption_visible=True)

    def _show_icon_only(self, save: bool = False) -> None:
        self.caption_visible = False
        if self._icon_ring is not None:
            try:
                self._icon_cv.itemconfigure(self._icon_ring, outline=BORDER)
            except Exception:
                pass
        try:
            self.root.withdraw()
        except Exception:
            pass
        if self._icon_win is not None:
            try:
                self._icon_win.deiconify()
                if self.always_on_top:
                    self._icon_win.attributes("-topmost", True)
                self._icon_win.lift()
            except Exception:
                pass
        if save:
            self.engine._update_config(caption_visible=False)

    def _minimize_to_icon(self) -> None:
        self._show_icon_only(save=True)

    def _toggle_caption(self) -> None:
        if self.caption_visible and self.root.state() != "withdrawn":
            self._show_icon_only(save=True)
        else:
            self._open_caption(save=True)
            self._activate_self(focus_entry=True)

    def _activate_self(self, focus_entry: bool = False) -> None:
        """Bring this borderless window to the OS foreground so keys reach it."""
        try:
            hwnd = int(self.root.winfo_id() or 0)
            par = int(user32.GetParent(hwnd) or 0) if hwnd else 0
            target = par or hwnd
            if target:
                Engine._force_foreground(target)
        except Exception:
            pass
        try:
            self.root.focus_force()
            if focus_entry:
                self.entry.focus_set()
        except Exception:
            pass

    def _show_placeholder(self) -> None:
        if not self.entry.get():
            self.entry.insert(0, self._placeholder)
            self.entry.configure(fg=DIM)

    def _clear_placeholder(self, _e=None) -> None:
        if self.entry.get() == self._placeholder:
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)

    def _drag_start(self, e) -> None:
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e) -> None:
        vx, vy, vw, vh = _virtual_screen_rect()
        h = max(self._bubble_h, self.root.winfo_height())
        nx = e.x_root - self._dx
        ny = e.y_root - self._dy
        nx = max(vx, min(nx, vx + max(0, vw - self._bubble_w)))
        ny = max(vy, min(ny, vy + max(0, vh - h)))
        self._bubble_pos = [nx, ny]
        self.root.geometry(f"+{nx}+{ny}")

    def _drag_end(self, _e=None) -> None:
        self.engine._update_config(bubble_x=self._bubble_pos[0], bubble_y=self._bubble_pos[1])

    # -- helpers ---------------------------------------------------------
    def _greet(self) -> None:
        try:
            notice = self.engine.begin_session()
        except Exception:
            notice = ""
        text = self.engine.greeting_text()
        if notice:
            text = f"{text} {notice}"
        self._set_msg(text, TEXT)
        self._speak_text(text)

    def _speak_text(self, text: str) -> None:
        self.voice_enabled = bool(self.engine.config.get("voice_enabled", False))
        if self.recording:
            # Never talk while the microphone is listening for a command.
            self._refresh_wake_pause()
            return
        if self.voice_enabled and text:
            self._speaking = True
            self._refresh_wake_pause()
            self.speaker.speak(text)
        else:
            self._refresh_wake_pause()

    def _listen_after_prompt(self) -> None:
        """Say 'Yes?' (if voice is on), then open the mic once speech has finished."""
        self._pending_listen = True
        self._speak_text("Yes?")
        if not self._speaking:
            # Voice is off: listen immediately.
            self._pending_listen = False
            self._toggle_mic()
        else:
            self.root.after(4500, self._pending_listen_timeout)

    def _pending_listen_timeout(self) -> None:
        if self._pending_listen and not self.recording and not self._speaking:
            self._pending_listen = False
            self._toggle_mic()

    def _try_pending_listen(self) -> None:
        if self.recording or not self._pending_listen:
            return
        if self._speaking:
            self.root.after(200, self._try_pending_listen)
            return
        self._pending_listen = False
        self._toggle_mic()

    # First words that look like a real command (used only to decide whether to
    # speak an immediate "Opening.../Checking..." acknowledgement).
    ACK_STARTS = {
        "open", "launch", "start", "run", "close", "kill", "exit", "terminate",
        "stop", "type", "write", "dictate", "enter", "go", "navigate", "take",
        "show", "find", "locate", "search", "create", "make", "list", "set",
        "turn", "play", "pause", "resume", "next", "previous", "volume", "mute",
        "unmute", "minimize", "maximize", "restore", "snap", "switch", "focus",
        "click", "press", "tap", "tell", "remind", "remember", "forget", "what",
        "who", "when", "where", "why", "how", "time", "date", "battery", "cpu",
        "ram", "memory", "system", "status", "diagnostics", "help", "mic",
        "voice", "wake", "speak", "use", "read", "repeat", "do", "screenshot",
        "lock", "shutdown", "restart", "sleep", "refresh", "add", "cancel",
        "clear", "delete", "remove", "copy", "move", "rename", "save", "print",
        "zoom", "controls", "logs", "activity", "ai", "ask", "check", "version",
        "spell", "introduce", "new", "reload", "back", "forward", "up", "down",
        "empty", "dictation", "window", "windows",
    }
    # Stray acknowledgements / filler picked up from background speech. These are
    # never executed as commands (they caused bogus "Working on it..." replies).
    NOISE_UTTERANCES = {
        "good", "yeah", "yep", "yes", "no", "nope", "okay", "ok", "alright",
        "all right", "thank you", "thanks", "thank you very much", "hmm", "huh",
        "um", "uh", "sorry", "please", "cool", "nice", "great", "fine", "sure",
        "right", "what", "nothing", "never mind", "nevermind", "i dont know",
        "i don't know", "you know", "i think so", "maybe", "whatever",
    }

    @classmethod
    def _is_noise_utterance(cls, text: str) -> bool:
        s = re.sub(r"[^a-z' ]+", " ", (text or "").lower())
        s = re.sub(r"\s+", " ", s).strip()
        return not s or s in cls.NOISE_UTTERANCES

    def _submit_voice(self, text: str) -> None:
        """Route a voice transcript; ignore stray acknowledgements/noise words."""
        if self._is_noise_utterance(text):
            try:
                record_activity("ignored", source="voice", input=str(text)[:300],
                                reason="not a command")
            except Exception:
                pass
            self._set_status("idle")
            msg = "I didn't catch a command. Please say it again."
            self._set_msg(msg, "#fbbf24")
            self._speak_text(msg)
            return
        self._submit(text, from_voice=True)

    @classmethod
    def _ack_for(cls, text: str) -> str:
        """Short spoken/visible acknowledgement before a voice command runs."""
        t = Engine._normalize_command(text).strip()
        low = t.lower()
        first = re.split(r"\s+", low)[0].strip(" .!?,") if low else ""
        if first not in cls.ACK_STARTS:
            # Unrecognised free-form text: don't claim "Working on it..."; the
            # engine will immediately answer with a clear "didn't understand".
            return ""
        m = re.match(r"^(?:open|launch|start|run(?:\s+app)?)\s+(.+)$", low)
        if m and not re.match(r"^(?:and\s+)?(?:type|write|send)\b", m.group(1)):
            return f"Opening {m.group(1).strip(' .')}..."
        m = re.match(r"^(?:close|kill|exit|terminate|stop\s+app)\s+(.+)$", low)
        if m:
            return f"Closing {m.group(1).strip(' .')}..."
        if re.search(r"\b(go\s+to|navigate|take\s+me|show\s+me)\b", low):
            return "Going there..."
        if re.match(r"^(?:type|write|dictate|enter\s+text)\b", low):
            return "Typing that now..."
        if re.match(r"^(?:what|who|when|where|why|how|tell|time|date|battery|cpu|ram|system|status|mic)\b", low):
            return "Checking..."
        return "Working on it..."

    def _refresh_wake_pause(self) -> None:
        if self.recording or self._busy > 0 or self._speaking:
            self._wake_pause.set()
        else:
            self._wake_pause.clear()

    def _begin_busy(self) -> None:
        self._busy += 1
        self._refresh_wake_pause()

    def _end_busy(self) -> None:
        self._busy = max(0, self._busy - 1)
        self._refresh_wake_pause()

    def _show_bubble(self) -> None:
        self._open_caption(save=False)

    def _resize_bubble(self, extra_lines: int) -> None:
        """Grow the bubble upward for wrapped replies (bottom edge stays put)."""
        extra = max(0, min(6, extra_lines))
        h = 134 + extra * 18
        prev_h = self._bubble_h
        self._bubble_h = h
        try:
            if self.root.state() != "withdrawn":
                x = self.root.winfo_x()
                cur_h = self.root.winfo_height()
                bottom = self.root.winfo_y() + max(prev_h, cur_h if cur_h > 1 else prev_h)
                y = bottom - h
            else:
                x, y = self._bubble_pos
            vx, vy, vw, vh = _virtual_screen_rect()
            x = max(vx, min(x, vx + max(0, vw - self._bubble_w)))
            y = max(vy, min(y, vy + max(0, vh - h)))
            self._bubble_pos = [x, y]
            self.root.geometry(f"{self._bubble_w}x{h}+{x}+{y}")
        except Exception:
            pass

    def _set_msg(self, text: str, color: str = TEXT) -> None:
        self.msg.configure(text=text, fg=color)
        lines = max(1, math.ceil(len(text) / 62))
        self._resize_bubble(lines - 1)

    def _set_status(self, state: str) -> None:
        """Update the always-visible state bubble: listening, thinking, etc."""
        if state == "idle" and getattr(self.engine, "dictation", False):
            state = "dictation"
        styles = {
            "idle": ("● IDLE", DIM),
            "listening": ("● LISTENING", GREEN),
            "thinking": ("● THINKING", ACCENT),
            "typing": ("● TYPING", BLUE),
            "speaking": ("● SPEAKING", BLUE),
            "dictation": ("● DICTATION ON", GREEN),
        }
        text, color = styles.get(state, styles["idle"])
        self._ui_state = state
        self.status_dot.configure(text=text, fg=color)
        self._update_icon_status(state)

    def _keep_on_top(self) -> None:
        """Re-assert topmost so the bubble/icon stays above other windows."""
        if self.always_on_top:
            try:
                if self.root.state() != "withdrawn":
                    self.root.attributes("-topmost", True)
                    self.root.lift()
                if self._icon_win is not None and self._icon_win.state() != "withdrawn":
                    self._icon_win.attributes("-topmost", True)
                    self._icon_win.lift()
            except Exception:
                pass
        self.root.after(2000, self._keep_on_top)

    def _on_escape(self) -> None:
        """Esc clears the input / message; it does not hide the bubble."""
        if self.entry.get() and self.entry.get() != self._placeholder:
            self.entry.delete(0, "end")
            self._show_placeholder()
            return
        if self.always_on_top:
            self._clear_chips()
            self._set_msg("Ready. Give me a command or press MIC.", TEXT)
        else:
            self._hide()

    def _say(self, text: str) -> None:
        self._speak_text(text)

    def _clear_chips(self) -> None:
        for b in self.chip_buttons:
            b.destroy()
        self.chip_buttons.clear()

    def _show_chips(self, options: List[str], commands: Optional[List[str]] = None) -> None:
        self._clear_chips()
        for i, opt in enumerate(options[:4]):
            cmd = commands[i] if commands and i < len(commands) else opt
            b = self.tk.Button(self.chips, text=str(opt)[:26], command=lambda c=cmd: self._on_chip(c),
                               font=("Segoe UI", 9, "bold"), bg="#1f242d", fg=TEXT,
                               activebackground="#334155", activeforeground=TEXT,
                               relief="flat", bd=0, padx=10, pady=2, cursor="hand2")
            b.pack(side="left", padx=(0, 6))
            self.chip_buttons.append(b)

    def _on_chip(self, command: str) -> None:
        self.engine.pending = None  # the chip already picked the choice
        self._submit(command)

    def _before_typing(self) -> None:
        """Called from a worker thread right before EDITH types into a window."""
        ev = threading.Event()
        self.ui_q.put(("hide_sync", ev))
        ev.wait(1.5)

    # -- commands --------------------------------------------------------
    def _on_enter(self) -> None:
        text = self.entry.get().strip()
        if not text or text == self._placeholder:
            return
        self.entry.delete(0, "end")
        self._submit(text)

    def _submit(self, text: str, from_voice: bool = False) -> None:
        text = text.strip()
        if not text:
            return
        self._clear_chips()
        ack = self._ack_for(text) if from_voice else ""
        if ack:
            # Immediate feedback: acknowledge what we are about to do, then run it.
            self._set_msg(ack, BLUE)
            self._speak_text(ack)
            try:
                record_activity("ack", source="voice", text=ack, command=text)
            except Exception:
                pass
        else:
            self._set_msg(f'"{text}"', TEXT)
        self.eq.set_state("thinking")
        self._set_status("thinking")
        self._begin_busy()
        source = "voice" if from_voice else "text"

        def worker() -> None:
            try:
                # Engine calls before_typing() itself whenever it is about to
                # type, so EDITH gets out of the way for local AND AI actions.
                res = self.engine.process(text, progress_cb=lambda s: self.ui_q.put(("progress", s)),
                                          source=source)
                res["_voice"] = from_voice
                res["_heard"] = text
                self.ui_q.put(("result", res))
            except Exception as exc:
                try:
                    record_crash_event("task_exception", traceback.format_exc()[-1500:])
                    record_activity("error", source=source, input=text,
                                    detail=f"task_exception: {exc}")
                except Exception:
                    pass
                self.ui_q.put(("result", {"ok": False, "response": f"Local error: {exc}",
                                          "options": None, "option_commands": None,
                                          "_voice": from_voice, "_heard": text}))

        threading.Thread(target=worker, daemon=True).start()

    def _dictate(self, text: str) -> None:
        """Dictation mode: type a MIC transcript into the active window."""
        self._set_msg(f'Typing: "{text[:60]}"', GREEN)
        self.eq.set_state("thinking")
        self._set_status("typing")
        self._begin_busy()

        def worker() -> None:
            try:
                ok, msg, _ = self.engine.type_text(text)
                self.ui_q.put(("result", {"ok": ok, "response": msg, "action": "dictation_type",
                                          "options": None, "option_commands": None}))
            except Exception as exc:
                try:
                    record_crash_event("task_exception", traceback.format_exc()[-1500:])
                except Exception:
                    pass
                self.ui_q.put(("result", {"ok": False, "response": f"Dictation failed: {exc}",
                                          "action": "dictation_type",
                                          "options": None, "option_commands": None}))

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_dictation(self) -> None:
        self.engine.dictation = not bool(self.engine.dictation)
        if self.engine.dictation:
            self._set_msg("Dictation on (Ctrl+Alt+D toggles). Press MIC or Ctrl+Alt+Space and speak; "
                          "I'll type it into the active window.", GREEN)
            self._set_status("dictation")
        else:
            self._set_msg("Dictation off. Voice commands work normally again.", TEXT)
            self._set_status("idle")

    def _toggle_mic(self) -> None:
        if self.recording:
            # Second press stops a long recording early.
            self._record_stop.set()
            self._set_msg("Finishing listening...", BLUE)
            return
        if not self.stt.available():
            self._set_msg(
                f"Local speech model missing ({self.stt.model_path()}) or Python not found. Typing still works.",
                DIM)
            return
        if self._speaking:
            # Speaker must be off while listening: wait for the current line to end.
            self._pending_listen = True
            self._set_msg("Finishing speech, then listening...", BLUE)
            self.root.after(200, self._try_pending_listen)
            return
        # Drop anything still queued for the speaker before opening the mic.
        self._pending_listen = False
        try:
            self.speaker.stop()
        except Exception:
            pass
        self.recording = True
        self._record_stop.clear()
        self._partial_busy.clear()
        self._refresh_wake_pause()
        self.mic_btn.configure(text="STOP", fg=GREEN)
        self.eq.set_state("listening")
        self._set_status("listening")
        limit = int(self.engine.config.get("long_speech_seconds", 120) or 120)
        self._set_msg(f"Listening... speak (up to {limit}s; MIC or Ctrl+Alt+Space stops)", GREEN)
        self._set_listening_started()
        threading.Thread(target=self._record_worker, daemon=True).start()

    def _set_listening_started(self) -> None:
        self._listen_started = time.time()

    def _partial_progress(self, frames: List[bytes], elapsed: float, rms: float) -> None:
        """Called from record_wav about twice a second: live streaming transcript."""
        if not self.recording:
            return
        self.ui_q.put(("progress", f"Listening... {int(elapsed)}s (MIC to stop)"))
        streaming = bool(self.engine.config.get("streaming_stt", True))
        if not streaming or elapsed < 0.9 or self._partial_busy.is_set():
            return
        now = time.time()
        if now - getattr(self, "_last_partial_at", 0.0) < 1.5:
            return
        self._last_partial_at = now
        self._partial_busy.set()
        snapshot = list(frames)

        def work() -> None:
            tmp = ""
            try:
                import wave

                tmp = tempfile.mktemp(suffix=".wav", prefix="edith_partial_")
                with wave.open(tmp, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b"".join(snapshot))
                text = self.stt.transcribe(tmp)
                if text and self.recording:
                    self.ui_q.put(("partial", text.strip()))
            except Exception:
                pass
            finally:
                self._partial_busy.clear()
                if tmp:
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass

        threading.Thread(target=work, daemon=True).start()

    def _record_worker(self) -> None:
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=".wav", prefix="edith_rec_")
            os.close(fd)
            limit = float(self.engine.config.get("long_speech_seconds", 120) or 120)
            ok = record_wav(tmp_path, max_seconds=limit, initial_timeout=6.0,
                            silence_hold=1.25, stop_event=self._record_stop,
                            on_progress=self._partial_progress,
                            mic_device=str(self.engine.config.get("mic_device") or ""))
            if not ok:
                self.ui_q.put(("voice_result", ""))
                return
            self.ui_q.put(("progress", "Transcribing locally..."))
            self.ui_q.put(("status", "thinking"))
            text = self.stt.transcribe(tmp_path)
            if text is None:
                raise RuntimeError("local speech engine failed to start")
            self.ui_q.put(("voice_result", text))
        except Exception as exc:
            try:
                record_crash_event("voice_exception", traceback.format_exc()[-1500:])
            except Exception:
                pass
            err = type(exc).__name__
            self.ui_q.put(("voice_error", f"{err}: {exc}"))
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

    # -- pumps -----------------------------------------------------------
    def _animate(self) -> None:
        self.eq.animate()
        self.root.after(33, self._animate)

    def _pump(self) -> None:
        now_ts = time.time()
        if now_ts - self._last_reminder_check >= 1.0:
            self._last_reminder_check = now_ts
            try:
                due_items = self.engine.pop_due_reminders()
            except Exception:
                due_items = []
            for item in due_items:
                rtext = str(item.get("text") or "Reminder")
                self._show_bubble()
                self._set_msg(f"Reminder: {rtext}", "#fbbf24")
                try:
                    self.root.bell()
                except Exception:
                    pass
                show_toast("EDITH Reminder", rtext)
                self._speak_text(f"Reminder: {rtext}")
        try:
            while True:
                kind, data = self.ui_q.get_nowait()
                if kind == "toggle":
                    if self.root.state() == "withdrawn":
                        # Remember what the user was looking at before EDITH came up.
                        self.engine.note_foreground()
                        self._toggle_caption()
                        self._activate_self(focus_entry=True)
                    else:
                        self._hide()
                elif kind == "mic_toggle":
                    self._toggle_mic()
                elif kind == "dictation_toggle":
                    self._toggle_dictation()
                elif kind == "mic_changed":
                    self._start_wake_listener()
                elif kind == "wake":
                    rest = str(data or "").strip()
                    # Pop the caption open on wake so the feedback is visible even
                    # when it was hidden behind the small E icon.
                    if self.root.state() == "withdrawn":
                        self._open_caption(save=False)
                    if not rest:
                        if not self.recording:
                            self._set_msg("Yes? Listening...", GREEN)
                            self._listen_after_prompt()
                    elif self.engine.dictation:
                        self._dictate(rest)
                    else:
                        self._submit_voice(rest)
                elif kind == "hide_sync":
                    if self.root.state() != "withdrawn":
                        self.root.withdraw()
                        self._auto_hidden = True
                        # Focus is returning to the user's window; remember it.
                        self.root.after(160, self.engine.note_foreground)
                    if hasattr(data, "set"):
                        data.set()
                elif kind == "progress":
                    self._set_msg(str(data), BLUE)
                elif kind == "partial":
                    if self.recording:
                        self._set_msg(f"Listening: {data}", GREEN)
                elif kind == "status":
                    self._set_status(str(data))
                elif kind == "voice_state":
                    st = str(data)
                    self.eq.set_state(st)
                    if st == "speaking":
                        self._speaking = True
                        self._set_status("speaking")
                        self._refresh_wake_pause()
                    else:
                        self._speaking = False
                        self._refresh_wake_pause()
                        if self._ui_state == "speaking":
                            self._set_status("idle")
                        if self._pending_listen and not self.recording and self._busy == 0:
                            self._pending_listen = False
                            self._toggle_mic()
                elif kind == "result":
                    if self._auto_hidden:
                        self._auto_hidden = False
                        if self.root.state() == "withdrawn":
                            self._open_caption(save=False)
                    voice_in = bool(data.get("_voice"))
                    heard = str(data.get("_heard") or "")
                    resp = str(data.get("response", ""))
                    action = str(data.get("action") or "")
                    ok = bool(data.get("ok"))
                    if voice_in and not ok and action in ("conversation", "empty", "ai_error"):
                        resp = f'I heard "{heard}" but didn\'t understand it. Please repeat.'
                    opts = data.get("options") or None
                    if opts:
                        cmds = data.get("option_commands") or None
                        self._show_chips(list(opts), list(cmds) if cmds else None)
                    self._set_msg(resp, TEXT if ok else "#fbbf24")
                    self.eq.set_state("idle")
                    self._set_status("idle")
                    if action != "dictation_type":
                        self._say(resp)
                    if action == "voice" and not self.engine.config.get("voice_enabled", False):
                        try:
                            self.speaker.stop()
                        except Exception:
                            pass
                        self._speaking = False
                        self._refresh_wake_pause()
                    if action == "dictation":
                        self._set_status("idle" if not self.engine.dictation else "dictation")
                    self._end_busy()
                elif kind == "voice_result":
                    self.recording = False
                    self._record_stop.clear()
                    self.mic_btn.configure(text="MIC", fg="#94a3b8")
                    self.eq.set_state("idle")
                    self._refresh_wake_pause()
                    raw_text = str(data or "").strip()
                    text = raw_text
                    wake_only = False
                    if text:
                        rest = WakeWordListener.parse(text)
                        if rest is not None:
                            wake_only = rest == ""
                            text = rest
                    try:
                        record_activity("stt", source="mic", text=raw_text[:300],
                                        command=text[:300])
                    except Exception:
                        pass
                    if self.root.state() == "withdrawn":
                        self._open_caption(save=False)
                    if wake_only and not text:
                        self._set_msg("Yes? Listening...", GREEN)
                        self._listen_after_prompt()
                    elif text and self.engine.dictation:
                        self._dictate(text)
                    elif text:
                        self._submit_voice(text)
                    else:
                        self._set_status("idle")
                        msg = "I didn't hear anything. Please say 'hi Edith' and try again."
                        self._set_msg(msg, "#fbbf24")
                        self._speak_text(msg)
                elif kind == "voice_error":
                    self.recording = False
                    self._record_stop.clear()
                    self.mic_btn.configure(text="MIC", fg="#94a3b8")
                    self.eq.set_state("idle")
                    self._set_status("idle")
                    self._refresh_wake_pause()
                    try:
                        record_activity("error", source="voice", detail=str(data))
                    except Exception:
                        pass
                    self._set_msg(f"Microphone/speech unavailable: {data}. Typing still works.", "#fbbf24")
        except queue.Empty:
            pass
        self.root.after(40, self._pump)

    def _hide(self) -> None:
        self._show_icon_only(save=True)

    def _quit(self) -> None:
        try:
            self.engine.end_session()
        except Exception:
            pass
        try:
            if self._wake_listener is not None:
                self._wake_listener.stop()
        except Exception:
            pass
        try:
            self._record_stop.set()
            for hk in getattr(self, "_hotkeys", []):
                hk.stop()
            self.speaker.shutdown()
            self.stt.close()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


# ---------------------------------------------------------------------------
# Self-test (no GUI, no side effects)
# ---------------------------------------------------------------------------


def run_selftest() -> int:
    eng = Engine(dry_run=True)
    cases = [
        ("open notepad", "open_app", True),
        ("open kestrel", "open_app", True),
        ("open arke", "open_app", True),
        ("open edge", "open_app", True),
        ("open file explorer", "open_app", True),
        ("open chrome", "open_app", True),
        ("open downloads", "open_app", True),
        ("open smd", "open_app", False),
        ("open crom", "open_app", True),  # fuzzy -> chrome
        ("close notepad", "close_app", True),
        ("close notepad and chrome", "close_app", True),
        ("close notepad and browser", "close_app", True),
        ("open notepad and calculator", "open_app", True),
        ("show logs", "logs", True),
        ("close explorer", "close_app", False),
        ("close *", "close_app", False),
        ("close cmd", "close_app", True),
        ("type hello world", "typing", True),
        ("type hello and press enter", "typing", True),
        ("write message and send", "typing", True),
        ("open notepad and type meeting notes", "direct_typing", True),
        ("open notepad and type hello and press enter", "direct_typing", True),
        ("search for ai news", "browser_search", False),  # offline by default
        ("google quantum computing", "browser_search", False),
        ("minimize window", "window_control", True),
        ("snap window left", "window_control", True),
        ("snap window right", "window_control", True),
        ("show desktop", "window_control", True),
        ("switch window", "window_control", True),
        ("create folder named Project Alpha", "file_op", True),
        ("create file notes.txt", "file_op", True),
        ("list files in downloads", "file_op", True),
        ("system status", "diagnostics", True),
        ("battery", "diagnostics", True),
        ("screenshot", "screenshot", True),
        ("click next", "ui_click", True),
        ("click finish", "ui_click", True),
        # laptop map / navigation / find
        ("go to downloads", "navigate", True),
        ("navigate to c drive", "navigate", True),
        ("open folder downloads", "navigate", True),
        ("show my downloads folder", "navigate", True),
        ("go to zzz nowhere place", "navigate", False),
        ("go to zzz drive", "navigate", False),
        ("drives", "drives", True),
        ("show places", "map", True),
        ("refresh map", "map", True),
        ("where am i", "navigation_info", True),
        ("go up", "explorer_nav", True),
        ("go back", "explorer_nav", True),
        ("find my resume", "find", True),
        ("search files for notes", "find", True),
        # navigation synonyms / paraphrases / place aliases
        ("edith take me to downloads", "navigate", True),
        ("can you please open downloads folder", "navigate", True),
        ("i want to see my pictures", "navigate", True),
        ("jump to documents", "navigate", True),
        ("head to desktop", "navigate", True),
        ("pull up notepad", "navigate", True),
        ("show me music", "navigate", True),
        ("go to my photos", "navigate", True),
        ("go to local disk c", "navigate", True),
        ("where is downloads", "navigation_info", True),
        ("photos", "navigate", True),
        ("my profile", "navigate", True),
        ("desktop", "navigate", True),
        # typing everywhere: focused window, named app, browser/web pages
        ("type hello world", "typing", True),
        ("type hello world in chrome", "direct_typing", True),
        ("type in notepad: meeting at five", "direct_typing", True),
        ("write hello there into antigravity ide", "direct_typing", True),
        ("dictate buy milk in notepad and press enter", "direct_typing", True),
        ("type hello in the search bar", "typing", True),
        ("switch to chrome and type hello", "direct_typing", True),
        ("type in chrome", "typing", False),
        # per-app control maps: what is and isn't supported
        ("controls for chrome", "app_controls", True),
        ("what can you do in notepad", "app_controls", True),
        ("what can you do in gravity ide", "app_controls", True),
        ("what can you do in antigravity app", "app_controls", True),
        ("show app controls", "app_controls", True),
        ("controls for zzz unknown app", "app_controls", False),
        ("controls for kestrel", "app_controls", True),
        ("what can you do in arke", "app_controls", True),
        ("new tab in kestrel", "app_action", True),
        ("close tab in kestrel", "app_action", True),
        ("reload page in browser", "app_action", True),
        ("find in page in chrome", "app_action", True),
        ("zoom in in chrome", "app_action", True),
        ("zoom in in kestrel", "app_action", True),
        ("save file in notepad", "app_action", True),
        ("command palette in antigravity ide", "app_action", True),
        ("open terminal in vscode", "app_action", True),
        ("command palette in notepad", "app_action", False),
        ("new folder in arke", "app_action", False),
        ("new tab in paint", "app_action", False),
        # dictation mode toggle
        ("dictate", "dictation", True),
        ("stop dictation", "dictation", True),
        # personalization memory
        ("my name is Manjunath", "memory", True),
        ("what is my name", "memory", True),
        ("remember my favorite color is blue", "memory", True),
        ("what do you remember about color", "memory", True),
        ("what is my favorite color", "memory", True),
        ("show memory", "memory", True),
        ("forget everything", "memory", True),
        # date, time, calendar
        ("what time is it", "date_time", True),
        ("what is today's date", "date_time", True),
        ("date and time", "date_time", True),
        ("what's on my calendar", "calendar", True),
        # reminders
        ("remind me in 10 minutes to stretch", "reminder", True),
        ("remind me at 5:30 pm to call mom", "reminder", True),
        ("remind me tomorrow at 9 am to meet", "reminder", True),
        ("show reminders", "reminder", True),
        ("cancel reminder 1", "reminder", True),
        ("clear reminders", "reminder", True),
        ("set a timer for 30 seconds", "reminder", True),
        ("clear reminders", "reminder", True),
        # updates and crash report
        ("check for updates", "updates", True),
        ("what's new", "updates", True),
        ("crash report", "crash_report", True),
        ("clear crash log", "crash_report", True),
        # microphone / wake-word diagnostics and selection
        ("mic status", "mic", True),
        ("list microphone", "mic", True),
        ("list microphones", "mic", True),
        ("why is wake word not working", "mic", True),
        ("wake word off", "mic", True),
        ("wake word on", "mic", True),
        # voices
        ("use male voice", "voice", True),
        ("use female voice", "voice", True),
        ("voice status", "voice", True),
        ("speak faster", "voice", True),
        ("speak slower", "voice", True),
        ("voice off", "voice", True),
        ("voice on", "voice", True),
        # app settings pages
        ("open wifi settings", "settings", True),
        ("open bluetooth settings", "settings", True),
        ("show sound settings", "settings", True),
        # web navigation and site search in Kestrel
        ("open youtube", "open_app", True),
        ("open whatsapp", "open_app", True),
        ("open whats app through browser", "open_app", True),
        ("open whatsapp web in browser", "open_app", True),
        ("go to github.com", "navigate", True),
        ("search youtube for python tutorial", "web_navigate", True),
        ("youtube search lofi", "web_navigate", True),
        # search everywhere
        ("search everywhere for resume", "search_everywhere", True),
        ("find notes.txt anywhere", "search_everywhere", True),
        # Spotify / media keys
        ("play music", "media", True),
        ("play song despacito on spotify", "media", True),
        ("pause music", "media", True),
        ("next song", "media", True),
        ("previous track", "media", True),
        ("volume up", "media", True),
        ("mute", "media", True),
        # greetings / wake normalization (bare "hello" now greets)
        ("hello", "greeting", True),
        ("hi edith", "greeting", True),
        ("who are you", "identity", True),
        ("spell your name", "identity", True),
        ("what does edith stand for", "identity", True),
        # optional AI layer is off by default
        ("ai status", "ai", True),
        ("ask ai what is the weather", "ai", False),
    ]
    failures = 0
    for text, action, expect_ok in cases:
        res = eng.process(text)
        got_ok = bool(res["ok"])
        ok = got_ok == expect_ok and (action is None or res["action"] == action)
        if not ok:
            failures += 1
        print(f"[{'PASS' if ok else 'FAIL'}] {text!r:46} -> {res['action']:14} ok={got_ok} | {res['response'][:70]}")
    # unprotected sanity
    assert is_protected_process("explorer") and is_protected_process("EXPLORER.EXE")
    assert not is_protected_process("notepad.exe")
    # v2 helpers
    assert WakeWordListener.parse("hi edith open notepad") == "open notepad"
    assert WakeWordListener.parse("hey edith, what time is it") == "what time is it"
    assert WakeWordListener.parse("hey edith") == ""
    assert WakeWordListener.parse("hello there") is None
    assert WakeWordListener.parse("hi edit open notepad") == "open notepad"
    assert WakeWordListener.parse("hi eddie") == ""
    assert WakeWordListener.parse("e d i t h what time is it") == "what time is it"
    assert WakeWordListener.parse("hi there edith") == ""
    assert WakeWordListener.parse("okay edith open calc") == "open calc"
    assert WakeWordListener.parse("um hi edith") == ""
    assert WakeWordListener.parse("edit this file") is None
    assert WakeWordListener.parse("Hi Edith, open note pad.") == "open note pad"
    # Whisper mis-hearings of "hi edith" still wake when a command follows.
    assert WakeWordListener.parse("I edit close mode pad and browser.") == "close mode pad and browser"
    assert WakeWordListener.parse("I eat its open note pad.") == "open note pad"
    assert WakeWordListener.parse("I edit.") is None
    assert WakeWordListener.parse("I edit files in vs code") is None
    assert _is_virtual_mic_name("Virtual Mic (Virtual Mic for AudioRelay)")
    assert _is_virtual_mic_name("Stereo Mix (Realtek Audio)")
    assert not _is_virtual_mic_name("Microphone (Realtek(R) Audio)")
    assert DEFAULT_CONFIG["voice_enabled"] is False
    assert DEFAULT_CONFIG["voice_pitch"] == 0
    assert DEFAULT_CONFIG["caption_visible"] is False
    assert web_url_for("github.com") == "https://github.com"
    assert web_url_for("youtube") == "https://www.youtube.com"
    assert web_url_for("notes.txt") is None
    assert parse_hotkey("ctrl+alt+space") == (0x20, 0x0003)
    assert Speaker.NEURAL_VOICES["male"] == "en-US-GuyNeural"
    assert Speaker.NEURAL_VOICES["female"] == "en-US-AvaNeural"
    assert speakable_text("EDITH online. E.D.I.T.H. ready.") == "Edith online. Edith ready."
    assert _version_tuple("2.0.0") > _version_tuple("1.9.9")
    print(f"\nselftest: {len(cases) - failures}/{len(cases)} passed")
    return 1 if failures else 0


# ---------------------------------------------------------------------------


def _install_crash_hooks() -> None:
    """Record uncaught exceptions to crash.log so 'crash report' can explain them."""
    def _hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        try:
            detail = "".join(traceback.format_exception(exc_type, exc, tb))[-4000:]
            record_crash_event("uncaught_exception", detail)
        except Exception:
            pass
        try:
            sys.__excepthook__(exc_type, exc, tb)
        except Exception:
            pass

    sys.excepthook = _hook
    if hasattr(threading, "excepthook"):
        def _thread_hook(args) -> None:
            if args.exc_type is SystemExit:
                return
            try:
                name = args.thread.name if args.thread is not None else "thread"
                detail = f"{name}: {args.exc_type.__name__}: {args.exc_value}"
                if args.exc_traceback is not None:
                    detail += "\n" + "".join(traceback.format_tb(args.exc_traceback))[-1500:]
                record_crash_event("thread_exception", detail)
            except Exception:
                pass

        threading.excepthook = _thread_hook


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(run_selftest())
    if "--version" in sys.argv:
        print(f"EDITH {VERSION}")
        return
    if "--crash-report" in sys.argv:
        eng = Engine(dry_run=True)
        ok, msg = eng.crash_report()
        print(msg)
        return
    if "--test-voice" in sys.argv:
        cfg = _load_config()
        for arg in sys.argv:
            if arg.startswith("--voice="):
                cfg["voice_gender"] = arg.split("=", 1)[1].strip().lower()
        print(f"[EDITH] Voice test ({cfg.get('voice_gender', 'female')})...")
        Speaker(config=cfg).say_now("E.D.I.T.H. audio synthesis online and operational.")
        return
    _install_crash_hooks()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp UI on scaled displays
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("stark.edith.local")
    except Exception:
        pass
    try:
        EdithApp().run()
    except Exception:
        record_crash_event("uncaught_exception", traceback.format_exc()[-4000:])
        raise


if __name__ == "__main__":
    main()
