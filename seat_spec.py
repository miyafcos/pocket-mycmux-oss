"""The models a Codex, claude-codex or Antigravity seat can be switched to, and Codex's screens for it.

Lists come from what each CLI itself reads, so the phone offers what the PC would:
- Codex 0.177: ~/.codex/models_cache.json (the rows its own /model shows).
- claude-codex: modelPicker.options in its settings.json.
- agy 1.6: `agy models`, one line per model and effort; the phone gets one row per model.

Codex has no `/model <name>`. Its /model opens a list, then a list of efforts, where
`enter` saves the choice as the PC's default and `s` keeps it to this session. The last
row says which: "enter select" only opens the next list, "enter default" saves. Both
lists wrap at their ends. read_codex_menu() says which list is up, where the cursor is
and what the keys do, and nothing is pressed without it (seat_switch.py).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: A value typed into a seat after /model: no spaces, nothing a CLI could read as a flag.
MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")

_AGY_ROW = re.compile(r"(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*)\t(?P<label>\S.*?)\s*")
_AGY_EFFORT = re.compile(r"(?P<name>.+) \((?P<effort>Low|Medium|High|XHigh|Max)\)")

_CODEX_MODEL_TITLE = "Select Model and Effort"
_CODEX_EFFORT_TITLE = re.compile(r"Select Reasoning Level for (?P<model>\S.*)")
_CODEX_ADVANCED_TITLE = re.compile(r"Advanced Reasoning\b.*")
_CODEX_ROW = re.compile(r"(?P<cursor>\u203a\s*)?(?P<number>\d{1,2})\. (?P<label>\S.*?)(?:\s{2,}.*)?")
#: "Context 6% used \u00b7 GPT-5.6-Luna medium \u00b7 ~\\dir \u00b7 Ready"
_CODEX_FOOTER = re.compile(r"\s*Context\s+\d+%\s+(?:used|left)\s+\u00b7\s+(?P<model>\S.*?)\s+(?P<effort>"
                           + "|".join(EFFORT_ORDER) + r")\s+\u00b7\s")
_CODEX_TAG = re.compile(r"\s*\((?:current|default)\)$")
#: The rows of the effort list, as Codex words them.
CODEX_EFFORT_LABELS = {
    "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high",
    "max": "Max", "ultra": "Ultra", "persistent": "Persistent",
}
CODEX_MORE_LABEL = "More reasoning\u2026"
#: The efforts as agy writes them after a model's name.
AGY_EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh", "max": "Max"}


def ordered(efforts: Any) -> list[str]:
    known = {value for value in efforts if isinstance(value, str)}
    return [value for value in EFFORT_ORDER if value in known]


def codex_models(path: Path) -> list[dict[str, Any]]:
    """The rows Codex's own /model lists, in its order. Empty when the cache cannot be read."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8")).get("models")
    except (OSError, ValueError, AttributeError):
        return []
    models = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("visibility") != "list":
            continue
        slug, shown = row.get("slug"), row.get("display_name")
        levels = row.get("supported_reasoning_levels")
        efforts = ordered(level.get("effort") if isinstance(level, dict) else level
                          for level in levels if level) if isinstance(levels, list) else []
        # One level would make Enter on the model row the last key, and Enter saves a default.
        if not isinstance(slug, str) or not MODEL_ID_RE.fullmatch(slug) or not isinstance(shown, str) or len(efforts) < 2:
            continue
        default = row.get("default_reasoning_level")
        models.append({"id": slug, "label": re.sub(r"^(GPT-[\d.]+)-", r"\1 ", shown), "shown": shown, "efforts": efforts,
                       "defaultEffort": default if default in efforts else efforts[0],
                       "priority": row.get("priority") if isinstance(row.get("priority"), int) else 999})
    models.sort(key=lambda model: model.pop("priority"))
    return models


def claude_codex_models(path: Path) -> list[dict[str, Any]]:
    """The models claude-codex's own picker offers, with the effort a new seat of each starts at."""
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(settings, dict):
        return []
    picker, saved = settings.get("modelPicker"), settings.get("modelSettings")
    options = picker.get("options") if isinstance(picker, dict) else None
    saved = saved if isinstance(saved, dict) else {}
    models = []
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict):
            continue
        name, label = option.get("model"), option.get("label")
        if not isinstance(name, str) or not MODEL_ID_RE.fullmatch(name) or not isinstance(label, str) or not label:
            continue
        own = saved.get(name)
        effort = own.get("effortLevel") if isinstance(own, dict) else None
        effort = effort if effort in CLAUDE_EFFORTS else settings.get("effortLevel")
        models.append({"id": name, "label": label, "efforts": list(CLAUDE_EFFORTS),
                       "defaultEffort": effort if effort in CLAUDE_EFFORTS else "high"})
    return models


