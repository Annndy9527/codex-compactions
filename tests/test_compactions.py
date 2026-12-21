"""Semantic tests; all fixtures are in memory and contain no real chat data."""

import ctypes
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

MODULE_PATH = Path(__file__).resolve().parents[1] / "compactions.py"
SPEC = importlib.util.spec_from_file_location("counter_under_test", MODULE_PATH)
counter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(counter)
STAMP = "2000-01-01T00:00:00.123Z"


def record(kind="compacted", text="synthetic", ordinal=True, stamp=STAMP):
    obj = {"timestamp": stamp}
    if ordinal:
        obj["ordinal"] = 7 if ordinal is True else ordinal
    obj["type"] = kind
    obj["payload"] = {"message": text}
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def snapshot(data, file_id="1:2", mtime=10):
    return {"file_id": file_id, "size": len(data), "mtime_ns": mtime}


def cached(data):
    state = counter.count_snapshot(io.BytesIO(data), snapshot(data))
    return {**snapshot(data), **state, "file": "synthetic.jsonl", "queried_at": STAMP,
            "history_base": None}


def session_record(sid, history_base=None):
    obj = {"timestamp": STAMP, "ordinal": 0, "type": "session_meta",
           "payload": {"id": sid}}
    if history_base is not None:
        obj["payload"]["history_base"] = history_base
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def compress_fixture(data):
    library = counter.zstd_library()
    library.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    library.ZSTD_compressBound.restype = ctypes.c_size_t
    library.ZSTD_compress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    library.ZSTD_compress.restype = ctypes.c_size_t
    output = ctypes.create_string_buffer(library.ZSTD_compressBound(len(data)))
    size = library.ZSTD_compress(output, len(output), data, len(data), 3)
    if library.ZSTD_isError(size):
        raise AssertionError("synthetic fixture compression failed")
    return output.raw[:size]


class MemoryFile(io.BytesIO):
    def __init__(self, data, number):
        super().__init__(data)
        self.number = number

    def fileno(self):
        return self.number


