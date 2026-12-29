#!/usr/bin/env python3
"""Zero-PyObjC macOS system probes and low-power window helpers via ctypes.

Keeps the long-running daemon footprint around ~10 MB instead of loading
PyObjC/AppKit/Quartz (~41 MB) and Apple Vision/CoreML (~100+ MB).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
import subprocess
import threading
import time
from typing import Any

WECHAT_BUNDLE_ID = "com.tencent.xinWeChat"
WECHAT_EXEC_SUFFIX = "/WeChat.app/Contents/MacOS/WeChat"

_kCFStringEncodingUTF8 = 0x08000100
_kCFNumberSInt64Type = 4
_kCFNumberFloat64Type = 6
_kCGWindowListOptionOnScreenOnly = 1
_kCGWindowListExcludeDesktopElements = 16


@dataclass(frozen=True, slots=True)
class WeChatWindowState:
    pid: int | None
    running: bool
    frontmost: bool
    hidden: bool
    onscreen_main: bool
    any_ax_window: bool
    main_size: tuple[int, int] | None = None

    @property
    def explicitly_hidden_or_closed(self) -> bool:
        """True when user pressed Cmd+H (hidden) or Cmd+W (no AX windows)."""
        return self.running and (self.hidden or not self.any_ax_window)


class _MacOSBindings:
    """Lazy-initialized ctypes bindings with cached CFString constants."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready = False
        self.cg: Any = None
        self.cf: Any = None
        self.as_lib: Any = None
        self.iokit: Any = None
        self.libproc: Any = None
        self.k_cf_bool_true: ctypes.c_void_p | None = None
        self.keys: dict[str, ctypes.c_void_p] = {}

    def ensure(self) -> bool:
        if self._ready:
            return True
        with self._lock:
            if self._ready:
                return True
            try:
                cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
                cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                as_lib = ctypes.CDLL(
                    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
                )
                iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
                libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")

                # Permissions
                as_lib.AXIsProcessTrusted.argtypes = []
                as_lib.AXIsProcessTrusted.restype = ctypes.c_bool
                cg.CGPreflightScreenCaptureAccess.argtypes = []
                cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool

                # CoreFoundation
                cf.CFRelease.argtypes = [ctypes.c_void_p]
                cf.CFRelease.restype = None
                cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
                cf.CFArrayGetCount.restype = ctypes.c_long
                cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
                cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
                cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                cf.CFDictionaryGetValue.restype = ctypes.c_void_p
                cf.CFStringCreateWithCString.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_uint32,
                ]
                cf.CFStringCreateWithCString.restype = ctypes.c_void_p
                cf.CFStringGetCString.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_long,
                    ctypes.c_uint32,
                ]
                cf.CFStringGetCString.restype = ctypes.c_bool
                cf.CFNumberGetValue.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.c_void_p,
                ]
                cf.CFNumberGetValue.restype = ctypes.c_bool
                cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
                cf.CFBooleanGetValue.restype = ctypes.c_bool

                # CoreGraphics
                cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
                cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
                cg.CGSessionCopyCurrentDictionary.argtypes = []
                cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p

                # AXUIElement
                as_lib.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
                as_lib.AXUIElementCreateApplication.restype = ctypes.c_void_p
                as_lib.AXUIElementCopyAttributeValue.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                as_lib.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
                as_lib.AXUIElementSetAttributeValue.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ]
                as_lib.AXUIElementSetAttributeValue.restype = ctypes.c_int32

                # IOKit power source
                iokit.IOPSCopyPowerSourcesInfo.argtypes = []
                iokit.IOPSCopyPowerSourcesInfo.restype = ctypes.c_void_p
                iokit.IOPSGetProvidingPowerSourceType.argtypes = [ctypes.c_void_p]
                iokit.IOPSGetProvidingPowerSourceType.restype = ctypes.c_void_p

                # libproc
                libproc.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
                libproc.proc_listallpids.restype = ctypes.c_int
                libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                libproc.proc_pidpath.restype = ctypes.c_int

                self.cg = cg
                self.cf = cf
                self.as_lib = as_lib
                self.iokit = iokit
                self.libproc = libproc
                self.k_cf_bool_true = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue")

                for name in (
                    "kCGWindowOwnerPID",
                    "kCGWindowOwnerName",
                    "kCGWindowLayer",
                    "kCGWindowBounds",
                    "Width",
                    "Height",
                    "CGSSessionScreenIsLocked",
                    "AXFrontmost",
                    "AXHidden",
                    "AXWindows",
                ):
                    self.keys[name] = cf.CFStringCreateWithCString(
                        None, name.encode("utf-8"), _kCFStringEncodingUTF8
                    )
                self._ready = True
                return True
            except Exception:
                return False

    def read_cfstr(self, ptr: Any) -> str:
        if not ptr:
            return ""
        buf = ctypes.create_string_buffer(512)
        if self.cf.CFStringGetCString(ptr, buf, 512, _kCFStringEncodingUTF8):
            return buf.value.decode("utf-8", errors="replace")
        return ""

    def read_int64(self, ptr: Any) -> int | None:
        if not ptr:
            return None
        val = ctypes.c_int64(0)
        if self.cf.CFNumberGetValue(ptr, _kCFNumberSInt64Type, ctypes.byref(val)):
            return int(val.value)
        return None

    def read_float64(self, ptr: Any) -> float | None:
        if not ptr:
            return None
        val = ctypes.c_double(0.0)
        if self.cf.CFNumberGetValue(ptr, _kCFNumberFloat64Type, ctypes.byref(val)):
            return float(val.value)
        return None


