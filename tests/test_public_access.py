"""With POCKET_ACCESS_KEY set, reaching the loopback port opens nothing.

Any account on a PC can connect to 127.0.0.1 and write any header, and can reach
the public URL through the PC's own Tailscale address.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.parse
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from test_bundle_portable import request_with, running_server
from test_public_defaults import load_function

KEY = "synthetic-access-value-0123456789"
OWNER = "owner@example.test"
STATUS = {"Self": {"UserID": 1, "TailscaleIPs": ["100.64.0.1", "fd7a:115c:a1e0::1"]},
          "User": {"1": {"LoginName": "pc-account@example.test"}}}

# The lines of the last requests are held back, as a slow disk would do.
SLOW_LOG = """
import pathlib, time
opened = pathlib.Path.open
class Slow:
    def __init__(self, handle):
        self.handle = handle
    def __getattr__(self, name):
        return getattr(self.handle, name)
    def write(self, text):
        if '"DELETE"' in text:
            time.sleep(2)
        return self.handle.write(text)
def slow_open(path, *args, **options):
    handle = opened(path, *args, **options)
    return Slow(handle) if path.name == "access.jsonl" and args[:1] == ("a",) else handle
pathlib.Path.open = slow_open
"""


def tailscale(status: dict[str, Any] | None) -> str:
    """Stands in for the Tailscale CLI (None: unreadable), whatever this PC has."""
    return f"""
import json, shutil, subprocess
status = {status!r}
run, which = subprocess.run, shutil.which
def fake_run(args, *rest, **options):
    if list(args)[1:] != ["status", "--json"]:
        return run(args, *rest, **options)
    if status is None:
        raise OSError("unreadable")
    return subprocess.CompletedProcess(args, 0, json.dumps(status), "")
subprocess.run = fake_run
shutil.which = lambda name, *a, **k: "tailscale" if name == "tailscale" else which(name, *a, **k)
"""


def relayed(source: str) -> list[tuple[str, str]]:
    """What Serve sends for the owner, typed by hand on this PC."""
    return [("Host", "pc.example.test"), ("Tailscale-User-Login", OWNER),
            ("X-Forwarded-For", source)]


def wait_for_record(state: Path, method: str, status: int) -> None:
    """The log is written in the background: wait for the last request's line."""
    log = state / "access.jsonl"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        # A line still being written has no newline yet.
        rows = [json.loads(line) for line in text.split("\n")[:-1]]
        if any(row["method"] == method and row["status"] == status for row in rows):
            return
        time.sleep(0.1)
    raise AssertionError("the last request was never logged")


def answer(port: int, method: str, path: str, headers: dict[str, str] | None = None,
           body: str | None = None) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("log", ["", SLOW_LOG], ids=["log", "slow-log"])
def test_the_port_answers_only_under_the_value(tmp_path: Path, log: str) -> None:
    with running_server(tmp_path, {"POCKET_ACCESS_KEY": KEY}, f"/{KEY}/pocket/api/hello",
                        tailscale(STATUS) + log) as (port, state):
        (state / "allowed_logins.json").write_text(json.dumps({"logins": [OWNER]}), encoding="utf-8")
        local = [("Host", f"127.0.0.1:{port}")]
        forged = relayed("100.64.0.9")
        for headers in (local, forged):
            for path in ("/", "/pocket/", "/pocket/api/hello", "/pocket/api/session",
                         "/pocket/pair", "/wrong/pocket/api/health", f"/{KEY}x/pocket/api/health",
                         f"/pocket/{KEY}/api/health"):
                assert request_with(port, headers, path) == 403, path
            assert request_with(port, headers, f"/{KEY}/pocket/api/health") == 200
            assert request_with(port, headers, f"/{KEY}/pocket/") == 200
        assert request_with(port, relayed("100.64.0.1"), f"/{KEY}/pocket/api/health") == 403
        assert request_with(port, local, f"/{KEY}/pocket") == 308
        # Writes that pass every later check, so only the value can stop them.
        token = json.loads(answer(port, "GET", f"/{KEY}/pocket/api/session")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}",
                   "X-Pocket-CSRF": token}
        for method in ("POST", "DELETE"):
            status, body = answer(port, method, "/pocket/api/nothing", headers, "{}")
            assert (status, json.loads(body)["error"]) == (403, "notAllowed"), method
            status, body = answer(port, method, f"/{KEY}/pocket/api/nothing", headers, "{}")
            assert (status, json.loads(body)["error"]) == (404, "not found"), method
        # The value reaches no file the server writes.
        wait_for_record(state, "DELETE", 404)
        for path in state.rglob("*"):
            if path.is_file() and path.suffix != ".lock":  # Windows keeps locks unreadable
                assert KEY.encode() not in path.read_bytes(), path.name