class CompactionSemantics(unittest.TestCase):
    def test_counts_top_level_events_and_not_quoted_body(self):
        data = record("response_item", 'example: {"type":"compacted"}; compressed twice') + record()
        result = counter.scan_stream(io.BytesIO(data), 0, len(data))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["last_compaction"], STAMP)

    def test_legacy_format_and_crlf(self):
        data = record(ordinal=False).replace(b"\n", b"\r\n")
        self.assertEqual(counter.scan_stream(io.BytesIO(data), 0, len(data))["count"], 1)

    def test_desktop_state_and_usage_metadata_are_not_compactions(self):
        data = (record("world_state", 'state contains the word compacted') + record("token_usage_record")
                + record("inter_agent_communication_metadata") + record())
        self.assertEqual(counter.scan_stream(io.BytesIO(data), 0, len(data))["count"], 1)

    def test_unfinished_record_is_counted_only_after_newline(self):
        data = record("event_msg") + record()[:-1]
        entry = cached(data)
        self.assertEqual(entry["count"], 0)
        self.assertGreater(entry["pending_bytes"], 0)
        finished = data + b"\n"
        result = counter.count_snapshot(io.BytesIO(finished), snapshot(finished, mtime=11), entry)
        self.assertEqual(result["method"], "incremental")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["pending_bytes"], 0)

    def test_appending_reads_only_the_new_records(self):
        old = record() + record("event_msg")
        addition = record() + record("response_item")
        new = old + addition
        result = counter.count_snapshot(io.BytesIO(new), snapshot(new, mtime=11), cached(old))
        self.assertEqual(result["method"], "incremental")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["bytes_read"], len(addition))

    def test_truncation_recounts_instead_of_keeping_old_count(self):
        old = record() + record()
        new = record()
        result = counter.count_snapshot(io.BytesIO(new), snapshot(new, mtime=11), cached(old))
        self.assertEqual(result["method"], "full")
        self.assertEqual(result["count"], 1)

    def test_replacement_with_the_same_length_and_a_new_file_identity(self):
        data = record()
        result = counter.count_snapshot(io.BytesIO(data), snapshot(data, file_id="1:3"), cached(data))
        self.assertEqual(result["method"], "full")

    def test_same_size_rewrite_recounts(self):
        old = record()
        new = old.replace(b'"type":"compacted"', b'"type":"event_msg"')
        self.assertEqual(len(old), len(new))
        result = counter.count_snapshot(io.BytesIO(new), snapshot(new, mtime=11), cached(old))
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["method"], "full")

    def test_growth_with_rewritten_prefix_fails_anchor_check(self):
        old = record()
        new = old.replace(b'"type":"compacted"', b'"type":"event_msg"') + record()
        result = counter.count_snapshot(io.BytesIO(new), snapshot(new, mtime=11), cached(old))
        self.assertEqual(result["method"], "full")
        self.assertEqual(result["count"], 1)

    def test_unknown_event_format_raises_instead_of_returning_zero(self):
        with self.assertRaises(counter.QueryError):
            data = record("future_compaction_type")
            counter.scan_stream(io.BytesIO(data), 0, len(data))

    def test_invalid_compaction_timestamp_raises(self):
        with self.assertRaises(counter.QueryError):
            data = record(stamp="unknown")
            counter.scan_stream(io.BytesIO(data), 0, len(data))

    def test_empty_file(self):
        result = counter.scan_stream(io.BytesIO(b""), 0, 0)
        self.assertEqual(result["count"], 0)
        self.assertIsNone(result["last_compaction"])

    def test_four_megabyte_line_does_not_allocate_a_four_megabyte_buffer(self):
        data = record("response_item", "x" * (4 * 1024 * 1024)) + record()
        stream = io.BytesIO(data)
        tracemalloc.start()
        try:
            result = counter.scan_stream(stream, 0, len(data))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(result["count"], 1)
        self.assertLess(peak, 2 * 1024 * 1024)

    def test_unchanged_cache_does_not_open_the_session_file(self):
        data = record()
        entry = cached(data)
        selected = {"id": str(UUID(int=1)),
                    "title": "synthetic", "path": "synthetic.jsonl"}
        fake_stat = SimpleNamespace(st_dev=1, st_ino=2, st_size=len(data), st_mtime_ns=10)
        with patch.object(counter, "load_cache", return_value={selected["id"]: entry}), \
             patch.object(counter.Path, "stat", return_value=fake_stat), \
             patch.object(counter, "open_shared", side_effect=AssertionError("session must stay unopened")):
            result = counter.query(selected)
        self.assertEqual(result["method"], "cache")
        self.assertEqual(result["bytes_read"], 0)
        self.assertEqual(result["count"], 1)

    def test_missing_cache_needs_no_existing_runtime_directory(self):
        with patch.object(counter.Path, "exists", return_value=False), \
             patch.object(counter.Path, "mkdir", side_effect=AssertionError("read must not write")):
            self.assertEqual(counter.load_cache(), {})


