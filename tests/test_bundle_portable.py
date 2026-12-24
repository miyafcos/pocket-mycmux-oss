"""The server must start on a bare, isolated Python (the embeddable build ships
no site-packages, no tz database and does not put the script folder on sys.path).

This starts the real server.py the way mycmux's bundle does: `python -I -S`, the
server folder added to sys.path by hand (what the `_pth` entry does), the tz
database made unavailable on every OS, and an empty home folder.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

LAUNCHER = """
import sys, runpy, zoneinfo
zoneinfo.reset_tzpath(to=[])          # no tz database, as in the embeddable build
root, state, port = sys.argv[1:4]
sys.path.insert(0, root)              # what `../server` in python3XX._pth does
sys.argv = [root + "/server.py", "--port", port, "--state-dir", state]
runpy.run_path(root + "/server.py", run_name="__main__")
"""


def server_folder_listing() -> dict[str, tuple[int, int]]:
    """Every file under the server folder with its size and mtime (byte-code
    folders left out). Taken before and after a run: nothing may appear or change."""
    listing: dict[str, tuple[int, int]] = {}
    for path in ROOT.rglob("*"):
        if "__pycache__" in path.parts or ".pytest_cache" in path.parts or not path.is_file():
            continue
        stat = path.stat()
        listing[path.relative_to(ROOT).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return listing


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
        return response.status, response.read()


@contextlib.contextmanager
def running_server(tmp_path: Path, extra_env: dict[str, str] | None = None,
                   ready: str = "/pocket/api/hello", preamble: str = ""):
    """The real server on a free port, started the bundle's way. Yields
    (port, state_folder); the process is ended afterwards."""
    state = tmp_path / "state"
    home = tmp_path / "home"
    state.mkdir()
    home.mkdir()
    port = free_port()
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"SYSTEMROOT", "PATH", "TEMP", "TMP"}
    }
    env.update(USERPROFILE=str(home), HOME=str(home), PYTHONDONTWRITEBYTECODE="1", MYCMUX_RUNTIME_DIR=str(home / ".mycmux"))
    env.update(extra_env or {})
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", "-c", preamble + LAUNCHER, str(ROOT), str(state), str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        deadline = time.monotonic() + 40
        while True:
            if process.poll() is not None:
                raise AssertionError("server exited early:\n" + (process.stdout.read() if process.stdout else ""))
            try:
                get(port, ready)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise AssertionError("hello never answered")
                time.sleep(0.3)
        yield port, state
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_the_real_server_starts_without_site_tzdata_or_the_script_folder(tmp_path: Path) -> None:
    before = server_folder_listing()
    with running_server(tmp_path) as (port, state):
        status, body = get(port, "/pocket/api/hello")
        assert status == 200
        assert json.loads(body)["app"] == "pocket-mycmux"
        # Pages that use the time zone must answer too.
        assert get(port, "/pocket/api/health")[0] == 200
        # Request logs go under --state-dir, nothing under the server folder.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (state / "access.jsonl").exists():
            time.sleep(0.2)
        assert (state / "access.jsonl").exists()
    assert server_folder_listing() == before, "wrote into the server folder instead of --state-dir"


def request_with(port: int, headers: list[tuple[str, str]], path: str = "/pocket/api/health") -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders()
        return connection.getresponse().status
    finally:
        connection.close()


def test_a_relayed_request_that_claims_a_local_host_is_refused(tmp_path: Path) -> None:
    # `tailscale serve` keeps the Host the client wrote and adds the forwarding
    # headers to everything it relays; a machine with no login header (a tagged
    # one) could otherwise pass as "local" by writing Host: 127.0.0.1.
    with running_server(tmp_path) as (port, _state):
        assert request_with(port, [("Host", "127.0.0.1")]) == 200
        for name in ("X-Forwarded-Proto", "X-Forwarded-For", "X-Forwarded-Host", "Forwarded", "Tailscale-Funnel-Request"):
            assert request_with(port, [("Host", "127.0.0.1"), (name, "https")]) == 403, name
        assert request_with(port, [("Host", "evil.example.test")]) == 403


def test_quota_times_fall_back_to_a_fixed_offset_without_a_tz_database() -> None:
    code = (
        "import sys, zoneinfo\n"
        "zoneinfo.reset_tzpath(to=[])\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import quota_service\n"
        "print(quota_service._iso_jst('2026-12-18T00:00:00+00:00'))\n"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, str(ROOT)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "2026-12-18T09:00+09:00"


def test_mycmux_data_folder_follows_the_os() -> None:
    sys.path.insert(0, str(ROOT))
    try:
        import mycmux_cli_accounts as accounts
    finally:
        sys.path.remove(str(ROOT))
    assert accounts._mycmux_data("win32").parts[-3:] == ("AppData", "Roaming", "com.miyazaki.mycmux")
    assert accounts._mycmux_data("darwin").parts[-3:] == ("Library", "Application Support", "com.miyazaki.mycmux")
