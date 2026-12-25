"""Parse Claude selection screens without making terminal calls."""
from __future__ import annotations

import hashlib
import re
from typing import Any, NamedTuple

# Shared with the card's dialog parser and push eligibility. In particular, a
# box border or a quote prefix must never be stripped before matching these.
CODEX_CHOICE_CURSOR_RE = re.compile(r"^\s*\u203a\s*\d{1,3}[.)]\s+\S")
CLAUDE_CHOICE_CURSOR_RE = re.compile(r"^\s*\u276f\s*\d{1,3}[.)]\s+\S")

# Claude Code 2.1.291 can draw a status chip into the overline, e.g. "▔▔▔ ◉ xhigh · /effort ▔"
# right after a model change (captured 2026-10-06), so the overline only has to start with the rule.
_TOP = re.compile(r"^\s*\u2594{3,}.*$")
_RULE = re.compile(r"^\s*\u2500{3,}\s*$")
_NOTE_RULE = re.compile(r"^[\s\u2500\u254c]+$")
_COUNTDOWN = re.compile(
    r"^(?:[^\S\n]|\u2502)*(?:\u26a0\ufe0f?[\s\u2502]+)?Claude[\s\u2502]+Code[\s\u2502]+will[\s\u2502]+"
    r"automatically[\s\u2502]+block[\s\u2502]+this[\s\u2502]+request[\s\u2502]+in[\s\u2502]+"
    r"(?:\d+:\d\d|about[\s\u2502]+\d+[\s\u2502]+\w+),[\s\u2502]+to[\s\u2502]+avoid[\s\u2502]+"
    r"holding[\s\u2502]+up[\s\u2502]+an[\s\u2502]+unattended[\s\u2502]+session"
    r"(?:[^\S\n]|[.\u2502])*$",
    re.MULTILINE,
)
_STABLE_COUNTDOWN = (
    "Claude Code will automatically block this request in [countdown], "
    "to avoid holding up an unattended session"
)
_ROW = re.compile(
    r"^\s*(?P<cursor>[\u276f\u203a>])?\s*(?P<scroll>[\u2191\u2193])?"
    r"\s*(?P<num>\d{1,3})\.\s+(?P<text>.+?)\s*$"
)
_PART = re.compile(r"^(?P<key>\S+)\s+(?:to|for)\s+(?P<meaning>.+)$")
_SHORTCUT = re.compile(r"(?:^|\s)(?:Enter|Esc|Escape|Tab|Space|[a-z]|←/→|↑/↓)\s+(?:to|for)\s+")
_SHELL_PROMPT = re.compile(r"^\s*(?:PS\s+[^>\r\n]*>|[A-Za-z]:\\[^>\r\n]*>|[$#>])\s*$")
_INLINE = re.compile(
    r"(?<!\S)(?P<key>Enter|Esc|Escape|Tab|Space|[a-z]|\u2190/\u2192|\u2191/\u2193)"
    r"\s+(?:to|for)\s+(?P<meaning>.+)$"
)
_MORE = re.compile(r"^\s*(?:\u2026|\.{3})\s*\+\d+\s+.+$")
_ADJUST = "\u2190/\u2192 to adjust"
_MARKS = re.compile(r"^[\s\u25cf\u25c9\u25cb\u25d0-\u25d3\u25ce\u25c6\u25c7]+")
_NAMED = {"enter": "enter", "esc": "esc", "escape": "esc", "tab": "tab", "space": "space"}
_SPINNER_ONE_WORD = re.compile(r"^\s*\S\s+\S+…\s+\(")
# Claude's spinner while a turn runs: a frame glyph, a verb or a todo's activeForm (one or
# more words), "…", then a parenthesis opening with the elapsed time, "running" (hooks),
# "esc" or the thinking note, e.g. "✶ Updating the tests… (7s · ↓ 476 tokens · thought
# for 1s)". mycmux's pane.read trims every line, so answer text and todo rows arrive at
# the left edge too; only this parenthesis tells a live spinner from text ending in "…".
# A finished turn's "✻ Worked for 12s" or "✻ Churned for 11s · done 11:57" has neither.
_SPINNER = re.compile(r"^\s*[·✢✳✶✻✽*]\s+\S[^…]*…\s+\((?:\d+[hms]\b|running\s|esc\s|thinking|thought\s)")
# At a turn's start the parenthesis is not drawn yet ("· Transfiguring…", captured
# 2026-11-03), so a bare one-word verb counts only right above the composer, past tips
# and the effort chip.
_SPINNER_BARE = re.compile(r"^\s*[·✢✳✶✻✽*]\s+[A-Z][a-z]+…\s*$")
_TIP = re.compile(r"^\s*⎿\s+Tip:")
# Claude Code's effort chip above the composer, e.g. "◐ medium · /effort" (captured with
# 2.1.316) or "◈ max · ultracode · may wait for your next message" (2.1.317 strings).
_STATUS_CHIP = re.compile(
    r"^\s*[○◐◑◒◓●◉◈]\s+(?:effort:\s*)?\w+(?:\s+·\s+ultracode)?"
    r"\s+·\s+(?:/effort|may wait for your next message)\s*$")
