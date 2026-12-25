"""A message from the phone goes in past whatever stands in the PC's input line, and into a seat that is starting.

Synthetic data only. `Terminal` is one Claude Code tab the way mycmux answers for it: its input line, and what
Ctrl+S and Enter do to it. Nothing touches a real mycmux.
"""
import pytest

import server

RULE, FAINT, STASH = "\u2500" * 80, 8, "\x13"
DRAFT, COMMAND = "a draft on the PC", "/example a command that is not sent yet"


def cells(col, text, flags=0):
    return [col, 1, text, None, None, flags]


class Terminal:
    def __init__(self, draft="", suggestion="", drawn=True):
        self.draft, self.suggestion, self.drawn = draft, suggestion, drawn
        self.aside, self.messages, self.stashes, self.revision = None, [], 0, 7

    def rows(self):
        if not self.drawn:
            return [[] for _ in range(8)]
        shown = [cells(2, self.draft)] if self.draft else [cells(2, self.suggestion, FAINT)] if self.suggestion else []
        return [[cells(0, "\u25cf An answer.")], [], [cells(65, "draft stashed")] if self.aside else [], [cells(0, RULE)],
                [cells(0, "\u276f"), *shown], [cells(0, RULE)], [cells(0, "-- INSERT -- auto mode on")]]

    def __call__(self, command, *args):
        if command == "panes":
            return {"panes": [{"id": "pane-s", "tabs": [{"id": "tab-s", "sessionId": "pty-s", "claudeSessionId": "claude-s",
                                                        "agentStatus": "idle"}]}]}
        if command == "status":
            return {"sessions": [{"session_id": "pty-s", "input_revision": self.revision, "ui_state": "done", "view": {
                "session_id": "pty-s", "lifecycle": "alive", "activity": "idle", "session_epoch": 3, "session_revision": 11,
                "attention": {"kind": "none", "attention_id": None}}}]}
        if command == "read":
            texts = [" ".join(cell[2] for cell in row) for row in self.rows()]
            return {"sessionId": "pty-s", "lines": [text for text in texts if text]}
        if command == "screen":
            return {"sessionId": "pty-s", "cols": 80, "rows": len(self.rows()), "lines": self.rows(),
                    "cursor": {"col": 2 + len(self.draft), "row": 4, "visible": True}}
        assert command == "send" and args[:2] == ("--session", "pty-s"), (command, args)
        assert args[-2:] == ("--expect-input-revision", str(self.revision))
        text = args[2].removeprefix("--text=")
        self.revision += 1 if text == STASH else 2  # mycmux counts a message and its Enter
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


def test_the_guess_of_the_next_message_is_not_a_draft(serve):
    terminal = Terminal(suggestion="a guess of what comes next")
    assert serve(terminal).submit("claude-s", "from the phone")["result"] == "delivered"
    assert terminal.messages == ["from the phone"] and terminal.stashes == 0


@pytest.mark.parametrize("draft,stashes", [(DRAFT, 1), (COMMAND, 2)])
def test_a_draft_on_the_pc_steps_aside_and_comes_back(serve, draft, stashes):
    terminal = Terminal(draft)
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
