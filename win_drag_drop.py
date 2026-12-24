# -*- coding: utf-8 -*-
"""Windows 原生文件拖放（WM_DROPFILES，纯 ctypes，无第三方依赖）。

用法::

    hook = DropFilesHook(root.winfo_id(), on_drop_paths)
    hook.install()
    ...
    hook.uninstall()

on_drop_paths(paths) 在窗口过程（Tk 主线程）中被调用，只应做入队等极轻量操作，
不要在里面直接操作 Tk 控件。文件与文件夹都可以拖入；路径为完整 Unicode 路径。
"""
import ctypes
import sys
from ctypes import wintypes as wt

WM_DROPFILES = 0x0233
GWL_WNDPROC = -4

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, WPARAM, LPARAM)

if sys.platform != "win32":  # pragma: no cover
    raise ImportError("DropFilesHook 仅支持 Windows")

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

if ctypes.sizeof(ctypes.c_void_p) == 8:
    _GetWindowLong = _user32.GetWindowLongPtrW
    _SetWindowLong = _user32.SetWindowLongPtrW
else:  # pragma: no cover - 32-bit fallback
    _GetWindowLong = _user32.GetWindowLongW
    _SetWindowLong = _user32.SetWindowLongW

_GetWindowLong.argtypes = [wt.HWND, ctypes.c_int]
_GetWindowLong.restype = ctypes.c_void_p
_SetWindowLong.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
_SetWindowLong.restype = ctypes.c_void_p

_user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, WPARAM, LPARAM]
_user32.CallWindowProcW.restype = LRESULT

_shell32.DragAcceptFiles.argtypes = [wt.HWND, wt.BOOL]
_shell32.DragAcceptFiles.restype = None
_shell32.DragQueryFileW.argtypes = [wt.HANDLE, wt.UINT, wt.LPWSTR, wt.UINT]
_shell32.DragQueryFileW.restype = wt.UINT
_shell32.DragFinish.argtypes = [wt.HANDLE]
_shell32.DragFinish.restype = None


class DropFilesHook:
    """给指定 HWND 安装 WM_DROPFILES 接收器（子类化窗口过程并转发原过程）。"""

    def __init__(self, hwnd, on_drop_paths):
        self.hwnd = int(hwnd)
        self._callback = on_drop_paths
        self._old_proc = None
        self._proc = WNDPROC(self._wndproc)  # 必须持有引用，防止回调被回收
        self._installed = False

    def install(self):
        if self._installed:
            return
        if not self.hwnd:
            raise OSError("无效的窗口句柄")
        old = _GetWindowLong(self.hwnd, GWL_WNDPROC)
        if not old:
            raise ctypes.WinError(ctypes.get_last_error())
        self._old_proc = ctypes.c_void_p(old)
        prev = _SetWindowLong(self.hwnd, GWL_WNDPROC, ctypes.cast(self._proc, ctypes.c_void_p))
        if not prev:
            err = ctypes.get_last_error()
            if err:
                self._old_proc = None
                raise ctypes.WinError(err)
        _shell32.DragAcceptFiles(self.hwnd, True)
        self._installed = True

    def uninstall(self):
        if not self._installed:
            return
        try:
            _shell32.DragAcceptFiles(self.hwnd, False)
            cur = _GetWindowLong(self.hwnd, GWL_WNDPROC)
            mine = ctypes.cast(self._proc, ctypes.c_void_p).value
            if cur and mine and cur == mine and self._old_proc is not None:
                _SetWindowLong(self.hwnd, GWL_WNDPROC, self._old_proc)
        finally:
            self._installed = False

    def _read_drop(self, hdrop):
        paths = []
        try:
            count = _shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
            for i in range(int(count)):
                length = _shell32.DragQueryFileW(hdrop, i, None, 0)
                if not length:
                    continue
                buf = ctypes.create_unicode_buffer(length + 1)
                got = _shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                if got:
                    paths.append(buf.value)
        finally:
            _shell32.DragFinish(hdrop)
        return paths

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_DROPFILES:
            try:
                paths = self._read_drop(wparam)
                if paths and self._callback is not None:
                    self._callback(paths)
            except Exception:  # noqa - 绝不能让异常穿过 ctypes 回调
                pass
            return 0
        return _user32.CallWindowProcW(self._old_proc, hwnd, msg, wparam, lparam)
