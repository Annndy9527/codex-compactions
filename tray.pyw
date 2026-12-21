"""On-demand view of local Codex session compactions. Start via tray-task.ps1."""
from pathlib import Path
from datetime import datetime
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont

# Only the source edition needs the sibling module directory with Python -I.
if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import compactions as counter
import follow
import tray_native as win


def short_time(stamp):
    return stamp[5:16] if stamp else '暂无'


def token_text(value):
    if value is None:
        return '—'
    if 0 < value < 1_000_000:
        return '<1M'
    return f'{(value + 500_000) // 1_000_000}M'


def load_page(emit, cancel, page, size, archived):
    """Run outside Tk. Query only a visible page, never a hidden/abandoned one."""
    if cancel.is_set():
        return
    try:
        entries = counter.discover(include_archived=archived)
    except (counter.QueryError, OSError, ValueError) as exc:
        emit('error', str(exc))
        return
    page = max(0, min(page, (len(entries) - 1) // size))
    rows = entries[page * size:(page + 1) * size]
    emit('list', rows, page, len(entries))
    for index, item in enumerate(rows):
        if cancel.is_set():
            return
        try:
            result = counter.query(item)
            emit('row', index, result, '')
        except (counter.QueryError, OSError, ValueError) as exc:
            emit('row', index, None, str(exc))
    emit('done')


BG = '#191c20'
LINE = '#303439'
TEXT = '#f1f4f6'
MUTED = '#a1a9b4'
GREEN = '#71edc0'
DIM = '#77818f'
WIDTH = 392
ROW = 34
HEAD = 72
FOOT = 42


class Panel:
    def __init__(self, root):
        self.window = tk.Toplevel(root)
        self.window.withdraw()
        self.window.title('Codex 会话压缩')
        self.window.overrideredirect(True)
        self.window.attributes('-topmost', True)
        self.window.configure(bg=BG)
        self.canvas = tk.Canvas(self.window, bd=0, highlightthickness=0, bg=BG)
        self.canvas.pack(fill='both', expand=True)
        self.visible = False
        self.archived = False
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.window.bind('<Escape>', lambda _: self.hide())
        self.window.bind('<FocusOut>', lambda _: self.window.after(100, self.hide_if_inactive))
        self.window.bind('<F5>', lambda _: self.refresh())
        self.window.bind('<Left>', lambda _: self.turn(-1))
        self.window.bind('<Right>', lambda _: self.turn(1))
        self.window.bind('<MouseWheel>', lambda e: self.turn(-1 if e.delta > 0 else 1))
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<Motion>', self.motion)
        self.canvas.bind('<Leave>', lambda _: self.hover(None))
        self.fonts = {}
        self.hits = []
        self.hot = None
        self.polling = None

    def toggle(self):
        if self.visible:
            self.hide()
        else:
            self.open()

    def open(self):
        self.area, self.scale = win.work_area()
        left, top, right, bottom = self.area
        self.width = min(WIDTH, int((right - left) / self.scale) - 24)
        self.size = min(10, max(1, int(((bottom - top) / self.scale - HEAD - FOOT - 38) // ROW)))
        self.page = 0
        self.visible = True
        self.refresh()
        self.window.attributes('-alpha', 0)
        self.window.deiconify()
        self.window.update_idletasks()
        self.resize()
        self.window.attributes('-alpha', 1)
        win.SetForegroundWindow(self.hwnd)
        self.window.focus_force()

    def hide_if_inactive(self):
        if self.visible and self.window.focus_displayof() is None:
            self.hide()

    def hide(self):
        self.visible = False
        self.cancel.set()
        if self.polling:
            self.window.after_cancel(self.polling)
            self.polling = None
        self.window.withdraw()
        self.canvas.delete('all')
        self.rows, self.results, self.hits = [], {}, []
        self.hot = None

    def resize(self):
        slots = max(2, min(self.size, self.total or 2))
        self.height = HEAD + ROW * slots + FOOT
        w, h = self.px(self.width), self.px(self.height)
        self.window.geometry(f'{w}x{h}')
        self.window.update_idletasks()
        x, y = win.position(self.area, w, h, self.px(12))
        self.hwnd = win.place(self.window, x, y, w, h, self.px(12))
        self.draw()

    def turn(self, delta):
        new = self.page + delta
        if self.visible and 0 <= new < self.pages:
            self.page = new
            self.refresh()

    def refresh(self):
        if not self.visible:
            return
        self.cancel.set()
        if self.polling:
            self.window.after_cancel(self.polling)
        stop = self.cancel = threading.Event()
        self.rows, self.results = [], {}
        self.error, self.status, self.hot = '', '正在读取会话…', None
        self.total, self.pages = getattr(self, 'total', 0), 1
        self.ready = False
        self.resize()
        events = queue.SimpleQueue()
        options = self.page, self.size, self.archived

        def worker():
            # Serialise updates to the existing counter's metadata cache.
            with self.lock:
                try:
                    load_page(lambda *a: events.put(a), stop, *options)
                except Exception:
                    events.put(('error', '暂时无法查询，请刷新重试。'))

        threading.Thread(target=worker, daemon=True, name='compaction-query').start()
        self.polling = self.window.after(25, self.consume, events)

    def consume(self, events):
        self.polling = None
        if not self.visible:
            return
        again, resized, changed = True, False, False
        while not events.empty():
            event, *data = events.get()
            changed = True
            if event == 'list':
                self.rows, self.page, self.total = data
                self.pages = max(1, (self.total + self.size - 1) // self.size)
                self.ready = resized = True
            elif event == 'row':
                index, result, error = data
                self.results[index] = result, error
            elif event == 'done':
                self.status = datetime.now(counter.BEIJING).strftime('%H:%M 更新')
                again = False
            elif event == 'error':
                self.error, self.status = data[0], '读取失败'
                self.total, self.rows = 0, []
                again, resized = False, True
        if again:
            if self.rows:
                self.status = f'统计中  {len(self.results)} / {len(self.rows)}'
            self.polling = self.window.after(65, self.consume, events)
        if resized:
            self.resize()
        elif changed:
            self.draw()

    def px(self, n):
        return round(n * self.scale)

    def coords(self, *args):
        return [self.px(v) for v in args]

    def font(self, size, bold=False):
        key = (self.px(size), bold)
        if key not in self.fonts:
            self.fonts[key] = tkfont.Font(root=self.window, family='Microsoft YaHei UI',
                                          size=-key[0], weight='bold' if bold else 'normal')
        return self.fonts[key]

    def ellipsis(self, text, limit):
        font = self.font(13)
        if font.measure(text) <= self.px(limit):
            return text
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if font.measure(text[:mid] + '…') <= self.px(limit):
                low = mid
            else:
                high = mid - 1
        return text[:low] + '…'

    def text(self, x, y, value, size=13, color=TEXT, anchor='w', bold=False, **kwargs):
        self.canvas.create_text(*self.coords(x, y), text=value, fill=color, anchor=anchor,
                                font=self.font(size, bold), **kwargs)

    def line(self, *points, color=MUTED, thickness=1.5):
        self.canvas.create_line(*self.coords(*points), width=self.px(thickness),
                                fill=color, capstyle=tk.ROUND, joinstyle=tk.ROUND)

    def pill(self, x, y, width, height, color):
        r = height / 2
        for a in (x, x + width - height):
            self.canvas.create_oval(*self.coords(a, y, a + height, y + height), fill=color, outline='')
        self.canvas.create_rectangle(*self.coords(x + r, y, x + width - r, y + height),
                                     fill=color, outline='')

    def hit(self, name, x, y, w, h, action):
        self.hits.append((name, (x, y, x + w, y + h), action))

    def target(self, event):
        x, y = event.x / self.scale, event.y / self.scale
        for name, (a, b, c, d), action in self.hits:
            if a <= x <= c and b <= y <= d:
                return name, action
        return None, None

    def motion(self, event):
        self.hover(self.target(event)[0])

    def hover(self, name):
        if self.hot != name and self.visible:
            self.hot = name
            self.canvas.configure(cursor='hand2' if name is not None and not isinstance(name, tuple) else '')
            self.draw()

    def click(self, event):
        _, action = self.target(event)
        if action:
            action()

    def archive(self):
        self.archived = not self.archived
        self.page = 0
        self.refresh()

    def header(self, tokens_x, count_x):
        w = self.width
        for dy, color in ((10, '#13a892'), (5, '#35d4af'), (0, GREEN)):
            self.canvas.create_polygon(*self.coords(14, 18+dy, 25, 12+dy, 36, 18+dy, 25, 24+dy),
                                       fill=color, outline=BG, width=self.px(1.5))
        self.text(44, 23, 'Codex 会话统计', 15, bold=True)
        for name, x, action in (('refresh', w-56, self.refresh), ('hide', w-23, self.hide)):
            self.hit(name, x-15, 8, 30, 30, action)
            if self.hot == name:
                self.pill(x-15, 8, 30, 30, '#343940')
        x = w-56
        self.canvas.create_arc(*self.coords(x-6, 17, x+6, 29), start=65, extent=295, style='arc',
                               outline=TEXT, width=self.px(1.5))
        self.line(x+2, 15, x+5, 19, x, 20, color=TEXT)
        x = w-23
        self.line(x-5, 18, x+5, 28, color=TEXT)
        self.line(x+5, 18, x-5, 28, color=TEXT)
        self.canvas.create_rectangle(*self.coords(1, 45, w-1, HEAD), fill='#22262b', outline='')
        self.text(16, 58, '最近会话', 12, MUTED)
        self.text(tokens_x, 58, '累计 Token', 12, MUTED, 'center')
        self.hit((58, '1M 为一百万 Token，含缓存输入。悬停在数值上可查看精确用量。'),
                 tokens_x-35, 45, 70, HEAD-45, None)
        self.text(count_x, 58, '压缩次数', 12, MUTED, 'center')
        self.text(w-16, 58, '上次压缩', 12, MUTED, 'e')

    def footer(self):
        w, y = self.width, self.height - FOOT / 2
        self.line(1, y - FOOT / 2, w - 1, y - FOOT / 2, color=LINE, thickness=1)
        self.hit('archive', 10, y-15, 86, 30, self.archive)
        self.pill(16, y-8, 29, 16, GREEN if self.archived else '#48505a')
        x = 37 if self.archived else 24
        self.pill(x-5, y-5, 10, 10, BG if self.archived else TEXT)
        self.text(52, y, '含归档', 12, TEXT if self.hot == 'archive' else MUTED)
        self.text(106, y, self.status, 12, MUTED)
        if self.pages > 1:
            self.text(w-63, y, f'{self.page+1} / {self.pages}', 12, TEXT, 'center')
            for dx, sign in ((w-103, -1), (w-23, 1)):
                active = 0 <= self.page + sign < self.pages
                if active:
                    self.hit(sign, dx-14, y-14, 28, 28, lambda s=sign: self.turn(s))
                    if self.hot == sign:
                        self.pill(dx-14, y-14, 28, 28, LINE)
                self.line(dx-sign*2, y-5, dx+sign*3, y, dx-sign*2, y+5,
                          color=TEXT if active else '#505660')
        elif self.ready:
            self.text(w-16, y, f'共 {self.total} 个会话', 12, MUTED, 'e')

    def hint(self, y, text):
        # A canvas-only hint keeps long titles readable without a new window.
        item = self.canvas.create_text(*self.coords(22, 0), anchor='nw', font=self.font(12),
                                       width=self.px(self.width-44), fill=TEXT, text=text)
        height = self.canvas.bbox(item)[3]
        top = self.px(y+ROW/2+6)
        if top + height + self.px(8) > self.px(self.height):
            top = self.px(y-ROW/2-6) - height
        self.canvas.move(item, 0, top)
        x1, y1, x2, y2 = self.canvas.bbox(item)
        box = self.canvas.create_rectangle(x1-self.px(8), y1-self.px(5), x2+self.px(8), y2+self.px(5),
                                           fill='#30363d', outline='#48505a')
        self.canvas.tag_lower(box, item)

    def draw(self):
        w, h = self.width, self.height
        self.hits = []
        self.canvas.delete('all')
        # Reserve the actual width of unusually large totals.
        amounts = [token_text(entry.get('tokens_used')) for entry in self.rows]
        widest = max((self.font(12).measure(s) for s in amounts), default=0)
        token_half = max(35, widest / (2 * self.scale) + 3)
        count_x = w - 127
        tokens_x = count_x - 37 - token_half
        token_left = tokens_x - token_half
        self.header(tokens_x, count_x)
        if not self.rows:
            message = self.error or ('暂无会话' if self.ready else '正在读取会话…')
            self.text(w/2, (HEAD+h-FOOT)/2, message, 13, MUTED, 'center',
                      width=self.px(w-50), justify='center')
        for i, entry in enumerate(self.rows):
            y = HEAD + ROW * (i + .5)
            if i:
                self.line(16, y - ROW / 2, w-16, y - ROW / 2, color=LINE, thickness=1)
            title = counter.safe_text(entry['title'])[:120] or '未命名会话'
            if entry.get('archived'):
                title = '〔归档〕' + title
            label = self.ellipsis(title, token_left-20)
            self.text(16, y, label, 13)
            if label != title:
                self.hit((y, title), 12, y-ROW/2, token_left-14, ROW, None)
            self.text(tokens_x, y, amounts[i], 12, '#d5e3ee' if amounts[i] != '—' else DIM, 'center')
            tokens = entry.get('tokens_used')
            if tokens is not None:
                self.hit((y, f'{tokens:,} Token'), token_left, y-ROW/2, 2*token_half, ROW, None)
            result, error = self.results.get(i, (None, ''))
            if result is None:
                self.text(count_x, y, '—' if error else '•••', 11, DIM, 'center')
                self.text(w-16, y, '查询失败' if error else '等待中', 12,
                          '#fac28b' if error else DIM, 'e')
            else:
                count = result['count']
                pill_width = max(30, len(str(count)) * 8 + 14)
                self.pill(count_x-pill_width/2, y-10, pill_width, 20, '#183b34' if count else '#282d33')
                self.text(count_x, y, str(count), 12, GREEN if count else MUTED, 'center', True)
                self.text(w-16, y, short_time(result['last_compaction_local']), 12,
                          '#c9d0d9' if count else DIM, 'e')
        self.footer()
        if isinstance(self.hot, tuple):
            self.hint(*self.hot)


def self_test():
    """Check the bundled dependencies without opening any Codex data or tray icon."""
    import io
    import sqlite3
    import contextlib

    with contextlib.closing(sqlite3.connect(':memory:')) as db:
        db.execute('SELECT 1').fetchone()
    # Single-segment Zstandard frame with one uncompressed block.
    payload = b'{"timestamp":"2000-01-01T00:00:00Z","type":"compacted","payload":{}}\n'
    frame = (bytes.fromhex('28 b5 2f fd 20') + bytes([len(payload)])
             + ((len(payload) << 3) | 1).to_bytes(3, 'little') + payload)
    with contextlib.closing(counter.ZstdReader(io.BytesIO(frame))) as reader:
        if counter.scan_stream(reader, 0, reader.logical_size)['count'] != 1:
            return 1
    root = tk.Tk()
    root.withdraw()
    try:
        Panel(root)
        root.update_idletasks()
        win.check(win.DestroyIcon(win.make_icon(32)))
    finally:
        root.destroy()
    return 0


def run():
    if sys.argv[1:] == ['--self-test']:
        return self_test()
    if sys.argv[1:] == ['--stop']:
        return 0 if win.stop() else 1
    with win.singleton() as first:
        if not first:
            return 0
        portable = getattr(sys, 'frozen', False)
        background = sys.argv[1:] == ['--background']
        linked = follow.configure(initial=True) if portable and not sys.argv[1:] else False
        handle = win.desktop_handle()
        if background:
            # Activation can precede the desktop process on a cold start.
            for _ in range(16):
                if handle:
                    break
                time.sleep(.5)
                handle = win.desktop_handle()
        if not handle:
            if portable and not background:
                text = ('联动已启用。打开 Codex 桌面应用后，统计图标会自动出现在任务栏。'
                        if linked else '请先打开 Codex 桌面应用，再启动会话统计。')
                win.user.MessageBoxW(None, text, 'Codex 会话统计', 0x40)
            return 0
        win.user.SetProcessDpiAwarenessContext(win.c.c_void_p(-4))
        root = tk.Tk()
        root.withdraw()
        panel = Panel(root)
        icon = win.TrayIcon(root, panel.toggle, root.quit, follow.configure if portable else None)

        def check_owner():
            nonlocal handle
            if not win.running(handle):
                win.CloseHandle(handle)
                handle = win.desktop_handle()  # immediate restart or app upgrade
                if not handle:
                    root.quit()
                    return
            root.after(2000, check_owner)

        try:
            root.after(2000, check_owner)
            root.mainloop()
        finally:
            panel.hide()
            icon.close()
            root.destroy()
            if handle:
                win.CloseHandle(handle)
    return 0


if __name__ == '__main__':
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8')
    raise SystemExit(run())