# Todo rows ("⎿  ☐ Read the capture", then "☒ ..."; the glyphs of Claude Code's figures
# table) can push the spinner past the 12-line window; only they, tips and the effort chip
# are skipped on the way up, so a spinner left in older history is never reached.
_TODO = re.compile(r"^\s*(?:⎿\s+)?[☐☒◻◼✔]\s")
_SPINNER_REACH = 80


def _composer_frame(lines: list[str], start: int = 0) -> tuple[int, int] | None:
    """Locate the most recent complete input frame."""
    for top in reversed(range(start, len(lines))):
        if not _RULE.fullmatch(lines[top]):
            continue
        for bottom in range(top + 1, len(lines)):
            if _RULE.fullmatch(lines[bottom]):
                content = lines[top + 1:bottom]
                if content and re.match(r"^\s*\u276f(?:\s|$)", content[0]):
                    return top, bottom
                break
    return None


def composer_text(lines: list[str], start: int = 0) -> str | None:
    """Return the text inside a complete input frame, excluding its cursor."""
    frame = _composer_frame(lines, start)
    if frame is None:
        return None
    top, bottom = frame
    content = lines[top + 1:bottom]
    first = re.sub(r"^\s*\u276f ?", "", content[0])
    return "\n".join([first, *content[1:]])


class Composer(NamedTuple):
    """Claude Code's input box as the terminal draws it."""

    letters: str  #: what stands in it, wrapped rows joined, without any spacing
    placeholder: bool  #: Claude Code wrote that itself: a guess of the next message, an example, a hint
    stashed: bool | None  #: another draft already waits behind Ctrl+S; None: that is covered, or the key gets nowhere

    @property
    def typed(self) -> bool:
        return bool(self.letters) and not self.placeholder


_RULE_START = re.compile(r"^\s*\u2500{3,}")
#: The rule above a draft too tall for the box, when the rows shown around the cursor leave out the one with the sign.
CUT_RULE_RE = re.compile(r"^\s*\u2500{3,}\s*\u2191 \d+ more\b")
#: The bits of a faint cell and of one in reverse video in mycmux's `screen` answer.
_FAINT, _REVERSE = 8, 16
#: Words a list of names can open on ("/mo", "@src", ":smi", "/add-dir C:/"). It covers the row of notices.
_LISTED_RE = re.compile(r"@|(?:^|\s)[/:]")
#: Where the names stand in it, the chosen one behind the sign. What they mean stands further right, and goes on below.
_NAMES_COLUMN = 4
#: What stands above the box while a question or a prompt waits for the draft in it to go (2.1.357).
_ASKS_BEHIND_RE = re.compile(r"^\s*Send or clear your\b")
#: The first row of the list of background agents while the conversation shown is that of an agent.
_AGENT_SHOWN_RE = re.compile(r"^\s*\u25ef\s+main\s*$")


def _first_column(row: list[Any]) -> int | None:
    return next((col + len(text) - len(text.lstrip()) for col, _, text, *_ in row if text.strip()), None)


