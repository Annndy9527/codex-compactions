"""On-demand compaction counts. Standard library only; Codex files are read-only."""

import contextlib
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

CODEX_HOME = Path.home() / ".codex"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CACHE_FILE = APP_DIR / "runtime" / "counts.json"
SCHEMA = 2
READ_SIZE = 256 * 1024
HEADER_SIZE = 512
ANCHOR_SIZE = 256
MAX_CACHE_BYTES = 1024 * 1024
MAX_META_BYTES = 1024 * 1024
ZSTD_MAX_WINDOW = 8 * 1024 * 1024
_zstd = None
BEIJING = timezone(timedelta(hours=8))
UUID_TEXT = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SESSION_ID = re.compile(r"^" + UUID_TEXT + r"$", re.IGNORECASE)
HEADER = re.compile(
    rb'^\s*\{\s*"timestamp"\s*:\s*"(?P<timestamp>[^"\r\n]+)"\s*,\s*'
    rb'(?:"ordinal"\s*:\s*(?P<ordinal>\d+)\s*,\s*)?"type"\s*:\s*"(?P<kind>[^"\r\n]+)"\s*,'
)
KNOWN_TYPES = {
    b"session_meta", b"response_item", b"event_msg", b"turn_context", b"compacted",
    b"world_state", b"token_usage_record",
    b"inter_agent_communication_metadata",
}


class QueryError(Exception):
    pass


@contextlib.contextmanager
def open_shared(path):
    """Allow Windows writers, renames and deletions while holding a read handle."""
    if os.name != "nt":
        with Path(path).open("rb", buffering=0) as stream:
            yield stream
        return
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x08000080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(fd, "rb", buffering=0) as stream:
        yield stream


class ZstdBuffer(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]


def zstd_candidates():
    """Use known installation locations, never a bare DLL name or the working directory."""
    if getattr(sys, "frozen", False):
        yield Path(__file__).resolve().with_name("libzstd.dll")
        return

    native = CODEX_HOME / "runtimes" / "codex-primary-runtime" / "dependencies" / "native"
    for runtime in ("ucrt64", "mingw64"):
        yield native / "git" / runtime / "bin" / "libzstd.dll"
    yield native / "poppler" / "Library" / "bin" / "libzstd.dll"

    if os.name == "nt":
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\GitForWindows") as key:
                    location, kind = winreg.QueryValueEx(key, "InstallPath")
            except OSError:
                continue
            if kind == winreg.REG_SZ and location:
                for runtime in ("ucrt64", "mingw64"):
                    yield Path(location) / runtime / "bin" / "libzstd.dll"


def zstd_path():
    for candidate in zstd_candidates():
        if candidate.is_absolute() and candidate.is_file():
            return candidate
    return None


def zstd_library():
    global _zstd
    if _zstd is None:
        path = zstd_path()
        if path is None:
            raise QueryError("无法读取 Zstandard 日志，本机没有找到可用的 libzstd.dll。")
        try:
            library = ctypes.CDLL(str(path))
            declarations = {
                "ZSTD_getFrameContentSize": ([ctypes.c_void_p, ctypes.c_size_t], ctypes.c_ulonglong),
                "ZSTD_createDStream": ([], ctypes.c_void_p),
                "ZSTD_initDStream": ([ctypes.c_void_p], ctypes.c_size_t),
                "ZSTD_DCtx_setMaxWindowSize": ([ctypes.c_void_p, ctypes.c_size_t], ctypes.c_size_t),
                "ZSTD_decompressStream": ([ctypes.c_void_p, ctypes.POINTER(ZstdBuffer), ctypes.POINTER(ZstdBuffer)], ctypes.c_size_t),
                "ZSTD_freeDStream": ([ctypes.c_void_p], ctypes.c_size_t),
                "ZSTD_isError": ([ctypes.c_size_t], ctypes.c_uint),
                "ZSTD_getErrorName": ([ctypes.c_size_t], ctypes.c_char_p),
            }
            for name, (arguments, result) in declarations.items():
                function = getattr(library, name)
                function.argtypes, function.restype = arguments, result
            _zstd = library
        except (OSError, AttributeError) as error:
            raise QueryError(f"无法读取 Zstandard 日志，本机现有解压库不可用：{error}") from None
    return _zstd