_B = _MacOSBindings()
_NOTIFY_LOCK = threading.Lock()
_LAST_NOTIFY_AT: dict[str, float] = {}


def check_permissions() -> tuple[bool, bool]:
    if not _B.ensure():
        return False, False
    return bool(_B.as_lib.AXIsProcessTrusted()), bool(_B.cg.CGPreflightScreenCaptureAccess())


def get_pid_path(pid: int) -> str:
    if pid <= 0 or not _B.ensure():
        return ""
    buf = ctypes.create_string_buffer(4096)
    length = _B.libproc.proc_pidpath(int(pid), buf, 4096)
    if length <= 0:
        return ""
    return buf.value.decode("utf-8", errors="replace")


def find_wechat_pid() -> int | None:
    """Zero-fork lookup of the running WeChat main process PID via libproc."""
    if not _B.ensure():
        return None
    count_hint = _B.libproc.proc_listallpids(None, 0)
    if count_hint <= 0:
        return None
    capacity = count_hint + 128
    pids = (ctypes.c_int * capacity)()
    actual = _B.libproc.proc_listallpids(pids, ctypes.sizeof(pids))
    if actual <= 0:
        return None
    path_buf = ctypes.create_string_buffer(4096)
    for i in range(min(actual, capacity)):
        pid = int(pids[i])
        if pid <= 0:
            continue
        if _B.libproc.proc_pidpath(pid, path_buf, 4096) <= 0:
            continue
        if path_buf.value.decode("utf-8", errors="replace").endswith(WECHAT_EXEC_SUFFIX):
            return pid
    return None


def _ax_copy_bool(app_el: Any, key_name: str) -> bool:
    out = ctypes.c_void_p()
    err = _B.as_lib.AXUIElementCopyAttributeValue(app_el, _B.keys[key_name], ctypes.byref(out))
    if err != 0 or not out.value:
        return False
    try:
        return bool(_B.cf.CFBooleanGetValue(out))
    finally:
        _B.cf.CFRelease(out)


def _ax_window_count(app_el: Any) -> int:
    out = ctypes.c_void_p()
    err = _B.as_lib.AXUIElementCopyAttributeValue(app_el, _B.keys["AXWindows"], ctypes.byref(out))
    if err != 0 or not out.value:
        return 0
    try:
        return int(_B.cf.CFArrayGetCount(out))
    finally:
        _B.cf.CFRelease(out)