class MainChatDiscovery(unittest.TestCase):
    @staticmethod
    def sid(number):
        return str(UUID(int=number))

    def row(self, number, kind="user", archived=0, name="synthetic", path=None, source="vscode"):
        sid = self.sid(number)
        if path is None:
            area = "archived_sessions" if archived else "sessions"
            path = str(counter.CODEX_HOME / area / ("rollout-synthetic-" + sid + ".jsonl"))
        return (sid, name, path, archived, kind, source)

    def discover(self, rows, include_archived=False, session_id=None, tokens=None):
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, "
                           "rollout_path TEXT, archived INTEGER, thread_source TEXT, source TEXT)")
        connection.executemany("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)", rows)
        if tokens is not None:
            connection.execute("ALTER TABLE threads ADD COLUMN tokens_used INTEGER")
            connection.executemany("UPDATE threads SET tokens_used = ? WHERE id = ?",
                                   [(value, self.sid(number)) for number, value in tokens.items()])
        connection.commit()
        statements = []
        connection.set_trace_callback(statements.append)
        fake_stat = SimpleNamespace(st_size=123, st_mtime=0, st_mtime_ns=10)
        with patch.object(counter.sqlite3, "connect", return_value=connection) as connect, \
             patch.object(counter, "title_index", return_value={}), \
             patch.object(counter.Path, "is_file", return_value=True), \
             patch.object(counter.Path, "stat", return_value=fake_stat), \
             patch.object(counter.Path, "rglob", side_effect=AssertionError("no log directory scan")), \
             patch.object(counter, "open_shared", side_effect=AssertionError("no log content reads")):
            result = counter.discover(include_archived, session_id)
        self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
        self.assertTrue(connect.call_args.kwargs["uri"])
        self.assertIn("PRAGMA query_only=ON", statements)
        self.assertEqual(sum(sql.startswith('SELECT ') for sql in statements), 1)
        self.assertFalse(any(s.split()[0].upper() in {"INSERT", "UPDATE", "DELETE"} for s in statements))
        return result

    def test_totals_come_from_one_registry_query_including_archives(self):
        rows = [self.row(1), self.row(2, archived=1), self.row(3), self.row(4), self.row(5)]
        tokens = {1: 0, 2: 5_000_012_345, 3: None, 4: -1, 5: 'invalid'}
        items = self.discover(rows, include_archived=True, tokens=tokens)
        self.assertEqual({item['id']:item['tokens_used'] for item in items},
                         {self.sid(1): 0, self.sid(2): 5_000_012_345, self.sid(3): None,
                          self.sid(4): None, self.sid(5): None})
        explicit = self.discover(rows, True, self.sid(2), tokens=tokens)
        self.assertEqual(explicit[0]['tokens_used'], 5_000_012_345)

    def test_old_registry_keeps_compactions_without_reporting_zero_tokens(self):
        self.assertIsNone(self.discover([self.row(1)])[0]['tokens_used'])

    def test_internal_threads_are_hidden_but_real_main_chats_are_kept(self):
        rows = [self.row(1, name="Guardian review"), self.row(2, kind="agent_created_thread"),
                self.row(3, kind="guardian_review", name="Guardian review"),
                self.row(4, kind="subagent", name=""), self.row(5, kind="future_internal")]
        result = self.discover(rows)
        self.assertEqual({r["id"] for r in result}, {self.sid(1), self.sid(2)})
        self.assertEqual(result[0]["title"], "Guardian review")

    def test_main_chat_with_empty_thread_source_stays_in_the_list(self):
        rows = [self.row(1, kind=None, name="Synthetic chat"),
                self.row(2, kind=None, name="Guardian review",
                         source='{"subagent":{"other":"guardian"}}')]
        result = self.discover(rows)
        self.assertEqual([r["id"] for r in result], [self.sid(1)])

    def test_archived_main_chats_are_included_only_when_requested(self):
        rows = [self.row(1), self.row(2, archived=1), self.row(3, kind="subagent", archived=1)]
        self.assertEqual(len(self.discover(rows)), 1)
        result = self.discover(rows, include_archived=True)
        self.assertEqual({r["id"] for r in result}, {self.sid(1), self.sid(2)})
        self.assertTrue(next(r for r in result if r["id"] == self.sid(2))["archived"])

    def test_registered_file_is_used_even_with_an_extra_uuid_in_its_name(self):
        path = counter.CODEX_HOME / "sessions" / ("rollout-synthetic-" + self.sid(1)
                                                + "_" + self.sid(99) + ".jsonl")
        recorded_paths = [str(path)]
        if os.name == "nt":
            recorded_paths.append("\\\\?\\" + str(path))
        for recorded in recorded_paths:
            with self.subTest(path=recorded):
                result = self.discover([self.row(1, path=recorded)])
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["id"], self.sid(1))
                self.assertEqual(result[0]["path"], str(path.resolve()))

    def test_explicit_id_can_resolve_an_internal_or_archived_record(self):
        rows = [self.row(1), self.row(2, kind="guardian_review", archived=1)]
        result = self.discover(rows, include_archived=True, session_id=self.sid(2))
        self.assertEqual([r["id"] for r in result], [self.sid(2)])

    def test_registered_path_outside_the_session_directories_is_ignored(self):
        outside = counter.CODEX_HOME.parent / "unrelated.jsonl"
        self.assertEqual(self.discover([self.row(1, path=str(outside))]), [])

    def test_unavailable_registry_does_not_fall_back_to_internal_logs(self):
        with patch.object(counter.Path, "is_file", return_value=False), \
             patch.object(counter.sqlite3, "connect", side_effect=AssertionError("must not create a database")), \
             self.assertRaises(counter.QueryError):
            counter.discover()
        with patch.object(counter.Path, "is_file", return_value=True), \
             patch.object(counter.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")), \
             patch.object(counter.Path, "rglob", side_effect=AssertionError("no unfiltered fallback")), \
             self.assertRaises(counter.QueryError):
            counter.discover()


class LinkedHistory(unittest.TestCase):
    SID = str(UUID(int=1))

    def test_total_belongs_to_the_thread_even_when_segments_are_cached(self):
        base = {'thread_id': self.SID, 'end_byte_offset': 120, 'end_ordinal_exclusive': 2}
        def cached_segment(selected, *_):
            return dict(selected, history_base=None if 'limit' in selected else base,
                        snapshot_bytes=120, count=1, last_compaction_utc=STAMP, bytes_read=0,
                        records=2, cache_saved=True, method='cache', tokens_used=5)
        with patch.object(counter, 'query_file', side_effect=cached_segment), \
             patch.object(counter, 'find_history_file', return_value=Path('older.jsonl')):
            result = counter.query(dict(id=self.SID, path='now.jsonl', title='synthetic', tokens_used=654321))
        self.assertEqual(result['history_segments'], 2)
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['tokens_used'], 654321)

    def run_query(self, data, lookup, cache=None, forbid_open=False, current_name="current.jsonl"):
        numbers = {name: number for number, name in enumerate(data, 1)}
        stats = {name: SimpleNamespace(st_dev=1, st_ino=numbers[name], st_size=len(value),
                                      st_mtime_ns=10) for name, value in data.items()}
        selected = {"id": self.SID, "title": "synthetic", "path": current_name}
        def open_file(path):
            if forbid_open:
                raise AssertionError("cached fragments must not be scanned")
            return MemoryFile(data[str(path)], numbers[str(path)])
        with patch.object(counter.Path, "stat", autospec=True,
                          side_effect=lambda path: stats[str(path)]), \
             patch.object(counter.os, "fstat", side_effect=lambda fd: stats[next(n for n in numbers if numbers[n] == fd)]), \
             patch.object(counter, "open_shared", side_effect=open_file), \
             patch.object(counter, "load_cache", return_value=cache or {}), \
             patch.object(counter, "save_cache", return_value=True), \
             patch.object(counter, "find_history_file", side_effect=lambda base, path, *args, **kwargs: lookup(base, path)):
            return counter.query(selected)

    def test_count_includes_old_history_only_up_to_the_referenced_boundary(self):
        inherited = session_record(self.SID) + record(ordinal=7)
        old = inherited + record(ordinal=8)
        base = {"thread_id": self.SID, "end_byte_offset": len(inherited), "end_ordinal_exclusive": 8}
        current = session_record(self.SID, base) + record(ordinal=9)
        result = self.run_query({"current.jsonl": current, "old.jsonl": old}, lambda *_: Path("old.jsonl"))
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["history_segments"], 2)
        self.assertEqual(result["bytes_read"], len(current) + len(inherited))

    def test_missing_history_does_not_return_a_partial_total(self):
        base = {"thread_id": self.SID, "end_byte_offset": 100, "end_ordinal_exclusive": 8}
        current = session_record(self.SID, base) + record(ordinal=9)
        def missing(*_):
            raise counter.QueryError("missing history")
        with self.assertRaises(counter.QueryError):
            self.run_query({"current.jsonl": current}, missing)

    def test_wrong_ordinal_boundary_does_not_return_a_total(self):
        old = session_record(self.SID) + record(ordinal=7)
        base = {"thread_id": self.SID, "end_byte_offset": len(old), "end_ordinal_exclusive": 99}
        current = session_record(self.SID, base) + record(ordinal=100)
        with self.assertRaises(counter.QueryError):
            self.run_query({"current.jsonl": current, "old.jsonl": old}, lambda *_: Path("old.jsonl"))

    def test_cached_old_and_current_segments_keep_the_full_total(self):
        old = session_record(self.SID) + record(ordinal=7)
        base = {"thread_id": self.SID, "end_byte_offset": len(old), "end_ordinal_exclusive": 8}
        current = session_record(self.SID, base) + record(ordinal=9)
        entries = {}
        for name, data, number, history, limit in (("current.jsonl", current, 1, base, None),
                                                   ("old.jsonl", old, 2, None, len(old))):
            entry = cached(data)
            entry.update(file=name, file_id=f"1:{number}", history_base=history)
            key = self.SID if limit is None else (self.SID + "@" +
                counter.hashlib.sha256(name.encode()).hexdigest()[:16] + ":" + str(limit))
            entries[key] = entry
        result = self.run_query({"current.jsonl": current, "old.jsonl": old}, lambda *_: Path("old.jsonl"),
                                cache=entries, forbid_open=True)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["method"], "cache")
        self.assertEqual(result["bytes_read"], 0)

    def test_cyclic_history_is_rejected(self):
        old = session_record(self.SID) + record(ordinal=7)
        base = {"thread_id": self.SID, "end_byte_offset": len(old), "end_ordinal_exclusive": 8}
        current = session_record(self.SID, base) + record(ordinal=9)
        def fake_part(selected, *_):
            path = selected["path"]
            return {"path": path, "snapshot_bytes": len(current) if path == "current.jsonl" else len(old),
                    "history_base": base}
        with patch.object(counter, "query_file", side_effect=fake_part), \
             patch.object(counter, "find_history_file", return_value=Path("old.jsonl")), \
             self.assertRaises(counter.QueryError):
            counter.query({"id": self.SID, "title": "synthetic", "path": "current.jsonl"})

    def test_history_boundary_requires_a_complete_record_and_exact_ordinal(self):
        old = session_record(self.SID) + record(ordinal=7)
        self.assertTrue(counter.history_boundary_matches(io.BytesIO(old), len(old), 8))
        self.assertFalse(counter.history_boundary_matches(io.BytesIO(old), len(old) - 1, 8))
        self.assertFalse(counter.history_boundary_matches(io.BytesIO(old), len(old), 9))

    def test_ambiguous_history_files_are_rejected(self):
        old = session_record(self.SID) + record(ordinal=7)
        base = {"thread_id": self.SID, "end_byte_offset": len(old), "end_ordinal_exclusive": 8}
        paths = [counter.CODEX_HOME / "sessions" / "old-a.jsonl",
                 counter.CODEX_HOME / "sessions" / "old-b.jsonl"]
        with patch.object(counter.Path, "rglob", side_effect=[paths, []]), \
             patch.object(counter, "load_cache", return_value={}), \
             patch.object(counter.Path, "is_symlink", return_value=False), \
             patch.object(counter.Path, "stat", return_value=SimpleNamespace(st_size=len(old), st_dev=1, st_ino=2, st_mtime_ns=10)), \
             patch.object(counter, "open_shared", side_effect=lambda _: io.BytesIO(old)), \
             self.assertRaises(counter.QueryError):
            counter.find_history_file(base, counter.CODEX_HOME / "sessions" / "current.jsonl", self.SID)

    def test_segment_id_history_base_is_resolved_through_the_file_name(self):
        segment = str(UUID(int=2))
        inherited = session_record(self.SID) + record(ordinal=7)
        old = inherited + record(ordinal=8)
        base = {"thread_id": segment, "end_byte_offset": len(inherited), "end_ordinal_exclusive": 8}
        path = counter.CODEX_HOME / "sessions" / ("rollout-" + self.SID + "_" + segment + ".jsonl")
        current = counter.CODEX_HOME / "sessions" / ("rollout-" + self.SID + "_" +
                                                    str(UUID(int=3)) + ".jsonl")
        with patch.object(counter.Path, "rglob", side_effect=[[path], []]), \
             patch.object(counter, "load_cache", return_value={}), \
             patch.object(counter.Path, "is_symlink", return_value=False), \
             patch.object(counter.Path, "resolve", autospec=True, side_effect=lambda p: p), \
             patch.object(counter.Path, "is_relative_to", autospec=True, return_value=True), \
             patch.object(counter.Path, "stat", return_value=SimpleNamespace(st_size=len(old), st_dev=1, st_ino=2, st_mtime_ns=10)), \
             patch.object(counter, "open_shared", side_effect=lambda _: io.BytesIO(old)):
            self.assertEqual(counter.find_history_file(base, current, self.SID), path)

    def test_segment_id_ancestor_is_validated_by_the_session_id(self):
        segment = str(UUID(int=2))
        inherited = session_record(self.SID) + record(ordinal=7)
        old = inherited + record(ordinal=8)
        base = {"thread_id": segment, "end_byte_offset": len(inherited), "end_ordinal_exclusive": 8}
        current = session_record(self.SID, base) + record(ordinal=9)
        result = self.run_query({"current.jsonl": current, "old.jsonl": old}, lambda *_: Path("old.jsonl"))
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["history_segments"], 2)


