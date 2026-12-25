"""A message from the phone goes in past whatever stands in the PC's input line, and into a seat that is starting.

Synthetic data only. `Terminal` is one Claude Code tab the way mycmux answers for it: its input line, and what
Ctrl+S and Enter do to it. Nothing touches a real mycmux.
"""
import subprocess

import pytest

import process_args
import server

RULE, FAINT, REVERSE, STASH, REDRAW = "\u2500" * 80, 8, 16, "\x13", "\x0c"
DRAFT, COMMAND = "a draft on the PC", "/example a command that is not sent yet"


def cells(col, text, flags=0):
    return [col, 1, text, None, None, flags]


class Terminal:
    def __init__(self, draft="", suggestion="", drawn=True, own_cursor=False, elsewhere=None, lost="", page=None, long=False, focus=True):
        self.draft, self.suggestion, self.drawn = draft, suggestion, drawn
        self.own_cursor = own_cursor  # Claude Code hides the terminal's cursor and draws one itself
        self.elsewhere = elsewhere  # where the cursor is while the input line does not take what is typed
        self.lost = lost  # which of mycmux's two copies of the screen the input line is missing from
        self.page = page  # what stands under the hidden cursor of a page in place of the input line
        self.long = long  # the end of a long seat, which no longer tells that the cursor was hidden
        self.focus = focus  # Claude Code draws no cursor while its terminal has none
        self.aside, self.messages, self.stashes, self.redraws, self.revision = None, [], 0, 0, 7

    def rows(self, copy=""):
        if not self.drawn:
            return [[] for _ in range(8)]
        shown = [cells(2, self.draft)] if self.draft else [cells(2, self.suggestion, FAINT)] if self.suggestion else []
        if self.own_cursor and self.focus and not self.elsewhere:
            shown = ([cells(2, self.suggestion[0], REVERSE), cells(3, self.suggestion[1:], FAINT)] if self.suggestion and not self.draft
                     else [*shown, cells(2 + len(self.draft), " ", REVERSE)])
        box = [[cells(0, RULE)], [cells(0, "\u276f"), *shown], [cells(0, RULE)]]
        if self.page:
            box = [[cells(0, "\u2594" * 80)], [cells(2, *self.page), cells(4, "Earlier in this session (0)")], [cells(2, "esc to close")]]
        return [[cells(0, "\u25cf An answer.")], [], [cells(65, "draft stashed")] if self.aside else [],
                *([[], [], []] if copy in self.lost.split() else box), [cells(0, "-- INSERT -- auto mode on")]]

    def __call__(self, command, *args):
        if command == "panes":
            return {"panes": [{"id": "pane-s", "tabs": [{"id": "tab-s", "sessionId": "pty-s", "claudeSessionId": "claude-s",
                                                        "agentStatus": "idle"}]}]}
        if command == "status":
            return {"sessions": [{"session_id": "pty-s", "input_revision": self.revision, "ui_state": "done", "view": {
                "session_id": "pty-s", "lifecycle": "alive", "activity": "idle", "session_epoch": 3, "session_revision": 11,
                "attention": {"kind": "none", "attention_id": None}}}]}
        if command == "read":
            texts = [" ".join(cell[2] for cell in row) for row in self.rows("read")]
            return {"sessionId": "pty-s", "lines": [text for text in texts if text]}
        if command == "screen":
            col, row = self.elsewhere or (2 + len(self.draft), 4)
            return {"sessionId": "pty-s", "cols": 80, "rows": len(self.rows()), "lines": self.rows("screen"),
                    "cursor": {"col": col, "row": row, "visible": self.long or not (self.own_cursor or self.elsewhere or self.page)}}
        assert command == "send" and args[:2] == ("--session", "pty-s"), (command, args)
        assert args[-2:] == ("--expect-input-revision", str(self.revision))
        text = args[2].removeprefix("--text=")
        self.revision += 1 if text in {STASH, REDRAW} else 2  # mycmux counts a message and its Enter
        if text == REDRAW:
            self.redraws += 1
            self.lost = ""
            return 0, {"queuedBytes": 1, "unverified": True}
        if text == STASH:
            self.stashes += 1
            self.draft, self.aside = ("", self.draft) if self.draft else (self.aside, None)
            return 0, {"queuedBytes": 1, "unverified": True}
        assert args[3:5] == ("--key", "enter")
        self.messages.append(self.draft + text.removeprefix("\x1b[200~").removesuffix("\x1b[201~"))
        self.draft = self.suggestion = ""
        if self.aside and not self.aside.startswith("/"):  # Claude Code brings the others back itself
            self.draft, self.aside = self.aside, None
        return 0, {"ok": True, "confirmed": True, "sent": True}