def _names_listed(above: list[list[Any]]) -> bool:
    """Whether the last row above the box is one of a list of names. In a narrow pane a long notice starts there too."""
    for row in reversed(above):
        column = _first_column(row)
        if column == _NAMES_COLUMN or column == 2 and "".join(run[2] for run in row).lstrip().startswith("\u276f"):
            return True
        if column != _first_column(above[-1]):
            break
    return False


def _another_draft_waits(above: list[list[Any]], columns: int, typed: str) -> bool | None:
    """Read the row of notices, the last one above the box: joined by dots, blank when there are none.

    It ends two columns before the edge, and so does a row of a list that is cut short there. In a narrow pane the
    other notices are cut, "draft stashed" never is (tried down to 22 columns on 2026-12-23). Neither True nor False
    while a question waits behind the draft: mycmux lets nothing through to such a seat, Ctrl+S included.
    """
    if not above or any(_ASKS_BEHIND_RE.match("".join(run[2] for run in row)) for row in above[-4:]):
        return None
    runs = [run for run in above[-1] if run[2].strip()]
    if not runs:
        return False
    if runs[-1][0] + runs[-1][1] * len(runs[-1][2].rstrip()) != columns - 2:
        return None
    if "stashed" in "".join(run[2] for run in runs).lower():
        return True
    return None if _LISTED_RE.search(typed) and _names_listed(above) else False


def composer_cells(shot: dict[str, Any]) -> Composer | None:
    """Read the input box the cursor stands in from the cells of mycmux's `screen` answer.

    Letters alone cannot tell a draft from what Claude Code writes into an empty box. The cells can: every letter
    of its own is faint, and the cursor still stands before the first one. None: the cursor is scrolled out of sight
    or somewhere else, so nothing is known about the box, or what is typed there goes to a background agent whose
    conversation somebody opened on the PC ("Message @general-purpose", seen on 2026-12-23).

    A hidden cursor counts where it stands. Claude Code hides it until it has its settings from the service, and
    where those are turned off, and draws its own in that place: a cell in reverse video, the first letter of its own
    words included. It hides the cursor once, at its start, so a copy made from the end of a long seat shows both.
    A list under the box that takes the keys has the cursor at the left edge (Claude Code 2.1.358, 2026-12-25).
    """
    rows, cursor, height, columns = shot.get("lines"), shot.get("cursor"), shot.get("rows"), shot.get("cols")
    if (not isinstance(rows, list) or not isinstance(cursor, dict)
            or any(type(number) is not int for number in (height, columns, cursor.get("col"), cursor.get("row")))):
        return None
    rows, at = rows[-height:], cursor["row"]
    if not 0 <= at < len(rows):
        return None
    texts = ["".join(run[2] for run in row) for row in rows]
    # One pasted into the line stands two columns further right than those of the box. The name of a session (/rename,
    # /branch) stands in the upper one, and a long one leaves nothing of it but the last sign.
    rules = [n for n, row in enumerate(rows) if _RULE_START.match(texts[n]) and _first_column(row) == 0
             or texts[n].endswith("\u2500") and row[-1][0] + len(row[-1][2]) == columns]
    top = max((n for n in rules if n < at), default=None)
    bottom = min((n for n in rules if n > at), default=None)
    if top is None or bottom is None:
        return None
    runs = [run for row in rows[top + 1:bottom] for run in row if run[2].strip()]
    if CUT_RULE_RE.match(texts[top]):
        runs.insert(0, [0, 1, "\u276f\u2026", None, None, 0])  # the rows above are not shown
    elif not texts[top + 1].lstrip().startswith("\u276f"):
        return None
    sign, *typed = runs
    if cursor.get("visible") is False and cursor["col"] < sign[0] + 2:
        return None
    beside = sign[2].strip()[1:]
    letters = "".join("".join(text.split()) for text in (beside, *(run[2] for run in typed)))
    if letters.startswith("Message@") or any(_AGENT_SHOWN_RE.match(text) for text in texts[bottom + 1:]):
        return None
    return Composer(
        letters,
        placeholder=(not beside.strip() and any(run[5] & _FAINT for run in typed)
                     and all(run[5] & _FAINT or run[5] & _REVERSE and run[0] == cursor["col"] for run in typed)
                     and at == top + 1 and cursor["col"] == sign[0] + 2),
        stashed=_another_draft_waits(rows[:top], columns,
                                     " ".join(run[2] for row in rows[top + 1:bottom] for run in row)))