class ZstdReader:
    """Bounded, read-only decoding; backward seeks replay without a disk copy."""
    def __init__(self, raw):
        self.raw, self.library, self.context = raw, zstd_library(), None
        raw.seek(0)
        header = raw.read(64)
        self.logical_size = self.library.ZSTD_getFrameContentSize(header, len(header))
        if self.logical_size >= (1 << 64) - 2:
            raise QueryError("Zstandard 日志的原始长度无法确认，未返回不完整计数。")
        self.reset()

    def check(self, result):
        if self.library.ZSTD_isError(result):
            message = self.library.ZSTD_getErrorName(result).decode("utf-8", "replace")
            raise QueryError(f"Zstandard 日志解码失败：{message}")
        return result

    def close(self):
        if self.context:
            self.library.ZSTD_freeDStream(self.context)
            self.context = None

    def reset(self):
        self.close()
        self.raw.seek(0)
        self.context = self.library.ZSTD_createDStream()
        if not self.context:
            raise QueryError("无法创建 Zstandard 解码器。")
        try:
            self.check(self.library.ZSTD_initDStream(self.context))
            self.check(self.library.ZSTD_DCtx_setMaxWindowSize(self.context, ZSTD_MAX_WINDOW))
        except BaseException:
            self.close()
            raise
        self.input, self.storage = ZstdBuffer(), None
        self.position, self.last_result, self.eof = 0, 1, False

    def fileno(self):
        return self.raw.fileno()

    def read(self, size):
        if size < 0:
            raise ValueError("unbounded decompression is not supported")
        if not size or self.eof:
            return b""
        output_bytes = ctypes.create_string_buffer(min(size, READ_SIZE))
        output = ZstdBuffer(ctypes.addressof(output_bytes), len(output_bytes), 0)
        while output.pos < output.size:
            if self.input.pos == self.input.size:
                block = self.raw.read(READ_SIZE)
                if not block:
                    if self.last_result:
                        raise QueryError("Zstandard 日志不完整或被截断。")
                    self.eof = True
                    break
                self.storage = ctypes.create_string_buffer(block)
                self.input = ZstdBuffer(ctypes.addressof(self.storage), len(block), 0)
            previous = (self.input.pos, output.pos)
            self.last_result = self.check(self.library.ZSTD_decompressStream(
                self.context, ctypes.byref(output), ctypes.byref(self.input)))
            if previous == (self.input.pos, output.pos):
                raise QueryError("Zstandard 日志解码未能继续。")
        self.position += output.pos
        return output_bytes.raw[:output.pos]

    def seek(self, offset):
        if offset < 0:
            raise ValueError("negative seek")
        if offset < self.position:
            self.reset()
        while self.position < offset:
            if not self.read(min(READ_SIZE, offset - self.position)):
                raise QueryError("Zstandard 日志的记录范围超出实际内容。")
        return self.position


@contextlib.contextmanager
def open_log(path):
    with open_shared(path) as raw:
        if str(path).endswith(".jsonl.zst"):
            stream = ZstdReader(raw)
            try:
                yield stream
            finally:
                stream.close()
        else:
            yield raw


def available_rollout(path):
    if path.is_file():
        return path
    compressed = Path(str(path) + ".zst")
    return compressed if str(path).endswith(".jsonl") and compressed.is_file() else None


