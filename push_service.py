"""APNs waiting alerts. Importing this module needs only the standard library."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import json
import logging
import math
import os
import queue
import re
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping

import picker_screen

# All notification copy lives here (contracts v1.2 and v2.0).
TITLE = "ポケット"
INPUT_BODY = "承認か質問で止まっている席があります"
INPUT_LABEL_BODY = "承認か質問で止まっています"
APPROVAL_BODY = "承認を待っている席があります"
APPROVAL_LABEL_BODY = "承認を待っています"
MANY_BODY = "承認か質問で止まっている席が {n} 件あります"
TEST_BODY = "通知の試しです。このまま届けば設定は合っています。"
APPROVAL_SUBTITLE = "承認を待っています"
QUESTION_SUBTITLE = "質問に答えを待っています"
WAITING_SUBTITLE = "承認か質問で止まっています"
# A question the reply goes on behind (Codex): nothing has stopped, so nothing says so.
ASIDE_BODY = "作業を続けながら、答えを待っている席があります"
ASIDE_LABEL_BODY = "作業を続けながら、答えを待っています"
MANY_ASIDE_BODY = "答えを待っている席が {n} 件あります"
DEFAULT_TOPIC = "dev.miyazaki.pocket"
COMPLETED_BODY = "\u8fd4\u7b54\u304c\u7d42\u308f\u3063\u305f\u5e2d\u304c\u3042\u308a\u307e\u3059\u3002"
COMPLETED_LABEL_BODY = "\u8fd4\u7b54\u304c\u7d42\u308f\u308a\u307e\u3057\u305f\u3002"
_LAST_LEGACY_AGY_BUILD = "202611190904"
DETAIL_SECONDS = 3.0
SEND_SECONDS = 15.0
TEST_SECONDS = 20.0
JOIN_SECONDS = 5.0
JWT_REFRESH_SECONDS = 1200.0
#: The icon number alone is pushed at most this often.
BADGE_INTERVAL_SECONDS = 60.0
#: mycmux decides every row within this long of its start; earlier counts are partial.
BADGE_START_SECONDS = 10.0
TOKEN = re.compile(r"[0-9a-f]{64,200}\Z", re.ASCII)
BUILD = re.compile(r"[0-9A-Za-z._-]{0,32}\Z", re.ASCII)
REASONS = frozenset((
    "BadDeviceToken", "DeviceTokenNotForTopic", "Unregistered", "ExpiredProviderToken",
    "InvalidProviderToken", "Forbidden", "TooManyRequests", "TooManyProviderTokenUpdates",
    "BadTopic", "MissingTopic", "TopicDisallowed", "BadPriority", "BadExpirationDate",
    "BadCollapseId", "BadPath", "BadMessageId", "DuplicateHeaders", "IdleTimeout",
    "MissingDeviceToken", "MissingProviderToken", "PayloadEmpty", "PayloadTooLarge",
    "BadCertificate", "BadCertificateEnvironment", "ExpiredToken", "MethodNotAllowed",
    "InternalServerError", "ServiceUnavailable", "Shutdown", "Unknown",
))


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    topic: str = DEFAULT_TOPIC
    team_id: str = ""
    key_id: str = ""
    key_path: Path | None = None
    pc_active_seconds: float = 60
    pc_hold_seconds: float = 120
    settle_seconds: float = 3
    error: str | None = "noConfig"

    @property
    def configured(self) -> bool:
        return self.enabled and self.error is None


def config_path() -> Path:
    override = os.environ.get("POCKET_PUSH_CONFIG")
    return Path(override) if override else Path.home() / ".pocket-push" / "config.json"


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or type(raw.get("enabled")) is not bool:
            return Config()
        topic = raw.get("topic", DEFAULT_TOPIC)
        if not isinstance(topic, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,255}", topic):
            return Config()
        if not raw["enabled"]:
            return Config(topic=topic)
        team, key, filename = raw.get("teamId"), raw.get("keyId"), raw.get("keyPath")
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", value)
               for value in (team, key)) or not isinstance(filename, str) or not filename:
            return Config(enabled=True, topic=topic)
        thresholds = [raw.get(name, default) for name, default in (
            ("pcActiveSeconds", 60), ("pcActiveHoldSeconds", 120), ("settleSeconds", 3))]
        if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
               for value in thresholds):
            return Config(enabled=True, topic=topic)
        key_path = Path(filename)
        if not key_path.is_absolute():
            key_path = path.parent / key_path
        readable = key_path.is_file() and os.access(key_path, os.R_OK)
        return Config(True, topic, team, key, key_path, *thresholds,
                      error=None if readable else "keyUnreadable")
    except (OSError, ValueError, TypeError):
        return Config()


@dataclass(frozen=True)
class Wait:
    session: str
    attention_id: str
    kind: str
    since: float
    completed: bool = False
    #: False: the reply goes on behind the question.
    stops: bool = True


@dataclass(frozen=True)
class Decision:
    observed: dict[str, Wait]
    due: tuple[Wait, ...]
    held: tuple[Wait, ...]
    badge: int
    #: Conversations that need the user, by their seats. None: mycmux sends no seats.
    count: int | None = None


def _aside_ask(view: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The seat's question, when the reply goes on behind it."""
    seat = view.get("seat")
    ask = seat.get("ask") if isinstance(seat, dict) else None
    return ask if isinstance(ask, dict) and ask.get("blocking") is False else None