def own_cursor(shot: dict[str, Any]) -> bool:
    """Whether a hidden cursor can stand in the input line: in a box that is there, on the one Claude Code draws, or
    where the copy of the screen shows nothing. It draws none while the terminal has no focus. On a page such as
    /tasks the cursor stands on the sign of the chosen row."""
    col, row = shot["cursor"]["col"], shot["lines"][-shot["rows"]:][shot["cursor"]["row"]]
    return composer_cells(shot) is not None or all(
        run[5] & _REVERSE for run in row if run[2].strip() and run[0] <= col < run[0] + run[1] * len(run[2]))


def is_working(lines: list[str]) -> bool:
    """Use only the spinner/elapsed line above the current composer."""
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return False
    frame = _composer_frame(lines)
    if frame is None:
        return False
    top, _ = frame
    if any(_SPINNER_ONE_WORD.match(line) or _SPINNER.match(line) for line in lines[max(0, top - 12):top]):
        return True
    for line in reversed(lines[max(0, top - _SPINNER_REACH):top]):
        if not line.strip() or _TIP.match(line) or _STATUS_CHIP.match(line) or _TODO.match(line):
            continue
        return bool(_SPINNER.match(line) or _SPINNER_BARE.match(line))
    return False


def _keys(key: str) -> list[str]:
    if key == "\u2190/\u2192":
        return ["left", "right"]
    if key == "\u2191/\u2193":
        return ["up", "down"]
    if key.lower() in _NAMED:
        return [_NAMED[key.lower()]]
    if re.fullmatch(r"[a-z]", key):
        return [key]
    return []


def action_label(meaning: str, title: str) -> tuple[str, bool | None]:
    normalized = meaning.lower()
    if "set as default" in normalized:
        return "\u65e2\u5b9a\u306b\u3059\u308b", True
    if any(value in normalized for value in (
        "use this session only", "for this session only", "this session only"
    )):
        return "\u3053\u306e\u5e2d\u3060\u3051", False
    if normalized == "cancel":
        return "\u9589\u3058\u308b", False
    if normalized == "confirm":
        return "\u6c7a\u5b9a", True if title == "Effort" else None
    if normalized == "select":
        return "\u9078\u3076", None
    if normalized == "toggle":
        return "\u5207\u308a\u66ff\u3048", None
    if normalized in {"go back", "back"}:
        return "\u623b\u308b", False
    return meaning, None


def screen_fingerprint(lines: list[str]) -> str:
    """Keep selection identities stable while Claude's known countdown ticks."""
    return hashlib.sha256(_COUNTDOWN.sub(
        _STABLE_COUNTDOWN, "\n".join(lines)).encode("utf-8")).hexdigest()


def _footer(lines: list[str]) -> tuple[int, int, list[tuple[str, str, str]]] | None:
    """Read a complete footer ending at the bottom nonempty row, within six rows."""
    end = next((index for index in range(len(lines) - 1, -1, -1) if lines[index].strip()), None)
    if end is None:
        return None
    first = end
    while first > max(0, end - 5) and lines[first - 1].strip():
        first -= 1
    for start in range(first, end + 1):
        candidates = " ".join(line.strip() for line in lines[start:end + 1]).split(" · ")
        matches = [_PART.fullmatch(part) for part in candidates]
        if not all(matches) or any(_SHORTCUT.search(match["meaning"]) for match in matches):
            continue
        if any(match["key"].lower() in {"esc", "escape"}
               and match["meaning"].lower().startswith("cancel ") for match in matches):
            continue
        if len(matches) < 2 and not (
            matches[0]["key"].lower() in {"esc", "escape"}
            and matches[0]["meaning"].lower() == "cancel"
        ):
            continue
        return start, end, [(part, match["key"], match["meaning"])
                            for part, match in zip(candidates, matches)]
    return None


