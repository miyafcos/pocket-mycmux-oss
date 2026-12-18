"""Recognize current Antigravity composer and selections from mycmux lines."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import unicodedata


_RULE = re.compile(r"^[\u2500-\u2501]{20,}$")
_FOOTER = re.compile(
    r"(?P<mode>auto|plan|accept[ -]edits) \u00b7 (?P<model>.+) \u00b7 (?P<effort>low|medium|high|xhigh|max)$"
)
_SHORT_FOOTER = re.compile(r"(?:\? for shortcuts|Gemini .+ \u00b7 (?:low|medium|high|xhigh|max))$")
_EMPTY_HINT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
_CHOICE = re.compile(r"^(?P<cursor>> )?(?P<index>[1-9][0-9]*)\. (?P<label>\S.*)$")
_QUESTION = re.compile(r"^Question (\d+)/(\d+): (\S.*)$")
_APPROVAL_MARKER = "Requesting permission for:"
_APPROVAL_QUESTION = "Run this command?"
_APPROVAL_FOOTER = "\u2191/\u2193 Navigate \u00b7 tab Amend \u00b7 ctrl+g edit/expand command"
_QUESTION_FOOTER = "\u2191/\u2193 Navigate \u00b7 enter Select \u00b7 esc Skip"
_BUSY = re.compile(r"^[\u2800-\u28ff] +\S")
_UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ufffd]")


@dataclass(frozen=True)
class Screen:
    state: str
    model: str | None = None
    effort: str | None = None
    draft_present: bool = False


def observe(lines: list[str]) -> Screen:
    tail = [line.strip() for line in lines if line.strip()]
    footer = _FOOTER.search(tail[-1]) if tail else None
    if footer is None:
        return Screen("unobserved")
    model, effort = footer["model"], footer["effort"]
    suffix = {"xhigh": "XHigh"}.get(effort, effort.capitalize())
    if not model.endswith(f" ({suffix})"):
        model = f"{model} ({suffix})"
    composer = len(tail) >= 4 and _RULE.fullmatch(tail[-4]) and _RULE.fullmatch(tail[-2])
    if composer and tail[-3] in {">", "> " + _EMPTY_HINT}:
        if tail[-1].startswith("? for shortcuts"):
            return Screen("idle", model, effort)
        if tail[-1].startswith("esc to cancel") and any(_BUSY.match(row) for row in tail[-7:-4]):
            return Screen("working", model, effort)
    if len(tail) >= 2 and tail[-2] in {_APPROVAL_FOOTER, _QUESTION_FOOTER}:
        return Screen("attention", model, effort)
    # A draft, slash menu, startup dialog, or another overlay owns the keys.
    return Screen("blocked", model, effort)


@dataclass(frozen=True)
class Composer:
    rows: tuple[str, ...]
    at_end: bool
    footer: str

    @property
    def empty(self):
        return self.rows == ("",) and self.at_end


def _cell_text(runs, cols):
    parts = []
    end = 0
    for run in runs:
        if not isinstance(run, list) or len(run) != 6:
            return None
        col, width, glyphs, *_ = run
        if (type(col) is not int or not end <= col < cols or type(width) is not int or width not in (1, 2)
                or not isinstance(glyphs, str) or not glyphs
                or any(unicodedata.category(ch)[0] in "CM" or ch == "\ufffd" for ch in glyphs)):
            # The wire groups equal-width glyphs. Do not guess the extent
            # of combined graphemes, hidden controls, or damaged readings.
            return None
        parts.extend((" " * (col - end), glyphs))
        end = col + width * len(glyphs)
        if end > cols:
            return None
    return "".join(parts), end


def composer(screen):
    """Read the visible, focused agy input box from pane.screen.v1."""
    cols, rows = screen.get("cols"), screen.get("lines")
    cursor = screen.get("cursor")
    if (screen.get("atBottom") is not True or type(cols) is not int or cols < 20
            or not isinstance(rows, list) or not all(isinstance(row, list) for row in rows)
            or not isinstance(cursor, dict) or cursor.get("visible") is not True):
        return None
    row_at, col_at = cursor.get("row"), cursor.get("col")
    if type(row_at) is not int or type(col_at) is not int or not 2 <= col_at < cols:
        return None
    # Both box rules span the full width from column zero. A horizontal
    # rule typed in the body starts after the prompt margin.
    decoded = [_cell_text(row, cols) for row in rows]
    rules = [i for i, row in enumerate(decoded)
             if row is not None and row[1] == cols and _RULE.fullmatch(row[0])]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2:]
    if not top < row_at < bottom or any(row is None for row in decoded[top + 1:]):
        return None

    footers = [line.strip() for line, _ in decoded[bottom + 1:] if line.strip()]
    footer = footers[0] if footers else ""
    if len(footers) > 1 or (footer and not (_FOOTER.search(footer) or _SHORT_FOOTER.fullmatch(footer))):
        return None
    first, *continuations = decoded[top + 1:bottom]
    if first[0] != ">" and not first[0].startswith("> "):
        return None
    if any(line and not line.startswith("  ") for line, _ in continuations):
        return None

    body = [line[2:].rstrip(" ") for line, _ in (first, *continuations)]
    if body == [_EMPTY_HINT] and footer.startswith("? for shortcuts") and col_at == 2:
        body = [""]
        end_at = 2
    else:
        line, end = decoded[bottom - 1]
        end_at = max(2, end - (len(line) - len(line.rstrip(" "))))
    at_end = row_at == bottom - 1 and col_at >= end_at
    if at_end:
        body[-1] += " " * (col_at - end_at)
    return Composer(tuple(body), at_end, footer)


def _choices(lines):
    options, cursor = [], None
    for line in lines:
        match = _CHOICE.fullmatch(line)
        if match:
            index = int(match["index"])
            if index != len(options) + 1 or (match["cursor"] and cursor is not None):
                return [], None
            options.append({"index": index, "label": match["label"], "description": "", "role": "unsupported"})
            if match["cursor"]:
                cursor = index
        elif options:
            options[-1]["label"] += " " + line
        else:
            return [], None
    return options, cursor


def selection(lines, conversation, pending, *, terminal_session_id=None, agent_process=None):
    """The screen identifies a widget. The exact pending step authorizes keys."""
    tail = [line.strip() for line in lines if line.strip()]
    if observe(lines).state != "attention" or not pending or not conversation:
        return None
    if not pending.get("call") or len(tail) < 6:
        return None
    approval = tail[-2] == _APPROVAL_FOOTER
    if approval:
        boundary = max((i for i, line in enumerate(tail[:-2]) if line == _APPROVAL_QUESTION), default=-1)
        if boundary < 3:
            return None
        marker = max((i for i, line in enumerate(tail[:boundary]) if line == _APPROVAL_MARKER), default=-1)
        if marker < 1 or not _RULE.fullmatch(tail[marker - 1]):
            return None
        command = pending.get("command", "")
        if (pending.get("tool") != "run_command" or not command or _UNSAFE_TEXT.search(command)
                or command != " ".join(tail[marker + 1:boundary])):
            return None
        question = _APPROVAL_QUESTION + "\n" + command
        options, cursor = _choices(tail[boundary + 1:-2])
        if ([row["index"] for row in options] != [1, 2, 3, 4] or cursor is None
                or options[0]["label"] != "Yes, run command" or options[-1]["label"] != "No, cancel"
                or not options[1]["label"].startswith("Yes, and always allow in this conversation")
                or not options[2]["label"].startswith("Yes, and always allow for commands")):
            return None
        options[0]["role"] = options[-1]["role"] = "option"
    else:
        boundary = max((i for i, line in enumerate(tail[:-2]) if _QUESTION.fullmatch(line)), default=-1)
        if boundary < 2 or not _RULE.fullmatch(tail[boundary - 1]) or tail[boundary - 2] != "Question":
            return None
        header = _QUESTION.fullmatch(tail[boundary])
        if ((header[1], header[2]) != ("1", "1") or pending.get("tool") != "ask_question"
                or not pending.get("hasQuestion")):
            return None
        try:
            questions = json.loads(pending["arguments"])["questions"]
            if not isinstance(questions, list) or len(questions) != 1:
                return None
            item = questions[0]
            question, labels = item["question"], item["options"]
        except (ValueError, KeyError, TypeError):
            return None
        if (item.get("is_multi_select") is not False or not isinstance(question, str)
                or not isinstance(labels, list) or not all(isinstance(label, str) for label in labels)
                or not labels or any(_UNSAFE_TEXT.search(value) for value in [question, *labels])):
            return None
        first_choice = next((i for i in range(boundary + 1, len(tail) - 2) if _CHOICE.fullmatch(tail[i])), len(tail) - 2)
        if " ".join([header[3], *tail[boundary + 1:first_choice]]) != question:
            return None
        options, cursor = _choices(tail[first_choice:-2])
        if cursor is None or [row["label"] for row in options] != [*labels, "Write-in..."]:
            return None
        for row in options[:-1]:
            row["role"] = "option"
    ask = {"kind": "single", "question": question, "options": options, "multi_select": False}
    identity = [terminal_session_id, agent_process, conversation, pending["index"], pending["call"], ask]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=True, sort_keys=True).encode("ascii")).hexdigest()
    return {"ask": ask, "cursor": cursor, "fingerprint": fingerprint, "approval": approval}
