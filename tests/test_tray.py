"""Local tests for the Windows tray. Test sessions are synthetic."""
from contextlib import nullcontext
from importlib.machinery import SourceFileLoader
import importlib.util
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import tray_native as win

spec = importlib.util.spec_from_loader('tray', SourceFileLoader('tray', str(ROOT / 'tray.pyw')))
tray = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tray)


class NativeTests(unittest.TestCase):
    def test_portable_self_test_avoids_live_data_and_tray(self):
        if tray.counter.zstd_path() is None:
            self.skipTest("Zstandard unavailable")
        with patch.object(sys, 'argv', ['app', '--self-test']), \
             patch.object(tray.counter, 'discover', side_effect=AssertionError('live data')), \
             patch.object(win, 'desktop_handle', side_effect=AssertionError('real desktop')), \
             patch.object(win, 'TrayIcon', side_effect=AssertionError('real tray')):
            self.assertEqual(tray.run(), 0)

    def test_portable_missing_desktop_prompt_only_on_manual_launch(self):
        with patch.object(sys, 'frozen', True, create=True), \
             patch.object(win, 'singleton', return_value=nullcontext(True)), \
             patch.object(win, 'desktop_handle', return_value=None), \
             patch.object(tray.follow, 'configure', return_value=False) as configure, \
             patch.object(tray.time, 'sleep') as sleep, \
             patch.object(win.user, 'MessageBoxW') as message:
            with patch.object(sys, 'argv', ['app', '--background']):
                self.assertEqual(tray.run(), 0)
            self.assertEqual(sleep.call_count, 16)
            configure.assert_not_called()
            message.assert_not_called()
            with patch.object(sys, 'argv', ['app']):
                self.assertEqual(tray.run(), 0)
            configure.assert_called_once_with(initial=True)
            message.assert_called_once()

    def test_desktop_parent_excludes_helpers_and_cli(self):
        processes = [(1, 99, 'explorer.exe'), (2, 1, 'ChatGPT.exe'),
                     (3, 2, 'ChatGPT.exe'), (4, 3, 'codex.exe'), (5, 1, 'codex.exe')]
        self.assertEqual(win.roots(processes), [2, 5])
        self.assertTrue(win.matches(win.APP_ID, r'Example\WindowsApps\some-version\app\ChatGPT.exe'))
        self.assertTrue(win.matches(win.APP_ID, r'Example\WindowsApps\other-version\app\Codex.exe'))
        self.assertFalse(win.matches(win.APP_ID, r'Example\WindowsApps\some-version\app\resources\codex.exe'))
        self.assertFalse(win.matches('other!App', r'Example\WindowsApps\some-version\app\ChatGPT.exe'))

    def test_only_one_instance_per_session(self):
        name = win.MUTEX + '-test'
        with win.singleton(name) as first, win.singleton(name) as second:
            self.assertTrue(first)
            self.assertFalse(second)
        with win.singleton(name) as third:
            self.assertTrue(third)

    def test_native_icons(self):
        for size in (16, 20, 24, 32):
            icon = win.make_icon(size)
            self.assertTrue(icon)
            self.assertTrue(win.DestroyIcon(icon))

    def test_negative_monitor_and_taskbar_clearance(self):
        x, y = win.position((-1920, -20, 0, 1020), 450, 520, 12)
        self.assertEqual((x, y), (-462, 488))
        self.assertEqual(win.position((30, 40, 390, 440), 390, 420, 10), (30, 40))

    def test_native_callbacks_reach_tk_without_reentering_it(self):
        # Real Win32 messages, hidden Tk window, no Explorer icon or real sessions.
        root = tray.tk.Tk()
        root.withdraw()
        events = []
        with patch.object(win, 'notify', return_value=True) as shell, \
             patch.object(win, 'HOST', win.HOST + '-test'):
            icon = win.TrayIcon(root, lambda: events.append('select'), root.quit)
            try:
                icon.menu = lambda: events.append('menu')
                for message, data in ((win.CALLBACK, 0x400), (win.CALLBACK, 0x401),
                                      (win.CALLBACK, win.WM_CONTEXTMENU),
                                      (icon.taskbar_created, 0), (win.WM_CLOSE, 0)):
                    self.assertTrue(win.post(icon.hwnd, message, 0, data))
                root.after(1500, lambda: (events.append('timeout'), root.quit()))
                root.mainloop()
                self.assertEqual(events, ['select', 'select', 'menu'])
                self.assertEqual(shell.call_count, 4)  # register + version, twice
            finally:
                icon.close()
                root.destroy()
            self.assertEqual(shell.call_args.args[0], win.NIM_DELETE)

    def test_no_desktop_does_not_create_tk_or_tray(self):
        with patch.object(win, 'singleton', return_value=nullcontext(True)), \
             patch.object(win, 'desktop_handle', return_value=None) as desktop, \
             patch.object(tray.tk, 'Tk', side_effect=AssertionError('GUI must stay closed')):
            self.assertEqual(tray.run(), 0)
            desktop.assert_called_once()

    def test_owner_exits_tray_closes_without_querying_sessions(self):
        # A signalled event exercises the same Win32 wait as a terminated process.
        create = win.api(win.kernel, 'CreateEventW', win.w.HANDLE, win.c.c_void_p,
                         win.w.BOOL, win.w.BOOL, win.w.LPCWSTR)
        handle = win.check(create(None, True, True, None))
        root = tray.tk.Tk()
        root.withdraw()
        timed_out = []
        root.after(4000, lambda: (timed_out.append(True), root.quit()))
        with patch.object(sys, 'argv', ['app', '--background']), \
             patch.object(sys, 'frozen', True, create=True), \
             patch.object(tray.follow, 'configure', side_effect=AssertionError('no background prompt')), \
             patch.object(tray.time, 'sleep') as sleep, \
             patch.object(win, 'singleton', return_value=nullcontext(True)), \
             patch.object(win, 'desktop_handle', side_effect=[None, None, handle, None]) as desktop, \
             patch.object(win, 'notify', return_value=True) as shell, \
             patch.object(win, 'HOST', win.HOST + '-owner-test'), \
             patch.object(tray.tk, 'Tk', return_value=root), \
             patch.object(tray.counter, 'discover') as discover:
            self.assertEqual(tray.run(), 0)
            self.assertFalse(timed_out)
            self.assertEqual(desktop.call_count, 4)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(shell.call_args.args[0], win.NIM_DELETE)
            discover.assert_not_called()