def metadata(stat):
    return {"file_id": f"{stat.st_dev}:{stat.st_ino}", "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def local_time(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def scan_stream(stream, start, end, count=0, last=None, records=0, last_ordinal=None):
    """Read a bounded snapshot, keeping at most a header and suffix per line."""
    stream.seek(start)
    position = start
    complete = start
    prefix = bytearray()
    suffix = b""
    while position < end:
        block = stream.read(min(READ_SIZE, end - position))
        if not block:
            raise QueryError("日志在读取期间被截断，请重新查询。")
        begin = 0
        while begin < len(block):
            newline = block.find(b"\n", begin)
            stop = len(block) if newline < 0 else newline
            room = HEADER_SIZE - len(prefix)
            if room > 0:
                prefix.extend(block[begin:min(stop, begin + room)])
            suffix = (block[stop - 64:stop] if stop - begin >= 64
                      else (suffix + block[begin:stop])[-64:])
            if newline < 0:
                break
            match = HEADER.match(prefix)
            if not match or match["kind"] not in KNOWN_TYPES or not suffix.rstrip().endswith(b"}"):
                raise QueryError(f"日志第 {records + 1} 条记录的格式无法确认，未返回不可靠的计数。")
            if match["kind"] == b"compacted":
                try:
                    stamp = match["timestamp"].decode("ascii")
                    local_time(stamp)
                except (ValueError, UnicodeError):
                    raise QueryError(f"第 {records + 1} 条压缩记录的时间格式无法确认。") from None
                count += 1
                last = stamp
            records += 1
            last_ordinal = int(match["ordinal"]) if match["ordinal"] is not None else None
            complete = position + newline + 1
            prefix.clear()
            suffix = b""
            begin = newline + 1
        position += len(block)
    return {"count": count, "last_compaction": last, "records": records,
            "offset": complete, "bytes_read": end - start, "pending_bytes": end - complete,
            "last_ordinal": last_ordinal}


def anchors(stream, offset):
    result = []
    for start, length in ((0, min(offset, ANCHOR_SIZE)),
                          (max(0, offset - ANCHOR_SIZE), min(offset, ANCHOR_SIZE))):
        stream.seek(start)
        data = stream.read(length)
        if len(data) != length:
            raise QueryError("日志在读取期间发生变化，请重新查询。")
        result.append(hashlib.sha256(data).hexdigest())
    return result


def valid_entry(entry, path):
    if not isinstance(entry, dict) or entry.get("file") != str(path):
        return False
    for field in ("size", "mtime_ns", "offset", "records", "count"):
        if type(entry.get(field)) is not int or entry[field] < 0:
            return False
    if entry["offset"] > entry["size"] or entry["count"] > entry["records"]:
        return False
    if str(path).endswith(".zst") and (type(entry.get("physical_size")) is not int or entry["physical_size"] < 0):
        return False
    if "last_ordinal" not in entry or (entry["last_ordinal"] is not None and
                                      (type(entry["last_ordinal"]) is not int or entry["last_ordinal"] < 0)):
        return False
    if "history_base" not in entry or not valid_history_base(entry["history_base"]):
        return False
    if not isinstance(entry.get("file_id"), str):
        return False
    hashes = entry.get("anchors")
    if not isinstance(hashes, list) or len(hashes) != 2:
        return False
    if any(not isinstance(h, str) or not re.fullmatch("[0-9a-f]{64}", h) for h in hashes):
        return False
    if "last_compaction" not in entry or (entry["count"] == 0) != (entry["last_compaction"] is None):
        return False
    if entry["last_compaction"] is not None:
        try:
            local_time(entry["last_compaction"])
        except (ValueError, TypeError, AttributeError):
            return False
    return True


def unchanged(snapshot, entry):
    return all(snapshot[key] == entry[key] for key in ("file_id", "size", "mtime_ns"))


def count_snapshot(stream, snapshot, entry=None):
    use_incremental = bool(
        entry and snapshot["file_id"] == entry["file_id"]
        and snapshot["size"] > entry["size"]
        and anchors(stream, entry["offset"]) == entry["anchors"]
    )
    if use_incremental:
        state = scan_stream(stream, entry["offset"], snapshot["size"],
                            entry["count"], entry["last_compaction"], entry["records"], entry["last_ordinal"])
    else:
        state = scan_stream(stream, 0, snapshot["size"])
    state["method"] = "incremental" if use_incremental else "full"
    state["anchors"] = anchors(stream, state["offset"])
    return state


def load_cache():
    if not CACHE_FILE.exists():
        return {}
    try:
        if CACHE_FILE.stat().st_size > MAX_CACHE_BYTES:
            raise ValueError("cache too large")
        with open_shared(CACHE_FILE) as stream:
            content = stream.read(MAX_CACHE_BYTES + 1)
        obj = json.loads(content)
        if obj.get("schema") == 1 and SCHEMA == 2:
            return {}  # Recount legacy entries that did not describe linked history.
        if obj.get("schema") != SCHEMA or not isinstance(obj.get("sessions"), dict):
            raise ValueError("unsupported cache")
        return obj["sessions"]
    except (OSError, ValueError, AttributeError):
        print("提示：缓存不可用，将重新统计；原始会话不受影响。", file=sys.stderr)
        return {}


def save_cache(session_id, entry):
    """Atomic metadata-only write. Failed caching never prevents a count result."""
    temporary = None
    try:
        sessions = load_cache()
        sessions[session_id] = entry
        # Bound persistent state; eviction only costs an occasional full recount.
        if len(sessions) > 512:
            sessions = dict(sorted(sessions.items(),
                                   key=lambda pair: str(pair[1].get("queried_at", "")))[-512:])
        data = json.dumps({"schema": SCHEMA, "sessions": sessions}, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        if len(data) > MAX_CACHE_BYTES:
            raise OSError("缓存超过容量上限")
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = CACHE_FILE.parent / ("counts-" + uuid.uuid4().hex + ".tmp")
        with temporary.open("xb") as stream:
            stream.write(data)
        os.replace(temporary, CACHE_FILE)
        return True
    except (OSError, TypeError, AttributeError) as error:
        print(f"提示：计数已完成，但缓存未更新：{error}", file=sys.stderr)
        return False
    finally:
        # Only our exact, uniquely named staging file can be removed here.
        if temporary is not None and temporary.exists():
            try:
                if temporary.parent.resolve() == CACHE_FILE.parent.resolve():
                    temporary.unlink()
            except OSError:
                pass


def title_index():
    titles = {}
    path = CODEX_HOME / "session_index.jsonl"
    if not path.exists():
        return titles
    try:
        with open_shared(path) as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                    if isinstance(record.get("id"), str) and isinstance(record.get("thread_name"), str):
                        titles[record["id"].lower()] = record["thread_name"]
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    return titles


def discover(include_archived=False, session_id=None):
    """List main chats; resolve explicit IDs through the same read-only registry."""
    database = CODEX_HOME / "state_5.sqlite"
    if not database.is_file():
        raise QueryError("没有找到 Codex 会话登记信息 state_5.sqlite；未把内部日志混入列表。")
    # Some main chats have a NULL thread_source. Internal records carry a subagent in source.
    conditions = ["id = ?"] if session_id else [
        "(thread_source IN ('user', 'agent_created_thread')"
        " OR (thread_source IS NULL AND source NOT LIKE '{\"subagent\"%'))"]
    parameters = [session_id.lower()] if session_id else []
    if not include_archived:
        conditions.append("archived = 0")
    try:
        with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                              timeout=0.2)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA cache_size=-256")
            # This is already the whole thread's latest recorded total. Fetch it
            # with the list, even if individual rollout segments are cached.
            sql = ("SELECT id, name, rollout_path, archived, tokens_used FROM threads WHERE "
                   + " AND ".join(conditions))
            try:
                rows = list(connection.execute(sql, parameters))
            except sqlite3.OperationalError as error:
                if str(error) != "no such column: tokens_used":
                    raise
                rows = list(connection.execute(sql.replace(", tokens_used FROM", ", NULL FROM"), parameters))
    except sqlite3.Error as error:
        raise QueryError(f"会话登记信息暂时无法读取，请稍后重试：{error}") from None
    titles = title_index()
    entries = []
    allowed_roots = [(CODEX_HOME / area).resolve() for area in ("sessions", "archived_sessions")]
    for sid, name, recorded_path, archived, tokens in rows:
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) or not recorded_path:
            continue
        sid = sid.lower()
        # SQLite records the actual file, including fork/resume suffixes. Never
        # infer a different session ID from the filename or pick an older copy.
        try:
            if recorded_path.startswith("\\\\?\\UNC\\"):
                recorded_path = "\\\\" + recorded_path[8:]
            elif recorded_path.startswith("\\\\?\\"):
                recorded_path = recorded_path[4:]
            path = Path(recorded_path).resolve()
            if not any(path.is_relative_to(root) for root in allowed_roots):
                continue
            path = available_rollout(path)
            if path is None:
                continue
            stat = path.stat()
        except (OSError, ValueError):
            continue
        entries.append({"id": sid, "title": name or titles.get(sid, "未命名会话"),
                        "tokens_used": tokens if type(tokens) is int and tokens >= 0 else None,
                        "path": str(path), "mtime_ns": stat.st_mtime_ns,
                        "updated_at": datetime.fromtimestamp(stat.st_mtime, BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
                        "bytes": stat.st_size, "archived": bool(archived)})
    return sorted(entries, key=lambda item: item["mtime_ns"], reverse=True)


def valid_history_base(base):
    return base is None or (
        isinstance(base, dict) and isinstance(base.get("thread_id"), str)
        and SESSION_ID.fullmatch(base["thread_id"]) is not None
        and all(type(base.get(field)) is int and base[field] > 0
                for field in ("end_byte_offset", "end_ordinal_exclusive"))
    )


def read_session_meta(stream):
    stream.seek(0)
    data = bytearray()
    complete = False
    while len(data) <= MAX_META_BYTES:
        block = stream.read(min(16 * 1024, MAX_META_BYTES + 1 - len(data)))
        if not block:
            break
        newline = block.find(b"\n")
        data.extend(block if newline < 0 else block[:newline])
        if newline >= 0:
            complete = True
            break
    if len(data) > MAX_META_BYTES:
        raise QueryError("会话元数据超过读取上限，无法确认关联历史。")
    if not complete:
        raise QueryError("会话元数据尚未完整写入，请稍后查询。")
    try:
        event = json.loads(data)
        payload = event["payload"]
        sid = payload["id"]
        base = payload.get("history_base")
        if event["type"] != "session_meta" or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            raise ValueError("unsupported metadata")
        if not valid_history_base(base):
            raise ValueError("unsupported history reference")
        if base is not None:
            base = {field: base[field] for field in ("thread_id", "end_byte_offset", "end_ordinal_exclusive")}
        return sid.lower(), base
    except (ValueError, KeyError, TypeError, AttributeError):
        raise QueryError("会话元数据或历史引用格式无法确认，未返回不完整计数。") from None


def history_boundary_matches(stream, end, ordinal):
    """Identify the exact prefix using its newline and final record ordinal."""
    stream.seek(end - 1)
    if stream.read(1) != b"\n":
        return False
    stream.seek(max(0, end - 64))
    if not stream.read(min(64, end)).rstrip().endswith(b"}"):
        return False
    position = end - 1
    line_start = 0
    while position:
        start = max(0, position - 16 * 1024)
        stream.seek(start)
        block = stream.read(position - start)
        newline = block.rfind(b"\n")
        if newline >= 0:
            line_start = start + newline + 1
            break
        position = start
    stream.seek(line_start)
    header = HEADER.match(stream.read(min(HEADER_SIZE, end - line_start)))
    return bool(header and header["kind"] in KNOWN_TYPES and header["ordinal"] is not None
                and int(header["ordinal"]) == ordinal - 1)


def history_cache_key(sid, path, limit):
    return sid + "@" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16] + ":" + str(limit)