def _confirmation_start(lines: list[str]) -> int | None:
    """A footerless question must end in a consecutive list starting at one."""
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    if not nonempty or _SHELL_PROMPT.fullmatch(lines[nonempty[-1]]):
        return None
    for index in reversed(nonempty):
        if not lines[index].strip().endswith("?"):
            continue
        boundary = next((before for before in range(index - 1, -1, -1)
                         if _TOP.fullmatch(lines[before]) or _RULE.fullmatch(lines[before])), -1)
        heading = next((before for before in range(boundary + 1, index + 1)
                        if lines[before].strip()), None)
        if heading != index:
            return None
        width = len(lines[boundary].strip()) if boundary >= 0 else 0
        numbers = []
        previous = ""
        for choice in (line for line in lines[index + 1:] if line.strip()):
            row = _ROW.fullmatch(choice)
            if row:
                numbers.append(int(row["num"]))
            elif not (numbers and width
                      and not _RULE.fullmatch(choice) and not _TOP.fullmatch(choice)
                      and not re.match(r"^\s*[❯›>](?:\s|$)", choice)
                      and len(previous.rstrip()) + 1 + len(choice.split()[0]) > width):
                return None
            previous = choice
        if len(numbers) >= 2 and numbers == list(range(1, len(numbers) + 1)):
            return index
        return None
    return None