class PageTests(unittest.TestCase):
    def setUp(self):
        self.entries = [dict(id=str(i), title='会话 ' + str(i)) for i in range(11)]

    def load(self, page=0, size=5, archived=False, cancel=None, side_effect=None):
        events = []
        if cancel is None:
            cancel = threading.Event()
        def output(*args):
            events.append(args)
        with patch.object(tray.counter, 'discover', return_value=self.entries) as discover, \
             patch.object(tray.counter, 'query', side_effect=side_effect or self.answer) as query:
            tray.load_page(output, cancel, page, size, archived)
        return events, discover, query

    @staticmethod
    def answer(entry):
        return {'count': int(entry['id']), 'last_compaction_local': None}

    def test_only_visible_rows_are_queried(self):
        events, discover, query = self.load(page=1, archived=True)
        discover.assert_called_once_with(include_archived=True)
        self.assertEqual([c.args[0]['id'] for c in query.call_args_list], list('56789'))
        self.assertEqual(events[0], ('list', self.entries[5:10], 1, 11))
        self.assertEqual(events[-1], ('done',))

    def test_page_clamped_when_sessions_removed(self):
        events, _, query = self.load(page=42)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(events[0], ('list', self.entries[-1:], 2, 11))
        self.entries.clear()
        events, _, query = self.load()
        self.assertEqual(events[0], ('list', [], 0, 0))
        query.assert_not_called()

    def test_hiding_panel_stops_further_reads(self):
        cancel = threading.Event()
        def close(entry):
            cancel.set()
            return self.answer(entry)
        _, _, query = self.load(cancel=cancel, side_effect=close)
        self.assertEqual(query.call_count, 1)
        _, discover, query = self.load(cancel=cancel)
        discover.assert_not_called()
        query.assert_not_called()

    def test_failed_query_is_not_reported_as_zero(self):
        def fail_one(entry):
            if entry['id'] == '1':
                raise tray.counter.QueryError('unsupported')
            return self.answer(entry)
        events, _, query = self.load(side_effect=fail_one)
        self.assertEqual(query.call_count, 5)
        self.assertIn(('row', 1, None, 'unsupported'), events)
        self.assertIn(('row', 0, self.answer(self.entries[0]), ''), events)

    def test_registry_failure_does_not_look_empty(self):
        events = []
        with patch.object(tray.counter, 'discover', side_effect=tray.counter.QueryError('locked')):
            tray.load_page(lambda *args: events.append(args), threading.Event(), 0, 8, False)
        self.assertEqual(events, [('error', 'locked')])

    def test_readable_time(self):
        self.assertEqual(tray.short_time(None), '暂无')
        self.assertEqual(tray.short_time('2000-01-01 12:34:56'), '01-01 12:34')

    def test_millions_rounding_and_unknown_value(self):
        for value, expected in ((None, '—'), (0, '0M'), (1, '<1M'), (999_999, '<1M'),
                                (1_000_000, '1M'), (1_499_999, '1M'), (1_500_000, '2M'),
                                (2_750_000, '3M'), (102_000_001, '102M')):
            with self.subTest(value=value):
                self.assertEqual(tray.token_text(value), expected)

    def test_compression_failure_does_not_hide_tokens(self):
        self.entries[0]['tokens_used'] = 2_000_001
        events, _, _ = self.load(side_effect=tray.counter.QueryError('unknown log format'))
        self.assertEqual(events[0][1][0]['tokens_used'], 2_000_001)
        self.assertIn(('row', 0, None, 'unknown log format'), events)