def get_wechat_window_state(
    *,
    min_width: float = 360.0,
    min_height: float = 260.0,
    pid: int | None = None,
) -> WeChatWindowState:
    """Inspect WeChat process and main-window mapping in ~1ms without PyObjC."""
    if not _B.ensure():
        return WeChatWindowState(None, False, False, False, False, False)

    wx_pid = pid if (pid is not None and pid > 0) else find_wechat_pid()
    if wx_pid is None:
        return WeChatWindowState(None, False, False, False, False, False)

    # Confirm the provided PID is still alive
    try:
        os.kill(wx_pid, 0)
    except OSError:
        return WeChatWindowState(None, False, False, False, False, False)

    frontmost = False
    hidden = False
    any_ax_window = False
    app_el = _B.as_lib.AXUIElementCreateApplication(int(wx_pid))
    if app_el:
        try:
            frontmost = _ax_copy_bool(app_el, "AXFrontmost")
            hidden = _ax_copy_bool(app_el, "AXHidden")
            any_ax_window = _ax_window_count(app_el) > 0
        finally:
            _B.cf.CFRelease(app_el)

    onscreen_main = False
    main_size: tuple[int, int] | None = None
    arr = _B.cg.CGWindowListCopyWindowInfo(
        _kCGWindowListOptionOnScreenOnly | _kCGWindowListExcludeDesktopElements,
        0,
    )
    if arr:
        try:
            count = _B.cf.CFArrayGetCount(arr)
            k_pid = _B.keys["kCGWindowOwnerPID"]
            k_layer = _B.keys["kCGWindowLayer"]
            k_bounds = _B.keys["kCGWindowBounds"]
            k_w = _B.keys["Width"]
            k_h = _B.keys["Height"]
            for i in range(count):
                d = _B.cf.CFArrayGetValueAtIndex(arr, i)
                if not d:
                    continue
                owner_pid = _B.read_int64(_B.cf.CFDictionaryGetValue(d, k_pid))
                if owner_pid != wx_pid:
                    continue
                layer = _B.read_int64(_B.cf.CFDictionaryGetValue(d, k_layer))
                if layer != 0:
                    continue
                bounds = _B.cf.CFDictionaryGetValue(d, k_bounds)
                if not bounds:
                    continue
                w = _B.read_float64(_B.cf.CFDictionaryGetValue(bounds, k_w)) or 0.0
                h = _B.read_float64(_B.cf.CFDictionaryGetValue(bounds, k_h)) or 0.0
                if w >= min_width and h >= min_height:
                    onscreen_main = True
                    main_size = (int(w), int(h))
                    break
        finally:
            _B.cf.CFRelease(arr)

    return WeChatWindowState(
        pid=wx_pid,
        running=True,
        frontmost=frontmost,
        hidden=hidden,
        onscreen_main=onscreen_main,
        any_ax_window=any_ax_window,
        main_size=main_size,
    )


def has_onscreen_main_window(*, min_width: float = 360.0, min_height: float = 260.0) -> bool:
    return get_wechat_window_state(min_width=min_width, min_height=min_height).onscreen_main


def hide_wechat_if_inactive(pid: int | None = None) -> bool:
    """Silently hide WeChat via AXHidden ONLY when it is not the user's active app."""
    if not _B.ensure():
        return False
    wx_pid = pid if (pid is not None and pid > 0) else find_wechat_pid()
    if wx_pid is None:
        return False
    app_el = _B.as_lib.AXUIElementCreateApplication(int(wx_pid))
    if not app_el:
        return False
    try:
        if _ax_copy_bool(app_el, "AXFrontmost"):
            return False
        err = _B.as_lib.AXUIElementSetAttributeValue(
            app_el,
            _B.keys["AXHidden"],
            _B.k_cf_bool_true.value,
        )
        return err == 0
    finally:
        _B.cf.CFRelease(app_el)


def reopen_wechat_window_softly(
    *,
    stop_event: threading.Event | None = None,
    timeout_seconds: float = 2.0,
) -> bool:
    """Map WeChat's main window in the background without stealing focus or popping up."""
    try:
        if has_onscreen_main_window():
            return True
        subprocess.run(
            ["open", "-g", "-b", WECHAT_BUNDLE_ID],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        deadline = time.monotonic() + max(0.4, timeout_seconds)
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return False
            if has_onscreen_main_window():
                return True
            if stop_event is not None:
                stop_event.wait(0.12)
            else:
                time.sleep(0.12)
        return False
    except Exception:
        return False


def is_screen_locked() -> bool:
    """Return True if the macOS console screen is currently locked."""
    if not _B.ensure():
        return False
    sess = _B.cg.CGSessionCopyCurrentDictionary()
    if not sess:
        return False
    try:
        ptr = _B.cf.CFDictionaryGetValue(sess, _B.keys["CGSSessionScreenIsLocked"])
        return bool(_B.cf.CFBooleanGetValue(ptr)) if ptr else False
    finally:
        _B.cf.CFRelease(sess)


def is_on_battery() -> bool:
    """Return True when the Mac is running on battery power."""
    if not _B.ensure():
        return False
    psi = _B.iokit.IOPSCopyPowerSourcesInfo()
    if not psi:
        return False
    try:
        ptype = _B.iokit.IOPSGetProvidingPowerSourceType(psi)
        return "battery" in _B.read_cfstr(ptype).lower()
    finally:
        _B.cf.CFRelease(psi)


def send_macos_notification(
    key: str,
    title: str,
    message: str,
    *,
    cooldown_seconds: float = 3600.0,
) -> bool:
    """Send a throttled macOS notification for critical degraded states only."""
    now = time.monotonic()
    with _NOTIFY_LOCK:
        last = _LAST_NOTIFY_AT.get(key, -1e9)
        if now - last < cooldown_seconds:
            return False
        _LAST_NOTIFY_AT[key] = now
    try:
        # Pass strings via argv to completely eliminate AppleScript injection.
        script = 'on run {t, m}\ndisplay notification m with title t\nend run'
        subprocess.run(
            ["osascript", "-e", script, "--", title[:80], message[:240]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return True
    except Exception:
        return False