def scan_picker(lines: list[str], *, include_source: bool = False) -> dict[str, Any] | None:
    """Parse a shortcut footer or a confirmation, with no input below it."""
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return None
    found_footer = _footer(lines)
    confirmation = None if found_footer is not None else _confirmation_start(lines)
    if found_footer is None and confirmation is None:
        return None
    footer, footer_end, parts = found_footer if found_footer is not None else (
        len(lines), len(lines) - 1,
        [("Enter to select", "Enter", "select"), ("Esc to cancel", "Esc", "cancel")])
    if composer_text(lines, footer + 1) is not None:
        return None
    top = next((index for index in range((confirmation if confirmation is not None else footer) - 1, -1, -1)
                if _TOP.fullmatch(lines[index])), confirmation)
    has_top_rule = False
    if top is None:
        top = max(0, footer - 30)
        for index in range(footer - 1, -1, -1):
            line = lines[index]
            if _RULE.fullmatch(line) or (
                re.match(r"^\s*\u276f\s*\S", line) and not _ROW.fullmatch(line)
            ):
                has_top_rule = bool(_RULE.fullmatch(line))
                top = index + 1
                break
        content_start = top
    else:
        content_start = top + 1 if _TOP.fullmatch(lines[top]) else top
        has_top_rule = top > 0 and bool(_RULE.fullmatch(lines[top - 1]))
    title_index = next((index for index in range(content_start, footer)
                        if lines[index].strip()), None)
    if title_index is None:
        return None
    title = lines[title_index].strip()
    rows, notes, body = [], [], []
    adjust = None
    above = below = False
    more_text = None
    content_started = False
    inline_parts = []
    content_lines = lines[title_index + 1:footer]
    # Join the wrapped adjustment in a copy; fingerprints keep the original rows.
    for offset, line in enumerate(content_lines):
        if not line.rstrip().endswith(_ADJUST.rsplit(" ", 1)[0]):
            continue
        following = next((index for index in range(offset + 1, len(content_lines))
                          if content_lines[index].strip()), None)
        if following is not None and content_lines[following].lstrip().startswith("adjust"):
            content_lines[offset] = line.rstrip() + " " + content_lines[following].strip()
            content_lines[following] = ""
    content = "\n".join(content_lines)
    countdown_lines = {
        index for match in _COUNTDOWN.finditer(content)
        for index in range(content.count("\n", 0, match.start()),
                           content.count("\n", 0, match.end()) + 1)
    }
    continuing_row = False
    width = len(lines[top].strip()) if _TOP.fullmatch(lines[top]) else 0
    for offset, line in enumerate(content_lines):
        if offset in countdown_lines:
            continuing_row = False
            notes.append(line.strip().removeprefix("\u2502 ").strip())
            continue
        row = _ROW.fullmatch(line)
        if row:
            continuing_row = True
            content_started = True
            rows.append({
                "number": int(row["num"]),
                "text": re.sub(r"[ \t]?\u2714", "", row["text"]).strip(),
                "cursor": bool(row["cursor"]),
                "checked": "\u2714" in row["text"],
            })
            above = above or row["scroll"] == "\u2191"
            below = below or row["scroll"] == "\u2193"
        elif _MORE.fullmatch(line):
            continuing_row = False
            content_started = True
            more_text = line.strip()
        elif _ADJUST in line:
            continuing_row = False
            content_started = True
            adjust = {"text": _MARKS.sub("", line.split(_ADJUST, 1)[0]).strip(),
                      "keys": ["left", "right"]}
        elif line.strip():
            wrapped = (width and offset > 0 and len(content_lines[offset - 1].rstrip())
                       + 1 + len(line.split()[0]) > width)
            if (continuing_row and wrapped and not _INLINE.search(line)
                    and not re.search(r"[─━]", line)):
                rows[-1]["text"] += " " + re.sub(r"[ \t]?✔", "", line).strip()
                rows[-1]["checked"] = rows[-1]["checked"] or "✔" in line
                continue
            continuing_row = False
            note = line.strip().removeprefix("\u2502 ").strip()
            if not content_started and _NOTE_RULE.fullmatch(note):
                continue
            # A scale begins with its Faster/Smarter legend. Keep both the
            # legend and the following scale exactly as they were rendered.
            scale = ("\u2500" in line or "\u2501" in line
                     or (offset + 1 < len(content_lines)
                         and "\u2500" in content_lines[offset + 1]
                         and not _NOTE_RULE.fullmatch(content_lines[offset + 1])))
            if content_started or scale:
                content_started = True
                if (wrapped and body and not scale and not _INLINE.search(body[-1])
                        and not re.search(r"[─━]", body[-1])):
                    body[-1] += " " + line.strip()
                else:
                    body.append(line)
                inline = _INLINE.search(line)
                if inline:
                    inline_parts.append((inline[0], inline["key"], inline["meaning"]))
            else:
                if wrapped and notes and not line.lstrip().startswith("│"):
                    notes[-1] += " " + note
                else:
                    notes.append(note)
        else:
            continuing_row = False
    if found_footer is not None and rows:
        numbers = [row["number"] for row in rows]
        if ((numbers[0] != 1 and not above)
                or numbers != list(range(numbers[0], numbers[0] + len(numbers)))
                or sum(row["cursor"] for row in rows) != 1):
            return None
    actions, extra_keys = [], []
    for text, key, meaning in [*parts, *inline_parts]:
        keys = _keys(key)
        if not keys:
            continue
        if keys == ["tab"] and meaning.lower() == "amend":
            continue
        if meaning.lower() in {"navigate", "adjust"}:
            extra_keys.extend(keys)
            if meaning.lower() == "adjust" and keys == ["left", "right"] and adjust is None:
                adjust = {"text": "", "keys": keys}
            continue
        if len(keys) != 1:
            continue
        label, persists = action_label(meaning, title)
        action = {"key": keys[0], "text": text, "label": label, "persists": persists}
        if action not in actions:
            actions.append(action)
    if (rows and sum(row["cursor"] for row in rows) == 1
            and "enter" not in extra_keys
            and not any(action["key"] == "enter" for action in actions)):
        label, _ = action_label("confirm", title)
        actions.insert(0, {"key": "enter", "text": "Enter to confirm",
                           "label": label, "persists": None})
    keys = list(dict.fromkeys([
        *(["up", "down"] if rows else []),
        *(adjust["keys"] if adjust else []),
        *extra_keys, *(action["key"] for action in actions),
    ]))
    if not keys:
        return None
    more = None
    if above or below or more_text:
        more = {"above": above, "below": below or bool(more_text and not above),
                "text": more_text}
    result = {
        "kind": "picker", "agent": "claude", "title": title, "notes": notes,
        "rows": rows, "more": more, "adjust": adjust, "body": body,
        "actions": actions, "keys": keys,
        "fingerprint": screen_fingerprint(lines[top:footer_end + 1]),
    }
    if include_source:
        # Push needs the raw dashed command frame that notes/body intentionally
        # flatten. Default card/answer results and their fingerprints stay exact.
        result["_source"] = {"lines": lines[top:footer_end + 1], "has_top_rule": has_top_rule}
    return result