def same_physical_source(snapshot, entry):
    return (snapshot["size"] == entry.get("physical_size", entry["size"])
            and all(snapshot[key] == entry[key] for key in ("file_id", "mtime_ns")))


def find_history_file(base, current_path, session_id, allow_cache=True):
    """Locate the one segment whose name carries base["thread_id"].

    Logs may use the session ID or a per-segment ID in history_base.
    The file name identifies the segment, while the payload identifies the session.
    """
    matches = set()
    session_id = session_id.lower()
    cache = load_cache() if allow_cache else {}
    current_path = Path(current_path).resolve()
    for directory in ("sessions", "archived_sessions"):
        root = CODEX_HOME / directory
        for candidate in root.rglob("*" + base["thread_id"] + "*.jsonl*"):
            try:
                if not str(candidate).endswith((".jsonl", ".jsonl.zst")) or candidate.is_symlink():
                    continue
                candidate = candidate.resolve()
                if candidate == current_path or not candidate.is_relative_to(root.resolve()):
                    continue
                snapshot = metadata(candidate.stat())
                entry = cache.get(history_cache_key(base["thread_id"].lower(), candidate, base["end_byte_offset"]))
                if (valid_entry(entry, candidate) and same_physical_source(snapshot, entry)
                        and entry["offset"] == base["end_byte_offset"]
                        and entry["last_ordinal"] == base["end_ordinal_exclusive"] - 1):
                    matches.add(candidate)
                    continue
                with open_log(candidate) as stream:
                    size = stream.logical_size if isinstance(stream, ZstdReader) else snapshot["size"]
                    if size < base["end_byte_offset"]:
                        continue
                    sid, _ = read_session_meta(stream)
                    if sid == session_id and history_boundary_matches(
                            stream, base["end_byte_offset"], base["end_ordinal_exclusive"]):
                        matches.add(candidate)
            except (OSError, QueryError, ValueError):
                continue
    if len(matches) != 1:
        raise QueryError("关联历史日志未找到或无法唯一确认，未返回不完整计数。")
    return matches.pop()