def test_an_unreadable_status_admits_only_the_local_probe(tmp_path: Path) -> None:
    with running_server(tmp_path, {"POCKET_ACCESS_KEY": KEY}, f"/{KEY}/pocket/api/hello",
                        tailscale(None)) as (port, state):
        (state / "allowed_logins.json").write_text(json.dumps({"logins": [OWNER]}), encoding="utf-8")
        assert request_with(port, [("Host", f"127.0.0.1:{port}")], f"/{KEY}/pocket/api/hello") == 200
        for source in ("100.64.0.1", "100.64.0.9"):
            assert request_with(port, relayed(source), f"/{KEY}/pocket/api/health") == 403, source


def test_login_files_are_not_handed_out(tmp_path: Path) -> None:
    with running_server(tmp_path) as (port, _state):
        home = tmp_path / "home"
        names = {"notes.txt": 200, "oauth_creds.json": 403, "MyCreds.txt": 403,
                 "hosts.yml": 403, "Hosts.YML": 403, "hosts.yaml.txt": 200}
        for name, expected in names.items():
            (home / name).write_text("synthetic", encoding="utf-8")
            query = urllib.parse.urlencode({"path": str(home / name)})
            assert answer(port, "GET", f"/pocket/api/file?{query}")[0] == expected, name


def test_the_login_entrance_is_closed(tmp_path: Path) -> None:
    with running_server(tmp_path) as (port, _state):
        origin = f"http://127.0.0.1:{port}"
        token = json.loads(answer(port, "GET", "/pocket/api/session")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "Origin": origin, "X-Pocket-CSRF": token}
        # Not a product name, so that nothing is ever started by this test.
        assert answer(port, "POST", "/pocket/api/quota/login", headers, '{"product": 0}')[0] == 404
        assert answer(port, "GET", "/pocket/api/quota/login")[0] == 404


def let_in(value: str, keyed: bool, headers: list[tuple[str, str]],
           status: dict[str, Any], listed: tuple[str, ...] = ()) -> bool:
    namespace = {"re": re, "Any": Any, "ACCESS_KEY": value}
    load_function("tailscale_login", namespace)
    check = load_function("_authorize_identity", namespace, "PocketHandler")
    message = Message()
    for name, text in headers:
        message[name] = text
    handler = SimpleNamespace(
        headers=message, client_address=("127.0.0.1", 1), _send_json=Mock(),
        server=SimpleNamespace(tailscale_status=SimpleNamespace(get=lambda: status),
                               allowed_logins=SimpleNamespace(get=lambda: frozenset(listed))))
    return check(handler, keyed)


@pytest.mark.parametrize(("value", "keyed", "source", "allowed"), [
    (KEY, True, "100.64.0.9", True),             # the owner's phone
    (KEY, True, "100.64.0.1", False),            # this PC, through its own address
    (KEY, True, "fd7a:115c:a1e0::1", False),     # the same over IPv6
    (KEY, False, "100.64.0.9", False),           # a direct connection without the value
    ("", True, "100.64.0.1", True),              # started without a value: as before
])
def test_who_is_let_in_through_serve(value: str, keyed: bool, source: str, allowed: bool) -> None:
    assert let_in(value, keyed, relayed(source), STATUS, (OWNER,)) is allowed


@pytest.mark.parametrize("status", [
    {},                                                        # not read yet
    {"Self": {"UserID": 1}},                                   # no addresses
    {"Self": {"UserID": 1, "TailscaleIPs": []}},
])
def test_a_relayed_request_waits_for_this_pcs_addresses(status: dict[str, Any]) -> None:
    local = [("Host", "127.0.0.1:8994")]
    assert let_in(KEY, True, relayed("100.64.0.9"), status, (OWNER,)) is False
    assert let_in(KEY, True, local, status) is True            # the launcher's probe
    assert let_in("", True, relayed("100.64.0.9"), status, (OWNER,)) is True


def test_a_relayed_request_needs_its_sender() -> None:
    assert let_in(KEY, True, relayed("100.64.0.9")[:2], STATUS, (OWNER,)) is False
