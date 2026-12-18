"""The server must start on a bare, isolated Python (the embeddable build ships
no site-packages, no tz database and does not put the script folder on sys.path).

This starts the real server.py the way mycmux's bundle does: `python -I -S`, the
server folder added to sys.path by hand (what the `_pth` entry does), the tz
database made unavailable on every OS, and an empty home folder.
"""

from __future__ import annotations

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


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
        return response.status, response.read()


def test_the_real_server_starts_without_site_tzdata_or_the_script_folder(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    state.mkdir()
    home.mkdir()
    port = free_port()
    before = {
        name: (ROOT / "_state" / name).stat().st_mtime_ns
        for name in ("access.jsonl", "metrics.jsonl", "quota-accounts.json")
        if (ROOT / "_state" / name).exists()
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"SYSTEMROOT", "PATH", "TEMP", "TMP"}
    }
    env.update(USERPROFILE=str(home), HOME=str(home), PYTHONDONTWRITEBYTECODE="1", MYCMUX_RUNTIME_DIR=str(home / ".mycmux"))
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-X", "utf8", "-c", LAUNCHER, str(ROOT), str(state), str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        deadline = time.monotonic() + 40
        hello = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("server exited early:\n" + (process.stdout.read() if process.stdout else ""))
            try:
                status, body = get(port, "/pocket/api/hello")
                hello = (status, json.loads(body))
                break
            except OSError:
                time.sleep(0.3)
        assert hello is not None, "hello never answered"
        assert hello[0] == 200
        assert hello[1]["app"] == "pocket-mycmux"
        # Pages that use the time zone must answer too.
        assert get(port, "/pocket/api/health")[0] == 200
        # Request logs go under --state-dir, nothing under the server folder.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (state / "access.jsonl").exists():
            time.sleep(0.2)
        assert (state / "access.jsonl").exists()
        after = {
            name: (ROOT / "_state" / name).stat().st_mtime_ns
            for name in before
            if (ROOT / "_state" / name).exists()
        }
        assert after == before, "wrote beside server.py instead of --state-dir"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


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