def bounded_snapshot(snapshot, limit):
    if limit is None:
        return snapshot
    if type(limit) is not int or not 0 < limit <= snapshot["size"]:
        raise QueryError("关联历史日志被截断或范围无法确认。")
    return {**snapshot, "size": limit}


def query_file(selected, refresh=False, no_cache=False):
    begin = time.perf_counter()
    path = Path(selected["path"])
    limit = selected.get("limit")
    cache_key = selected["id"] if limit is None else history_cache_key(selected["id"], path, limit)
    entry = None if no_cache or refresh else load_cache().get(cache_key)
    if not valid_entry(entry, path):
        entry = None
    compressed = str(path).endswith(".jsonl.zst")
    physical = metadata(path.stat())
    if compressed:
        if entry and same_physical_source(physical, entry):
            current = {**physical, "size": entry["size"]}
        else:
            entry, current = None, physical
    else:
        current = bounded_snapshot(physical, limit)
    persisted = None
    if entry and unchanged(current, entry):
        state = dict(entry)
        state.update(method="cache", bytes_read=0, pending_bytes=current["size"] - entry["offset"])
        cached_saved = True
    else:
        with open_log(path) as stream:
            original = metadata(os.fstat(stream.fileno()))
            logical = {**original, "size": stream.logical_size} if compressed else original
            before = bounded_snapshot(logical, limit)
            sid, base = read_session_meta(stream)
            expected = str(selected.get("session_id", selected["id"])).lower()
            if sid != expected:
                raise QueryError("日志所属会话与登记信息不一致。")
            state = count_snapshot(stream, before, entry)
            if compressed and limit is None:
                stream.seek(stream.logical_size)
                if stream.read(1):
                    raise QueryError("Zstandard 日志包含额外数据，原始长度无法确认。")
            after = metadata(os.fstat(stream.fileno()))
            if after["size"] < original["size"] or (
                after["size"] == original["size"] and after["mtime_ns"] != original["mtime_ns"]
            ):
                raise QueryError("日志在读取期间被改写，请重新查询。")
        persisted = {**before, **{key: state[key] for key in
                     ("count", "last_compaction", "records", "offset", "anchors", "last_ordinal")},
                     "history_base": base, "physical_size": original["size"],
                     "file": str(path), "queried_at": datetime.now(timezone.utc).isoformat()}
        cached_saved = False
    if limit is not None and (state["pending_bytes"] or state["last_ordinal"] != selected["end_ordinal_exclusive"] - 1):
        raise QueryError("关联历史的记录边界不一致，未返回不完整计数。")
    if persisted is not None and not no_cache:
        cached_saved = save_cache(cache_key, persisted)
    return {"id": selected["id"], "title": selected["title"], "path": str(path),
            "count": state["count"], "last_compaction_utc": state["last_compaction"],
            "last_compaction_local": local_time(state["last_compaction"]),
            "method": state["method"], "bytes_read": state["bytes_read"],
            "complete_offset": state["offset"], "snapshot_bytes": current["size"] if state["method"] == "cache" else before["size"],
            "pending_bytes": state["pending_bytes"], "records": state["records"],
            "history_base": entry["history_base"] if state["method"] == "cache" else base,
            "cache_saved": cached_saved, "elapsed_ms": round((time.perf_counter() - begin) * 1000, 2)}