class CompactPanel(unittest.TestCase):
    def test_millions_fit_and_hover_preserves_exact_totals(self):
        root = tray.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        p = tray.Panel(root)
        p.width = tray.WIDTH
        p.height = tray.HEAD + 2 * tray.ROW + tray.FOOT
        p.page, p.pages, p.total = 0, 2, 12
        p.ready, p.status = True, '12:00 更新'
        p.rows = [{'title': '这是需要查看完整名称的会话' * 3, 'tokens_used': 97_123_456},
                  {'title': '第二个会话', 'tokens_used': 5_000_012_345}]
        p.results = {0: ({'count': 123, 'last_compaction_local': '2000-01-01 12:34:56'}, ''),
                     1: (None, 'read error')}
        for scale in (1, 1.25, 1.5, 2):
            with self.subTest(scale=scale):
                p.scale = scale
                p.draw()
                canvas = p.canvas
                headers = sorted((canvas.bbox(item), canvas.itemcget(item, 'text'))
                                 for item in canvas.find_all() if canvas.type(item) == 'text'
                                 and canvas.coords(item)[1] == p.px(58))
                self.assertEqual([s for _, s in headers],
                                 ['最近会话', '累计 Token', '压缩次数', '上次压缩'])
                self.assertTrue(all(a[0][2] < b[0][0] for a, b in zip(headers, headers[1:])))
                for row, amount in enumerate(('97M', '5000M')):
                    y = p.px(tray.HEAD + (row + .5) * tray.ROW)
                    labels = sorted((canvas.bbox(item), canvas.itemcget(item, 'text'))
                                    for item in canvas.find_all() if canvas.type(item) == 'text'
                                    and canvas.coords(item)[1] == y)
                    self.assertEqual(len(labels), 4)
                    self.assertEqual(labels[1][1], amount)
                    self.assertEqual(labels[2][1], '123' if row == 0 else '—')
                    for column in (1, 2):
                        header, value = headers[column][0], labels[column][0]
                        self.assertAlmostEqual((header[0]+header[2])/2, (value[0]+value[2])/2, delta=1)
                    x1, _, x2, _ = labels[1][0]
                    hint, _ = p.target(SimpleNamespace(x=(x1+x2)//2, y=y))
                    self.assertEqual(hint[1], f"{p.rows[row]['tokens_used']:,} Token")
                    count = labels[2][0]
                    self.assertIsNone(p.target(SimpleNamespace(x=(count[0]+count[2])//2, y=y))[0])
                    self.assertTrue(all(a[0][2] < b[0][0] for a,b in zip(labels, labels[1:])))
                self.assertLess(tray.WIDTH, 452)
                self.assertLess(tray.HEAD + 10*tray.ROW + tray.FOOT, 94 + 10*45 + 57)


if __name__ == '__main__':
    unittest.main(verbosity=2)
