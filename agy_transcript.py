"""Read Antigravity CLI conversation records without taking SQLite locks."""
from __future__ import annotations

from collections import OrderedDict
from codecs import getincrementaldecoder
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import re
import sqlite3
import struct
from threading import Lock
from tempfile import TemporaryDirectory


CONVERSATION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_STEP_TYPES = (14, 15, 101, 132)
_FINAL_STATUSES = (3, 4, 6, 7, 8)
_STEP_BYTES = 8 * 1024 * 1024
_STEP_FIELDS = 4096
_WAL_SNAPSHOT_BYTES = 256 * 1024 * 1024
_COPY_BYTES = 1024 * 1024
_WAL_COPY_LOCK = Lock()
_WAL_SNAPSHOT = None
_EVENT_TEXT = 2000
USER_TEXT_LIMIT = 4000
_CURSOR_STEP = 256
_CURSOR_BLOCK = 1 << 30
_CURSOR_NAMESPACES = {}
_CURSOR_LOCK = Lock()
_UNKNOWN_TYPES = OrderedDict()
_UNKNOWN_LOCK = Lock()
_CONTROL_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_COLUMNS = (f"idx,step_type,status,step_format,CASE WHEN typeof(step_payload) NOT IN ('null','blob') "
            f"OR length(step_payload)>{_STEP_BYTES} "
            "THEN x'00' ELSE step_payload END")


class RecordError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _varint(data: memoryview, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128 and value < (1 << 64):
            return value, pos
    raise RecordError("agyRecordUnsupported")


class WireFields(dict):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget


def wire_fields(raw: bytes | memoryview, budget=None) -> WireFields:
    """Split one protobuf message. Interpret only the fields the CLI emits."""
    if not isinstance(raw, (bytes, memoryview)) or len(raw) > _STEP_BYTES:
        raise RecordError("agyRecordUnsupported")
    data = memoryview(raw)
    budget = [_STEP_FIELDS] if budget is None else budget
    fields = WireFields(budget)
    pos = 0
    while pos < len(data):
        if budget[0] == 0:
            raise RecordError("agyRecordUnsupported")
        budget[0] -= 1
        tag, pos = _varint(data, pos)
        number, kind = divmod(tag, 8)
        if not 0 < number < (1 << 29):
            raise RecordError("agyRecordUnsupported")
        if kind == 0:
            value, pos = _varint(data, pos)
        else:
            if kind == 2:
                length, pos = _varint(data, pos)
            elif kind in (1, 5):
                length = 8 if kind == 1 else 4
            else:
                raise RecordError("agyRecordUnsupported")
            if pos + length > len(data):
                raise RecordError("agyRecordUnsupported")
            value = data[pos:pos + length]
            pos += length
        fields.setdefault(number, []).append(value)
    return fields


def blobs(fields, number):
    for value in fields.get(number, ()):
        if not isinstance(value, memoryview):
            raise RecordError("agyRecordUnsupported")
        yield value


def message(fields, number):
    value = next(blobs(fields, number), None)
    return wire_fields(value, fields.budget) if value is not None else {}


def text(fields, number, limit=None):
    value = next(blobs(fields, number), None)
    if value is None:
        return ""
    # Decode only enough bytes to cover the character limit. An incomplete
    # code point at the cut is fine; malformed bytes before it are not.
    try:
        if limit is not None and len(value) > 4 * limit:
            return getincrementaldecoder("utf-8")().decode(value[:4 * limit], final=False)[:limit]
        return bytes(value).decode("utf-8")[:limit]
    except UnicodeError as exc:
        raise RecordError("agyRecordUnsupported") from exc


def stamp(path: Path) -> tuple:
    """Observe the published commit without taking SQLite locks."""
    journal = path.with_name(path.name + "-journal")
    try:
        if path.is_symlink():
            raise RecordError("agyRecordUnsupported")
        if journal.exists():
            raise RecordError("agyRecordBusy")
        with path.open("rb") as file:
            head = file.read(100)
            size = file.seek(0, 2)
        info = path.stat()
        if journal.exists():
            raise RecordError("agyRecordBusy")
    except FileNotFoundError as exc:
        raise RecordError("agyRecordMissing") from exc
    except OSError as exc:
        raise RecordError("agyRecordBusy") from exc
    if (len(head) < 100 or not head.startswith(b"SQLite format 3\x00")
            or head[18:20] not in {b"\x01\x01", b"\x02\x02"}):
        raise RecordError("agyRecordUnsupported")
    # Include page one and the WAL commit header. Directory timestamps may
    # be stale on Windows until the writer closes.
    if head[24:28] != head[92:96]:
        raise RecordError("agyRecordBusy")
    wal = _wal_stamp(path, head) if head[18:20] == b"\x02\x02" else None
    return (info.st_dev, info.st_ino, size, info.st_mtime_ns, head, wal)


def _wal_stamp(path, db_header):
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if not wal.exists() and not shm.exists():
        return None
    try:
        if wal.is_symlink() or shm.is_symlink():
            raise RecordError("agyRecordUnsupported")
        with wal.open("rb") as file:
            wal_header = file.read(32)
        # Buffered reads may cross into Win32's mandatory byte-range locks,
        # which start past the header we actually need.
        with shm.open("rb", buffering=0) as file:
            index = file.read(96)
    except OSError as exc:
        raise RecordError("agyRecordBusy") from exc
    # The wal-index has two copies of its published 48-byte header. It is
    # observed as an ordinary read-only file, without attaching shared memory.
    if len(index) != 96 or index[:48] != index[48:] or index[12] != 1:
        raise RecordError("agyRecordBusy")
    if (struct.unpack_from("=I", index)[0] != 3007000
            or _checksum(struct.iter_unpack("=II", index[:40]), (0, 0)) != struct.unpack_from("=II", index, 40)):
        raise RecordError("agyRecordBusy")
    frame_count, page_count = struct.unpack_from("=II", index, 16)
    # An initialized index can publish zero committed frames even when
    # there are stale or uncommitted bytes in the WAL.
    if frame_count == 0:
        return wal_header, index[:48], 0, 0, 0
    if len(wal_header) != 32 or not page_count:
        raise RecordError("agyRecordBusy")
    magic, version, page_size = struct.unpack_from(">III", wal_header)
    db_size = struct.unpack_from(">H", db_header, 16)[0]
    valid_page_size = 512 <= page_size <= 65536 and page_size & (page_size - 1) == 0
    if (magic not in {0x377F0682, 0x377F0683} or version != 3007000 or not valid_page_size
            or page_size != (65536 if db_size == 1 else db_size)):
        raise RecordError("agyRecordUnsupported")
    if index[32:40] != wal_header[16:24]:
        raise RecordError("agyRecordBusy")
    return wal_header, index[:48], page_size, frame_count, page_count


def _checksum(pairs, seed):
    first, second = seed
    for left, right in pairs:
        first = (first + left + second) & 0xffffffff
        second = (second + right + first) & 0xffffffff
    return first, second


def _wal_image(path: Path, before: tuple, destination: Path) -> None:
    # SQLite Database File Format, sections 4.1 and 4.2. Use the commit that
    # the writer published, validate every frame, and apply only its pages to
    # a private image one page at a time. SQLite never opens the live WAL
    # or index.
    wal_header, index, page_size, count, pages = before[-1]
    frame_size = page_size + 24
    wal_bytes = 32 + count * frame_size
    image_bytes = pages * page_size
    if max(before[2], wal_bytes, image_bytes) > _WAL_SNAPSHOT_BYTES:
        raise RecordError("agyRecordUnsupported")
    endian = ">II" if wal_header[3] & 1 else "<II"
    digest = _checksum(struct.iter_unpack(endian, wal_header[:24]), (0, 0))
    if digest != struct.unpack_from(">II", wal_header, 24):
        raise RecordError("agyRecordBusy")
    try:
        with (destination.open("w+b") as image, path.open("rb") as main,
              path.with_name(path.name + "-wal").open("rb") as wal):
            remaining = min(image_bytes, before[2])
            while remaining:
                chunk = main.read(min(remaining, _COPY_BYTES))
                if not chunk:
                    raise RecordError("agyRecordBusy")
                image.write(chunk)
                remaining -= len(chunk)
            image.truncate(image_bytes)
            if wal.read(32) != wal_header:
                raise RecordError("agyRecordBusy")
            for _ in range(count):
                frame = wal.read(frame_size)
                if len(frame) != frame_size:
                    raise RecordError("agyRecordBusy")
                page, commit_pages = struct.unpack_from(">II", frame)
                content = memoryview(frame)[24:]
                digest = _checksum(struct.iter_unpack(endian, frame[:8]), digest)
                digest = _checksum(struct.iter_unpack(endian, content), digest)
                if (not page or frame[8:16] != wal_header[16:24]
                        or digest != struct.unpack_from(">II", frame, 16)):
                    raise RecordError("agyRecordBusy")
                if page <= pages:
                    image.seek((page - 1) * page_size)
                    image.write(content)
            if commit_pages != pages or digest != struct.unpack_from("=II", index, 24):
                raise RecordError("agyRecordBusy")
            image.seek(0)
            header = bytearray(image.read(100))
            header[18:20] = b"\x01\x01"
            struct.pack_into(">I", header, 28, pages)
            header[92:96] = header[24:28]
            image.seek(0)
            image.write(header)
    except OSError as exc:
        raise RecordError("agyRecordBusy") from exc
    if stamp(path) != before:
        raise RecordError("agyRecordBusy")


@dataclass
class _WalSnapshot:
    key: tuple
    directory: TemporaryDirectory
    path: Path
    readers: int = 0


@contextmanager
def _snapshot_path(path, before, work_dir):
    global _WAL_SNAPSHOT
    if before[-1] is None or before[-1][3] == 0:
        yield path
        return
    key = (path.absolute(), before, work_dir.absolute() if work_dir is not None else None)
    if not _WAL_COPY_LOCK.acquire(blocking=False):
        raise RecordError("agyRecordBusy")
    try:
        snapshot = _WAL_SNAPSHOT
        if snapshot is None or snapshot.key != key:
            # Hold at most one image. Readers of its exact stamp can share it;
            # a different version cannot evict it until they have closed.
            if snapshot is not None:
                if snapshot.readers:
                    raise RecordError("agyRecordBusy")
                snapshot.directory.cleanup()
                _WAL_SNAPSHOT = None
            if work_dir is not None:
                work_dir.mkdir(parents=True, exist_ok=True)
            temporary = TemporaryDirectory(prefix="awy-", dir=work_dir)
            copy = Path(temporary.name) / "snapshot.db"
            try:
                _wal_image(path, before, copy)
            except BaseException:
                temporary.cleanup()
                raise
            snapshot = _WAL_SNAPSHOT = _WalSnapshot(key, temporary, copy)
        snapshot.readers += 1
    except OSError as exc:
        raise RecordError("agyRecordBusy") from exc
    finally:
        _WAL_COPY_LOCK.release()
    try:
        yield snapshot.path
    finally:
        with _WAL_COPY_LOCK:
            snapshot.readers -= 1


@contextmanager
def read_snapshot(path: Path, *, work_dir: Path | None = None, fingerprint=None):
    before = stamp(path)
    if fingerprint is not None and before != fingerprint:
        raise RecordError("agyRecordBusy")
    try:
        with _snapshot_path(path, before, work_dir) as source, closing(sqlite3.connect(
                source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)) as db:
            db.execute("PRAGMA cache_size=-2048")
            yield db
    except sqlite3.Error as exc:
        if stamp(path) != before:
            raise RecordError("agyRecordBusy") from exc
        raise RecordError("agyRecordUnsupported") from exc
    if stamp(path) != before:
        raise RecordError("agyRecordBusy")


def record_path(root: Path, conversation: str) -> Path:
    if not isinstance(conversation, str) or not CONVERSATION_ID.fullmatch(conversation):
        raise RecordError("agyConversationUnbound")
    return root / f"{conversation}.db"


def _int(fields, number, default=0):
    value = fields.get(number, [default])[0]
    return value if type(value) is int else default


def _timestamp(meta, field):
    stamp = message(meta, field)
    if not stamp:
        return None
    try:
        seconds = _int(stamp, 1) + _int(stamp, 2) / 1e9
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OverflowError, ValueError, OSError):
        return None


def _step(row):
    idx, kind, status, fmt, raw = row
    if any(type(v) is not int for v in (idx, kind, status, fmt)) or idx < 0 or fmt != 0:
        raise RecordError("agyRecordUnsupported")
    if raw is None:
        # Removed records have no body. Oversized records use an invalid
        # wire tag above, so a known step fails closed at its decode.
        return {}, {}
    fields = wire_fields(raw)
    if _int(fields, 1) != kind or _int(fields, 4) != status:
        raise RecordError("agyRecordUnsupported")
    return fields, message(fields, 5)


def _tool_call(call):
    return {"id": text(call, 1, 160), "name": text(call, 2, 100), "arguments": _display_text(call, 3)}


def _display_text(fields, number):
    value = text(fields, number, _EVENT_TEXT + 1)
    return value if len(value) <= _EVENT_TEXT else value[:_EVENT_TEXT - 3] + "..."


def _event(role, kind, ts, value, tool_count=0, **extra):
    if role != "user" or kind != "message":
        value = _CONTROL_TEXT.sub("", value).strip()
    return {"role": role, "kind": kind, "ts": ts, "text": value, "toolCount": tool_count, **extra}


def _events(row):
    _, kind, status, _, _ = row
    if kind not in _STEP_TYPES or status not in _FINAL_STATUSES:
        return []
    fields, meta = _step(row)
    if not fields:
        return []
    ts = _timestamp(meta, 1)
    if kind == 14:
        user = text(message(fields, 19), 2, USER_TEXT_LIMIT)
        return [_event("user", "message", ts, user)] if user else []
    if kind == 101:
        request = _display_text(message(fields, 114), 1)
        return [_event("user", "subagentRequest", ts, request)] if request else []
    if kind == 15:
        result = message(fields, 20)
        thinking = _display_text(result, 3)
        reply = _display_text(result, 8) or _display_text(result, 1)
        if len(result.get(7, ())) > _CURSOR_STEP - 3:
            raise RecordError("agyRecordUnsupported")
        events = []
        if thinking:
            events.append(_event("assistant", "thinking", ts, thinking))
        if reply:
            events.append(_event("assistant", "message", ts, reply))
        for call in blobs(result, 7):
            tool = _tool_call(wire_fields(call, result.budget))
            if tool["name"]:
                label = f'{tool["name"]}\n{tool["arguments"]}'
                purpose = "subagentCall" if tool["name"] == "invoke_subagent" else "toolCall"
                events.append(_event("assistant", purpose, ts, label, 1, tool=tool))
        return events
    tool = _tool_call(message(meta, 4))
    error = message(fields, 31)
    if error:
        value = _display_text(error, 3) or _display_text(error, 2)
        if value:
            return [_event("assistant", "error", ts, value, 1, tool=tool)]
    result = message(message(fields, 140), 2)
    output = _display_text(result, 1)
    if tool["name"] and output:
        return [_event("assistant", "toolResult", ts, output, 1, tool=tool)]
    return []


