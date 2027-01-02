# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Windows 单实例互斥锁与跨进程窗口唤醒工具（命名互斥体 + 命名事件 + 前台授权）。"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Callable

DEFAULT_MUTEX_NAME = "Local\\UFiie.Velo.SingleInstance"
DEFAULT_ACTIVATE_EVENT_NAME = "Local\\UFiie.Velo.Activate"
DEFAULT_PID_MAP_NAME = "Local\\UFiie.Velo.SingleInstance.Pid"

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
FILE_MAP_READ = 0x0004
PAGE_READWRITE = 0x04
FILE_MAP_WRITE = 0x0002
WAIT_OBJECT_0 = 0
WAIT_FAILED = 0xFFFFFFFF
INFINITE = 0xFFFFFFFF
ASFW_ANY = 0xFFFFFFFF


def _get_win32_apis():
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    kernel32.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = wintypes.HANDLE

    kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenEventW.restype = wintypes.HANDLE

    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL

    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    kernel32.CreateFileMappingW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateFileMappingW.restype = wintypes.HANDLE

    kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenFileMappingW.restype = wintypes.HANDLE

    kernel32.MapViewOfFile.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    kernel32.MapViewOfFile.restype = wintypes.LPVOID

    kernel32.UnmapViewOfFile.argtypes = [wintypes.LPVOID]
    kernel32.UnmapViewOfFile.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    user32.AllowSetForegroundWindow.restype = wintypes.BOOL

    return wintypes, kernel32, user32


class SingleInstanceGuard:
    """保证同一 Windows 用户会话内仅运行一个 Velo 实例，并支持唤醒已有窗口。"""

    def __init__(
        self,
        mutex_name: str = DEFAULT_MUTEX_NAME,
        event_name: str = DEFAULT_ACTIVATE_EVENT_NAME,
        pid_map_name: str = DEFAULT_PID_MAP_NAME,
    ) -> None:
        self.mutex_name = mutex_name
        self.event_name = event_name
        self.pid_map_name = pid_map_name
        self.is_primary = False
        self._mutex = None
        self._activate_event = None
        self._stop_event = None
        self._pid_map = None
        self._pid_view = None
        self._listener_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._released = False

    def acquire(self) -> bool:
        """尝试获取单实例锁。首个实例返回 True，已存在实例返回 False。"""
        if os.name != "nt":
            self.is_primary = True
            return True

        wintypes, kernel32, _ = _get_win32_apis()
        mutex = kernel32.CreateMutexW(None, False, self.mutex_name)
        err = ctypes.get_last_error()
        if not mutex:
            # 异常情况下不阻断用户启动
            self.is_primary = True
            return True

        if err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(mutex)
            self.is_primary = False
            return False

        self._mutex = mutex
        self._activate_event = kernel32.CreateEventW(None, False, False, self.event_name)
        self._stop_event = kernel32.CreateEventW(None, True, False, None)

        invalid_handle = wintypes.HANDLE(-1).value
        pid_map = kernel32.CreateFileMappingW(
            invalid_handle,
            None,
            PAGE_READWRITE,
            0,
            4,
            self.pid_map_name,
        )
        if pid_map:
            view = kernel32.MapViewOfFile(pid_map, FILE_MAP_WRITE, 0, 0, 4)
            if view:
                ctypes.c_uint32.from_address(view).value = int(os.getpid())
                self._pid_map = pid_map
                self._pid_view = view
            else:
                kernel32.CloseHandle(pid_map)

        self.is_primary = True
        self._released = False
        return True

    def _read_existing_pid(self) -> int:
        if os.name != "nt":
            return 0
        _, kernel32, _ = _get_win32_apis()
        mapping = kernel32.OpenFileMappingW(FILE_MAP_READ, False, self.pid_map_name)
        if not mapping:
            return 0
        try:
            view = kernel32.MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, 4)
            if not view:
                return 0
            try:
                return int(ctypes.c_uint32.from_address(view).value)
            finally:
                kernel32.UnmapViewOfFile(view)
        finally:
            kernel32.CloseHandle(mapping)

    def signal_existing(self, retry_timeout_sec: float = 1.0) -> bool:
        """授权前台焦点并唤醒已运行的主实例窗口。"""
        if os.name != "nt":
            return False

        _, kernel32, user32 = _get_win32_apis()
        existing_pid = self._read_existing_pid()
        try:
            user32.AllowSetForegroundWindow(existing_pid if existing_pid > 0 else ASFW_ANY)
        except Exception:
            pass

        deadline = time.monotonic() + max(0.0, retry_timeout_sec)
        while True:
            event = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, self.event_name)
            if event:
                try:
                    return bool(kernel32.SetEvent(event))
                finally:
                    kernel32.CloseHandle(event)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def start_listener(self, on_activate: Callable[[], None]) -> None:
        """在后台守护线程监听后续实例的唤醒信号。"""
        if os.name != "nt" or not self.is_primary:
            return
        if not self._activate_event or not self._stop_event:
            return
        with self._lock:
            if self._listener_thread is not None or self._released:
                return
            wintypes, kernel32, _ = _get_win32_apis()
            handles = (wintypes.HANDLE * 2)(self._stop_event, self._activate_event)

            def _listen() -> None:
                while True:
                    wait_res = kernel32.WaitForMultipleObjects(2, handles, False, INFINITE)
                    if wait_res == WAIT_OBJECT_0 or wait_res == WAIT_FAILED:
                        break
                    if wait_res == WAIT_OBJECT_0 + 1:
                        try:
                            on_activate()
                        except Exception:
                            pass

            thread = threading.Thread(target=_listen, name="velo-single-instance", daemon=True)
            self._listener_thread = thread
            thread.start()

    def release(self) -> None:
        """停止监听线程并释放所有内核句柄（幂等）。"""
        if os.name != "nt":
            return
        with self._lock:
            if self._released:
                return
            self._released = True
            stop_event = self._stop_event
            activate_event = self._activate_event
            pid_view = self._pid_view
            pid_map = self._pid_map
            mutex = self._mutex
            listener = self._listener_thread
            self._stop_event = None
            self._activate_event = None
            self._pid_view = None
            self._pid_map = None
            self._mutex = None
            self._listener_thread = None

        _, kernel32, _ = _get_win32_apis()
        if stop_event:
            try:
                kernel32.SetEvent(stop_event)
            except Exception:
                pass
        if listener is not None and listener is not threading.current_thread():
            listener.join(timeout=1.5)

        if pid_view:
            try:
                kernel32.UnmapViewOfFile(pid_view)
            except Exception:
                pass
        for handle in (stop_event, activate_event, pid_map, mutex):
            if handle:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass
