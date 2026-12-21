"""Match mycmux's exact live process to Antigravity's current conversation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic

from agy_transcript import CONVERSATION_ID


_PREFIX = rb"^[IWEF](\d{4}) (\d{2}:\d{2}:\d{2})\.\d+\s+\d+ [^\r\n]+?\] "
_START = re.compile(_PREFIX + rb"Starting language server process with pid (\d+)\s*$", re.MULTILINE)
_STREAM = re.compile(
    _PREFIX + rb"(Streaming conversation ([0-9a-f-]{36})|Stopping conversation stream)\s*$",
)
_INPUT = re.compile(_PREFIX + rb'HandleUserInput called with text: (".*")$')
# agy 1.6.1 added a third count: "(items=1, media=0, tags=0)".
_SENT = re.compile(_PREFIX + rb"Sending user message to conversation ([0-9a-f-]{36}) "
                   rb"\(items=\d+, media=\d+(?:, [a-z_]+=\d+)*\)$")
_LOG_HEAD = 16 * 1024
_LOG_TAIL = 2 * 1024 * 1024
_LOG_LINE = 64 * 1024
_RECENT_RECEIPTS = 64
_LOG_FILENAME = re.compile(r"cli-(\d{8}_\d{6})(?:[._-].*)?\.log")


@dataclass(frozen=True)
class Process:
    pid: int
    started: int

    @property
    def token(self) -> str:
        return f"{self.pid}:{self.started}"


def message_digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LogState:
    identity: tuple
    offset: int
    conversation: str | None
    stream_at: int = -1
    previous_stream_at: int = -1
    draft: tuple[int, str, str | None, int] | None = None
    receipts: tuple[tuple[int, str], ...] = ()
    file_end: int = 0
    input_count: int = 0

    def same_stream(self, before: LogState) -> bool:
        return (self.identity == before.identity and self.stream_at == before.stream_at
                and self.conversation == before.conversation)

    def delivered_after(self, before: LogState, text: str, *, earlier_inputs: int = 0) -> bool:
        if self.conversation is None or self.identity != before.identity:
            return False
        same_stream = self.same_stream(before)
        new_stream = before.conversation is None and self.previous_stream_at == before.stream_at
        if not (same_stream or new_stream):
            return False
        if not 0 < self.input_count - before.input_count <= earlier_inputs + 1:
            return False
        digest = message_digest(text)
        return sum(pos >= before.file_end and value == digest for pos, value in self.receipts) > earlier_inputs


def process_for(payload, session_id) -> Process | None:
    entries = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or len(entries) != 1:
        return None
    entry = entries[0]
    if not isinstance(entry, dict) or entry.get("session_id") != session_id:
        return None
    view = entry.get("view")
    if not isinstance(view, dict) or view.get("session_id") != session_id or view.get("lifecycle") != "alive":
        return None
    process = view.get("process")
    if not isinstance(process, dict):
        return None
    pid, started = process.get("pid"), process.get("started_at")
    if type(pid) is int and pid > 0 and type(started) is int and started > 0:
        return Process(pid, started)
    return None


def _log_start(path, info, head: bytes) -> tuple[int, float] | None:
    match = _START.search(head)
    if match is None:
        return None
    # The year must come from the log, independently of the process we are
    # trying to match. Nonstandard names need a file birth time.
    name = _LOG_FILENAME.fullmatch(path.name)
    try:
        origin = (datetime.strptime(name[1], "%Y%m%d_%H%M%S") if name else
                  datetime.fromtimestamp(info.st_birthtime))
        suffix = f"{match[1].decode()} {match[2].decode()}"
    except (AttributeError, ValueError, OSError, OverflowError):
        return None
    for year in (origin.year, origin.year + 1, origin.year - 1):
        try:
            logged = datetime.strptime(f"{year}{suffix}", "%Y%m%d %H:%M:%S")
            if abs((logged - origin).total_seconds()) <= 120:
                return int(match[3]), logged.timestamp()
        except (ValueError, OSError, OverflowError):
            continue
    return None


def _matches(start, process):
    return (start is not None and start[0] == process.pid
            and -1 <= start[1] - process.started / 1000 <= 120)


def _stream(line):
    match = _STREAM.fullmatch(line)
    if match is None:
        return False, None
    conversation = match[4].decode("ascii") if match[4] else None
    return True, conversation if conversation and CONVERSATION_ID.fullmatch(conversation) else None


class ConversationLogs:
    def __init__(self):
        self._lock = Lock()
        self._cache: dict[Path, LogState] = {}
        self._heads: dict[Path, tuple] = {}

    def resolve(self, directory: Path, process: Process) -> str | None:
        observed = self.observe(directory, process)
        return observed.conversation if observed is not None else None

    def observe(self, directory: Path, process: Process) -> LogState | None:
        """Reuse indexed startup records across seats. Revalidate the winner."""
        with self._lock:
            candidates = self._candidates(directory, process)
            if len(candidates) != 1:
                return None
            try:
                return self._active(candidates[0], process)
            except OSError:
                return None

    def _candidates(self, directory, process):
        candidates = []
        seen = set()
        now = monotonic()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(".log"):
                        continue
                    path = directory / entry.name
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        key = (info.st_dev, info.st_ino, getattr(info, "st_birthtime", None))
                        cached = self._heads.get(path)
                        if (cached is None or key != cached[0] or info.st_size < cached[1]
                                or (cached[2] is None and (now >= cached[3] or info.st_size != cached[1]))):
                            with path.open("rb") as log:
                                start = _log_start(path, info, log.read(_LOG_HEAD))
                            cached = self._heads[path] = (key, info.st_size, start, now + 1)
                        seen.add(path)
                        if _matches(cached[2], process):
                            candidates.append(path)
                    except OSError:
                        continue
        except OSError:
            return []
        self._heads = {path: self._heads[path] for path in seen}
        return candidates

    def _active(self, path: Path, process: Process) -> LogState | None:
        with path.open("rb") as log:
            info = os.fstat(log.fileno())
            if not _matches(_log_start(path, info, log.read(_LOG_HEAD)), process):
                return None
            log.seek(0, 2)  # An open log's size from stat() can lag on Windows.
            size = log.tell()
            key = (info.st_dev, info.st_ino, process)
            old = self._cache.get(path)
            state = old if old is not None and old.identity == key and old.file_end <= size else LogState(key, 0, None)
            offset, active, draft = state.offset, state.conversation, state.draft
            stream_at, previous_stream_at = state.stream_at, state.previous_stream_at
            input_count = state.input_count
            receipts = deque(state.receipts, maxlen=_RECENT_RECEIPTS)
            start = max(offset, size - _LOG_TAIL)
            if start != offset:
                # Treat a boundary-crossing line as one record, including a
                # stream start/stop. If the prefix is unknown, do not reuse A.
                back = max(offset, start - _LOG_LINE)
                log.seek(back)
                prefix = log.read(start - back)
                newline = prefix.rfind(b"\n")
                if newline >= 0 or back == offset:
                    start = back + newline + 1
                    active, stream_at = self._conversation_before(log, start)
                else:
                    log.seek(start)
                    rest = log.read(size - start)
                    newline = rest.find(b"\n")
                    if newline < 0:
                        return None
                    start += newline + 1
                    active, stream_at = None, start - 1
                previous_stream_at = -1
                draft = None
                receipts.clear()
                # Missing input records only increase the bound on earlier writes.
            log.seek(start)
            raw = log.read(size - start)
            end = raw.rfind(b"\n") + 1
            position = start
            for line in raw[:end].split(b"\n")[:-1]:
                current_position = position
                position += len(line) + 1
                line = line.rstrip(b"\r")
                marker, conversation = _stream(line)
                if marker and (conversation != active or conversation is None):
                    previous_stream_at, stream_at = stream_at, current_position
                    active = conversation
                    receipts.clear()
                elif (match := _INPUT.match(line)) is not None:
                    try:
                        draft = (current_position, message_digest(json.loads(match[3])), active, stream_at)
                    except (ValueError, UnicodeError, AttributeError):
                        draft = None
                    else:
                        input_count += 1
                elif (match := _SENT.match(line)) is not None:
                    if draft is not None and active == match[3].decode("ascii"):
                        position_at_input, digest, conversation_at_input, input_stream = draft
                        if ((conversation_at_input, input_stream) == (active, stream_at)
                                or (conversation_at_input is None and input_stream == previous_stream_at)):
                            receipts.append((position_at_input, digest))
                    draft = None
            if len(self._cache) >= 128 and path not in self._cache:
                self._cache.pop(next(iter(self._cache)))
            state = LogState(key, start + end, active, stream_at, previous_stream_at, draft,
                             tuple(receipts), size, input_count)
            self._cache[path] = state
            return state

    @staticmethod
    def _conversation_before(log, end: int) -> tuple[str | None, int]:
        # Each block ends at a newline. Search backwards without splitting
        # a record or allocating the entire log.
        while end > 0:
            start = max(0, end - _LOG_TAIL)
            log.seek(start)
            block = log.read(end - start)
            first_end = block.find(b"\n") + 1 if start else 0
            if start and (first_end == 0 or start + first_end == end):
                # The part before this block cannot be ruled out as a marker.
                return None, end - 1
            position = end
            for line in reversed(block[first_end:].split(b"\n")[:-1]):
                position -= len(line) + 1
                marker, conversation = _stream(line.rstrip(b"\r"))
                if marker:
                    return conversation, position
            end = start + first_end
        return None, -1
