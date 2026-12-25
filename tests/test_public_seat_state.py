"""mycmux 0.91.5 decides one state per tab (seat). The server passes it on and judges nothing else.

fixtures/seat_contract.json is the sample values mycmux itself is tested against. Synthetic data only.
"""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import desk_view
import push_service as push
import relay_mirror
import server

SEATS = {case["name"]: case["seat"] for case in json.loads(
    (Path(__file__).parent / "fixtures" / "seat_contract.json").read_text(encoding="utf-8"))["cases"]}
RULE = "\u2500" * 37
EMPTY = ["last answer", RULE, "\u276f", RULE, "-- INSERT -- auto mode on"]
CLOSED_MENU = ["Enter to confirm \u00b7 Esc to cancel", "\u25cf kept going", *EMPTY]


def seat(name, **changes):
    return {**copy.deepcopy(SEATS[name]), **changes}


def tab(**changes):
    return {"id": "tab-main", "label": "Seat", "sessionId": "pty-main", "claudeSessionId": "claude-main",
            "type": "terminal", "agentStatus": "working", **changes}


class Bridge:
    """One Claude seat; nothing touches a real mycmux."""

    def __init__(self, value, *, attention="none", screen=EMPTY, activity="idle"):
        self.screen, self.sends = list(screen), []
        self.status = {"sessions": [{
            "session_id": "pty-main", "input_revision": 3, "ui_state": "done", "seat": value,
            "view": {"lifecycle": "alive", "activity": activity, "session_epoch": 1, "session_revision": 2,
                     "attention": {"kind": attention, "attention_id": "attn-1"}}}]}

    def __call__(self, *args):
        if args == ("panes", "--all"):
            return {"panes": [{"tabs": [tab()]}]}
        if args[0] == "status":
            return copy.deepcopy(self.status)
        if args[0] == "read":
            return {"sessionId": "pty-main", "lines": list(self.screen)}
        if args[0] == "send":
            self.sends.append(args)
            return {"ok": True, "confirmed": True, "sent": True}
        raise server.BridgeError("bridgeUnavailable")


@pytest.fixture
def service(tmp_path):
    made = []

    def create(bridge):
        made.append(server.ReservationService(state_path=tmp_path / f"reserve-{len(made)}.json",
                                              bridge=bridge, start_worker=False))
        return made[-1]

    yield create
    for item in made:
        item.stop()


@pytest.mark.parametrize("name,options", [
    ("cut off", {}), ("limit is lifted", {"attention": "rate_limited", "screen": CLOSED_MENU}),
    ("background", {"activity": "unknown"}),
])
def test_text_goes_in_once_where_the_seat_takes_it(service, name, options):
    bridge = Bridge(seat(name), **options)
    queue = service(bridge)
    queue.reserve("claude-main", "go on")
    assert [row["status"] for row in queue.worker_once()] == ["delivered"]
    assert queue.worker_once() == []
    assert len(bridge.sends) == 1


@pytest.mark.parametrize("attention", ["approval", "input"])
def test_nothing_is_written_into_a_question(service, attention):
    bridge = Bridge(seat("approval"), attention=attention)
    queue = service(bridge)
    queue.reserve("claude-main", "go on")
    queue.worker_once()
    assert bridge.sends == []


def test_an_unopened_tab_that_waits_is_listed_and_takes_nothing():
    unopened = tab(lifecycle="declared", processStatusReason="no_live_pty_session")
    shown = server._feed_tab(unopened, {"pty-main": {"seat": seat("cut off")}})
    [row] = server._workspace_tab_rows([{"id": "pane", "tabs": [shown]}])
    assert (row["processStatusReason"], row["status"], row["linkable"]) == (None, "attention", False)


def test_a_seat_nobody_could_read_is_unobserved():
    shown = server._feed_tab(tab(), {"pty-main": {"seat": seat("cannot be read")}})
    assert (shown["uiState"], shown["screenObserved"]) == ("idle", False)
    assert server._tab_close_state(shown) == "unknown"
    view = {"terminalSessionId": "pty-main", "type": "terminal"}
    desk_view.DeskView._apply_feed(SimpleNamespace(api=server), view,
                                   (True, {"pty-main": {"seat": seat("cannot be read")}}))
    assert view["agentStatusStale"] is True


