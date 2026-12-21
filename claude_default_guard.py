"""Keep a phone's /model or /effort to the one seat it was sent to.

Claude Code 2.1.345 saves `/model <name>` as the default for new sessions
(settings.json "model") and `/effort low|medium|high|xhigh|auto` as the model's
default effort (modelSettings.<id>.effortLevel), rewriting the whole file as it
does so - which also drops the "mycmux_managed" marks mycmux puts on its hooks.
`/effort max` is session-only and saves nothing.
The owner asked (2026-12-12) that a switch from the phone change only that seat.

Measured 2026-12-12 on 2.1.345: writing the file back after the save leaves the
running seat on the model and effort it switched to (/status still says haiku).

So, just before such a command is written to a Claude seat, the file's bytes are
kept, and until WATCH_SECONDS after the last such command the file is watched.
A caller that learns sooner what became of its command ends its part early (end):
at once when nothing was written, SETTLE_SECONDS after the seat answered.
Each time the saved defaults differ from the kept ones they are put back:
- byte for byte, when nothing but the defaults (and the dropped mycmux marks)
  differs;
- otherwise only those keys, plus the marks of any section that is otherwise the
  same, so a change made meanwhile by anyone else stays.
The changed file is kept at <settings>.pocket-guard.bak before each write. A
write that fails (the file held open on Windows) is tried again on the next poll.

claude-codex is the same CLI on a settings.json of its own, and Antigravity saves
`/model <name>` as "model" in a settings.json of its own (agy 1.6.1). Measured
2026-12-20: both leave the running seat on the model it switched to when the file is
put back. The caller names the file; each file has its own watch.

ponytail: one watch per settings file with the oldest bytes as the defaults;
a default chosen on the PC itself within the window is put back too. Per-seat
watches would need to know which seat wrote the file, which the file never says.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any, Callable

#: The keys `/model` and `/effort` write.
SPEC_KEYS = ("model", "effortLevel", "modelSettings")
#: A late Enter on a send being confirmed can land well after the write itself.
WATCH_SECONDS = 120.0
#: The CLI saves the file before it answers, so this only has to cover a few polls.
SETTLE_SECONDS = 5.0
POLL_SECONDS = 0.25
COMMAND_RE = re.compile(r"\s*/(?:model[ \t]+\S[^\n]*|effort[ \t]+(?!max\s*$)\S[^\n]*)\s*")

Log = Callable[[dict[str, Any]], None]
#: One command's part of a watch, as arm() gives it out.
Token = tuple[Path, int]

_lock = threading.Lock()
#: settings file -> {command: when its part of the watch ends}
_watches: dict[Path, dict[int, float]] = {}
_numbers = count(1)


def settings_path() -> Path:
    override = os.environ.get("POCKET_CLAUDE_SETTINGS")
    return Path(override) if override else Path.home() / ".claude" / "settings.json"


def saves_default(text: str) -> bool:
    """A /model or /effort with a value Claude saves as a default."""
    return COMMAND_RE.fullmatch(str(text)) is not None


def _unmarked(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "mycmux_managed"}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


def _rest(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in _unmarked(data).items() if k not in SPEC_KEYS}


def _note(log: Log | None, outcome: str, path: Path, data: dict[str, Any] | None = None,
          error: str | None = None) -> None:
    if not log:
        return
    entry: dict[str, Any] = {"at": datetime.now(timezone.utc).isoformat(), "outcome": outcome,
                             "file": path.as_posix()}
    if data is not None:
        entry["changed"] = {k: data.get(k) for k in SPEC_KEYS if k != "modelSettings"}
    if error:
        entry["error"] = error
    try:
        log(entry)
    except Exception:  # noqa: BLE001 - a log must never stop the guard
        pass


def restore(path: Path, before: bytes, log: Log | None = None) -> str:
    """Put the saved defaults back; returns what was done."""
    try:
        current = path.read_bytes()
    except OSError:
        return "unreadable"
    if current == before:
        return "unchanged"
    try:
        now, then = json.loads(current), json.loads(before)
    except ValueError:
        return "unparsable"  # mid-write or hand-edited: never write over it
    if not isinstance(now, dict) or not isinstance(then, dict):
        return "unparsable"
    if all(now.get(k) == then.get(k) for k in SPEC_KEYS):
        return "unchanged"  # someone else's edit; the defaults are untouched
    if _rest(now) == _rest(then):
        data, outcome = before, "restored"
    else:
        merged = dict(now)
        for key in SPEC_KEYS:
            if key in then:
                merged[key] = then[key]
            else:
                merged.pop(key, None)
        for key, value in then.items():
            # Claude's rewrite dropped the mycmux marks; give back the ones of a
            # section nobody else changed.
            if key in merged and merged[key] != value and _unmarked(merged[key]) == _unmarked(value):
                merged[key] = value
        data, outcome = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), "restoredKeys"
    temporary = path.with_name(path.name + ".pocket-guard.tmp")
    try:
        path.with_name(path.name + ".pocket-guard.bak").write_bytes(current)
        temporary.write_bytes(data)
        if path.read_bytes() != current:
            temporary.unlink(missing_ok=True)
            return "changedMeanwhile"  # someone wrote again; look again next poll
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        _note(log, "writeFailed", path, now, f"{type(exc).__name__}: {exc}")
        return "writeFailed"
    _note(log, outcome, path, now)
    return outcome


def arm(text: str, log: Log | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        path: Path | None = None) -> Token | None:
    """Called just before `text` is written to a seat whose CLI saves its defaults in
    `path` (Claude Code's settings when omitted). Returns what end() takes, or None when
    no watch covers it."""
    if not saves_default(text):
        return None
    path = path or settings_path()
    with _lock:
        token = (path, next(_numbers))
        watch = _watches.get(path)
        if watch is not None:
            # One watch per file keeps the oldest bytes: a second switch
            # before the first save must not take the first save as the default.
            watch[token[1]] = clock() + WATCH_SECONDS
            return token
        try:
            before = path.read_bytes()
        except OSError:
            return None
        _watches[path] = {token[1]: clock() + WATCH_SECONDS}

    def run() -> None:
        seen = before
        try:
            while True:
                with _lock:
                    watch = _watches.get(path)
                    if watch is None or clock() > max(watch.values()):
                        _watches.pop(path, None)  # decided and cleared in one hold of the lock
                        return
                sleep(POLL_SECONDS)
                try:
                    current = path.read_bytes()
                except OSError:
                    continue
                if current == seen:
                    continue
                sleep(POLL_SECONDS)  # let a write in progress finish
                outcome = restore(path, before, log)
                if outcome in {"restored", "restoredKeys", "unchanged"}:
                    try:
                        seen = path.read_bytes()
                    except OSError:
                        pass
        except Exception as exc:  # noqa: BLE001 - never leave a dead watch armed
            _note(log, "guardFailed", path, None, f"{type(exc).__name__}: {exc}")
            with _lock:
                _watches.pop(path, None)

    try:
        threading.Thread(target=run, name="claude-default-guard", daemon=True).start()
    except RuntimeError:
        with _lock:
            _watches.pop(path, None)
        return None
    return token


def end(token: Token | None, seconds: float = 0.0, clock: Callable[[], float] = time.monotonic) -> None:
    """What became of the command is known, so a default chosen on the PC from now on is its owner's."""
    if token is None:
        return
    path, number = token
    with _lock:
        watch = _watches.get(path)
        if watch is not None and number in watch:
            watch[number] = min(watch[number], clock() + seconds)


def watching() -> bool:
    with _lock:
        return bool(_watches)