@lru_cache(maxsize=1024)
def _cursor_base(conversation: str, work_dir: Path | None) -> int:
    # Assign, rather than hash, the exact UUID. Persist the assignment in the
    # Pocket state directory so a restart cannot reuse it for another UUID.
    # The largest cursor still fits the existing Web and iPhone integer paths.
    with _CURSOR_LOCK:
        if work_dir is None:
            number = _CURSOR_NAMESPACES.setdefault(conversation, len(_CURSOR_NAMESPACES) + 1)
        else:
            try:
                work_dir.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(work_dir / "agy-cursors.db")) as db, db:
                    db.execute("CREATE TABLE IF NOT EXISTS namespace ("
                               "id INTEGER PRIMARY KEY, conversation TEXT NOT NULL UNIQUE)")
                    row = db.execute("SELECT id FROM namespace WHERE conversation=?", (conversation,)).fetchone()
                    if row is None:
                        db.execute("INSERT OR IGNORE INTO namespace (conversation) VALUES (?)", (conversation,))
                        row = db.execute("SELECT id FROM namespace WHERE conversation=?", (conversation,)).fetchone()
                    number = row[0]
            except (OSError, sqlite3.Error) as exc:
                raise RecordError("agyRecordBusy") from exc
        if not 0 < number < (1 << 23):
            raise RecordError("agyRecordUnsupported")
        return number * _CURSOR_BLOCK