def agy_models(output: str) -> list[dict[str, Any]]:
    """`agy models` as one row per model; "slugs" names the value to type for each effort ("" = has none)."""
    models: dict[str, dict[str, Any]] = {}
    for line in output.splitlines():
        match = _AGY_ROW.fullmatch(line)
        if match is None:
            continue
        slug, label = match["slug"], match["label"]
        level = _AGY_EFFORT.fullmatch(label)
        effort = level["effort"].lower() if level else ""
        if level and not slug.endswith("-" + effort):
            continue
        name = slug[:-len(effort) - 1] if level else slug
        row = models.setdefault(name, {"id": name, "label": level["name"] if level else label, "slugs": {}})
        row["slugs"][effort] = slug
    for row in models.values():
        row["efforts"] = ordered(row["slugs"])
        row["defaultEffort"] = ("medium" if "medium" in row["efforts"] else row["efforts"][0]) if row["efforts"] else None
    return list(models.values())


def pc_default(kind: str, path: Path, models: list[dict[str, Any]]) -> dict[str, str | None] | None:
    """What a new seat starts on when it is given no model: the row and the effort saved in `path`,
    the settings file of the CLI. None where the file names no model this list has.

    claude-codex's launcher takes the model from the models.json beside that file and sets it in
    the environment, so the "model" its settings hold is never used for a new seat."""
    try:
        text = path.read_text(encoding="utf-8")
        if kind == "codex":
            # ponytail: the top-level strings only, as the server runs on Python 3.10 without tomllib.
            # With a profile chosen there the values that count are elsewhere, so nothing is named.
            saved = dict(re.findall(r"""(?m)^[ \t]*(\w+)[ \t]*=[ \t]*["']([^"'\n]*)["']""",
                                    re.split(r"(?m)^[ \t]*\[", text, maxsplit=1)[0]))
            name = None if "profile" in saved else saved.get("model")
            effort = saved.get("model_reasoning_effort")
        elif kind == "claude-codex":
            routes = json.loads(path.with_name("models.json").read_text(encoding="utf-8-sig"))
            profile = (routes.get("backends") or {}).get(routes.get("defaultBackend")) or routes
            name, effort = profile.get("defaultModel"), None
        else:
            name, effort = json.loads(text).get("model"), None
    except (OSError, ValueError, AttributeError):
        return None
    row = find_model(models, name) if isinstance(name, str) else None
    if row is None:
        return None
    if kind == "antigravity":
        level = _AGY_EFFORT.fullmatch(name)  # "Gemini Carbon (Medium)"
        effort = level["effort"].lower() if level else None
    elif effort not in row["efforts"]:
        effort = row["defaultEffort"]
    return {"model": row["id"], "effort": effort}


def offered(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows as the phone reads them."""
    return [{key: row[key] for key in ("id", "label", "efforts", "defaultEffort")} for row in models]


def find_model(models: list[dict[str, Any]], name: str | None) -> dict[str, Any] | None:
    """The row for an id, a full agy value or a label, however the seat itself worded it."""
    if not name:
        return None
    wanted = name.casefold()
    for row in models:
        names = [row["id"], row["label"], row.get("shown") or "", *row.get("slugs", {}).values()]
        names += [f"{row['label']} ({effort})" for effort in row.get("slugs", {}) if effort]
        if wanted in (value.casefold() for value in names):
            return row
    return None


def codex_footer(lines: list[str], models: list[dict[str, Any]]) -> dict[str, str] | None:
    """The model and the effort Codex names under its input box: all there is to read before the first turn."""
    for line in reversed(lines):
        match = _CODEX_FOOTER.match(line)
        if match:
            row = find_model(models, match["model"])
            return {"model": row["id"], "effort": match["effort"]} if row else None
    return None


@dataclass(frozen=True)
class CodexMenu:
    kind: str  # "model", "effort" or "advanced"
    model: str | None
    rows: tuple[tuple[int, str], ...]
    cursor: int
    enter_opens: bool  # "enter select": the next list, nothing saved
    session_key: bool  # "s session": this session only

    @property
    def cursor_label(self) -> str | None:
        return next((label for number, label in self.rows if number == self.cursor), None)


def read_codex_menu(lines: list[str]) -> CodexMenu | None:
    """Which of Codex's two lists is up, from its title down to its key hints on the last row."""
    tail = [line.strip() for line in lines if line.strip()]
    if not tail or not tail[-1].endswith("esc back"):
        return None
    keys = tail[-1].split(" \u00b7 ")
    for index in range(len(tail) - 2, -1, -1):
        title = tail[index]
        effort = _CODEX_EFFORT_TITLE.fullmatch(title)
        if title == _CODEX_MODEL_TITLE:
            kind, model = "model", None
        elif effort:
            kind, model = "effort", effort["model"]
        elif _CODEX_ADVANCED_TITLE.fullmatch(title):
            kind, model = "advanced", None
        else:
            continue
        break
    else:
        return None
    rows, cursors = [], []
    for line in tail[index + 1:-1]:
        match = _CODEX_ROW.fullmatch(line)
        if match is None or (rows and int(match["number"]) != rows[-1][0] + 1):
            continue
        label = match["label"]
        while _CODEX_TAG.search(label):
            label = _CODEX_TAG.sub("", label)
        rows.append((int(match["number"]), label))
        if match["cursor"]:
            cursors.append(int(match["number"]))
    if not rows or len(cursors) != 1:
        return None
    return CodexMenu(kind, model, tuple(rows), cursors[0], "enter select" in keys, "s session" in keys)
