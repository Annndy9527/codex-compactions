"""The small Win32 surface used by the Codex compaction tray (64-bit Python)."""
from collections import deque
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
import struct
from uuid import NAMESPACE_DNS, uuid5

APP_ID = 'OpenAI.Codex_2p2nqsd0c76g0!App'
# Stable across installations, independent of any user, machine or installation path.
GUID = uuid5(NAMESPACE_DNS, 'codex-compactions.invalid')
HOST = 'CodexCompactions-' + str(GUID)
MUTEX = 'Local\\' + HOST
CALLBACK = 0x8000 + 41
WM_CLOSE = 0x10
WM_CONTEXTMENU = 0x7B
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_GUID = 0x20
LRESULT = c.c_ssize_t
WNDPROC = c.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
kernel = c.WinDLL('kernel32', use_last_error=True)
user = c.WinDLL('user32', use_last_error=True)
shell = c.WinDLL('shell32', use_last_error=True)
gdi = c.WinDLL('gdi32', use_last_error=True)


def api(dll, function, result, *args):
    fn = getattr(dll, function)
    fn.restype, fn.argtypes = result, args
    return fn


def check(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


CloseHandle = api(kernel, 'CloseHandle', w.BOOL, w.HANDLE)
OpenProcess = api(kernel, 'OpenProcess', w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
WaitForSingleObject = api(kernel, 'WaitForSingleObject', w.DWORD, w.HANDLE, w.DWORD)
GetApplicationUserModelId = api(kernel, 'GetApplicationUserModelId', w.LONG, w.HANDLE,
                                c.POINTER(w.DWORD), w.LPWSTR)
QueryFullProcessImageName = api(kernel, 'QueryFullProcessImageNameW', w.BOOL, w.HANDLE,
                                w.DWORD, w.LPWSTR, c.POINTER(w.DWORD))
ProcessIdToSessionId = api(kernel, 'ProcessIdToSessionId', w.BOOL, w.DWORD, c.POINTER(w.DWORD))


@contextmanager
def singleton(name=MUTEX):
    create = api(kernel, 'CreateMutexW', w.HANDLE, c.c_void_p, w.BOOL, w.LPCWSTR)
    c.set_last_error(0)
    handle = check(create(None, False, name))
    try:
        yield c.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    finally:
        CloseHandle(handle)


class ProcessEntry(c.Structure):
    _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD),
                ('heap', c.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                ('exe', w.WCHAR * 260)]


def processes():
    snapshot = api(kernel, 'CreateToolhelp32Snapshot', w.HANDLE, w.DWORD, w.DWORD)(2, 0)
    if snapshot == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        first = api(kernel, 'Process32FirstW', w.BOOL, w.HANDLE, c.POINTER(ProcessEntry))
        advance = api(kernel, 'Process32NextW', w.BOOL, w.HANDLE, c.POINTER(ProcessEntry))
        item = ProcessEntry(size=c.sizeof(ProcessEntry))
        results = []
        more = first(snapshot, c.byref(item))
        while more:
            results.append((item.pid, item.parent, item.exe))
            more = advance(snapshot, c.byref(item))
        return results
    finally:
        CloseHandle(snapshot)


def roots(entries):
    desktop = [(pid, parent) for pid, parent, name in entries
               if name.lower() in ('chatgpt.exe', 'codex.exe')]
    children = {pid for pid, parent in desktop}
    return [pid for pid, parent in desktop if parent not in children]


def matches(app_id, path):
    return app_id == APP_ID and path.lower().endswith((r'\app\chatgpt.exe', r'\app\codex.exe'))


def session_id(pid):
    result = w.DWORD()
    if ProcessIdToSessionId(pid, c.byref(result)):
        return result.value
    return None


def desktop_handle():
    """Return a waitable handle to the GUI parent in this Windows session."""
    own_session = session_id(os.getpid())
    for pid in roots(processes()):
        if own_session is None or session_id(pid) != own_session:
            continue
        handle = OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        image, identity = c.create_unicode_buffer(1024), c.create_unicode_buffer(512)
        if (QueryFullProcessImageName(handle, 0, image, c.byref(w.DWORD(len(image))))
                and GetApplicationUserModelId(handle, c.byref(w.DWORD(len(identity))), identity) == 0
                and matches(identity.value, image.value) and running(handle)):
            return handle
        CloseHandle(handle)
    return None


def running(handle):
    return WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT


class MonitorInfo(c.Structure):
    _fields_ = [('size', w.DWORD), ('bounds', w.RECT), ('work', w.RECT), ('flags', w.DWORD)]


def cursor():
    point = w.POINT()
    check(user.GetCursorPos(c.byref(point)))
    return point.x, point.y


def work_area():
    monitor = api(user, 'MonitorFromPoint', w.HMONITOR, w.POINT, w.DWORD)(w.POINT(*cursor()), 2)
    info = MonitorInfo(size=c.sizeof(MonitorInfo))
    check(api(user, 'GetMonitorInfoW', w.BOOL, w.HMONITOR, c.POINTER(MonitorInfo))(monitor, c.byref(info)))
    rect = info.work
    dpi = w.UINT(96)
    c.WinDLL('shcore').GetDpiForMonitor(w.HMONITOR(monitor), 0, c.byref(dpi), c.byref(w.UINT()))
    return (rect.left, rect.top, rect.right, rect.bottom), dpi.value / 96


def position(area, width, height, margin):
    left, top, right, bottom = area
    return max(left, right - margin - width), max(top, bottom - margin - height)


GetParent = api(user, 'GetParent', w.HWND, w.HWND)
SetForegroundWindow = api(user, 'SetForegroundWindow', w.BOOL, w.HWND)
SetWindowPos = api(user, 'SetWindowPos', w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
DestroyIcon = api(user, 'DestroyIcon', w.BOOL, w.HICON)


def place(widget, x, y, width, height, radius):
    """Absolute coordinates allow a monitor left of the primary display."""
    hwnd = GetParent(widget.winfo_id()) or widget.winfo_id()
    bounds = (width + 1, height + 1, 2 * radius, 2 * radius)
    region = api(gdi, 'CreateRoundRectRgn', w.HANDLE, *([c.c_int] * 6))(0, 0, *bounds)
    if region and not api(user, 'SetWindowRgn', c.c_int, w.HWND, w.HANDLE, w.BOOL)(hwnd, region, True):
        api(gdi, 'DeleteObject', w.BOOL, w.HANDLE)(region)
    check(SetWindowPos(hwnd, w.HWND(-1), x, y, width, height, 0x0010))  # SWP_NOACTIVATE
    return hwnd


def icon_bitmap(size):
    """Three folded layers on a transparent background, antialiased at tray size."""
    pixels = bytearray()
    for y in reversed(range(size)):
        for x in range(size):
            red = green = blue = count = 0
            for sy in range(4):
                for sx in range(4):
                    dx = abs((x + (sx + .5) / 4) / size - .5)
                    v = (y + (sy + .5) / 4) / size + dx * .45
                    if dx > .47:
                        continue
                    if .04 + .90 * dx <= v <= .48:
                        color = (117, 249, 201)
                    elif .55 <= v <= .72:
                        color = (44, 212, 171)
                    elif .79 <= v <= .96:
                        color = (10, 164, 144)
                    else:
                        continue
                    red += color[0]
                    green += color[1]
                    blue += color[2]
                    count += 1
            pixels.extend((blue // 16, green // 16, red // 16, (255 * count + 8) // 16))
    header = struct.pack('<IiiHHIIiiII', 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    return header + pixels + bytes(((size + 31) // 32) * 4 * size)


def make_icon(size):
    data = icon_bitmap(size)
    create = api(user, 'CreateIconFromResourceEx', w.HICON, c.c_char_p, w.DWORD, w.BOOL,
                 w.DWORD, c.c_int, c.c_int, w.UINT)
    return check(create(data, len(data), True, 0x30000, size, size, 0))


class Notification(c.Structure):
    _fields_ = [('size', w.DWORD), ('hwnd', w.HWND), ('id', w.UINT),
                ('flags', w.UINT), ('callback', w.UINT), ('icon', w.HICON),
                ('tip', w.WCHAR * 128), ('state', w.DWORD), ('mask', w.DWORD),
                ('info', w.WCHAR * 256), ('version', w.UINT), ('title', w.WCHAR * 64),
                ('info_flags', w.DWORD), ('guid', c.c_ubyte * 16), ('balloon', w.HICON)]


class IconId(c.Structure):
    _fields_ = [('size', w.DWORD), ('hwnd', w.HWND), ('id', w.UINT), ('guid', c.c_ubyte * 16)]


notify = api(shell, 'Shell_NotifyIconW', w.BOOL, w.DWORD, c.POINTER(Notification))
find_window = api(user, 'FindWindowW', w.HWND, w.LPCWSTR, w.LPCWSTR)
post = api(user, 'PostMessageW', w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
set_proc = api(user, 'SetWindowLongPtrW', c.c_void_p, w.HWND, c.c_int, c.c_void_p)
call_proc = api(user, 'CallWindowProcW', LRESULT, c.c_void_p, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


def icon_rect():
    ident = IconId(size=c.sizeof(IconId), hwnd=find_window('Static', HOST), id=1)
    ident.guid[:] = GUID.bytes_le
    rect = w.RECT()
    if shell.Shell_NotifyIconGetRect(c.byref(ident), c.byref(rect)) == 0:
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def stop():
    hwnd = find_window('Static', HOST)
    return not hwnd or bool(post(hwnd, WM_CLOSE, 0, 0))


class TrayIcon:
    """Hidden message receiver. Tk dispatches these messages on its GUI thread."""
    def __init__(self, root, activate, quit_tray, configure_follow=None):
        self.root, self.activate, self.quit = root, activate, quit_tray
        self.configure_follow = configure_follow
        self.pending = deque()
        self.modern = False
        self.taskbar_created = user.RegisterWindowMessageW('TaskbarCreated')
        create = api(user, 'CreateWindowExW', w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                     c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
        self.hwnd = check(create(0x80, 'Static', HOST, 0x80000000, 0, 0, 0, 0, None, None, None, None))
        self.proc = WNDPROC(self.dispatch)
        self.old_proc = check(set_proc(self.hwnd, -4, c.cast(self.proc, c.c_void_p)))
        self.data = Notification(size=c.sizeof(Notification), hwnd=self.hwnd, id=1,
                                 flags=NIF_GUID | 0x87, callback=CALLBACK, version=4)
        self.data.tip = 'Codex 会话压缩 · 单击查看'
        self.data.guid[:] = GUID.bytes_le
        self.data.icon = make_icon(max(16, user.GetSystemMetrics(49)))
        self.add()
        self.timer = root.after(80, self.process_events)

    def process_events(self):
        # Never call Tk from a ctypes WNDPROC inside Tcl's native message loop.
        # Re-entering tkinter there corrupts the CPython/Tcl thread state.
        try:
            while self.pending:
                self.pending.popleft()()
        finally:
            self.timer = self.root.after(80, self.process_events)

    def add(self, attempt=0):
        if not self.hwnd:
            return
        if notify(NIM_ADD, c.byref(self.data)) or notify(NIM_MODIFY, c.byref(self.data)):
            self.modern = bool(notify(NIM_SETVERSION, c.byref(self.data)))
        elif attempt < 8:
            self.root.after(1000, self.add, attempt + 1)
        else:
            self.quit()

    def dispatch(self, hwnd, msg, wp, lp):
        if msg == CALLBACK:
            event = lp & 0xFFFF
            if event in ((0x400, 0x401) if self.modern else (0x202,)):  # select / keyboard
                self.pending.append(self.activate)
            elif event == (WM_CONTEXTMENU if self.modern else 0x205):
                self.pending.append(self.menu)
            return 0
        if msg == self.taskbar_created:
            self.pending.append(self.add)
            return 0
        if msg == WM_CLOSE:
            self.pending.append(self.quit)
            return 0
        return call_proc(self.old_proc, hwnd, msg, wp, lp)

    def menu(self):
        handle = check(api(user, 'CreatePopupMenu', w.HMENU)())
        append = api(user, 'AppendMenuW', w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
        track = api(user, 'TrackPopupMenu', w.UINT, w.HMENU, w.UINT, c.c_int, c.c_int,
                    c.c_int, w.HWND, c.c_void_p)
        try:
            append(handle, 0, 1, '查看会话压缩')
            if self.configure_follow:
                append(handle, 0, 3, '随 Codex 启动…')
            append(handle, 0x800, 0, None)
            append(handle, 0, 2, '退出托盘')
            SetForegroundWindow(self.hwnd)
            command = track(handle, 0x182, *cursor(), 0, self.hwnd, None)
            post(self.hwnd, 0, 0, 0)
        finally:
            api(user, 'DestroyMenu', w.BOOL, w.HMENU)(handle)
        if command == 1:
            self.activate()
        elif command == 2:
            self.quit()
        elif command == 3 and self.configure_follow:
            self.configure_follow()

    def close(self):
        if self.hwnd:
            self.root.after_cancel(self.timer)
            notify(NIM_DELETE, c.byref(self.data))
            DestroyIcon(self.data.icon)
            set_proc(self.hwnd, -4, self.old_proc)
            api(user, 'DestroyWindow', w.BOOL, w.HWND)(self.hwnd)
            self.hwnd = None