def _unknown_types(db, key):
    with _UNKNOWN_LOCK:
        if key in _UNKNOWN_TYPES:
            _UNKNOWN_TYPES.move_to_end(key)
            return dict(_UNKNOWN_TYPES[key])
    result = {}
    for kind, count in db.execute("SELECT step_type,count(*) FROM steps "
                                  "WHERE step_type NOT IN (14,15,101,132) GROUP BY step_type LIMIT 513"):
        if type(kind) is not int or len(result) == 512:
            raise RecordError("agyRecordUnsupported")
        result[str(kind)] = count
    with _UNKNOWN_LOCK:
        _UNKNOWN_TYPES[key] = dict(result)
        if len(_UNKNOWN_TYPES) > 128:
            _UNKNOWN_TYPES.popitem(last=False)
    return result


def _shown(event: dict) -> dict | None:
    """The event as the talk shows it, like those of Claude Code and Codex: tools are only counted,
    and thinking and tool output are left out (owner 2026-12-11)."""
    if event["kind"] == "message":
        return event
    if event["kind"] == "subagentRequest":
        # Written by agy or by another agent, not by the person. Both clients fold this tag away.
        return {**event, "text": f"<task-notification>\n{event['text']}\n</task-notification>"}
    if event["kind"] in {"toolCall", "subagentCall"}:
        return {**event, "text": "", "tool": {"name": event["tool"]["name"]}}
    return None