class LibraryDiscovery(unittest.TestCase):
    def test_portable_edition_only_uses_its_own_dll(self):
        with patch.object(counter.sys, "frozen", True, create=True):
            self.assertEqual(list(counter.zstd_candidates()), [MODULE_PATH.with_name("libzstd.dll")])

    def test_runtime_lookup_is_relative_to_the_users_codex_directory(self):
        home = Path("example") / ".codex"
        with patch.object(counter, "CODEX_HOME", home):
            first = next(counter.zstd_candidates())
        self.assertTrue(first.is_relative_to(home))
        self.assertEqual(first.name, "libzstd.dll")

    def test_relative_and_missing_libraries_are_skipped(self):
        root = MODULE_PATH.parent
        missing = root / "missing" / "libzstd.dll"
        installed = root / "installed" / "libzstd.dll"
        candidates = [Path("libzstd.dll"), missing, installed]
        with patch.object(counter, "zstd_candidates", return_value=candidates), \
             patch.object(Path, "is_file", autospec=True, side_effect=lambda path: path != missing):
            self.assertEqual(counter.zstd_path(), installed)

    def test_missing_library_cannot_fall_back_to_a_bare_name(self):
        with patch.object(counter, "_zstd", None), \
             patch.object(counter, "zstd_candidates", return_value=[]), \
             patch.object(counter.ctypes, "CDLL") as loader, \
             self.assertRaises(counter.QueryError):
            counter.zstd_library()
        loader.assert_not_called()