def query(selected, refresh=False, no_cache=False):
    begin = time.perf_counter()
    session_id = str(selected.get("session_id", selected["id"])).lower()
    parts = [query_file(selected, refresh, no_cache)]
    seen = {(parts[0]["path"], parts[0]["snapshot_bytes"])}
    while parts[-1]["history_base"] is not None:
        if len(parts) >= 64:
            raise QueryError("关联历史超过 64 段，未返回不完整计数。")
        base = parts[-1]["history_base"]
        path = find_history_file(base, parts[-1]["path"], session_id, allow_cache=not (refresh or no_cache))
        identity = (str(path), base["end_byte_offset"])
        if identity in seen:
            raise QueryError("关联历史存在循环，未返回不完整计数。")
        seen.add(identity)
        ancestor = {"id": base["thread_id"].lower(), "session_id": session_id,
                    "title": selected["title"], "path": str(path),
                    "limit": base["end_byte_offset"], "end_ordinal_exclusive": base["end_ordinal_exclusive"]}
        parts.append(query_file(ancestor, refresh, no_cache))
    result = dict(parts[0])
    result["tokens_used"] = selected.get("tokens_used")
    stamps = [p["last_compaction_utc"] for p in parts if p["last_compaction_utc"]]
    last = max(stamps, key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))) if stamps else None
    result.update(count=sum(p["count"] for p in parts), last_compaction_utc=last,
                  last_compaction_local=local_time(last), bytes_read=sum(p["bytes_read"] for p in parts),
                  records=sum(p["records"] for p in parts), cache_saved=all(p["cache_saved"] for p in parts),
                  method=next(kind for kind in ("full", "incremental", "cache") if any(p["method"] == kind for p in parts)),
                  history_segments=len(parts), elapsed_ms=round((time.perf_counter() - begin) * 1000, 2))
    result["segments"] = [{key: part[key] for key in ("id", "path", "snapshot_bytes", "count", "method", "bytes_read")}
                          for part in parts]
    result.pop("history_base")
    return result


def safe_text(value):
    return "".join(ch if ch.isprintable() else " " for ch in str(value))