def page(path: Path, *, limit: int = 50, before: int | None = None, after: int | None = None,
         work_dir: Path | None = None) -> dict:
    if not 1 <= limit <= 50 or (before is not None and after is not None):
        raise ValueError("invalid page")
    base = _cursor_base(path.stem, work_dir)
    if any(v is not None and not base <= v < base + _CURSOR_BLOCK for v in (before, after)):
        raise RecordError("agyConversationChanged")
    fingerprint = stamp(path)
    forward = after is not None
    order = "ASC" if forward else "DESC"
    boundary = after if forward else before
    where = ""
    params = ()
    if boundary is not None:
        where = "WHERE idx >= ?" if forward else "WHERE idx <= ?"
        params = ((boundary - base) // _CURSOR_STEP,)
    events = []
    with read_snapshot(path, work_dir=work_dir, fingerprint=fingerprint) as db:
        for row in db.execute(f"SELECT {_COLUMNS} FROM steps {where} ORDER BY idx {order}", params):
            idx = row[0]
            if type(idx) is not int or not 0 <= idx < _CURSOR_BLOCK // _CURSOR_STEP:
                raise RecordError("agyRecordUnsupported")
            # A cursor counts every event of the step, shown or not, so it stays the same across versions.
            positioned = [(base + idx * _CURSOR_STEP + n, event)
                          for n, event in enumerate(map(_shown, _events(row))) if event is not None]
            for cursor, event in (positioned if forward else reversed(positioned)):
                if boundary is None or (cursor > boundary if forward else cursor < boundary):
                    events.append({**event, "cursor": str(cursor)})
            if len(events) > limit:
                break
        unknown = _unknown_types(db, (path, fingerprint))
    has_more = len(events) > limit
    result = events[:limit] if forward else list(reversed(events[:limit]))
    return {"events": result, "nextBefore": result[0]["cursor"] if result and has_more and not forward else None,
            "atStart": after is None and not has_more, "hasMore": has_more, "unknownStepTypes": unknown}


def summary(path: Path, *, work_dir: Path | None = None) -> dict:
    return _summary(path, stamp(path), work_dir)


@lru_cache(maxsize=128)
def _summary(path: Path, fingerprint: tuple, work_dir: Path | None) -> dict:
    with read_snapshot(path, work_dir=work_dir, fingerprint=fingerprint) as db:
        latest_user = latest_reply = latest = pending = None
        row = db.execute(f"SELECT {_COLUMNS} FROM steps WHERE step_type IN (14,15,101,132) "
                         "ORDER BY idx DESC LIMIT 1").fetchone()
        if row is not None:
            idx, kind, status, _, _ = row
            fields, meta = _step(row)
            latest = {"index": idx, "type": kind, "status": status, "ts": _timestamp(meta, 1)}
            if kind == 132 and status == 9:
                permission = message(fields, 56)
                call = message(meta, 4)
                call_id, tool = text(call, 1, 161), text(call, 2, 101)
                command = text(message(permission, 21), 2, 4097)
                arguments = text(call, 3, 8193)
                pending = {"index": idx, "call": call_id if len(call_id) <= 160 else "",
                           "tool": tool if len(tool) <= 100 else "",
                           "command": command if len(command) <= 4096 else "",
                           "arguments": arguments if len(arguments) <= 8192 else "",
                           "hasQuestion": 22 in permission}
        for row in db.execute(f"SELECT {_COLUMNS} FROM steps WHERE step_type=14 "
                              "AND status IN (3,4,6,7,8) ORDER BY idx DESC"):
            fields, meta = _step(row)
            value = text(message(fields, 19), 2, USER_TEXT_LIMIT + 1)
            if value:
                latest_user = {"index": row[0], "text": value, "ts": _timestamp(meta, 1)}
                break
        for row in db.execute(f"SELECT {_COLUMNS} FROM steps WHERE step_type=15 AND status=3 "
                              "AND idx>? ORDER BY idx DESC", (latest_user["index"] if latest_user else -1,)):
            fields, meta = _step(row)
            reply = message(fields, 20)
            value = _display_text(reply, 8) or _display_text(reply, 1)
            if value and not reply.get(7):
                latest_reply = {"index": row[0], "text": value,
                                "ts": _timestamp(meta, 8) or _timestamp(meta, 1)}
                break
    return {"latest": latest, "user": latest_user, "reply": latest_reply, "pending": pending}


@lru_cache(maxsize=128)
def _first_request(path: Path, fingerprint: tuple, work_dir: Path | None) -> str:
    with read_snapshot(path, work_dir=work_dir, fingerprint=fingerprint) as db:
        rows = db.execute(f"SELECT {_COLUMNS} FROM steps WHERE step_type IN (14,101) ORDER BY idx LIMIT 16")
        for row in rows:
            events = _events(row)
            if events:
                return events[0]["text"]
    return ""


def first_request(path: Path, *, work_dir: Path | None = None) -> str:
    return _first_request(path, stamp(path), work_dir)


def began(path: Path, *, work_dir: Path | None = None) -> str | None:
    """When the first step of the conversation was taken."""
    with read_snapshot(path, work_dir=work_dir) as db:
        row = db.execute(f"SELECT {_COLUMNS} FROM steps ORDER BY idx LIMIT 1").fetchone()
        return _timestamp(_step(row)[1], 1) if row is not None else None
