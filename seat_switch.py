"""Drive one seat to another model and effort, for that seat only.

server.py (SeatSpecService) checks that the seat is idle with an empty input line and nothing
open, and hands over a Console. Every key answers the screen it was read from: mycmux refuses
it once anything else was typed, so a person at the PC never has a key land on their screen.
"""
from __future__ import annotations

import time
from typing import Callable, Protocol

import seat_spec

#: /model opens its list at once on an idle seat; a PC under load has taken over a second.
MENU_SECONDS = 6.0
KEY_SECONDS = 3.0
POLL_SECONDS = 0.05
#: Presses mycmux may refuse unwritten, because the screen was redrawn, before this gives up.
REFUSALS = 3
#: Codex lists nine models today and the list wraps at its ends.
MOVES = 40
#: Leaving a list: how long to try, and how long a list whose command just went in may take to come up.
LEAVE_SECONDS = 8.0
APPEAR_SECONDS = 1.5


class SwitchError(Exception):
    """The seat was not driven to the end; `reason` is what the phone is told."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Console(Protocol):
    def lines(self, *, settled: bool = False) -> list[str]:
        """The screen now. The next write is bound to it. `settled` before the first write, so that
        a key the PC has already taken is on the screen."""

    def press(self, key: str) -> bool:
        """True once written; False when refused unwritten because the seat moved on."""

    def submit(self, text: str) -> bool:
        """Paste and Enter, with the same answer. An exception leaves open whether it went in."""


def until(ready: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not ready():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


def _open_models(console: Console, still_ready: Callable[[list[str]], bool]) -> None:
    """Type /model into an input line that `still_ready` says is empty."""
    for _ in range(REFUSALS):
        if not still_ready(console.lines(settled=True)):
            break  # nothing of ours is on the PC, and a list that is up there is its owner's
        try:
            if console.submit("/model"):
                return
        except Exception:
            leave_codex(console)
            raise
    raise SwitchError("termNotReady")


def _menu(console: Console, arrived: Callable[[seat_spec.CodexMenu], bool], seconds: float) -> seat_spec.CodexMenu:
    found: list[seat_spec.CodexMenu] = []

    def ready() -> bool:
        menu = seat_spec.read_codex_menu(console.lines())
        if menu is None or not arrived(menu):
            return False
        found.append(menu)
        return True

    if not until(ready, seconds):
        raise SwitchError("specNotSwitched")
    return found[0]


def _press(console: Console, menu: seat_spec.CodexMenu, key: str) -> None:
    """One key, written only while the list on the PC is exactly `menu`."""
    for attempt in range(REFUSALS):
        if attempt and seat_spec.read_codex_menu(console.lines()) != menu:
            break
        if console.press(key):
            return
    raise SwitchError("specNotSwitched")


def _move(console: Console, menu: seat_spec.CodexMenu, label: str) -> seat_spec.CodexMenu:
    """The cursor on the row `label`, one step at a time; rows out of view are below or wrap round."""
    for _ in range(MOVES):
        if menu.cursor_label == label:
            return menu
        here, kind = menu.cursor, menu.kind
        above = any(text == label and number < here for number, text in menu.rows)
        _press(console, menu, "up" if above else "down")
        menu = _menu(console, lambda now: now.kind == kind and now.cursor != here, KEY_SECONDS)
    raise SwitchError("specNotSwitched")


def _open(console: Console, menu: seat_spec.CodexMenu, arrived: Callable[[seat_spec.CodexMenu], bool]) -> seat_spec.CodexMenu:
    """Enter, where the list itself says it only opens the next one. Anywhere else Enter saves a default."""
    if not menu.enter_opens:
        raise SwitchError("specNotSwitched")
    _press(console, menu, "enter")
    return _menu(console, arrived, KEY_SECONDS)


def switch_codex(console: Console, shown: str, effort: str, still_ready: Callable[[list[str]], bool]) -> None:
    """Codex 0.177: /model, the model's row, the effort's row, then `s` for this session only."""
    label = seat_spec.CODEX_EFFORT_LABELS[effort]
    _open_models(console, still_ready)
    try:
        menu = _menu(console, lambda now: now.kind == "model", MENU_SECONDS)
        menu = _open(console, _move(console, menu, shown), lambda now: now.kind == "effort" and now.model == shown)
        if all(text != label for _, text in menu.rows):
            menu = _open(console, _move(console, menu, seat_spec.CODEX_MORE_LABEL), lambda now: now.kind == "advanced")
        menu = _move(console, menu, label)
        if not menu.session_key:
            raise SwitchError("specNotSwitched")
        try:
            _press(console, menu, "s")
        except SwitchError:
            raise
        except Exception:  # noqa: BLE001 - it may have gone in: whether the list closes tells
            pass
        gone = 0

        def closed() -> bool:
            nonlocal gone
            gone = gone + 1 if seat_spec.read_codex_menu(console.lines()) is None else 0
            return gone == 2  # one reading can catch a list half drawn

        if not until(closed, KEY_SECONDS):
            raise SwitchError("specNotSwitched")
    except Exception:  # a reading that failed leaves the list up just as a wrong screen does
        leave_codex(console)
        raise


def leave_codex(console: Console) -> None:
    """Close the lists this switch opened, through readings and keys that fail on the way.

    One Esc for each list, and only while it is up: on an empty input line Esc edits the last message.
    """
    started, left, pressed_at, gone = time.monotonic(), None, 0.0, 0
    while time.monotonic() - started < LEAVE_SECONDS:
        try:
            menu, now = seat_spec.read_codex_menu(console.lines()), time.monotonic()
            gone = gone + 1 if menu is None else 0
            if menu is None:
                # Twice running: one reading can catch a list half drawn.
                if gone > 1 and (left is not None or now - started >= APPEAR_SECONDS):
                    return
            elif menu != left or now - pressed_at >= KEY_SECONDS:
                if console.press("esc"):
                    left, pressed_at = menu, now
        except Exception:  # noqa: BLE001 - the caller already has an error to report; try again
            pass
        time.sleep(POLL_SECONDS)
