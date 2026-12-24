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


def answer(port: int, method: str, path: str, headers: dict[str, str] | None = None,
           body: str | None = None) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_the_port_answers_only_under_the_value(tmp_path: Path) -> None:
    with running_server(tmp_path, {"POCKET_ACCESS_KEY": KEY}, f"/{KEY}/pocket/api/hello") as (port, state):
        (state / "allowed_logins.json").write_text(json.dumps({"logins": [OWNER]}), encoding="utf-8")
        local = [("Host", f"127.0.0.1:{port}")]
        # What Serve sends for the owner's phone, typed by hand on this PC.
        forged = [("Host", "pc.example.test"), ("Tailscale-User-Login", OWNER),
                  ("X-Forwarded-For", "100.64.0.9")]
        for headers in (local, forged):
            for path in ("/", "/pocket/", "/pocket/api/hello", "/pocket/api/session",
                         "/pocket/pair", "/wrong/pocket/api/health", f"/{KEY}x/pocket/api/health",
                         f"/pocket/{KEY}/api/health"):
                assert request_with(port, headers, path) == 403, path
            assert request_with(port, headers, f"/{KEY}/pocket/api/health") == 200
            assert request_with(port, headers, f"/{KEY}/pocket/") == 200
        assert request_with(port, local, f"/{KEY}/pocket") == 308
        assert answer(port, "POST", "/pocket/api/launch", {"Content-Type": "application/json"}, "{}")[0] == 403
        assert answer(port, "DELETE", "/pocket/api/pad/x")[0] == 403
        # The value reaches no file the server writes.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (state / "access.jsonl").exists():
            time.sleep(0.2)
        assert (state / "access.jsonl").exists()
        time.sleep(0.5)
        for path in state.rglob("*"):
            if path.is_file() and path.suffix != ".lock":  # Windows keeps locks unreadable
                assert KEY.encode() not in path.read_bytes(), path.name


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


@pytest.mark.parametrize(("value", "keyed", "source", "allowed"), [
    (KEY, True, "100.64.0.9", True),             # the owner's phone
    (KEY, True, "100.64.0.1", False),            # this PC, through its own address
    (KEY, True, "fd7a:115c:a1e0::1", False),     # the same over IPv6
    (KEY, False, "100.64.0.9", False),           # a direct connection without the value
    ("", True, "100.64.0.1", True),              # started without a value: as before
])
def test_who_is_let_in_through_serve(value: str, keyed: bool, source: str, allowed: bool) -> None:
    namespace = {"re": re, "Any": Any, "ACCESS_KEY": value}
    load_function("tailscale_login", namespace)
    check = load_function("_authorize_identity", namespace, "PocketHandler")
    status = {"Self": {"UserID": 1, "TailscaleIPs": ["100.64.0.1", "fd7a:115c:a1e0::1"]},
              "User": {"1": {"LoginName": OWNER}}}
    headers = Message()
    headers["Tailscale-User-Login"] = OWNER
    headers["X-Forwarded-For"] = source
    handler = SimpleNamespace(
        headers=headers, client_address=("127.0.0.1", 1), _send_json=Mock(),
        server=SimpleNamespace(tailscale_status=SimpleNamespace(get=lambda: status),
                               allowed_logins=SimpleNamespace(get=frozenset)))
    assert check(handler, keyed) is allowed