def test_an_old_list_keeps_the_rows_that_wait():
    rows = [{"uiState": state, "screenObserved": True} for state in ("done", "working")]
    overview = {"mycmuxReadAt": "2026-12-25T00:00:00Z", "workspaces": [{"panes": [{"tabs": rows}]}]}
    server.mark_stale_list(overview, server._parse_timestamp(overview["mycmuxReadAt"]) + 31)
    assert [row["screenObserved"] for row in rows] == [True, False]


def test_closing_asks_while_work_is_left():
    shown = server._feed_tab(tab(), {"pty-main": {"seat": seat("failed reply beside running work")}})
    assert server._tab_close_state(shown) == "working"


class Phones:
    """Two registered phones and a clock."""

    def __init__(self, root):
        self.root, self.now, self.sent, self.views, self.responses = root, 1000.0, [], {}, []
        key = root / "synthetic-key.p8"
        key.write_text("SYNTHETIC KEY -- NEVER A REAL CREDENTIAL")
        (root / "config.json").write_text(json.dumps({"enabled": True, "teamId": "TESTTEAM00",
            "keyId": "TESTKEY000", "keyPath": str(key), "topic": push.DEFAULT_TOPIC}))
        self.service = self.make()

    def make(self):
        return push.PushService(
            self.root / "state", config_file=self.root / "config.json",
            snapshot=lambda: (True, copy.deepcopy(self.views), "connection-1"),
            metadata=lambda: {}, transport=self.post, signer=lambda config, at: "SYNTHETIC.JWT",
            clock=lambda: self.now, monotonic=lambda: self.now, last_input=lambda: None)

    def post(self, url, headers, payload, timeout):
        self.sent.append((url.rsplit("/", 1)[-1], payload["aps"].get("badge")))
        return self.responses.pop(0) if self.responses else (200, "")

    def tick(self, after):
        self.now += after
        self.service.poll_once()
        if not self.service._jobs.empty():
            self.service._jobs.get_nowait()
            self.service._deliver_badge()
            self.service._badge_queued = False


def view(value):
    return {"lifecycle": "alive", "attention": {"kind": "none", "attention_id": None}, "seat": value}


def test_each_phone_gets_the_number_once_also_over_a_restart_and_then_zero(tmp_path):
    phones = Phones(tmp_path)
    for token in ("aa" * 32, "bb" * 32):
        assert phones.service.register({"token": token, "environment": "production", "enabled": True,
                                        "bundleId": push.DEFAULT_TOPIC, "build": "202611060001"})[0] == 200
    phones.views = {"pty-main": view(seat("cut off"))}
    phones.responses = [(200, ""), (429, '{"reason":"TooManyRequests"}')]
    phones.tick(0)
    phones.tick(11)
    phones.tick(100)
    assert [number for _, number in phones.sent] == [1, 1, 1]
    assert phones.sent[1][0] == phones.sent[2][0] != phones.sent[0][0]
    phones.service.stop()
    phones.service = phones.make()
    phones.sent.clear()
    phones.tick(0)
    phones.tick(70)
    assert phones.sent == []
    phones.views = {}
    phones.tick(1)
    phones.tick(4)
    phones.service.stop()
    assert sorted(number for _, number in phones.sent) == [0, 0]


def test_the_mirror_copy_follows_a_state_that_changes_without_output(tmp_path, monkeypatch):
    mirror = relay_mirror.Mirror(SimpleNamespace(), root=tmp_path, clock=lambda: 2_000_000_000.0)
    row = {"claudeSessionId": "claude-main", "lastOutputAt": "2026-12-25T00:00:00Z", "status": "working"}
    talks = []

    def fetch(path):
        if path == "/overview":
            return 200, {"workspaces": [{"panes": [{"tabs": [copy.deepcopy(row)]}]}]}
        if path.startswith("/talk/"):
            talks.append(path)
        return 200, {"items": []}

    mirror.watcher = SimpleNamespace(status=lambda: {"winApiOk": True})
    monkeypatch.setattr(mirror, "_fetch", fetch)
    for value, expected in ((seat("working"), 1), (seat("working", checked_at=1), 1), (seat("background"), 2)):
        row["seat"] = value
        mirror.sync_once()
        assert len(talks) == expected