def _asked_by_seat(session: str, view: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """A question that does not stop the reply leaves attention empty; only the seat names it."""
    ask = _aside_ask(view)
    if ask is None or view["seat"].get("needs_you") is not True:
        return None
    return {"kind": "approval" if ask.get("kind") == "approval" else "input",
            "attention_id": f"seat:{session}:{ask.get('since')}"}


def evaluate_waits(views: Mapping[str, Any], now: float, previous: Mapping[str, Wait],
                   sent: set[str], config: Config, pc_idle: float | None,
                   *, connected: bool = True) -> Decision:
    """Pure transition: only live canonical attention, never inferred UI state."""
    observed: dict[str, Wait] = {}
    due, held = [], []
    badge = 0
    if not connected:
        return Decision({}, (), (), 0)
    needs = [view["seat"].get("needs_you") is True for view in views.values()
             if isinstance(view, dict) and isinstance(view.get("seat"), dict)]
    count = sum(needs) if needs else None
    for session, view in views.items():
        if not isinstance(session, str) or not session or not isinstance(view, dict):
            continue
        attention = view.get("attention")
        if view.get("lifecycle") != "alive" or not isinstance(attention, dict):
            continue
        if attention.get("kind") not in ("input", "approval"):
            attention = _asked_by_seat(session, view) or attention
        kind, attention_id = attention.get("kind"), attention.get("attention_id")
        if kind not in ("input", "approval") or not isinstance(attention_id, str):
            continue
        prior = previous.get(session)
        since = prior.since if prior and prior.attention_id == attention_id else now
        wait = Wait(session, attention_id, kind, min(since, now), attention.get("completed") is True,
                    _aside_ask(view) is None)
        observed[session] = wait
        elapsed = now - wait.since
        if elapsed < config.settle_seconds:
            continue
        active = pc_idle is not None and 0 <= pc_idle <= config.pc_active_seconds
        if active and elapsed < config.pc_hold_seconds:
            if attention_id not in sent:
                held.append(wait)
            continue
        badge += 1
        if attention_id not in sent:
            due.append(wait)
    return Decision(observed, tuple(due), tuple(held), badge if count is None else count, count)


def windows_idle_seconds() -> float | None:
    """GetLastInputInfo is local to this Windows session; failure means away."""
    if os.name != "nt":
        return None
    try:
        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]
        info = LastInput()
        info.cbSize = ctypes.sizeof(info)
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        user.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInput)]
        user.GetLastInputInfo.restype = ctypes.c_int32
        kernel.GetTickCount.argtypes = []
        kernel.GetTickCount.restype = ctypes.c_uint32
        if not user.GetLastInputInfo(ctypes.byref(info)):
            return None
        return ((kernel.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000
    except (OSError, AttributeError):
        return None


def session_hash(session: str, length: int = 8) -> str:
    return hashlib.sha256(session.encode("utf-8")).hexdigest()[:length]


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(" " if char.isspace() else char for char in value
                            if char.isspace() or not unicodedata.category(char).startswith("C")).split())


def _shorten(value: str, limit: int) -> str:
    # Python strings count Unicode scalars after _clean_text removes surrogates.
    return value if len(value) <= limit else value[:max(0, limit - 1)] + ("…" if limit else "")


def _summary_line(value: str) -> str:
    return _clean_text(value).strip(" │┃║┆┊┌┐└┘╭╮╰╯├┤┬┴┼─━═╌▔")


_APPROVAL_ROW = re.compile(r"^\s*(?P<cursor>[❯›])?\s*(?P<number>[0-9]{1,3})[.)]\s+(?P<text>.+)$")
_TOOL_HEADINGS = {"Bash command": "Bash", "PowerShell command": "PowerShell", "Edit file": "Edit",
                  "Write file": "Write", "Read file": "Read", "Fetch": "Fetch", "Tool use": "Tool use",
                  **{name: name for name in ("Bash", "PowerShell", "Edit", "Write", "Read", "WebFetch")}}
_TOOL_INLINE = re.compile(r"^(Bash|PowerShell|Edit|Write|WebFetch|Read|Fetch|Tool use):\s*(\S.*)$")
_UNKNOWN_TOOL_HEADING = re.compile(r"(?:MCP\b.*|mcp__[A-Za-z0-9_.:-]+|"
                                   r"[A-Za-z_][A-Za-z0-9_-]*(?: tool)?(?::[ \t]+\S.*)?)\Z")
_COMMAND_RULE = re.compile(r"^\s*╌{3,}\s*$")
_MCP_TARGET = re.compile(r"[A-Za-z0-9_.-]+ - [A-Za-z0-9_.-]+\(.*\) \(MCP\)\Z")
_APPROVAL_QUESTIONS = frozenset((
    "Would you like to run the following command?",
    "Do you want to proceed?", "Do you want to continue?",
    "Do you want to make this edit?", "Do you want to create this file?", "Do you want to fetch this URL?",
))
_OMITTED_TARGET = re.compile(r"…|\.{3}|\+\d+\s+(?:lines?|more)\b", re.IGNORECASE)


def approval_frame(lines: list[str]) -> list[str]:
    """Only a known, unindented question can start an approval dialog."""
    question = max((index for index, line in enumerate(lines)
                    if line and not line[0].isspace() and line.strip() in _APPROVAL_QUESTIONS), default=-1)
    return lines[question:] if question >= 0 else []


def approval_rows(lines: list[str], agent: str) -> list[dict[str, Any]]:
    pattern = {"claude": picker_screen.CLAUDE_CHOICE_CURSOR_RE,
               "codex": picker_screen.CODEX_CHOICE_CURSOR_RE}.get(agent)
    return [{"number": int(match["number"]), "text": match["text"].strip(),
             "cursor": pattern is not None and bool(pattern.match(line))}
            for line in approval_frame(lines)
            if (match := _APPROVAL_ROW.fullmatch(line))]


def _complete_summary(tool: str, target: str) -> tuple[str, bool]:
    summary = f"{tool}: {target}"
    return _shorten(summary, 160), bool(target) and len(summary) <= 160 and not _OMITTED_TARGET.search(target)


def _dialog_summary(lines: list[str]) -> tuple[str, bool]:
    frame = approval_frame(lines)
    if not frame:
        return "", False
    question = _summary_line(frame[0])
    before = []
    for raw in frame[1:]:
        if _APPROVAL_ROW.fullmatch(raw):
            break
        if raw.strip():
            before.append(raw)
    starts = [index for index, raw in enumerate(before) if raw.lstrip().startswith("$ ")]
    if len(starts) != 1:
        return _shorten(question, 160), False
    start = starts[0]
    command = [_summary_line(before[start].lstrip()[2:])]
    complete = True
    for raw in before[start + 1:]:
        if not raw[0].isspace():
            complete = False
            break
        command.append(_summary_line(raw))
    summary, fits = _complete_summary("Bash", " ".join(command))
    return summary, complete and fits


def _picker_summary(picker: Mapping[str, Any]) -> tuple[str, bool]:
    # Unverified/forged raw `lines` never participate. Only scan_picker's
    # opt-in source can supply delimiters, and it must hash to this picker.
    source = picker.get("_source") or {}
    raw_lines = source.get("lines", [])
    verified = (isinstance(raw_lines, list) and bool(raw_lines)
                and all(isinstance(line, str) for line in raw_lines)
                and picker_screen.screen_fingerprint(raw_lines) == picker.get("fingerprint"))
    framed = verified and source.get("has_top_rule") is True
    lines = [picker.get("title", ""), *picker.get("notes", []), *picker.get("body", [])]
    before = []
    for raw in lines:
        line = _summary_line(raw)
        if _APPROVAL_ROW.fullmatch(line):
            break
        if line:
            before.append(line)
    question = next((line for line in reversed(before) if line.endswith("?") or "(Y/n)" in line), "")
    if not before:
        return "", False
    heading = before[0]
    inline = _TOOL_INLINE.fullmatch(heading)
    tool = inline[1] if inline else _TOOL_HEADINGS.get(heading)
    if tool in {"Bash", "PowerShell"}:
        command_lines = []
        for raw in raw_lines if verified else []:
            if _APPROVAL_ROW.fullmatch(raw):
                break
            command_lines.append(raw)
        rules = [index for index, raw in enumerate(command_lines) if _COMMAND_RULE.fullmatch(raw)]
        if len(rules) == 2:
            target = " ".join(value for raw in command_lines[rules[0] + 1:rules[1]]
                              if (value := _summary_line(raw)))
            if target:
                summary, fits = _complete_summary(tool, target)
                return summary, framed and fits
        return _shorten(question, 160), False
    if inline:
        summary, fits = _complete_summary(tool, inline[2])
        # Additional target/prose rows may be a wrapped filename or URL. Until
        # that layout is unambiguous, the inline fragment cannot offer actions.
        extra_target = any(not (line.endswith("?") or "(Y/n)" in line) for line in before[1:])
        return summary, framed and fits and not extra_target and tool != "Tool use"
    target_lines = []
    for line in before[1:]:
        if (line.endswith("?") or "(Y/n)" in line
                or line.startswith(("Ask rule ", "/permissions", "Claude Code will automatically"))):
            break
        target_lines.append(line)
    if tool:
        unambiguous = len(target_lines) == 1
        if tool in {"Edit", "Write", "Read", "WebFetch", "Fetch"}:
            target_lines = target_lines[:1]
        if target_lines:
            target = " ".join(target_lines)
            summary, fits = _complete_summary(tool, target)
            identified = tool != "Tool use" or bool(_MCP_TARGET.fullmatch(target))
            return summary, framed and fits and identified and unambiguous
    elif target_lines and _UNKNOWN_TOOL_HEADING.fullmatch(heading):
        return _shorten(heading, 160), False
    return _shorten(question, 160), False


def approval_summary(lines: list[str]) -> str:
    """Pure dialog summary, bounded by its last question and first choice."""
    return _dialog_summary(lines)[0]


def _approval_projection(selection: Mapping[str, Any]) -> tuple[Mapping[str, Any], str, bool, list[dict[str, Any]]]:
    picker = selection.get("picker")
    if isinstance(picker, dict):
        summary, identified = _picker_summary(picker)
        return picker, summary, identified, picker.get("rows", [])
    dialog = selection.get("dialog")
    if isinstance(dialog, dict):
        lines = dialog.get("lines", [])
        source = dialog.get("_source")
        complete = True
        if isinstance(source, dict):
            raw = source.get("lines", [])
            # _unknown_dialog strips indentation and caps lines at 200. Keep
            # raw continuations only when every character is fingerprinted.
            complete = [line.strip() for line in raw] == lines
            if complete:
                lines = raw
        summary, identified = _dialog_summary(lines)
        identified = identified and complete
        return dialog, summary, identified, approval_rows(lines, dialog.get("agent", ""))
    return {}, "", False, []


def _one_shot_yes(text: str, agent: str) -> bool:
    text = re.sub(r"\s*\([A-Za-z0-9]\)$", "", text.strip()).strip()
    return text == {"claude": "Yes", "codex": "Yes, proceed"}.get(agent)


def _ask_options(ask: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [option for option in ask.get("options", [])
            if isinstance(option, dict) and option.get("role") == "option"]


def question_summary(ask: Mapping[str, Any]) -> str:
    question = _clean_text(ask.get("question"))
    if not question:
        return ""
    labels = "  ".join(f"{option['index']}) {_shorten(_clean_text(option.get('label')), 24)}"
                       for option in _ask_options(ask) if type(option.get("index")) is int)
    return _shorten(question + ("\n" + labels if labels else ""), 160)


def _question_fits(ask: Mapping[str, Any]) -> bool:
    if any(len(_clean_text(option.get("label"))) > 24 for option in _ask_options(ask)):
        return False
    labels = "  ".join(f"{option['index']}) {_shorten(_clean_text(option.get('label')), 24)}"
                       for option in _ask_options(ask) if type(option.get("index")) is int)
    return bool(labels) and question_summary(ask).endswith("\n" + labels)


def answer_hint(selection: Mapping[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Pure eligibility gate; identities come only from the card's parsers."""
    target = selection.get("target")
    if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", target):
        return "pocket.waiting", None
    ask = selection.get("ask")
    source, _, identified, rows = _approval_projection(selection) if ask is None else ({}, "", False, [])
    fingerprint = selection.get("fingerprint") if ask is not None else source.get("fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        return "pocket.waiting", None
    common = {"target": target, "fingerprint": fingerprint}
    if selection.get("agyApproval") is True:
        question = ask.get("question") if isinstance(ask, dict) else None
        if isinstance(question, str) and "\n" in question:
            prompt, command = question.split("\n", 1)
            if (prompt == "Run this command?" and command and _clean_text(command) == command
                    and len(question) <= 160 and not _OMITTED_TARGET.search(command)
                    and selection.get("cursor") == 1):
                return "pocket.approve", {"via": "key", **common, "yes": "enter", "no": "esc"}
        return "pocket.waiting", None
    if isinstance(ask, dict):
        options = _ask_options(ask)
        count = len(options)
        if (ask.get("kind") in {"single", "tabbed"} and not ask.get("multi_select")
                and not ask.get("multiSelect") and len(ask.get("tabs") or []) <= 1
                and len(ask.get("questions", [ask])) == 1 and _clean_text(ask.get("question"))
                and _question_fits(ask)
                and 2 <= count <= 4
                and [option.get("index") for option in options] == list(range(1, count + 1))):
            return f"pocket.choice{count}", {"via": "ask", **common, "count": count}
    elif source and identified:
        cursors = [row for row in rows if row["cursor"]]
        if (len(cursors) == 1 and cursors[0]["number"] == 1
                and _one_shot_yes(cursors[0]["text"], source.get("agent", ""))
                and [row["number"] for row in rows] == list(range(1, len(rows) + 1))
                and any(row["text"].startswith("No") for row in rows)
                and {"enter", "esc"} <= set(source.get("keys", []))):
            return "pocket.approve", {"via": "key", **common, "yes": "enter", "no": "esc"}
    return "pocket.waiting", None


def payload_for(waits: tuple[Wait, ...], metadata: Mapping[str, Any], detail: str,
                at: int, badge: int, *, selection: Mapping[str, Any] | None = None, build: str = ""
                ) -> tuple[dict[str, Any], str]:
    """Project an allowlist; detail is opt-in and never affects v1.2 payloads."""
    pocket: dict[str, Any] = {"v": 1, "at": at}
    alert = {"title": TITLE, "body": TEST_BODY}
    if not waits:
        pocket["type"] = "test"
        collapse = "t-" + str(at)
    elif len(waits) == 1:
        wait = waits[0]
        pocket.update(type="waiting", session=wait.session, kind=wait.kind)
        info = metadata.get(wait.session) or {}
        talk = info.get("talk")
        agy = info.get("agent") == "agy" or wait.attention_id.startswith("agy:")
        terminal = agy or (isinstance(talk, str) and talk.startswith("term:"))
        expected_talk = "term:" + wait.session
        # The shelf build decodes this link into a Claude-style composer.
        # APNs registration supplies the installed build independently of
        # the User-Agent shared by local builds.
        legacy_agy = (agy and isinstance(build, str) and re.fullmatch(r"[0-9]{12}", build)
                      and build <= _LAST_LEGACY_AGY_BUILD)
        if agy and not legacy_agy:
            pocket["agent"] = "agy"
        if terminal and not legacy_agy:
            pocket["talk"] = expected_talk
        elif isinstance(talk, str) and talk and not legacy_agy:
            pocket["talk"] = talk
        label = info.get("label")
        label = ("".join(char for char in label if not unicodedata.category(char).startswith("C"))[:40]
                 if isinstance(label, str) else "")
        named = detail == "label" and bool(label)
        alert["title"] = label if named else TITLE
        alert["body"] = ((APPROVAL_LABEL_BODY if named else APPROVAL_BODY) if wait.kind == "approval"
                         else (INPUT_LABEL_BODY if named else INPUT_BODY))
        if not wait.stops:
            alert["body"] = ASIDE_LABEL_BODY if named else ASIDE_BODY
        collapse = "w-" + session_hash(wait.session, 16)
    else:
        pocket.update(type="waiting-many", sessions=[wait.session for wait in waits[:10]], count=len(waits))
        many = MANY_BODY if all(wait.stops for wait in waits) else MANY_ASIDE_BODY
        alert["body"] = many.format(n=len(waits))
        collapse = "w-many"
    aps: dict[str, Any] = {"alert": alert, "sound": "default", "thread-id": "pocket.waiting",
                           "category": "pocket.waiting", "interruption-level": "time-sensitive"}
    if waits and badge > 0:
        aps["badge"] = badge
    payload = {"aps": aps, "pocket": pocket}
    if detail == "full" and len(waits) == 1:
        alert["title"] = label or TITLE
        alert["subtitle"] = APPROVAL_SUBTITLE if wait.kind == "approval" else WAITING_SUBTITLE
        # Even an unavailable detail read keeps the legacy named/anonymous body.
        alert["body"] = ((APPROVAL_LABEL_BODY if label else APPROVAL_BODY) if wait.kind == "approval"
                         else (INPUT_LABEL_BODY if label else INPUT_BODY))
        if not wait.stops:
            alert["subtitle"] = ASIDE_LABEL_BODY
            alert["body"] = ASIDE_LABEL_BODY if label else ASIDE_BODY
        if selection and not wait.completed:
            ask, dialog = selection.get("ask"), selection.get("dialog")
            if selection.get("agyApproval") is True and isinstance(ask, dict):
                alert["body"] = _shorten(_clean_text(ask.get("question")), 160) or alert["body"]
            elif isinstance(ask, dict):
                alert["subtitle"] = QUESTION_SUBTITLE
                alert["body"] = question_summary(ask) or alert["body"]
            else:
                source, summary, _, _ = _approval_projection(selection)
                if source:
                    alert["subtitle"] = APPROVAL_SUBTITLE
                    alert["body"] = summary or alert["body"]
            category, answer = answer_hint(selection)
            if answer is not None and (not terminal or (
                    not legacy_agy and talk == expected_talk and answer.get("target") == wait.session)):
                aps["category"] = category
                pocket["answer"] = answer
    if len(waits) == 1 and wait.completed:
        alert.pop("subtitle", None)
        alert["body"] = COMPLETED_LABEL_BODY if alert["title"] != TITLE else COMPLETED_BODY
    while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 4096:
        if detail == "full" and len(waits) == 1 and alert["body"]:
            if pocket.pop("answer", None) is not None:
                # Removing actions may itself make the envelope fit. Never
                # retain them if byte trimming could hide part of the target.
                aps["category"] = "pocket.waiting"
                continue
            alert["body"] = _shorten(alert["body"], len(alert["body"]) - 1)
        elif pocket.get("sessions"):
            pocket["sessions"].pop()
        else:
            raise ValueError("payloadTooLarge")
    return payload, collapse


def sign_jwt(config: Config, at: int) -> str:
    # Optional dependencies are deliberately loaded only on the sending worker.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    def encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    key = serialization.load_pem_private_key(config.key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("keyUnreadable")
    header = encode(json.dumps({"alg": "ES256", "kid": config.key_id}, separators=(",", ":")).encode())
    claims = encode(json.dumps({"iss": config.team_id, "iat": at}, separators=(",", ":")).encode())
    signing = header + "." + claims
    r, s = utils.decode_dss_signature(key.sign(signing.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    return signing + "." + encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


class APNsTransport:
    """One sender-owned HTTP/2 pool with a cancellable total request timeout.

    AsyncClient runs on a private loop in the existing sending thread. The
    outer asyncio deadline covers connect/write/read together, unlike HTTPX's
    individual socket timeouts. Construction/import remains lazy.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Any = None
        self._request: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()
        self._operations: set[asyncio.Task] = set()

    @staticmethod
    def _quiet_logs() -> None:
        # HTTP URLs and HTTP/2 headers contain the token and JWT.
        families = ("httpx", "httpcore", "hpack", "h2")
        names = set(families) | {name for name in list(logging.Logger.manager.loggerDict)
                                if name.startswith(tuple(prefix + "." for prefix in families))}
        for name in names:
            logger = logging.getLogger(name)
            logger.handlers = [logging.NullHandler()]
            logger.propagate = False

    async def _post(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                    timeout: float) -> tuple[int, str]:
        import httpx
        import h2  # noqa: F401 -- load the HTTP/2 extra only on send
        self._quiet_logs()
        for attempt in range(2):
            if self._client is None or self._client.is_closed:
                limits = httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=240.0)
                self._client = httpx.AsyncClient(http2=True, timeout=10.0, trust_env=False, limits=limits)
            try:
                response = await self._client.post(url, headers=headers, json=payload, timeout=min(10.0, timeout))
                break
            except (httpx.WriteError, httpx.ConnectError):
                self._discard_client()
                if attempt:
                    raise
        try:
            reason = response.json().get("reason", "Unknown")
        except (ValueError, AttributeError):
            reason = "Unknown"
        return response.status_code, reason

    def __call__(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                 timeout: float) -> tuple[int, str]:
        if timeout <= 0:
            raise TimeoutError("apnsTimeout")
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        self._request = self._loop.create_task(self._bounded_post(url, headers, payload, timeout))
        try:
            return self._loop.run_until_complete(self._request)
        except (TimeoutError, asyncio.CancelledError):
            self._discard_client()
            raise TimeoutError("apnsTimeout") from None
        except Exception:
            # A disconnected pool must not survive into the next job. Exception
            # text can contain request credentials, so expose only a fixed code.
            self._discard_client()
            raise OSError("apnsUnavailable") from None
        finally:
            self._request = None

    async def _bounded_post(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                            timeout: float) -> tuple[int, str]:
        operation = self._loop.create_task(self._post(url, headers, payload, timeout))
        self._operations.add(operation)
        def finished(task: asyncio.Task) -> None:
            self._operations.discard(task)
            if not task.cancelled():
                task.exception()
        operation.add_done_callback(finished)
        try:
            done, _ = await asyncio.wait((operation,), timeout=timeout)
            if not done:
                operation.cancel()
                raise TimeoutError("apnsTimeout")
            return operation.result()
        except asyncio.CancelledError:
            operation.cancel()
            raise

    def interrupt(self) -> None:
        loop, request = self._loop, self._request
        if loop is not None and request is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(request.cancel)
            except RuntimeError:
                pass

    def _discard_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            # Retire without extending the request deadline. The next loop
            # iteration or sender shutdown drives this asynchronous close.
            task = self._loop.create_task(client.aclose())
            self._closing.add(task)
            def finished(closing: asyncio.Task) -> None:
                self._closing.discard(closing)
                if not closing.cancelled():
                    closing.exception()  # consume close errors without exposing text
            task.add_done_callback(finished)

    def close(self) -> None:
        # Only the sender closes its pool/loop; stop() merely cancels IO.
        self._discard_client()
        if self._loop is not None:
            if self._closing or self._operations:
                async def finish() -> None:
                    tasks = tuple(self._closing | self._operations)
                    _, pending = await asyncio.wait(tasks, timeout=1.0)
                    for task in pending:
                        task.cancel()
                    await asyncio.sleep(0)
                self._loop.run_until_complete(finish())
            self._loop.close()
            self._loop = None


@dataclass(frozen=True)
class Result:
    status: int = 0
    error: str | None = None
    reason: str = "Unknown"


@dataclass
class Job:
    waits: tuple[Wait, ...] = ()
    token: str | None = None
    future: Future = field(default_factory=Future)
    deadline: float | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    #: Only the icon number, read when it is sent.
    badge: bool = False


class PushService:
    """One watcher and one bounded sender; HTTP and feed locks never cover IO."""

    def __init__(self, state_dir: Path, *, config_file: Path | None = None,
                 snapshot: Callable[[], tuple[bool, dict[str, Any], Any]] | None = None,
                 metadata: Callable[[], Mapping[str, Any]] = lambda: {},
                 selection: Callable[[str], Mapping[str, Any]] | None = None,
                 transport: Callable[..., tuple[int, str]] | None = None,
                 signer: Callable[[Config, int], str] = sign_jwt,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic,
                 last_input: Callable[[], float | None] = windows_idle_seconds,
                 readable: Callable[[], bool] = lambda: True) -> None:
        self.state_dir = Path(state_dir)
        self.config_file = config_file if config_file is not None else config_path()
        self.snapshot = snapshot or (lambda: (False, {}, None))
        self.metadata, self.signer = metadata, signer
        self.selection = selection
        #: False while mycmux has not been read for a while: the number then stays as it is.
        self.readable = readable
        self._detail_slot = threading.Lock()
        self._observation_lock = threading.Lock()
        self.transport = transport if transport is not None else APNsTransport()
        self.clock, self.monotonic, self.last_input = clock, monotonic, last_input
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._jobs: queue.Queue[Job] = queue.Queue(maxsize=16)
        self._observed: dict[str, Wait] = {}
        self._generation: Any = None
        self._pending: set[str] = set()
        self._held: set[str] = set()
        #: Per device: the number it last got ("count") and when a number alone was last sent ("at").
        self._badges: dict[str, dict[str, float]] = {}
        #: Whether this connection has sent seats.
        self._seated = False
        self._badge_seen: tuple[int, float] | None = None
        self._badge_queued = False
        self._connected_at = float("-inf")
        self._cooldowns: dict[str, float] = {}
        self._cooldown_errors: dict[str, str] = {}
        self._dirty_files: set[str] = set()
        self._state_retry_at = 0.0
        self._active_job: Job | None = None
        self._last_test: float | None = None
        self.last_sent_at: int | None = None
        self.last_error: str | None = None
        self._jwt: str | None = None
        self._jwt_at = 0.0
        self._jwt_config: Any = None
        self.watcher: threading.Thread | None = None
        self.sender: threading.Thread | None = None
        self.devices: dict[str, dict[str, Any]] = {}
        self.sent: OrderedDict[str, None] = OrderedDict()
        self._load_state()

    def _load_state(self) -> None:
        try:
            raw = json.loads((self.state_dir / "push_devices.json").read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for token, value in raw.items():
                    if (TOKEN.fullmatch(token) and isinstance(value, dict)
                            and value.get("environment") in ("production", "development")
                            and value.get("detail") in ("none", "label", "full")
                            and isinstance(value.get("bundleId"), str)
                            and type(value.get("registeredAt")) in (int, float)
                            and math.isfinite(value["registeredAt"])):
                        self.devices[token] = value
                self.devices = dict(sorted(self.devices.items(), key=lambda item: item[1]["registeredAt"])[-8:])
        except (OSError, ValueError, TypeError):
            pass
        try:
            raw = json.loads((self.state_dir / "push_sent.json").read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self.sent = OrderedDict((value, None) for value in raw[-500:] if isinstance(value, str))
        except (OSError, ValueError, TypeError):
            pass
        try:
            raw = json.loads((self.state_dir / "push_badges.json").read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._badges = {
                    token: {key: value[key] for key in ("count", "at") if type(value.get(key)) in (int, float)}
                    for token, value in raw.items() if token in self.devices and isinstance(value, dict)}
        except (OSError, ValueError, TypeError):
            pass

    def _save(self, name: str, value: Any) -> None:
        """Caller holds _lock. Unique temporary names also avoid replace races."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, filename = tempfile.mkstemp(prefix=".push-", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(filename, self.state_dir / name)
        finally:
            if os.path.exists(filename):
                os.unlink(filename)

    def _log(self, event: str, kind: str, waits: tuple[Wait, ...] = (),
             status: int = 0, reason: str | None = None, error: str | None = None) -> None:
        with self._lock:
            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                path = self.state_dir / "push.log"
                if path.exists() and path.stat().st_size >= 1024 * 1024:
                    os.replace(path, self.state_dir / "push.log.1")
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"at": int(self.clock() * 1000), "event": event, "type": kind,
                        "sessionHash": session_hash(waits[0].session) if len(waits) == 1 else None,
                        "status": status, "reason": reason, "error": error}, ensure_ascii=True) + "\n")
            except OSError:
                self.last_error = "stateWriteFailed"

    def _persist(self, name: str, value: Any, kind: str = "waiting") -> None:
        """Keep APNs outcome separate from best-effort durable bookkeeping."""
        try:
            self._save(name, value)
            self._dirty_files.discard(name)
            if not self._dirty_files and self.last_error == "stateWriteFailed":
                self.last_error = None
        except OSError:
            self._dirty_files.add(name)
            self._state_retry_at = self.monotonic() + 60
            self.last_error = "stateWriteFailed"
            self._log("failed", kind, reason="stateWriteFailed")

    def status(self) -> dict[str, Any]:
        config = load_config(self.config_file)
        with self._lock:
            matching = [token for token, device in self.devices.items() if device["bundleId"] == config.topic]
            error = self.last_error
            if error is None:
                error = next((self._cooldown_errors.get(token, "apnsRateLimited") for token in matching
                              if self._cooldowns.get(token, 0) > self.monotonic()), None)
            if self._dirty_files:
                error = "stateWriteFailed"
            if self.devices and not matching:
                error = "topicMismatch"
            return {"configured": config.configured, "enabled": config.enabled, "devices": len(self.devices),
                    "lastSentAt": self.last_sent_at, "lastError": config.error or error}

    def register(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        config = load_config(self.config_file)
        token = payload.get("token")
        checks = ((isinstance(token, str) and TOKEN.fullmatch(token), "invalidToken"),
                  (payload.get("environment") in ("production", "development"), "invalidEnvironment"),
                  (payload.get("bundleId") == config.topic, "invalidBundleId"),
                  (isinstance(payload.get("build"), str) and BUILD.fullmatch(payload["build"]), "invalidBuild"),
                  (type(payload.get("enabled")) is bool, "invalidEnabled"),
                  (payload.get("detail", "none") in ("none", "label", "full"), "invalidDetail"))
        for valid, error in checks:
            if not valid:
                return 400, {"ok": False, "error": error}
        with self._lock:
            devices = dict(self.devices)
            if payload["enabled"]:
                devices.pop(token, None)
                devices[token] = {"environment": payload["environment"], "bundleId": config.topic,
                    "build": payload["build"], "detail": payload.get("detail", "none"),
                    "registeredAt": int(self.clock() * 1000)}
                while len(devices) > 8:
                    del devices[next(iter(devices))]
            else:
                devices.pop(token, None)
            try:
                self._save("push_devices.json", devices)
            except OSError:
                return 500, {"ok": False, "error": "stateWriteFailed"}
            self.devices = devices
            self._dirty_files.discard("push_devices.json")
            if not self._dirty_files and self.last_error == "stateWriteFailed":
                self.last_error = None
            self._cooldowns = {key: until for key, until in self._cooldowns.items() if key in devices}
            self._cooldown_errors = {key: error for key, error in self._cooldown_errors.items() if key in devices}
            if self.last_error == "topicMismatch":
                self.last_error = None
        return 200, {"ok": True, "registered": payload["enabled"], "configured": config.configured}

    def start(self) -> None:
        with self._lock:
            if self.sender is not None or self._stop.is_set():
                return
            self.sender = threading.Thread(target=self._send_loop, name="pocket-push-sender", daemon=True)
            self.watcher = threading.Thread(target=self._watch_loop, name="pocket-push-watcher", daemon=True)
            try:
                self.sender.start()
                self.watcher.start()
            except RuntimeError:
                self._stop.set()
                raise

    def stop(self) -> None:
        self._stop.set()
        interrupt = getattr(self.transport, "interrupt", None)
        if interrupt is not None:
            interrupt()
        deadline = time.monotonic() + JOIN_SECONDS
        for thread in (self.watcher, self.sender):
            if thread is not None and thread.ident is not None and thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline - time.monotonic()))

    def _decision(self, config: Config) -> Decision:
        with self._observation_lock:
            connected, views, generation = self.snapshot()
            try:
                idle = self.last_input()
            except Exception:
                idle = None
            with self._lock:
                if generation != self._generation:
                    self._observed = {}
                    self._generation = generation
                    self._connected_at = self.monotonic()
                    self._seated = False
                decision = evaluate_waits(views, self.monotonic(), self._observed, set(self.sent), config,
                                          idle, connected=connected)
                self._observed = decision.observed
                if decision.count is not None:
                    self._seated = True
                elif connected and self._seated:
                    # mycmux sends seats and none is left: nobody is waiting, which is not "unknown".
                    decision = replace(decision, count=decision.badge)
                return decision

    def _matching_devices(self, config):
        if not config.configured or not self.devices or self._stop.is_set():
            self._held.clear()
            self._observed.clear()
            return []
        matching = [token for token, device in self.devices.items() if device["bundleId"] == config.topic]
        if not matching:
            self.last_error = "topicMismatch"
        elif self.last_error == "topicMismatch":
            self.last_error = None
        return matching

    def poll_once(self) -> None:
        config = load_config(self.config_file)
        with self._lock:
            if self._dirty_files and self.monotonic() >= self._state_retry_at:
                for name in tuple(self._dirty_files):
                    value = (self.devices if name == "push_devices.json" else
                             self._badges if name == "push_badges.json" else list(self.sent))
                    self._persist(name, value)
            if not config.configured or not self.devices or self._stop.is_set():
                self._held.clear()
                self._observed.clear()
                return
        decision = self._decision(config)
        with self._lock:
            matching = self._matching_devices(config)
            if not matching:
                return
            held = {wait.attention_id for wait in decision.held}
            for wait in decision.held:
                if wait.attention_id not in self._held:
                    self._log("held", "waiting", (wait,))
            self._held = held
            waits = tuple(wait for wait in decision.due if wait.attention_id not in self._pending)
            if not waits:
                self._queue_badge(decision.count if self.readable() else None, config.settle_seconds, matching)
                return
            # Devices resting after 429 must not create a hot retry loop.
            if all(self._cooldowns.get(token, 0) > self.monotonic() for token in matching):
                return
            try:
                self._jobs.put_nowait(Job(waits=waits))
                self._pending.update(wait.attention_id for wait in waits)
            except queue.Full:
                self._log("skipped", "waiting", reason="queueFull")

    def _badge_due(self, token: str, count: int) -> bool:
        """Caller holds _lock. Whether this device can be sent the number now."""
        last = self._badges.get(token, {})
        return (last.get("count") != count
                and not 0 <= self.clock() - last.get("at", -math.inf) < BADGE_INTERVAL_SECONDS
                and self._cooldowns.get(token, 0) <= self.monotonic())

    def _note_badge(self, token: str, **values: float) -> None:
        """Caller holds _lock."""
        self._badges[token] = {**self._badges.get(token, {}), **values}
        self._badges = {key: value for key, value in self._badges.items() if key in self.devices}
        self._persist("push_badges.json", self._badges, "badge")

    def _queue_badge(self, count: int | None, settle: float, tokens: list[str]) -> None:
        """Caller holds _lock. The number on the icon, when it changed and no alert carries it."""
        now = self.monotonic()
        if count is None:
            self._badge_seen = None
            return
        if self._badge_seen is None or self._badge_seen[0] != count:
            self._badge_seen = (count, now)
        if (self._badge_queued or self._pending
                or now - self._badge_seen[1] < settle
                or now - self._connected_at < BADGE_START_SECONDS
                or not any(self._badge_due(token, count) for token in tokens)):
            return
        try:
            self._jobs.put_nowait(Job(badge=True))
        except queue.Full:
            return
        self._badge_queued = True

    def _deliver_badge(self) -> Result:
        """No alert and no sound: the phone only redraws the number on the icon."""
        config = load_config(self.config_file)
        if not config.configured or self._stop.is_set():
            return Result(error="noConfig")
        count = self._decision(config).count
        if count is None:
            return Result(error="waitCleared")
        with self._lock:
            devices = [(token, dict(device)) for token, device in self.devices.items()
                       if device["bundleId"] == config.topic and self._badge_due(token, count)]
        payload = {"aps": {"badge": count},
                   "pocket": {"v": 1, "type": "badge", "at": int(self.clock() * 1000)}}
        result = Result(error="deviceNotFound")
        for token, device in devices:
            if not self.readable():  # asked right before each send
                return Result(error="waitCleared")
            with self._lock:
                # Written down before the send, so that a restart right after it does not send again.
                self._note_badge(token, at=self.clock())
            result = self._send_one(token, device, config, payload, "w-badge")
            self._log("sent" if result.status == 200 else "failed", "badge", (), result.status,
                      result.reason if result.error else None, result.error)
            if result.status == 200:
                with self._lock:
                    self._note_badge(token, count=count)
                    self.last_sent_at = int(self.clock() * 1000)
        return result

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                self._log("failed", "waiting", reason="watcherFailed")
            self._stop.wait(0.5)

    def test(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        deadline = self.monotonic() + TEST_SECONDS
        token = payload.get("token")
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return 400, {"ok": False, "error": "invalidToken"}
        with self._lock:
            if self._stop.is_set():
                return 503, {"ok": False, "error": "pushStopped"}
            if token not in self.devices:
                return 404, {"ok": False, "error": "deviceNotFound"}
            if not load_config(self.config_file).configured:
                return 409, {"ok": False, "error": "noConfig"}
            now = self.monotonic()
            if self._last_test is not None and now - self._last_test < 10:
                return 429, {"ok": False, "error": "testRateLimited"}
            self._last_test = now
            job = Job(token=token, deadline=deadline)
            try:
                self._jobs.put_nowait(job)
            except queue.Full:
                return 503, {"ok": False, "error": "pushBusy"}
        try:
            self.start()
        except RuntimeError:
            self.stop()
            return 503, {"ok": False, "error": "pushBusy"}
        try:
            result = job.future.result(timeout=max(0, deadline - self.monotonic()))
        except FutureTimeout:
            job.cancelled.set()
            job.future.cancel()
            # Do not wait for a state-file lock after the HTTP deadline.
            if self._active_job is job:
                interrupt = getattr(self.transport, "interrupt", None)
                if interrupt is not None:
                    interrupt()
            return 502, {"ok": False, "error": "apnsTimeout", "reason": "Unknown"}
        if result.error:
            return 502, {"ok": False, "error": result.error, "reason": result.reason}
        return 200, {"ok": True, "status": result.status}

    def _send_loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    job = self._jobs.get(timeout=0.2)
                except queue.Empty:
                    continue
                if not job.future.set_running_or_notify_cancel():
                    self._jobs.task_done()
                    continue
                with self._lock:
                    self._active_job = job
                try:
                    result = self._deliver_badge() if job.badge else self._deliver(job)
                except Exception:
                    result = Result(error="pushFailed")
                    with self._lock:
                        self.last_error = "pushFailed"
                        if job.token is None and not job.badge:
                            for token in self.devices:
                                if self._cooldowns.get(token, 0) <= self.monotonic():
                                    self._cooldowns[token] = self.monotonic() + 60
                                    self._cooldown_errors[token] = "pushFailed"
                    self._log("failed", "test" if job.token else "waiting", reason="pushFailed")
                finally:
                    with self._lock:
                        self._pending.difference_update(wait.attention_id for wait in job.waits)
                        if job.badge:
                            self._badge_queued = False
                        self._active_job = None
                job.future.set_result(result)
                self._jobs.task_done()
        finally:
            while True:
                try:
                    job = self._jobs.get_nowait()
                except queue.Empty:
                    break
                if not job.future.cancelled():
                    job.future.set_result(Result(error="pushStopped"))
                self._jobs.task_done()
            close = getattr(self.transport, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    self._log("failed", "test", reason="transportCloseFailed")

    def _read_detail(self, session: str) -> Mapping[str, Any]:
        """Called by the sender, outside state/feed locks, once per seat/job.

        Bridge reads have no cancellation argument. One daemon slot bounds
        outstanding IO; after a timeout other sends use the legacy body until
        it finishes. Late results are discarded and never reused.
        """
        if self.selection is None or not self._detail_slot.acquire(blocking=False):
            return {}
        result: Future = Future()
        deadline = self.monotonic() + DETAIL_SECONDS

        def read() -> None:
            try:
                try:
                    value = self.selection(session)
                    result.set_result(value if isinstance(value, Mapping) else {})
                except Exception:
                    # Do not retain/log exceptions that may contain a screen.
                    result.set_result({})
            finally:
                self._detail_slot.release()

        try:
            threading.Thread(target=read, name="pocket-push-detail", daemon=True).start()
        except Exception:
            self._detail_slot.release()
            return {}
        try:
            value = result.result(timeout=max(0, deadline - self.monotonic()))
            return value if self.monotonic() < deadline else {}
        except FutureTimeout:
            return {}

    def _deliver(self, job: Job) -> Result:
        if job.cancelled.is_set() or (job.deadline is not None and self.monotonic() >= job.deadline):
            return Result(error="apnsTimeout")
        config = load_config(self.config_file)
        if not config.configured or self._stop.is_set():
            return Result(error="noConfig")
        with self._lock:
            devices = [(token, dict(device)) for token, device in self.devices.items()
                       if (job.token is None or token == job.token) and device["bundleId"] == config.topic]
            if self.devices and not devices and (job.token is None or job.token in self.devices):
                self.last_error = "topicMismatch"
                return Result(error="topicMismatch")
        if not devices:
            return Result(error="deviceNotFound")
        decision = self._decision(config)
        due = {(wait.session, wait.attention_id): wait for wait in decision.due}
        waits = tuple(due[(wait.session, wait.attention_id)] for wait in job.waits
                      if (wait.session, wait.attention_id) in due)
        if job.token is None and not waits:
            self._log("skipped", "waiting", reason="waitCleared")
            return Result(error="waitCleared")
        metadata = self.metadata() if waits else {}
        # The listing may have blocked; validate connectivity and attention again.
        if waits:
            decision = self._decision(config)
            valid = {(wait.session, wait.attention_id) for wait in decision.due}
            waits = tuple(wait for wait in waits if (wait.session, wait.attention_id) in valid)
            if not waits:
                return Result(error="waitCleared")
        result = Result(error="deviceNotFound")
        delivered: dict[str, Wait] = {}
        details: dict[str, Mapping[str, Any]] = {}
        for token, device in devices:
            if self._stop.is_set() or job.cancelled.is_set():
                break
            with self._lock:
                if (self._cooldowns.get(token, 0) > self.monotonic()
                        and (job.token is None or self._cooldown_errors.get(token) == "apnsRateLimited")):
                    if job.token is not None:
                        return Result(429, self._cooldown_errors.get(token, "apnsRateLimited"), "TooManyRequests")
                    continue
                if self.devices.get(token) != device or device["bundleId"] != config.topic:
                    continue
            current_waits = ()
            if waits:
                decision = self._decision(config)
                valid = {(wait.session, wait.attention_id) for wait in decision.due}
                current_waits = tuple(wait for wait in waits if (wait.session, wait.attention_id) in valid)
            if waits and not current_waits:
                break
            # Honor a config switch even while a multi-device batch is in flight.
            if load_config(self.config_file) != config:
                break
            selection = None
            if device["detail"] == "full" and len(current_waits) == 1 and not current_waits[0].completed:
                session = current_waits[0].session
                if session not in details:
                    details[session] = self._read_detail(session)
                selection = details[session]
                # Reading may take three seconds: retain the existing attention,
                # connectivity and PC-hold checks immediately before sending.
                decision = self._decision(config)
                valid = {(wait.session, wait.attention_id) for wait in decision.due}
                current_waits = tuple(wait for wait in current_waits if (wait.session, wait.attention_id) in valid)
                if not current_waits:
                    break
            at = int(self.clock() * 1000)
            # The number stays as it is on the icon while mycmux is not being read.
            number = decision.badge if decision.count is None or self.readable() else 0
            try:
                payload, collapse = payload_for(current_waits, metadata, device["detail"], at,
                                                number, selection=selection, build=device.get("build", ""))
            except Exception:
                if device["detail"] != "full" or selection is None:
                    raise
                # A malformed parser result must not suppress the waiting alert
                # or expose its exception text through the sender's result.
                payload, collapse = payload_for(current_waits, metadata, "full", at, number,
                                                build=device.get("build", ""))
            result = self._send_one(token, device, config, payload, collapse, deadline=job.deadline,
                                    is_test=job.token is not None)
            kind = payload["pocket"]["type"]
            self._log("sent" if result.status == 200 else "dropped" if result.error == "apnsBadToken" else "failed",
                      kind, current_waits, result.status, result.reason if result.error else None, result.error)
            if result.error in ("deviceChanged", "noConfig", "pushStopped"):
                continue
            with self._lock:
                self.last_error = result.error
                if result.status == 200:
                    delivered.update((wait.attention_id, wait) for wait in current_waits)
                    self.last_sent_at = int(self.clock() * 1000)
                    if job.token is None and "badge" in payload["aps"]:
                        self._note_badge(token, count=payload["aps"]["badge"])
                    if job.token is not None and self._cooldown_errors.get(token) != "apnsRateLimited":
                        self._cooldowns.pop(token, None)
                        self._cooldown_errors.pop(token, None)
                elif job.token is None and token in self.devices:
                    self._cooldowns[token] = self.monotonic() + 60
                    self._cooldown_errors[token] = result.error or "apnsRejected"
        if delivered:
            with self._lock:
                for attention_id in delivered:
                    self.sent[attention_id] = None
                while len(self.sent) > 500:
                    self.sent.popitem(last=False)
                self._persist("push_sent.json", list(self.sent))
        return result

    def _provider_token(self, config: Config, refresh: bool = False) -> str:
        identity = (config.team_id, config.key_id, config.key_path)
        now = self.clock()
        if refresh or not self._jwt or identity != self._jwt_config or not 0 <= now - self._jwt_at < 3000:
            self._jwt = self.signer(config, int(now))
            self._jwt_at, self._jwt_config = now, identity
        return self._jwt

    def _send_one(self, token: str, device: dict[str, Any], config: Config,
                  payload: dict[str, Any], collapse: str, *, deadline: float | None = None,
                  is_test: bool = False) -> Result:
        deadline = min(self.monotonic() + SEND_SECONDS, deadline if deadline is not None else math.inf)
        with self._lock:
            if (self._cooldowns.get(token, 0) > self.monotonic()
                    and (not is_test or self._cooldown_errors.get(token) == "apnsRateLimited")):
                return Result(429, "apnsRateLimited", "TooManyRequests")
        environment = device["environment"]
        switched = refreshed = False
        while not self._stop.is_set():
            if self.monotonic() >= deadline:
                return Result(error="apnsTimeout")
            with self._lock:
                if self.devices.get(token) != device:
                    return Result(error="deviceChanged")
            if load_config(self.config_file) != config:
                return Result(error="noConfig")
            try:
                jwt = self._provider_token(config)
            except Exception:
                return Result(error="keyUnreadable")
            host = "api.sandbox.push.apple.com" if environment == "development" else "api.push.apple.com"
            headers = {"authorization": "bearer " + jwt, "apns-topic": config.topic,
                       "apns-push-type": "alert", "apns-priority": "10",
                       "apns-expiration": str(int(self.clock()) + 3600), "apns-collapse-id": collapse}
            try:
                remaining = deadline - self.monotonic()
                if remaining <= 0:
                    return Result(error="apnsTimeout")
                status, reason = self.transport("https://" + host + "/3/device/" + token, headers, payload, min(10.0, remaining))
            except TimeoutError:
                return Result(error="apnsTimeout")
            except Exception:
                return Result(error="apnsUnavailable")
            reason = reason if isinstance(reason, str) and reason in REASONS else "Unknown"
            if status == 200:
                if switched:
                    with self._lock:
                        if self.devices.get(token) == device:
                            devices = {**self.devices, token: {**device, "environment": environment}}
                            self.devices = devices
                            self._persist("push_devices.json", devices, payload.get("pocket", {}).get("type", "waiting"))
                return Result(200)
            if (status == 403 and reason in ("ExpiredProviderToken", "InvalidProviderToken")
                    and not refreshed and self.clock() - self._jwt_at >= JWT_REFRESH_SECONDS):
                refreshed = True
                self._jwt = None
                continue
            if status == 400 and reason == "BadDeviceToken" and not switched:
                switched = True
                environment = "development" if environment == "production" else "production"
                continue
            if status == 410 or (status == 400 and reason in ("DeviceTokenNotForTopic", "BadDeviceToken")):
                with self._lock:
                    if self.devices.get(token) == device:
                        devices = dict(self.devices)
                        del devices[token]
                        self.devices = devices
                        self._persist("push_devices.json", devices, payload.get("pocket", {}).get("type", "waiting"))
                        self._cooldowns.pop(token, None)
                        self._cooldown_errors.pop(token, None)
                return Result(status, "apnsBadToken", reason)
            if status == 429:
                with self._lock:
                    self._cooldowns[token] = self.monotonic() + 60
                    self._cooldown_errors[token] = "apnsRateLimited"
                return Result(status, "apnsRateLimited", reason)
            return Result(status, "apnsForbidden" if status == 403 else "apnsRejected", reason)
        return Result(error="pushStopped")