@pytest.fixture
def serve(tmp_path, monkeypatch):
    for name in ("_DRAFTS_ASIDE", "_DRAFTS_THAT_STAY", "_CLAUDE_REDRAWS", "_SEATS_QUIET"):
        monkeypatch.setattr(server, name, {})
    monkeypatch.setattr(server, "_CLAUDE_KEY_SEATS", set())
    monkeypatch.setattr(server, "CLAUDE_KEY_POLL_SECONDS", 0.005)
    monkeypatch.setattr(server, "DRAFT_QUIET_SECONDS", 0)
    monkeypatch.setattr(server, "SEAT_SETTLED_SECONDS", 0)
    monkeypatch.setattr(server, "_claude_runs", lambda _tab, _snapshot: True)
    monkeypatch.setattr(server, "ask_support", lambda: (lambda _lines: None,))  # the parser finds no question
    services = []

    def start(terminal):
        services.append(server.ReservationService(state_path=tmp_path / "reservations.json", bridge=terminal, start_worker=False))
        return services[-1]

    yield start
    for service in services:
        service.stop()


@pytest.mark.parametrize("own_cursor,long", [(False, False), (True, False), (True, True)])
def test_the_guess_of_the_next_message_is_not_a_draft(serve, own_cursor, long):
    terminal = Terminal(suggestion="a guess of what comes next", own_cursor=own_cursor, long=long)
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "delivered"
    assert terminal.messages == ["from the phone"] and terminal.stashes == 0


@pytest.mark.parametrize("own_cursor", [False, True])
@pytest.mark.parametrize("draft,stashes", [(DRAFT, 1), (COMMAND, 2)])
def test_a_draft_on_the_pc_steps_aside_and_comes_back(serve, draft, stashes, own_cursor):
    terminal = Terminal(draft, own_cursor=own_cursor)
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "delivered"
    assert terminal.messages == ["from the phone"], "never joined to the draft"
    assert (terminal.draft, terminal.aside, terminal.stashes) == (draft, None, stashes)


def test_the_first_message_waits_until_a_new_seat_has_drawn_its_input_line(serve):
    terminal = Terminal(drawn=False)
    service = serve(terminal)
    service.reserve("pty-s", "from the phone", terminal_tab={"id": "tab-s"}, launch_agent="claude")
    assert service.worker_once(between=True) == [] and terminal.messages == []
    terminal.drawn = True
    assert [row["status"] for row in service.worker_once(between=True)] == ["delivered"]
    assert terminal.messages == ["from the phone"]


@pytest.mark.parametrize("own_cursor", [False, True])
@pytest.mark.parametrize("elsewhere", [(0, 6), (0, 4)])
def test_no_key_is_pressed_on_a_draft_while_something_else_takes_the_keys(serve, own_cursor, elsewhere):
    terminal = Terminal(DRAFT, own_cursor=own_cursor, elsewhere=elsewhere)
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "reserved"
    assert (terminal.messages, terminal.stashes, terminal.redraws, terminal.draft) == ([], 0, 0, DRAFT)


def test_no_key_is_pressed_on_a_page_that_takes_the_place_of_the_input_line(serve):
    terminal = Terminal(page=("\u276f",))  # /tasks
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "reserved"
    assert (terminal.messages, terminal.stashes, terminal.redraws) == ([], 0, 0)


@pytest.mark.parametrize("own_cursor", [False, True])
def test_an_input_line_missing_from_the_copy_of_the_screen_is_painted_again(serve, own_cursor):
    terminal = Terminal(lost="read screen", own_cursor=own_cursor)
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "delivered"
    assert (terminal.messages, terminal.redraws) == (["from the phone"], 1)


@pytest.mark.parametrize("focus", [True, False])
def test_a_line_missing_from_one_copy_only_is_painted_again_with_a_guess_in_it(serve, focus):
    terminal = Terminal(suggestion="a guess of what comes next", lost="read", own_cursor=True, focus=focus)
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "delivered"
    assert (terminal.messages, terminal.redraws, terminal.stashes) == (["from the phone"], 1, 0)


@pytest.mark.parametrize("said,runs", [
    ("Fri Dec 25 09:36:02 2026     /opt/homebrew/bin/claude\n", True),
    ("Fri Dec 25 09:36:02 2026     claude\n", True),
    ("Fri Dec 25 09:36:03 2026     claude\n", False),  # the id went to another process since
    ("Fri Dec 25 09:36:02 2026     -zsh\n", False),
    ("", False),  # ended
    (OSError("no ps"), False),
    (subprocess.TimeoutExpired("ps", 5), False),
])
def test_a_mac_tells_whether_claude_code_still_runs(monkeypatch, said, runs):
    def run(command, **_options):
        assert command[-1] == "4321"
        if isinstance(said, Exception):
            raise said
        return subprocess.CompletedProcess(command, 0, stdout=said)

    monkeypatch.setattr(server.sys, "platform", "darwin")
    monkeypatch.setattr(process_args.subprocess, "run", run)
    view = {"session_id": "pty-s", "lifecycle": "alive", "process": {"pid": 4321, "started_at": 1798191362000}}
    assert server._claude_runs({"sessionId": "pty-s"}, {"sessions": [{"session_id": "pty-s", "view": view}]}) is runs