@unittest.skipUnless(counter.zstd_path() is not None, "existing local Zstandard runtime is unavailable")
class CompressedLogSupport(unittest.TestCase):
    def test_streaming_counts_and_backward_seeks_use_decoded_offsets(self):
        data = session_record(LinkedHistory.SID) + record("response_item", 'quoted "compacted"') + record()
        reader = counter.ZstdReader(io.BytesIO(compress_fixture(data)))
        try:
            self.assertEqual(reader.logical_size, len(data))
            self.assertEqual(counter.scan_stream(reader, 0, len(data))["count"], 1)
            reader.seek(12)
            self.assertEqual(reader.read(45), data[12:57])
            reader.seek(len(data))
            self.assertEqual(reader.read(1), b"")
        finally:
            reader.close()

    def test_truncated_zstandard_frame_fails_instead_of_returning_a_count(self):
        data = session_record(LinkedHistory.SID) + record()
        reader = counter.ZstdReader(io.BytesIO(compress_fixture(data)[:-3]))
        try:
            with self.assertRaises(counter.QueryError):
                reader.read(counter.READ_SIZE)
        finally:
            reader.close()

    def test_unchanged_compressed_cache_does_not_open_the_source(self):
        data = session_record(LinkedHistory.SID) + record()
        compressed = compress_fixture(data)
        entry = cached(data)
        entry.update(file="synthetic.jsonl.zst", physical_size=len(compressed))
        selected = {"id": LinkedHistory.SID, "title": "synthetic", "path": entry["file"]}
        fake_stat = SimpleNamespace(st_dev=1, st_ino=2, st_size=len(compressed), st_mtime_ns=10)
        with patch.object(counter, "load_cache", return_value={selected["id"]: entry}), \
             patch.object(counter.Path, "stat", return_value=fake_stat), \
             patch.object(counter, "open_shared", side_effect=AssertionError("cached source must not open")):
            result = counter.query(selected)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["method"], "cache")
        self.assertEqual(result["bytes_read"], 0)

    def test_missing_plain_path_uses_the_compressed_sibling(self):
        path = Path("synthetic.jsonl")
        with patch.object(counter.Path, "is_file", autospec=True,
                          side_effect=lambda p: str(p) == "synthetic.jsonl.zst"):
            self.assertEqual(counter.available_rollout(path), Path("synthetic.jsonl.zst"))

    def test_compressed_linked_history_counts_only_the_referenced_prefix(self):
        inherited = session_record(LinkedHistory.SID) + record(ordinal=7)
        old = inherited + record(ordinal=8)
        base = {"thread_id": LinkedHistory.SID, "end_byte_offset": len(inherited), "end_ordinal_exclusive": 8}
        current = session_record(LinkedHistory.SID, base) + record(ordinal=9)
        result = LinkedHistory().run_query(
            {"current.jsonl.zst": compress_fixture(current), "old.jsonl.zst": compress_fixture(old)},
            lambda *_args, **_kwargs: Path("old.jsonl.zst"), current_name="current.jsonl.zst")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["history_segments"], 2)
        self.assertEqual(result["bytes_read"], len(current) + len(inherited))

    def test_large_decoded_line_keeps_python_buffers_bounded(self):
        data = session_record(LinkedHistory.SID) + record("response_item", "x" * (4 * 1024 * 1024)) + record()
        raw = io.BytesIO(compress_fixture(data))
        tracemalloc.start()
        reader = None
        try:
            reader = counter.ZstdReader(raw)
            result = counter.scan_stream(reader, 0, len(data))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            if reader is not None:
                reader.close()
            tracemalloc.stop()
        self.assertEqual(result["count"], 1)
        self.assertLess(peak, 2 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
