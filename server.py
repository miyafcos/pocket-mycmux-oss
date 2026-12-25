from __future__ import annotations

import argparse
import agy_binding
import agy_screen
import agy_transcript
import base64
import claude_default_guard
import binascii
import errno
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from collections import OrderedDict
import contextlib
from contextlib import closing
from dataclasses import dataclass
import ctypes
from email.message import EmailMessage
from email.policy import SMTP
import fnmatch
import gzip
import hashlib
import html
from html.parser import HTMLParser
from functools import lru_cache
import importlib.util
import json
import math
import mimetypes
import ntpath
import os
import posixpath
import queue
import re
import secrets
import shlex
import sqlite3
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pad_service
import process_args
import quota_service
import seat_spec
import seat_switch
import hermes_bridge
import hermes_images
import upload_service
import transcript_changes
import transcript_snapshot
import ws_frame
import seat_activity
import pc_status
import push_service
import picker_screen
import skill_shelf
import skill_suggest
import skill_files
import agent_design_catalog
from input_injector import InjectorUnavailable
from mycmux_socket import MycmuxError, MycmuxSocket, StatusFeedThread, Unauthorized


ROOT = Path(__file__).resolve().parent
WEB_ROOT = (ROOT / "web").resolve()


def resolve_state_dir(argv: list[str] | None = None, environ: Any = None) -> Path:
    """Where this server keeps ``_state``: --state-dir, then POCKET_STATE_DIR.

    mycmux writes ``allowed_logins.json`` next to the ``server.py`` it was
    configured to launch, and the running server reads it next to its own
    ``__file__``. The two only agree while the command names a real .py file,
    which the sidecar ruling (D1=B, single executable) takes away, so the
    folder has to be nameable from outside instead of derived from the code's
    own location. Read from argv rather than from the parsed arguments because
    every path below is bound while this module is imported, long before
    ``main()`` runs.
    """
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    value = None
    for index, item in enumerate(argv):
        if item.startswith("--state-dir="):
            value = item.split("=", 1)[1]
        elif item == "--state-dir" and index + 1 < len(argv):
            value = argv[index + 1]
    value = value or environ.get("POCKET_STATE_DIR")
    if not value:
        return ROOT / "_state"
    return Path(value).expanduser().resolve()


#: Every ``_state`` path below hangs off this one value, so that naming the
#: folder once moves the whole set (allowed_logins.json and devices.json
#: included).
STATE_DIR = resolve_state_dir()

# The app that starts this server passes a value it makes anew. With it set,
# every request has to arrive under /<value>/ (the app puts it in the `tailscale
# serve` target), because any program on this PC can reach the loopback port and
# write whatever headers it likes. Popped so that no child process inherits it.
ACCESS_KEY = os.environ.pop("POCKET_ACCESS_KEY", "")

# The login snapshots follow --state-dir too: beside server.py may be a folder
# the server cannot write to (an installed app). With no override this is the
# folder it always used.
import quota_vault  # noqa: E402

quota_vault.DEFAULT_VAULT = STATE_DIR / "quota-accounts.json"

# The files that make the app. A build is what these bytes are, not a number
# anyone remembers to raise: the cache version was bumped by hand five times in
# one night and there was still no way to say which of them a phone was
# running. A hash of the bytes cannot disagree with what was served.
BUILD_ASSETS = (
    "index.html", "app.js", "pad.js", "style.css", "strings.ja.js",
    "sw.js", "manifest.json",
)
_BUILD_CACHE: dict[str, Any] = {"stamp": None, "id": ""}


def build_id() -> str:
    """Eight hex characters naming exactly the bytes now on disk."""
    stamp = []
    for name in BUILD_ASSETS:
        target = WEB_ROOT / name
        try:
            info = target.stat()
        except OSError:
            stamp.append((name, None, None))
            continue
        stamp.append((name, info.st_mtime_ns, info.st_size))
    key = tuple(stamp)
    if _BUILD_CACHE["stamp"] == key and _BUILD_CACHE["id"]:
        return str(_BUILD_CACHE["id"])
    digest = hashlib.blake2b(digest_size=8)
    for name in BUILD_ASSETS:
        target = WEB_ROOT / name
        digest.update(name.encode("utf-8"))
        try:
            digest.update(target.read_bytes())
        except OSError:
            digest.update(b"\0")
    value = digest.hexdigest()[:8]
    _BUILD_CACHE["stamp"] = key
    _BUILD_CACHE["id"] = value
    return value


BUILD_ID_RE = re.compile(r"\A[0-9a-f]{1,16}\Z")


def record_client_build(reported: str, current: str, agent: str) -> str:
    """One line saying which build a phone had loaded, and when.

    Only the shapes the app itself sends are written down, so nothing a caller
    invents ends up in the file. Kept small on purpose: this is a log to read
    after someone says it does not work, not a dataset.
    """
    seen = (reported or "").strip().lower()
    if not BUILD_ID_RE.match(seen):
        seen = "unknown"
    line = "\t".join([
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        seen,
        current,
        "stale" if seen not in {current, "unknown"} else "current",
        re.sub(r"[\t\r\n]", " ", agent or "")[:120],
    ])
    try:
        CLIENTS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if CLIENTS_LOG_PATH.exists() and CLIENTS_LOG_PATH.stat().st_size > CLIENTS_LOG_MAX_BYTES:
            kept = CLIENTS_LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            CLIENTS_LOG_PATH.write_text("\n".join(kept[-500:]) + "\n", encoding="utf-8")
        with CLIENTS_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    return seen


SENDS_LOG_PATH = STATE_DIR / "sends.log"
SENDS_LOG_MAX_BYTES = 256 * 1024
_SENDS_LOG_LOCK = threading.Lock()


def record_send_attempt(record: dict[str, Any]) -> None:
    """Only counts and controlled result codes; never the message or image."""
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
    try:
        with _SENDS_LOG_LOCK:
            SENDS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if SENDS_LOG_PATH.exists() and SENDS_LOG_PATH.stat().st_size + len(line) > SENDS_LOG_MAX_BYTES:
                # Bound the read as well as the retained file, even after an old oversized log.
                with SENDS_LOG_PATH.open("rb") as handle:
                    handle.seek(max(0, SENDS_LOG_PATH.stat().st_size - SENDS_LOG_MAX_BYTES // 2))
                    kept = handle.read().splitlines()[1:][-250:]
                SENDS_LOG_PATH.write_bytes(b"\n".join(kept) + (b"\n" if kept else b""))
            with SENDS_LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:
        pass


def send_normalization_count(value: str) -> int:
    return sum(len(match.group()) for match in re.finditer(
        r"\r\n|[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]", value))


def send_image_bytes(text: str) -> tuple[bool, int]:
    root = UPLOAD_ROOT.resolve()
    total = 0
    present = False
    for line in text.splitlines():
        candidate = line.strip().strip('"')
        if not candidate.lower().replace("\\", "/").startswith(str(root).lower().replace("\\", "/") + "/"):
            continue
        present = True
        try:
            path = Path(candidate).resolve()
            if path.is_relative_to(root) and path.is_file():
                total += path.stat().st_size
        except (OSError, ValueError):
            pass
    return present, total


FAULTS_LOG_PATH = STATE_DIR / "faults.log"
FAULTS_LOG_MAX_BYTES = 512 * 1024
FAULT_KINDS = frozenset({"error", "rejection", "request", "boot", "attachment"})


def record_fault(payload: dict[str, Any], current: str, agent: str) -> None:
    """One line per thing that went wrong on a phone.

    Only the four fields the app sends, each cut short. The detail can carry a
    fragment of whatever the app was holding when it broke, so this file stays
    on this machine and nothing here is read back into a page.
    """
    def field(name: str, limit: int) -> str:
        value = payload.get(name)
        if not isinstance(value, str):
            return ""
        return re.sub(r"[\t\r\n]+", " ", value).strip()[:limit]

    kind = field("kind", 16)
    if kind not in FAULT_KINDS:
        kind = "error"
    seen = field("build", 16)
    if not BUILD_ID_RE.match(seen.lower()):
        seen = "unknown"
    line = "\t".join([
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        kind,
        seen,
        current,
        field("route", 80) or "-",
        field("detail", 300) or "-",
        re.sub(r"[\t\r\n]", " ", agent or "")[:80],
    ])
    try:
        FAULTS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if FAULTS_LOG_PATH.exists() and FAULTS_LOG_PATH.stat().st_size > FAULTS_LOG_MAX_BYTES:
            kept = FAULTS_LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            FAULTS_LOG_PATH.write_text("\n".join(kept[-800:]) + "\n", encoding="utf-8")
        with FAULTS_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


BUILD_META_ANCHOR = b'<meta name="viewport"'
WORKER_CACHE_RE = re.compile(rb'(const CACHE_NAME = "pocket-static-)[^"]*(")')


def stamp_worker(payload: bytes, build: str) -> bytes:
    """Name the worker's cache after the build.

    A browser installs a new worker only when sw.js changes, and the cache is
    only replaced when its name changes, so both were a number raised by hand -
    which means both were a number that could be forgotten. Deriving them from
    the bytes makes the forgetting impossible.
    """
    return WORKER_CACHE_RE.sub(rb"\g<1>" + build.encode("ascii") + rb"\g<2>", payload, count=1)


def stamp_build(payload: bytes, build: str) -> bytes:
    """Put the build into the shell that carries it.

    The page has to know which build it *is*, not which build is current, and
    the only moment those are the same is when the bytes leave the server. The
    service worker caches whatever it got, so the stamp travels with the cached
    shell and stays true however old it becomes.
    """
    if BUILD_META_ANCHOR not in payload:
        return payload
    tag = ('<meta name="pocket-build" content="%s">\n  ' % build).encode("ascii")
    return payload.replace(BUILD_META_ANCHOR, tag + BUILD_META_ANCHOR, 1)


_RESEARCH_ULTRA_DEFAULTS = {"researchUltraRounds": 3, "researchUltraWorkers": 6}


def _machine_defaults(os_name: str = os.name) -> dict[str, Any]:
    """Per-machine settings that cannot be the same on Windows and macOS.

    Everything is derived from ``Path.home()`` rather than a literal user
    directory, so the same file works for either host. ``_state/machine.json``
    overrides any key; see ``_load_machine_config``. ``os_name`` is a seam for
    tests: patching ``os.name`` itself breaks ``pathlib`` on the other platform.
    """
    home = Path.home()
    if os_name == "nt":
        return {
            **_RESEARCH_ULTRA_DEFAULTS,
            "bridgeCli": ROOT / "scripts" / "mycmux_agent_cli_v088.py",
            "allowedFileRoots": [home],
            "launchCwdRoot": home,
            "launchPresets": [os.fspath(home)],
            "publicOrigin": "",
            "launchShell": ["powershell", "-NoLogo", "-NoExit"],
            "features": {"mail": False, "research": False},
            "hubSend": STATE_DIR / "optional" / "hub_send.py",
            "researchArchives": {"downloads": home / "Downloads"},
            "gwsCli": home / "bin" / "gws.exe",
            "hermes": {},
        }
    return {
        **_RESEARCH_ULTRA_DEFAULTS,
        "bridgeCli": home / "mycmux" / "scripts" / "mycmux_agent_cli.py",
        "allowedFileRoots": [home],
        "launchCwdRoot": home,
        "launchPresets": [os.fspath(home)],
        "publicOrigin": "",
        # A login shell, so the PATH that starts claude/codex is the one the
        # operator gets in Terminal.
        "launchShell": ["/bin/zsh", "-l"],
        "features": {"mail": False, "research": False},
        "hubSend": STATE_DIR / "optional" / "hub_send.py",
        "researchArchives": {"downloads": home / "Downloads"},
        "gwsCli": home / "bin" / "gws",
        "hermes": {},
    }


MACHINE_CONFIG_PATH = Path(
    os.environ.get("POCKET_MACHINE_CONFIG") or STATE_DIR / "machine.json"
)


def _tailscale_cli(platform: str | None = None) -> str:
    platform = sys.platform if platform is None else platform
    candidates = {
        "win32": (
            r"C:\Program Files\Tailscale\tailscale.exe",
            r"C:\Program Files (x86)\Tailscale\tailscale.exe",
        ),
        "darwin": (
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            "/Applications/Tailscale.app/Contents/MacOS/tailscale",
            "/usr/local/bin/tailscale",
            "/opt/homebrew/bin/tailscale",
        ),
    }.get(platform, ())
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("tailscale")
    if found:
        return found
    raise FileNotFoundError("Tailscale CLI not found")


def read_tailscale_status(timeout: float = 2) -> dict[str, Any]:
    """Read only; the caller can replace this function without invoking Serve."""
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    if sys.platform == "darwin":
        # Started from the Dock there is no terminal around us. The executable in
        # Tailscale's app then acts as the app: an error text with exit status 0.
        options["env"] = {**os.environ, "TAILSCALE_BE_CLI": "1"}
    completed = subprocess.run(
        [_tailscale_cli(), "status", "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=timeout,
        check=True, **options,
    )
    status = json.loads(completed.stdout)
    if not isinstance(status, dict) or not isinstance(status.get("Self"), dict):
        raise ValueError("Tailscale status has no Self object")
    return status


def tailscale_login(status: dict[str, Any]) -> str | None:
    own = status.get("Self") or {}
    users = status.get("User") or {}
    if not isinstance(own, dict) or not isinstance(users, dict):
        return None
    user = users.get(str(own.get("UserID")))
    login = user.get("LoginName") if isinstance(user, dict) else None
    return login if isinstance(login, str) and login else None


def tailscale_machine(status: dict[str, Any]) -> dict[str, Any]:
    own = status.get("Self")
    own = own if isinstance(own, dict) else {}
    name, dns = own.get("HostName"), own.get("DNSName")
    return {
        "name": name if isinstance(name, str) and name else socket.gethostname(),
        "os": {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux"),
        "dnsName": dns.rstrip(".") or None if isinstance(dns, str) else None,
    }


def public_origin_for(machine: dict[str, Any]) -> str | None:
    """この要求の端末の公開URLを返す。未設定の既定値は配らない。"""
    dns = machine.get("dnsName")
    if dns:
        return "https://" + dns
    if MACHINE["_publicOriginSource"] == "legacy default":
        return None
    return PUBLIC_ORIGIN


class TailscaleStatusCache:
    def __init__(self, reader=None, monotonic=None, retry_wait=None) -> None:
        self.reader = reader
        self.monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._checked: float | None = None
        self._status: dict[str, Any] = {}
        self._refreshing = False
        self._worker_running = False
        self._refresh_done = threading.Event()
        self._stop = threading.Event()
        self._retry_wait = retry_wait or self._stop.wait
        self._last_logged_error: str | None = None
        self._last_logged_at: float | None = None
        self.error: str | None = None

    def _read(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            status = self.reader() if self.reader is not None else read_tailscale_status(timeout=10)
            if not isinstance(status, dict) or not isinstance(status.get("Self"), dict):
                raise ValueError("Tailscale status has no Self object")
            if not tailscale_login(status):
                return status, "Self.UserID has no User.LoginName"
            return status, None
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
            # Never put raw CLI output (which may include credentials) in logs.
            return None, type(exc).__name__

    def _apply(self, status: dict[str, Any] | None, error: str | None) -> None:
        if status is not None and (error is None or not self._status):
            self._status = status
        self.error = error
        self._checked = self.monotonic()

    def _log_failure(self) -> None:
        # Import-time machine configuration can finish before the logger is defined.
        logger = globals().get("_log_server_error")
        if logger is None:
            return
        with self._lock:
            reason = self.error
            if reason is None:
                return
            now = self.monotonic()
            if (reason == self._last_logged_error and self._last_logged_at is not None
                    and now - self._last_logged_at < 60):
                return
            self._last_logged_error = reason
            self._last_logged_at = now
        logger("Tailscale identity unavailable: " + reason)

    def _refresh_background(self) -> None:
        while True:
            status, error = self._read()
            with self._lock:
                self._apply(status, error)
                good = bool(tailscale_login(self._status))
                self._refreshing = False
                self._refresh_done.set()
                if good:
                    self._worker_running = False
            if error is not None:
                self._log_failure()
            if good or self._retry_wait(5):
                with self._lock:
                    self._worker_running = False
                return
            with self._lock:
                self._refreshing = True
                self._refresh_done = threading.Event()

    def start(self) -> None:
        with self._lock:
            if self._worker_running:
                return
            if (tailscale_login(self._status) and self._checked is not None
                    and self.monotonic() - self._checked < 60):
                return
            self._worker_running = True
            self._refreshing = True
            self._refresh_done = threading.Event()
        try:
            threading.Thread(target=self._refresh_background, daemon=True,
                             name="pocket-tailscale-status").start()
        except RuntimeError:
            with self._lock:
                self._worker_running = False
                self._refreshing = False
                self._refresh_done.set()

    def stop(self) -> None:
        self._stop.set()

    def get(self) -> dict[str, Any]:
        self.start()
        with self._lock:
            if tailscale_login(self._status):
                return self._status
            pending = self._refresh_done if self._refreshing else None
        if pending is not None:
            pending.wait(3)
        with self._lock:
            return self._status


TAILSCALE_STATUS = TailscaleStatusCache()
DEFAULT_HUB_ORIGIN = ""


def parse_origin(value: str) -> str | None:
    """Scheme, host and optional port only. A path makes it not an origin.

    The phone throws the path away (Machine.origin() flattens it to "/") while
    this server would keep it as a prefix, so a hub moved to a sub-path would
    be read from two different places with a 404 as the only symptom.
    """
    try:
        parts = urlsplit(value.strip())
        parts.port  # Raises on a port that is not a number; that is the check.
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path.strip("/"):
        return None
    # netloc rather than hostname, so that an [::1] style host keeps its brackets.
    return parts.scheme + "://" + parts.netloc


def _load_machine_config(tailscale_status: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = _machine_defaults()
    status = TAILSCALE_STATUS.get() if tailscale_status is None else tailscale_status
    dns = tailscale_machine(status)["dnsName"]
    settings["_publicOriginSource"] = "legacy default"
    settings["hubOrigin"] = DEFAULT_HUB_ORIGIN
    if dns:
        settings["publicOrigin"] = "https://" + dns
        settings["_publicOriginSource"] = "tailscale Self.DNSName"
    try:
        stored = json.loads(MACHINE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return settings
    if not isinstance(stored, dict):
        return settings
    if isinstance(stored.get("publicOrigin"), str) and stored["publicOrigin"]:
        settings["publicOrigin"] = stored["publicOrigin"].rstrip("/")
        settings["_publicOriginSource"] = "machine.json"
    if isinstance(stored.get("hubOrigin"), str) and stored["hubOrigin"]:
        origin = parse_origin(stored["hubOrigin"])
        if origin is None:
            settings["_hubOriginError"] = (
                "machine.json hubOrigin is not an origin (scheme, host and optional"
                " port only); keeping " + settings["hubOrigin"]
            )
        else:
            settings["hubOrigin"] = origin
    for key in ("bridgeCli", "launchCwdRoot"):
        if isinstance(stored.get(key), str) and stored[key]:
            settings[key] = Path(stored[key])
    if isinstance(stored.get("allowedFileRoots"), list):
        roots = [Path(item) for item in stored["allowedFileRoots"] if isinstance(item, str)]
        if roots:
            settings["allowedFileRoots"] = roots
    for key in ("launchPresets", "launchShell"):
        if isinstance(stored.get(key), list):
            values = [item for item in stored[key] if isinstance(item, str)]
            if values:
                settings[key] = values
    if isinstance(stored.get("features"), dict):
        for name, value in stored["features"].items():
            if name in settings["features"] and isinstance(value, bool):
                settings["features"][name] = value
    for key, maximum in _RESEARCH_ULTRA_DEFAULTS.items():
        value = stored.get(key)
        if type(value) is int and 1 <= value <= maximum:
            settings[key] = value
    ultra_workspace = stored.get("researchUltraWorkspace")
    if isinstance(ultra_workspace, str) and ultra_workspace.strip():
        settings["researchUltraWorkspace"] = ultra_workspace.strip()
    # Machine-local only: the key reaches an endpoint that runs terminal-capable
    # work as the Mac's own user, so it lives in _state (gitignored) and never
    # in the defaults below.
    if isinstance(stored.get("hermes"), dict):
        settings["hermes"] = {
            name: value for name, value in stored["hermes"].items() if isinstance(value, str)
        }
    return settings


MACHINE = _load_machine_config()
#: Per-user helper paths all hang off the home directory, so the same source
#: file resolves correctly on either machine.
HOME = Path.home()
BRIDGE_CLI = MACHINE["bridgeCli"]
TRANSCRIPT_ROOT = Path.home() / ".claude" / "projects"
HYBRID_TRANSCRIPT_ROOT = Path.home() / ".claude-codex" / "config" / "projects"
CODEX_TRANSCRIPT_ROOT = Path.home() / ".codex" / "sessions"
AGY_HOME = Path.home() / ".gemini" / "antigravity-cli"
AGY_TRANSCRIPT_ROOT = AGY_HOME / "conversations"
AGY_LOG_ROOT = Path(os.environ.get("POCKET_AGY_LOG_DIR") or AGY_HOME / "log")
AGY_SETTINGS = AGY_HOME / "settings.json"
AGY_EXE = Path(os.environ.get("POCKET_AGY_EXE") or shutil.which("agy")
               or Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
#: How long one answer of `agy models` is offered before it is read again.
AGY_MODELS_SECONDS = 24 * 60 * 60
#: The rows Codex's own /model shows; Codex keeps this file current itself.
CODEX_MODELS_CACHE = Path.home() / ".codex" / "models_cache.json"
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"
#: How long a switch that was typed may take to show in the seat's own record.
SPEC_CONFIRM_SECONDS = 4.0
#: claude-codex may ask "Switch model?" first, and answers a command over a few redraws.
SPEC_COMMAND_SECONDS = 8.0
AGY_LOGS = agy_binding.ConversationLogs()
AGY_INPUT_SETTLE_SECONDS = 0.15
#: A seat whose status keeps changing refuses each Enter. After these the body waits for the operator.
AGY_ENTER_TRIES = 3
AGY_STATUS_RETRY_WINDOW_SECONDS = 0.25
#: With the seat's keys and its log both still this long, no earlier input is on its way.
AGY_QUIET_SECONDS = 2.0
#: Fresh readings of a seat that could not be written to yet, together longer than AGY_QUIET_SECONDS.
AGY_SEND_TRIES = 7
AGY_SEND_PAUSE_SECONDS = 0.3
#: A caller that gives its sends no key means the same message when it repeats the text this soon.
AGY_REPEAT_SECONDS = 25
#: A launch keeps its first messages before its CLI is up; a busy PC takes this long to start one.
LAUNCH_START_SECONDS = 180
# This installed Web build reuses its operation key on a manual retry.
AGY_LEGACY_WEB_RETRY_BUILD = "d276006b"
TERMINAL_TALK_AGENTS = frozenset({"agy", "codex"})
SPEC_SWITCH_KINDS = frozenset({"antigravity", "claude-codex", "codex"})
TALK_AGENTS = TERMINAL_TALK_AGENTS | {"claude"}
MYCMUX_RUNTIME_ROOT = Path(
    os.environ.get("MYCMUX_RUNTIME_DIR") or Path.home() / ".mycmux"
).resolve()
PANE_SESSION_MAPPING_ROOT = MYCMUX_RUNTIME_ROOT / "pane-sessions"
MAIL_SNAPSHOT = STATE_DIR / "optional" / "mail-snapshot.json"
MAIL_STANDARDS = STATE_DIR / "optional" / "mail-standards.md"
MAIL_CHECKER = STATE_DIR / "optional" / "check_mail.py"
MAIL_PROMPT = ROOT / "prompts" / "mail_draft_prompt.md"
MAIL_REVISE_PROMPT = ROOT / "prompts" / "mail_revise_prompt.md"
MAIL_JOBS_PATH = STATE_DIR / "mail_jobs.json"
MAIL_HIDDEN_PATH = STATE_DIR / "mail_hidden.json"
#: The pictures a phone sent to the harness room, kept so the room can show
#: them again (hermes_images). Machine-local like everything else in _state.
HERMES_IMAGES_DIR = STATE_DIR / "hermes_images"
MAIL_SENDS_PATH = STATE_DIR / "mail_sends.json"
LAUNCHES_PATH = STATE_DIR / "launches.json"
RESEARCH_JOBS_PATH = STATE_DIR / "research_jobs.json"
UPLOAD_ROOT = STATE_DIR / "uploads"
# Which build each phone is actually running. Three rounds of "it does not
# work" were answered with measurements taken against whatever was on disk at
# the time, and there was never any way to say what the phone had loaded.
CLIENTS_LOG_PATH = STATE_DIR / "clients.log"
CLIENTS_LOG_MAX_BYTES = 256 * 1024
RESEARCH_ROOT = HOME / "reports" / "_research"
RESEARCH_QUICK_PROMPT = ROOT / "prompts" / "research_quick.md"
RESEARCH_RECENT_PROMPT = ROOT / "prompts" / "research_recent.md"
RESEARCH_DEEP_PROMPT = ROOT / "prompts" / "research_deep.md"
RESEARCH_SALVAGE_PROMPT = ROOT / "prompts" / "research_salvage.md"
RESEARCH_ULTRA_PROMPT = ROOT / "prompts" / "research_ultra.md"
RESEARCH_SOURCE_PREAMBLE = ROOT / "prompts" / "research_source_preamble.md"
RESEARCH_QUICK_HTML = STATE_DIR / "optional" / "quick_html.py"
RESEARCH_HUB_SEND = MACHINE["hubSend"]
RESEARCH_ARCHIVES = MACHINE["researchArchives"]
RESEARCH_GROVE_ROOT = STATE_DIR / "optional" / "grove-search"
RESEARCH_GROVE_INSIGHT_ROOT = STATE_DIR / "optional" / "grove-insight"
#: How a research seat pulls figures out of its sources and embeds them
#: (2026-12-06: reports had grown to tens of thousands of characters with no
#: source figures). quick_html.py inlines the images report.md points at.
RESEARCH_VISUAL_GUIDE = STATE_DIR / "optional" / "research-visual-report.md"
RESEARCH_ULTRA_SEAT_CWD = STATE_DIR / "optional" / "ultra-seat"
RESEARCH_DISPATCH_LEDGER = STATE_DIR / "optional" / "dispatch_ledger.py"
RESEARCH_TIMEOUTS = {"quick": 600, "recent": 900, "deep": 2400, "ultra": 5400}
RESEARCH_SEAT_TIMEOUTS = {"quick": 1200, "deep": 5400, "insight": 10800}
#: Pictures the phone pasted into the research form (2026-12-10). They arrive
#: through /pocket/api/upload, so only files under UPLOAD_ROOT are taken.
RESEARCH_IMAGE_LIMIT = 4
RESEARCH_IMAGE_SUFFIXES = frozenset((".jpg", ".png", ".gif", ".webp"))
RESEARCH_SEAT_ACCEPTED_REPORT = "report.accepted.md"
#: The insight seat builds grove-insight's own report.html (hover notes,
#: folded appendix, question tree). Pocket freezes it with the report at DONE
#: and sends it as is; without a usable one it renders report.md with
#: quick_html as before (2026-12-09: the seat had been told not to build it).
RESEARCH_SEAT_HTML = "report.html"
RESEARCH_SEAT_ACCEPTED_HTML = "report.accepted.html"
#: quick_html warns above 24 MiB after shrinking images; a larger seat page
#: falls back to the render that does shrink them.
RESEARCH_SEAT_HTML_MAX_BYTES = 24 * 1024 * 1024
#: Minutes before the seat deadline by which report.html must be in place;
#: after that the seat skips it and writes DONE.md.
RESEARCH_SEAT_HTML_CUTOFF_MINUTES = 20
#: The seat renders index.html and sends it to the hub itself, writing the
#: send's stdout here (the research seat finishes the page and the send itself rather than handing them to Pocket). Pocket only records
#: the DOC_ID it finds; with none it renders and sends as before.
RESEARCH_SEAT_HUB_RECEIPT = "hub_send.out"
RESEARCH_GROVE_STOP_TIMEOUT = 30
RESEARCH_GROVE_SWEEP_SECONDS = 3
RESEARCH_GROVE_SWEEP_LIMIT = 4
RESEARCH_ULTRA_CLOSE_MAX_ATTEMPTS = 8
RESEARCH_ULTRA_POLL_SECONDS = 1.0
RESEARCH_ULTRA_STATUS_SECONDS = 5.0
RESEARCH_ULTRA_SPAWN_LOOKUP_SECONDS = 35.0  # mycmux_agent_cli_v088.py TIMEOUT_SECONDS
RESEARCH_ULTRA_LEDGER_TIMEOUT = 15
RESEARCH_ULTRA_PAUSE_TIMEOUT = 30
RESEARCH_ULTRA_REPORT_RESERVE_MINUTES = 10
#: Deep got 15 minutes on 2026-12-06: the report now embeds the sources' own
#: figures and runs research_figs.py check before DONE.md (it was 10).
RESEARCH_SEAT_REPORT_RESERVE_MINUTES = {"quick": 5, "deep": 15, "insight": 90}
_RESEARCH_SEAT_WORK_MODE = (
    "調べ終わるまでは質問せず進めてください。DONE.md を書いたあとは利用者が続きを頼むことがあります。"
)
_RESEARCH_SEAT_WAIT_INSTRUCTION = "DONE.md を書いたあとは席を閉じず、利用者の続きの指示を待ってください。"
RESEARCH_BUDGET_MINUTES = {"quick": 7, "deep": 28}
RESEARCH_SALVAGE_TIMEOUT = 300
#: Filing the report has to reach the hub itself, and on the Mac that means
#: Google Drive, where the first touch of anything not already cached costs
#: seconds per file. A cold run went past ten minutes on 2026-09-01 and was
#: killed with the document half-filed; a warm one finishes in under a second.
#: Windows reads the same hub off a local mirror, so its budget stays as it was.
RESEARCH_SEND_TIMEOUT = 600 if os.name == "nt" else 2400
#: Used twice: the standard route takes a written file over stdout when stdout
#: is shorter than this (and the file is RESEARCH_FILE_PREFERENCE_RATIO times
#: longer), and the deep template prints it as the report's floor.
#: That floor must match the guide (research-visual-report.md section 4) and
#: research_figs check --profile deep; change all three together.
RESEARCH_MIN_REPORT_CHARS = 3000
RESEARCH_FILE_PREFERENCE_RATIO = 4
GWS_CLI = MACHINE["gwsCli"]
MAIL_DIRECTION_MAX = 500
MAIL_INSTRUCTION_MAX = 500
MAIL_PROMPT_MAX_CHARS = 32000
MAIL_ACTIVE_STATUSES = {"queued", "drafting", "checking"}
MAIL_STATUSES = MAIL_ACTIVE_STATUSES | {"done", "failed"}
CACHE_TTL_SECONDS = 3.0
TRANSCRIPT_TAIL_BYTES = 512 * 1024
TRANSCRIPT_BLOCK_BYTES = 256 * 1024
TRANSCRIPT_SCAN_BYTES = 8 * 1024 * 1024
TRANSCRIPT_PAGE_LIMIT = 50
TALK_WAIT_INTERVAL = 0.2
TALK_WAIT_DEFAULT_TIMEOUT = 25
TALK_WAIT_MAX_TIMEOUT = 30
# A wait is a sleeping thread that stats one file five times a second; it is
# the cheapest request the server has. Its budget is sized so that every
# open talk screen (phone and web, several per seat while a phone re-opens
# one) is watched, and the ordinary-request budget below is what is left
# over once the whole watcher budget is in use.
TALK_WAIT_PER_SESSION = 4
TALK_WAIT_GLOBAL = 48
#: Told to a caller the watcher pool cannot take, as a jittered "come back in"
#: so refused phones do not return in lockstep.
TALK_WAIT_RETRY_AFTER_MS = (1000, 3000)
TRANSCRIPT_CONTINUATION_CURSOR_BASE = 1 << 63
MAX_EVENT_TEXT = 2000
MAX_SEND_TEXT = 4000
MAX_TERMINAL_SEND_TEXT = MAX_SEND_TEXT
TERMINAL_SEND_INTERVAL_SECONDS = 1.0
CODEX_READY_STABILITY_SECONDS = 2.0
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_BODY_BYTES = 6 * 1024 * 1024
#: A folder listing is drawn as one list on a phone, and the shelf has
#: directories holding thousands of names. The listing stops here and says it
#: was cut, rather than making the reader wait for a list nobody scrolls.
MAX_DIRECTORY_ENTRIES = 1500
FILE_READ_TIMEOUT_SECONDS = 10.0
FILE_READ_WORKERS = 4
FILE_READ_QUEUE = 8
RESERVATION_TTL_SECONDS = 14 * 24 * 60 * 60
RESERVATION_PENDING_TTL_SECONDS = 24 * 60 * 60
RESERVATION_INTERVAL_SECONDS = 10.0
#: The same for a message whose seat is still starting (`_starting`). Ten seconds stood between the seat's first input
#: line and the first message in it, and ten more when that line was still being drawn (2026-12-24).
STARTING_POLL_SECONDS = 1.0
#: How long a request to stop a message waits for an attempt to write it to end. At a seat that starts they follow
#: each other every second, and most of them leave the message waiting.
CANCEL_WAIT_SECONDS = 3.0
RESERVATION_PER_SESSION_COUNT = 20
RESERVATION_GLOBAL_COUNT = 200
RESERVATION_PER_SESSION_BYTES = 64 * 1024
RESERVATION_GLOBAL_BYTES = 512 * 1024
RESERVATION_PATH = STATE_DIR / "reservations.json"
# A Claude seat can take a message well after Enter: start-up and prompt hooks held
# one for 42 s on 2026-12-10, so the 0.5 s screen check called it "text remains" and
# the phone asked for a resend that then sat as a reservation. Such a send is kept
# as "delivering" and confirmed from the transcript instead of being failed.
SEND_CONFIRM_POLL_SECONDS = 2.0
SEND_CONFIRM_ENTER_AFTER_SECONDS = 90.0
SEND_CONFIRM_LIMIT_SECONDS = 180.0
SEND_CONFIRM_READ_LIMIT = 8 * 1024 * 1024
#: deliver_to_tab results that come after mycmux confirmed the write and Enter,
#: when only the screen read after it was inconclusive. A refused or unconfirmed
#: write ("enter delivery was not confirmed", "bridgeUnavailable") still fails at
#: once, so the phone can resend.
#: deliver_to_tab's answer to a write mycmux turned away before its first byte (_refused_unwritten).
GUARD_STALE_DELIVERY = "guarded write was stale"
#: Fresh reads and writes after a stale refusal, before the message is kept for the worker.
SEND_STALE_RETRIES = 2
SEND_STALE_RETRY_PAUSE_SECONDS = 0.3
#: No other try is begun after this long: the phone waits for the answer, the web page eight seconds.
SEND_STALE_SECONDS = 4.0
#: deliver_to_tab's answer when the message is in the line and its Enter was turned away, over and over or with the
#: line out of sight. None was written yet, so _confirm_outcome need not wait to press it.
ENTER_TURNED_AWAY = "enter was turned away"
SEND_CONFIRM_REASONS = frozenset({
    "sent text remains in the input prompt", "current input line was not identified",
    "screen delivery check did not complete", ENTER_TURNED_AWAY,
})
HTTP_HEADER_TIMEOUT_SECONDS = 8.0
HTTP_BODY_TIMEOUT_SECONDS = 10.0
#: Watchers plus ordinary requests. The watcher pool (TALK_WAIT_GLOBAL) is
#: refused before this limit is, so a saturated pool still leaves this many
#: slots for the home screen and sends.
HTTP_ORDINARY_CONCURRENT = 48
HTTP_MAX_CONCURRENT = TALK_WAIT_GLOBAL + HTTP_ORDINARY_CONCURRENT
#: One line per request: when, what, how long, how big, which kind of client.
#: Never the query string or the body.
ACCESS_LOG_PATH = STATE_DIR / "access.jsonl"
ACCESS_LOG_MAX_BYTES = 5 * 1024 * 1024
#: The phone's own measurements, one event per line, same rotation.
METRICS_LOG_PATH = STATE_DIR / "metrics.jsonl"
METRICS_LOG_MAX_BYTES = 5 * 1024 * 1024
METRICS_MAX_BODY_BYTES = 64 * 1024
METRICS_MAX_EVENTS = 500
METRICS_MAX_STRING = 200
METRICS_MAX_SESSION = 16
METRICS_NETWORKS = frozenset({"wifi", "cellular", "unknown"})
PAD_MAX_SOCKETS = 2
PAD_SOCKET_PATH = "/pocket/api/pad/socket"
PAD_SOCKET_READ_TIMEOUT = 20.0
PAD_PONG_DEADLINE = 45.0
PAD_SOCKET_MAX_SECONDS = 1800.0
PAD_STATUS_INTERVAL_SECONDS = 1.0
PAD_TOKEN_HEADER = "X-Pocket-Pad"


# --- Per-request timing and the phone's own measurements ---------------------
# Until now the only record of how the server
# behaved was the send log, so a slow home screen or a saturated watcher pool
# could only be guessed at from the phone's side. One line per request, and a
# place for the phone to put its own timings, make the next "it feels slow"
# answerable from the files.

class AsyncRotatingLogs:
    """One bounded writer for access and metrics; producers never do file I/O."""

    def __init__(self, capacity: int = 10000) -> None:
        self._queue: queue.Queue[tuple[Path, str, int]] = queue.Queue(maxsize=capacity)
        self._lock = threading.Lock()
        self._closing = False
        self.dropped = 0
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="pocket-rotating-logs")
        self._thread.start()

    def enqueue(self, path: Path, text: str, max_bytes: int) -> None:
        if not text:
            return
        with self._lock:
            if self._closing:
                self.dropped += 1
                return
            try:
                self._queue.put_nowait((path, text, max_bytes))
            except queue.Full:
                self.dropped += 1

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait for all entries already queued (used by tests and shutdown)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.005)
        return self._queue.unfinished_tasks == 0

    def close(self, timeout: float = 2.0) -> bool:
        with self._lock:
            self._closing = True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    def _run(self) -> None:
        handles: dict[Path, tuple[Any, int]] = {}
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.05)
                except queue.Empty:
                    with self._lock:
                        if self._closing:
                            break
                    continue
                try:
                    path, text, max_bytes = item
                    try:
                        self._write(handles, path, text, max_bytes)
                    except OSError:
                        current = handles.pop(path, None)
                        if current is not None:
                            current[0].close()
                finally:
                    self._queue.task_done()
        finally:
            for handle, _ in handles.values():
                try:
                    handle.close()
                except OSError:
                    pass

    def _write(self, handles: dict[Path, tuple[Any, int]], path: Path,
               text: str, max_bytes: int) -> None:
        current = handles.get(path)
        if current is None:
            path.parent.mkdir(parents=True, exist_ok=True)
            size = path.stat().st_size if path.exists() else 0
            if size >= max_bytes:
                os.replace(path, path.with_name(path.name + ".1"))
                size = 0
            handle = path.open("a", encoding="utf-8", newline="\n")
            handles[path] = (handle, size)
        else:
            handle, size = current
        chunk = []
        for line in text.splitlines(keepends=True):
            if size >= max_bytes:
                if chunk:
                    handle.write("".join(chunk))
                    handle.flush()
                    chunk.clear()
                handle.close()
                os.replace(path, path.with_name(path.name + ".1"))
                handle = path.open("a", encoding="utf-8", newline="\n")
                size = 0
                handles[path] = (handle, size)
            chunk.append(line)
            size += len(line.encode("utf-8"))
        if chunk:
            handle.write("".join(chunk))
            handle.flush()
        handles[path] = (handle, size)


_STANDALONE_LOG_WRITER: AsyncRotatingLogs | None = None
_STANDALONE_LOG_WRITER_LOCK = threading.Lock()


def _log_writer(writer: AsyncRotatingLogs | None) -> AsyncRotatingLogs:
    if writer is not None:
        return writer
    global _STANDALONE_LOG_WRITER
    with _STANDALONE_LOG_WRITER_LOCK:
        if _STANDALONE_LOG_WRITER is None:
            _STANDALONE_LOG_WRITER = AsyncRotatingLogs()
        return _STANDALONE_LOG_WRITER


#: Every word that appears as a fixed segment of an API path. A segment that
#: is not one of these is an identifier and is written as ``{id}``.
_ACCESS_ROUTE_WORDS = frozenset({
    "pocket", "api", "health", "quota", "login", "switch", "file", "meta",
    "lines", "overview", "session", "build", "launch", "launches", "agents",
    "research", "resume", "mail", "hidden", "hide", "draft", "jobs", "revise",
    "send", "reservations", "term", "ws", "talk", "tab", "ask", "wait", "key",
    "close", "pad", "input", "socket", "status", "pair", "upload", "stream", "fault",
    "hermes", "threads", "thread", "hub", "docs", "prefs", "metrics", "desk", "image",
})


def access_route(path: str) -> str:
    """The path with every identifier replaced by ``{id}``; static files are
    one bucket, since their names carry nothing worth timing apart."""
    if not path.startswith("/pocket/api/"):
        return "static"
    parts = path.split("/")
    return "/".join(
        part if part in _ACCESS_ROUTE_WORDS or part == "" else "{id}"
        for part in parts
    )


def access_client(user_agent: str) -> str:
    if user_agent.startswith("PocketIOS/"):
        return "native"
    if "Mozilla/" in user_agent:
        return "pwa"
    return "other"


def is_relay_poll(user_agent: str) -> bool:
    return user_agent.startswith("Python-urllib/")


def record_access(method: str, route: str, status: int | None, ms: float,
                  size: int, client: str, seat: str | None = None,
                  writer: AsyncRotatingLogs | None = None,
                  reject: str | None = None) -> None:
    entry = {
        "t": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "method": method, "route": route, "status": status,
        "ms": round(ms, 1), "bytes": size, "client": client,
    }
    if seat is not None:
        entry["seat"] = seat
    if reject is not None:
        entry["reject"] = reject
    line = json.dumps(entry, ensure_ascii=True, separators=(",", ":"))
    _log_writer(writer).enqueue(ACCESS_LOG_PATH, line + "\n", ACCESS_LOG_MAX_BYTES)


def _metrics_string(value: Any, limit: int = METRICS_MAX_STRING) -> str | None:
    if not isinstance(value, str) or len(value) > limit:
        return None
    return value


def _metrics_extra_ok(value: Any, depth: int = 0) -> bool:
    """Only scalars, short strings, and small nested shapes; never a body."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return not isinstance(value, float) or math.isfinite(value)
    if isinstance(value, str):
        return len(value) <= METRICS_MAX_STRING
    if depth >= 3:
        return False
    if isinstance(value, list):
        return len(value) <= 50 and all(_metrics_extra_ok(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return (len(value) <= 50 and all(
            isinstance(key, str) and len(key) <= METRICS_MAX_STRING
            and _metrics_extra_ok(item, depth + 1) for key, item in value.items()))
    return False


def validate_metrics_payload(payload: Any) -> list[dict[str, Any]]:
    """The events to write, each already carrying the batch's build, device and
    network. Raises ValueError with a controlled reason for anything else."""
    if not isinstance(payload, dict):
        raise ValueError("metricsInvalid")
    build = _metrics_string(payload.get("build"))
    device = _metrics_string(payload.get("device"))
    network = payload.get("network")
    events = payload.get("events")
    if (build is None or device is None or network not in METRICS_NETWORKS
            or not isinstance(events, list)):
        raise ValueError("metricsInvalid")
    if len(events) > METRICS_MAX_EVENTS:
        raise ValueError("metricsTooMany")
    rows = []
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("metricsInvalid")
        stamp = _metrics_string(event.get("t"))
        kind = _metrics_string(event.get("kind"))
        duration = event.get("ms")
        if (stamp is None or kind is None or isinstance(duration, bool)
                or not isinstance(duration, (int, float)) or not math.isfinite(duration)):
            raise ValueError("metricsInvalid")
        try:
            datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("metricsInvalid") from None
        row = {"t": stamp, "kind": kind, "ms": duration}
        if "session" in event and event["session"] is not None:
            session = _metrics_string(event["session"], METRICS_MAX_SESSION)
            if session is None:
                raise ValueError("metricsInvalid")
            row["session"] = session
        if "extra" in event and event["extra"] is not None:
            extra = event["extra"]
            if not isinstance(extra, dict) or not _metrics_extra_ok(extra):
                raise ValueError("metricsInvalid")
            row["extra"] = extra
        rows.append({"build": build, "device": device, "network": network, **row})
    return rows


def record_metrics(rows: list[dict[str, Any]], client: str,
                   writer: AsyncRotatingLogs | None = None) -> int:
    received = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    text = "".join(json.dumps({"received": received, "client": client, **row},
                              ensure_ascii=True, separators=(",", ":")) + "\n"
                   for row in rows)
    _log_writer(writer).enqueue(METRICS_LOG_PATH, text, METRICS_LOG_MAX_BYTES)
    return len(rows)


class SingleFlight:
    """Run one computation per key at a time; concurrent callers of the same
    key wait for the running one and receive its result (or its exception).

    On 2026-09-15 twenty-six overlapping home-screen refreshes each re-read
    the tail of every live transcript and the server answered nothing for 25
    minutes. Under this, the twenty-six become one read.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[Any, Future] = {}

    def run(self, key: Any, operation: Callable[[], Any]) -> Any:
        with self._lock:
            future = self._inflight.get(key)
            leader = future is None
            if leader:
                future = Future()
                self._inflight[key] = future
        if not leader:
            return future.result()
        try:
            value = operation()
        except BaseException as exc:
            future.set_exception(exc)
            raise
        else:
            future.set_result(value)
            return value
        finally:
            with self._lock:
                if self._inflight.get(key) is future:
                    del self._inflight[key]

    def discard_listings(self, owner_id: int) -> None:
        """Detach old reads; existing waiters finish, new callers read again."""
        with self._lock:
            for key in list(self._inflight):
                if (isinstance(key, tuple) and len(key) >= 2
                        and key[0] in {"overview", "lines", "listing"} and key[1] == owner_id):
                    del self._inflight[key]


SINGLE_FLIGHT = SingleFlight()


class _RecvReader:
    """Socket reader for WebSocket frames. makefile() + timeout is unsupported."""

    def __init__(self, sock: socket.socket, leftover: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(leftover)

    def read(self, n: int) -> bytes:
        if n <= 0:
            return b""
        while len(self._buf) < n:
            try:
                chunk = self._sock.recv(n - len(self._buf))
            except TimeoutError:
                raise
            except OSError as exc:
                winerror = getattr(exc, "winerror", None)
                if exc.errno in (errno.ETIMEDOUT, errno.EWOULDBLOCK, errno.EAGAIN) or winerror in (
                    10035,
                    10060,
                ):
                    raise TimeoutError from exc
                raise
            if not chunk:
                break
            self._buf.extend(chunk)
        payload = bytes(self._buf[:n])
        del self._buf[:n]
        return payload


BRIDGE_MAX_CONCURRENT = 4
LAUNCH_DUPLICATE_SECONDS = 5.0
LAUNCH_LEDGER_LIMIT = 100
LAUNCH_CWD_ROOT = MACHINE["launchCwdRoot"]
LAUNCH_KINDS = frozenset(("claude", "codex", "agy", "shell"))

# Where a launch lands inside its pane. "front" asks mycmux to make the new tab
# that pane's active one and says the request is the operator's own tap, so it is
# honoured in the workspace on screen too; a workspace the operator is not
# looking at still only gets its tab marked. mycmux answers with
# activationApplied either way, so the phone can say what actually happened
# instead of guessing.
LAUNCH_PLACEMENTS = ("front", "behind")
DEFAULT_LAUNCH_PLACEMENT = "front"

# Mirrors sanitizeLaunchSpecValue in src/lib/agentCatalog.ts and sanitized_model
# in src-tauri/src/ai/mod.rs: the first character must be alphanumeric so the
# value can never be read as a second flag by the CLI it is handed to.
LAUNCH_SPEC_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")

# The launcher menu, mirrored from src/lib/agentCatalog.ts so the phone offers
# exactly what the desktop launcher offers. tests/test_launch_catalog.py reads
# that file and fails when the two drift; it is the same guard the mycmux repo
# puts between its catalog and its two launcher scripts.
#
# "cli" is the executable the launcher ends up running, and its absence is what
# says a row takes no model or effort flags at all (hermes picks its own with
# `hermes model`). "agentKind" is the session identity mycmux tracks, absent for
# CLIs it does not track.
_CLAUDE_MODELS = (
    ("fable", "Fable (flagship)"),
    ("opus", "Opus"),
    ("sonnet", "Sonnet"),
    ("haiku", "Haiku"),
)
_CODEX_MODELS = (
    ("gpt-6.3-astra", "Astra (6.3 flagship)"),
    ("gpt-6.2-sol", "Sol (6.2)"),
    ("gpt-6.2-astra", "Astra (6.2)"),
    ("gpt-6.1-terra", "Terra (6.1)"),
    ("gpt-6-astra", "Astra (6, legacy)"),
    ("gpt-5.6-sol", "Sol (5.6 fallback)"),
    ("gpt-5.6-terra", "Terra (5.6 standard)"),
    ("gpt-5.6-luna", "Luna (5.6 light)"),
)
_AGY_MODELS = (
    ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
)
_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
_SHORT_EFFORTS = ("low", "medium", "high")

LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "target": "claude", "label": "Claude Code", "cli": "claude",
        "agentKind": "claude", "models": _CLAUDE_MODELS, "efforts": _CLAUDE_EFFORTS,
        # 2026-09-16: Opus at max effort is the standing default for a seat
        # started from the phone. Fable is selectable, never preselected.
        "defaultModel": "opus", "defaultEffort": "max",
    },
    {
        "target": "codex", "label": "Codex", "cli": "codex",
        "agentKind": "codex", "models": _CODEX_MODELS, "efforts": _CODEX_EFFORTS,
    },
    {
        "target": "claude-codex", "label": "claude-codex",
        "cli": "claude-codex", "agentKind": "claude-codex",
        "models": _CODEX_MODELS, "efforts": _CLAUDE_EFFORTS,
    },
    {
        "target": "grok", "label": "Grok Build", "cli": "grok", "agentKind": "grok",
        # grok takes `-m <MODEL>` but publishes no id list, so the field is free
        # text rather than a menu.
        "models": (), "efforts": _SHORT_EFFORTS,
    },
    {
        "target": "agy", "label": "Antigravity (agy)", "cli": "agy",
        "models": _AGY_MODELS, "efforts": _CLAUDE_EFFORTS,
    },
    {
        "target": "hermes", "label": "Hermes",
        "models": (), "efforts": (),
    },
    {"target": "omp", "label": "Oh My Pi", "models": (), "efforts": ()},
)

# The bare shell is not a catalog row: it skips the launcher entirely and is
# started by argv, which is the one place argv is the honest answer.
SHELL_TARGET = "shell"
LAUNCH_TARGETS = frozenset(
    [SHELL_TARGET] + [entry["target"] for entry in LAUNCH_AGENTS]
)


#: Rows whose models the CLI itself can name; the kinds are SeatSpecService's.
LAUNCH_LIST_KINDS = {"codex": "codex", "claude-codex": "claude-codex", "agy": "antigravity"}


def launch_agent_entry(target: str) -> dict[str, Any] | None:
    return next((entry for entry in LAUNCH_AGENTS if entry["target"] == target), None)


def launch_agent_rows(seats: "SeatSpecService | None" = None) -> list[dict[str, Any]]:
    """The menu as the phone reads it, models and efforts spelled out.

    `seats` gives the models a CLI offers today, each with its own efforts, and what it starts
    on when the phone picks nothing ("pcDefault"). The table above stands in where it has none:
    it follows mycmux's menu, and lags behind the CLIs.
    """
    rows: list[dict[str, Any]] = [
        {
            "target": SHELL_TARGET,
            "label": "Shell",
            "models": [],
            "efforts": [],
            # Spelled out rather than left off: every row answers the same
            # questions, so a client never has to know which keys a shell row
            # happens to omit.
            "acceptsSpec": False,
            "tracksSession": False,
            "keepsFirstMessage": False,
        }
    ]
    for entry in LAUNCH_AGENTS:
        kind = LAUNCH_LIST_KINDS.get(entry["target"])
        models = seats.models(kind, wait=False) if seats is not None and kind else []
        offered = seat_spec.offered(models)
        pc_default = seats.pc_default(kind, models) if models else None
        rows.append(
            {
                "target": entry["target"],
                "label": entry["label"],
                "models": [
                    {"value": row.pop("id"), **row} for row in offered
                ] or [
                    # Every name mycmux lists for agy has its effort in it, so none goes beside it.
                    {"value": value, "label": label, **({"efforts": []} if entry["target"] == "agy" else {})}
                    for value, label in entry["models"]
                ],
                "efforts": (seat_spec.ordered(effort for row in offered for effort in row["efforts"])
                            or list(entry["efforts"])),
                # A row with no cli takes no model / effort flags anywhere in the
                # chain, so the phone must not offer the free-text field either.
                "acceptsSpec": "cli" in entry,
                # Only these end up with a Claude session id a talk screen can
                # open; the rest launch and are read as terminals.
                "tracksSession": entry.get("agentKind") == "claude",
                # A message to the new seat can be handed over at once (POST /launch/reservations), so the
                # phone may open its talk while the PC still starts it.
                "keepsFirstMessage": entry["target"] in {"claude", "claude-codex"} | TERMINAL_TALK_AGENTS,
                **(
                    {"defaultModel": entry["defaultModel"]}
                    if "defaultModel" in entry
                    else {}
                ),
                **(
                    {"defaultEffort": entry["defaultEffort"]}
                    if "defaultEffort" in entry
                    else {}
                ),
                **({"pcDefault": pc_default} if pc_default else {}),
            }
        )
    return rows
RESEARCH_DEPTHS = frozenset(("quick", "recent", "deep", "ultra"))
RESEARCH_ARCHIVE_CHOICES = frozenset(("none", "drive", "downloads"))
RESEARCH_ACTIVE_STATUSES = frozenset(("queued", "running", "awaiting"))
RESEARCH_STATUSES = RESEARCH_ACTIVE_STATUSES | frozenset(
    ("done", "failed", "canceled")
)
RESEARCH_JOB_ID_RE = re.compile(r"^r\d{6}-[0-9a-f]{6}$")
LAUNCH_PRESETS = tuple(MACHINE["launchPresets"])
PUBLIC_ORIGIN = MACHINE["publicOrigin"]
CSRF_HEADER = "X-Pocket-CSRF"
LOCAL_LOG_PATH = STATE_DIR / "pocket-security.log"
SERVER_ERRORS_LOG_PATH = STATE_DIR / "server_errors.log"
#: Each time a phone /model or /effort was kept from becoming the PC default.
CLAUDE_DEFAULT_GUARD_LOG_PATH = STATE_DIR / "claude_default_guard.jsonl"
SERVER_ERRORS_LOG_MAX_BYTES = 256 * 1024
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SYSTEM_REMINDER_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>", re.DOTALL | re.IGNORECASE
)
COMMAND_PREFIX_RE = re.compile(
    r"^\s*<(?:command-name|command-message|local-command[^>]*)>", re.IGNORECASE
)
PROMPT_LINE_RE = re.compile(
    r"^\s*(?:\u276f|PS\s+[^>\r\n]*>|[A-Za-z]:\\[^>\r\n]*>|[$#>])"
)
CLAUDE_PROMPT_LINE_RE = re.compile(r"^\s*\u276f")
SHELL_PROMPT_LINE_RE = re.compile(
    r"^\s*(?:PS\s+[^>\r\n]*>|[A-Za-z]:\\[^>\r\n]*>|[$#>])\s*$"
)
#: The same prompts with a command typed after them.
SHELL_ROW_RE = re.compile(r"^\s*(?:PS\s+[^>\r\n]*>|[A-Za-z]:\\[^>\r\n]*>|[$#>](?:\s|$))")
#: U+00BB is the prompt Codex 0.177 draws at ultra effort (captured 2026-12-20).
CODEX_PROMPT_LINE_RE = re.compile(
    r"^\s*[\u203a\u00bb](?:\s|$)"
)
# Exact empty-prompt text observed on Codex 0.154.0.
CODEX_EMPTY_PROMPT_TEXT = "Ask Codex to do anything"
CODEX_STATUS_BAR_LINE_RE = re.compile(
    r"^\s*Context\s",
    re.IGNORECASE,
)
CODEX_STATUS_STATES = frozenset(
    {"Ready", "Starting", "Working", "Waiting", "Thinking"}
)
CODEX_SPINNER_LINE_RE = re.compile(
    r"^\s*\u2022\s+Working\s+\(",
    re.IGNORECASE,
)
CLAUDE_BUSY_SCREEN_RE = re.compile(
    r"\besc to interrupt\b"
    r"|(?:^|\s)Working\s*\(\d+[hms]"
    r"|^[\u2736\u273b\u273d\u2722]\s+.+(?:\u2026|\.\.\.).*\(\d+[hms]"
    r"|\bRunning\s+\d+\s+(?:shell\s+)?commands?\b",
    re.IGNORECASE | re.MULTILINE,
)
TUI_SEPARATOR_LINE_RE = re.compile(
    r"^\s*(?P<rule>[\u2500\u2501\u2504\u2505\u2508\u2509\u254c\u254d\u2550])"
    r"(?P=rule){2,}"
)
TUI_MODE_LINE_RE = re.compile(
    r"^\s*--\s+(?:INSERT|NORMAL)\s+--",
    re.IGNORECASE,
)
CLAUDE_PROMPT_FOLLOWING_LINE_RES = (
    TUI_SEPARATOR_LINE_RE,
)
CODEX_PROMPT_FOLLOWING_LINE_RES = (
    CODEX_STATUS_BAR_LINE_RE,
    CODEX_SPINNER_LINE_RE,
    TUI_MODE_LINE_RE,
    TUI_SEPARATOR_LINE_RE,
)
TUI_SCREEN_SCAN_LIMIT = 8
ALLOWED_FILE_ROOTS = tuple(MACHINE["allowedFileRoots"])
HUB_PUBLIC_ORIGIN = MACHINE["hubOrigin"]
HUB_MIRROR_ROOT = Path(
    os.environ.get("POCKET_HUB_MIRROR")
    or (
        str(Path.home() / "AppData" / "Local" / "AIHtmlHubMirror")
        if os.name == "nt"
        else str(Path.home() / ".hermes" / "html-hub-mirror")
    )
)
_HUB_INDEX_CACHE: dict[str, Any] = {"mtime": None, "by_name": None}
DENIED_FILE_ROOTS = tuple(
    # Both, because --state-dir moves the live state without making the folder
    # beside server.py (which may still hold an older copy) readable.
    dict.fromkeys((STATE_DIR, ROOT / "_state", ROOT / "_dispatch"))
)
#: Content types for the PWA's own assets. The stdlib mimetypes database is
#: seeded from the host (macOS answers "text/javascript" for .js where Windows
#: answers "application/javascript"), and the page must not be served
#: differently depending on which machine is hosting it.
STATIC_MIME_TYPES = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "application/javascript",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webmanifest": "application/manifest+json",
}
TEXT_FILE_SUFFIXES = {
    ".md",
    ".txt",
    ".log",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".csv",
    ".py",
    ".ps1",
    ".psm1",
    ".js",
    ".mjs",
    ".ts",
    ".tsx",
    ".sh",
    ".bat",
    ".cmd",
    ".toml",
    ".ini",
    ".cfg",
    ".xml",
    ".xsd",
    ".tsv",
    ".css",
    ".swift",
    ".sql",
    ".j2",
    ".tmpl",
    ".err",
}
FILE_MIME_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/plain",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".json": "text/plain",
    ".jsonl": "text/plain",
    ".yaml": "text/plain",
    ".yml": "text/plain",
    ".csv": "text/plain",
    ".py": "text/plain",
    ".ps1": "text/plain",
    ".psm1": "text/plain",
    ".js": "text/plain",
    ".mjs": "text/plain",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".sh": "text/plain",
    ".bat": "text/plain",
    ".cmd": "text/plain",
    ".toml": "text/plain",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".xml": "text/plain",
    ".xsd": "text/plain",
    ".tsv": "text/plain",
    ".css": "text/plain",
    ".swift": "text/plain",
    ".sql": "text/plain",
    ".j2": "text/plain",
    ".tmpl": "text/plain",
    ".err": "text/plain",
    ".pdf": "application/pdf",
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}
ACTIVE_CONTENT_MIME_TYPES = {
    "application/javascript",
    "application/xhtml+xml",
    "application/xml",
    "image/svg+xml",
    "text/html",
    "text/javascript",
    "text/xml",
}
DENIED_FILE_SEGMENT_PATTERNS = (
    ".env*",
    "*credentials*",
    "*token*",
    "*secret*",
    "*creds*",
    "hosts.yml",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "*.pem",
    "*.key",
    "*.ppk",
    "*.p12",
    "*.pfx",
    "*.p8",
    ".pocket-push",
    ".ssh",
    ".gnupg",
    "_state",
    ".git",
    "auth.json",
    "cookies*",
)

_PROCESS_LOCKS: set[str] = set()
_PROCESS_LOCKS_GUARD = threading.Lock()
BRIDGE_SEMAPHORE = threading.BoundedSemaphore(BRIDGE_MAX_CONCURRENT)
_SERVER_ERROR_LOG_LOCK = threading.Lock()


def _redact_diagnostic(value: str) -> str:
    cleaned = value.replace("\r", " ").replace("\n", " ")[:1000]
    return re.sub(
        r"(?i)(token|secret|password|authorization)(\s*[:=]\s*)\S+",
        r"\1\2[redacted]",
        cleaned,
    )


def _log_local(category: str, detail: str, request_id: str) -> None:
    try:
        LOCAL_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOCAL_LOG_PATH.exists() and LOCAL_LOG_PATH.stat().st_size >= 256 * 1024:
            return
        entry = {
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "category": category,
            "requestId": request_id,
            "detail": _redact_diagnostic(detail),
        }
        with LOCAL_LOG_PATH.open("a", encoding="ascii", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=True) + "\n")
    except OSError:
        return


def _log_server_error(summary: str) -> None:
    try:
        SERVER_ERRORS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _SERVER_ERROR_LOG_LOCK:
            timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            detail = json.dumps(_redact_diagnostic(summary), ensure_ascii=True)
            with SERVER_ERRORS_LOG_PATH.open("a", encoding="ascii", newline="\n") as handle:
                handle.write(f"{timestamp} {detail}\n")
            if SERVER_ERRORS_LOG_PATH.stat().st_size <= SERVER_ERRORS_LOG_MAX_BYTES:
                return
            payload = SERVER_ERRORS_LOG_PATH.read_bytes()
            retained = payload[len(payload) // 2 :]
            newline_index = retained.find(b"\n")
            if newline_index >= 0:
                retained = retained[newline_index + 1 :]
            temp_path = SERVER_ERRORS_LOG_PATH.with_name(
                f"{SERVER_ERRORS_LOG_PATH.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                temp_path.write_bytes(retained)
                os.replace(temp_path, SERVER_ERRORS_LOG_PATH)
            finally:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except (OSError, UnicodeError):
        return


class MachineFileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = None
        self._key = os.fspath(path.resolve()).casefold()
        with _PROCESS_LOCKS_GUARD:
            if self._key in _PROCESS_LOCKS:
                raise RuntimeError("state directory is already in use")
            _PROCESS_LOCKS.add(self._key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open("a+b")
            self._handle.seek(0, os.SEEK_END)
            if self._handle.tell() == 0:
                self._handle.write(b"0")
                self._handle.flush()
            self._handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError) as exc:
            self.close()
            raise RuntimeError("state directory is already in use") from exc

    def close(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except (OSError, ImportError):
                pass
            handle.close()
        with _PROCESS_LOCKS_GUARD:
            _PROCESS_LOCKS.discard(self._key)


class AllowedLogins:
    """A missing, removed or malformed allowlist grants no additional access.

    Values are casefolded on the way in, and every comparison against them is
    casefolded too: mycmux only trims what the operator typed, so a login that
    differs by case lined up in the list and never matched a request.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._stamp = None
        self._logins: frozenset[str] = frozenset()

    def get(self) -> frozenset[str]:
        with self._lock:
            try:
                info = self.path.stat()
                stamp = (info.st_mtime_ns, info.st_size)
                if stamp == self._stamp:
                    return self._logins
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                values = stored.get("logins") if isinstance(stored, dict) else None
                self._logins = frozenset(
                    value.casefold()
                    for value in values if isinstance(value, str) and value
                ) if isinstance(values, list) else frozenset()
                self._stamp = stamp
            except (OSError, UnicodeError, ValueError):
                self._logins = frozenset()
                self._stamp = None
            return self._logins


class DeviceStore:
    """Bounded observations, owned by one server and flushed at most every 30s."""

    def __init__(self, path: Path, monotonic=None) -> None:
        self.path = path
        self.monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._machine_lock = MachineFileLock(path.parent / f".{path.name}.lock")
        self._timer: threading.Timer | None = None
        self._closed = False
        self._dirty = False
        self._written: float | None = None
        self._disabled = False
        self._rows: dict[str, dict[str, Any]] = {}
        try:
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                stored = {}
            if not isinstance(stored, dict) or any(
                self.device_id(key) is None or not isinstance(row, dict)
                or not isinstance(row.get("lastSeen"), str)
                or _parse_timestamp(row["lastSeen"]) is None
                for key, row in stored.items()
            ):
                raise ValueError("invalid devices state")
            self._rows = dict(sorted(
                stored.items(), key=lambda item: _parse_timestamp(item[1]["lastSeen"])
            )[-100:])
        except (ValueError, UnicodeError) as exc:
            # Device observations are optional. Keep the corrupt bytes and the
            # machine lock, but never replace them with an empty/new device file.
            self._disabled = True
            quarantine = path.with_name(
                path.name + ".corrupt-"
                + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                + "-" + uuid.uuid4().hex
            )
            try:
                path.rename(quarantine)
                preservation = "preserved as " + quarantine.name
            except OSError as preserve_error:
                # A read-only directory must still leave the original untouched.
                preservation = "original retained; rename failed: " + type(preserve_error).__name__
            _log_server_error(
                "device recording disabled: " + type(exc).__name__ + "; " + preservation
            )
        except BaseException:
            self._machine_lock.close()
            raise

    @staticmethod
    def device_id(value: str | None) -> str | None:
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value
        ):
            return None
        return str(uuid.UUID(value))

    def record(self, device: str, login: str | None, agent: str, forwarded: str) -> None:
        key = self.device_id(device)
        if key is None:
            return
        with self._lock:
            if self._closed or self._disabled:
                return
            self._rows.pop(key, None)
            self._rows[key] = {
                "login": login, "lastSeen": _utc_now(),
                "userAgent": agent, "forwardedFor": forwarded,
            }
            while len(self._rows) > 100:
                del self._rows[next(iter(self._rows))]
            self._dirty = True
            self._flush_locked()

    def list_devices(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(row) for key, row in self._rows.items()}

    def _flush_locked(self) -> None:
        if self._closed or self._disabled or not self._dirty:
            return
        now = self.monotonic()
        remaining = 0 if self._written is None else 30 - (now - self._written)
        if remaining > 0:
            self._schedule_locked(remaining)
            return
        temporary = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(self._rows, ensure_ascii=True, indent=2) + "\n",
                encoding="utf-8", newline="\n",
            )
            os.replace(temporary, self.path)
            self._dirty = False
        except OSError as exc:
            _log_server_error("device record write failed: " + type(exc).__name__)
            self._schedule_locked(30)
        finally:
            self._written = self.monotonic()
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _schedule_locked(self, delay: float) -> None:
        if self._timer is None:
            self._timer = threading.Timer(delay, self._flush_due)
            self._timer.daemon = True
            self._timer.start()

    def _flush_due(self) -> None:
        with self._lock:
            self._timer = None
            self._flush_locked()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._machine_lock.close()


class BoundedExecutor:
    def __init__(self, max_workers: int, max_queue: int) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="pocket-file",
        )
        self._slots = threading.BoundedSemaphore(max_workers + max_queue)

    def submit(self, operation: Callable[[], Any]) -> Future[Any]:
        if not self._slots.acquire(blocking=False):
            raise FileAccessError(503, "fileBusy")
        try:
            future = self._executor.submit(operation)
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _future: self._slots.release())
        return future

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)


FILE_EXECUTOR = BoundedExecutor(FILE_READ_WORKERS, FILE_READ_QUEUE)


class BridgeError(RuntimeError):
    def __init__(self, code: str = "bridgeUnavailable", diagnostic: str = "") -> None:
        self.detail = code
        self.diagnostic = diagnostic
        public_codes = {
            "bridgeBusy",
            "bridgeUnavailable",
            "lastTabRefused",
            "tabNeedsConfirmation",
            "paneChanged",
            "paneCloseUnverified",
            "paneNotClosed",
            "renameFailed",
            "sessionNotAllowed",
            "sessionStateUnavailable",
            "codexRolloutUnavailable",
            "workspaceNotFound",
        }
        self.code = code if code in public_codes else "bridgeUnavailable"
        super().__init__(self.code)


class FileAccessError(RuntimeError):
    def __init__(self, status: int, code: str, **details: Any) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.details = details


class MailError(RuntimeError):
    def __init__(
        self,
        status: int,
        reason: str,
        check_findings: list[str] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.check_findings = check_findings or []


class ReservationError(RuntimeError):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


class CodexConversationChanged(BridgeError):
    """The tab's Codex is in another conversation than the one a message was kept for."""

    def __init__(self):
        super().__init__("sessionNotAllowed")


class AgyConversationChanged(ReservationError):
    def __init__(self, binding, *, agent=None):
        super().__init__(409, "agyConversationChanged")
        fields = (binding.fields() if binding is not None else
                  {"agentSessionId": None, "agentProcess": None, "agent": agent})
        self.body = {"error": self.reason, **fields}


class LaunchError(RuntimeError):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class ResearchError(RuntimeError):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


# Path handling is a trust boundary: everything below decides which files the
# API will hand out. Windows and macOS disagree on separators, drives and long
# names, so the platform-specific parts are isolated here and every caller stays
# the same. On Windows the behaviour is unchanged.
IS_WINDOWS = os.name == "nt"
PATH_FLAVOUR = ntpath if IS_WINDOWS else posixpath


def _long_windows_path(value: str) -> str:
    if not IS_WINDOWS:
        return value
    size = 32768
    buffer = ctypes.create_unicode_buffer(size)
    length = ctypes.windll.kernel32.GetLongPathNameW(value, buffer, size)
    if 0 < length < size:
        return buffer.value
    return value


def _normalized_path(value: str) -> str:
    """Normalize a path the way the host platform reads it.

    On Windows a forward slash is a separator and 8.3 short names have to be
    expanded before anything is compared. On POSIX a backslash is an ordinary
    filename character, so rewriting separators there would silently point at a
    different file.
    """
    if IS_WINDOWS:
        return ntpath.normpath(_long_windows_path(value.replace("/", "\\")))
    return posixpath.normpath(value)


def _path_casefold(value: str) -> str:
    """Fold case for comparisons.

    Windows and the default macOS volume are both case-insensitive. Folding also
    widens the deny list, which is the safe direction. An allow decision never
    rests on this alone: the final check re-reads the path from the opened
    descriptor.
    """
    return ntpath.normcase(value) if IS_WINDOWS else value.casefold()


def _path_is_within(candidate: str, root: str) -> bool:
    candidate_key = _path_casefold(_normalized_path(candidate))
    root_key = _path_casefold(_normalized_path(root))
    try:
        return PATH_FLAVOUR.commonpath((candidate_key, root_key)) == root_key
    except ValueError:
        return False


def _path_segments(value: str) -> list[str]:
    _, tail = PATH_FLAVOUR.splitdrive(value)
    # Both separators are split on regardless of platform. A POSIX filename may
    # legitimately contain a backslash, and splitting on it only ever yields
    # more segments to test against the deny list.
    return [
        segment.lower()
        for segment in re.split(r"[\\/]+", tail)
        if segment not in {"", ".", ".."}
    ]


def _is_uploaded_image_path(value: str) -> bool:
    expected_root = _normalized_path(os.path.join(os.path.realpath(STATE_DIR), "uploads"))
    resolved_root = _normalized_path(os.path.realpath(UPLOAD_ROOT))
    if _path_casefold(resolved_root) != _path_casefold(expected_root):
        return False
    roots = (_normalized_path(os.path.abspath(UPLOAD_ROOT)), resolved_root)
    for root in roots:
        if not _path_is_within(value, root):
            continue
        relative = PATH_FLAVOUR.relpath(_normalized_path(value), root).replace("\\", "/")
        if re.fullmatch(
            r"([0-9]{8})/\1T[0-9]{6}Z-[0-9a-f]{8}\.(?:jpg|png|gif|webp)",
            relative, re.IGNORECASE,
        ):
            return True
    return False


def _path_is_denied(value: str) -> bool:
    uploaded_image = _is_uploaded_image_path(value)
    state_roots = {_path_casefold(_normalized_path(os.path.realpath(root)))
                   for root in (STATE_DIR, ROOT / "_state")}
    if any(
        _path_is_within(value, os.fspath(root.resolve()))
        and not (uploaded_image and _path_casefold(_normalized_path(os.fspath(root.resolve()))) in state_roots)
        for root in DENIED_FILE_ROOTS
    ):
        return True
    segments = _path_segments(value)
    for index, segment in enumerate(segments):
        if uploaded_image and segment == "_state" and index == len(segments) - 4:
            continue
        if any(
            fnmatch.fnmatchcase(segment, pattern)
            for pattern in DENIED_FILE_SEGMENT_PATTERNS
        ):
            return True
    for index in range(len(segments) - 1):
        parent = segments[index]
        child = segments[index + 1]
        if parent == ".codex" and fnmatch.fnmatchcase(child, "auth*"):
            return True
        if parent == ".config" and child == "gws":
            return True
    return False


def _is_unsafe_absolute(normalized: str) -> bool:
    """Reject anything that is not a plain absolute path on this platform.

    Windows additionally rejects UNC shares, the ``\\\\?\\`` prefix and a colon in
    the tail, which would name an alternate data stream. POSIX has no drives,
    no UNC and no streams, so being absolute is the whole requirement there.
    """
    if not PATH_FLAVOUR.isabs(normalized):
        return True
    if not IS_WINDOWS:
        return False
    _, tail = ntpath.splitdrive(normalized)
    return (
        normalized.startswith("\\\\")
        or normalized.startswith("\\\\?\\")
        or ":" in tail
    )


def _roots_on_same_volume(
    normalized: str, roots: Any, *, resolve: bool = True
) -> list[str]:
    """Allowed roots that could possibly contain ``normalized``, normalized.

    Windows compares drive letters so a C: path is never tested against a G:
    root. POSIX has a single tree, so every root stays in play.

    ``resolve`` picks the real path of each root. Both forms are needed because
    macOS reaches the temp tree through a symlink (``/var`` -> ``/private/var``):
    a caller may name either side, and only the resolved form is trustworthy.
    """
    if IS_WINDOWS:
        candidate_drive = ntpath.normcase(ntpath.splitdrive(normalized)[0])
        roots = [
            root
            for root in roots
            if ntpath.normcase(ntpath.splitdrive(os.fspath(root))[0])
            == candidate_drive
        ]
    if resolve:
        return [
            _normalized_path(os.path.realpath(os.fspath(root))) for root in roots
        ]
    return [_normalized_path(os.fspath(root)) for root in roots]


def _within_any_declared_root(normalized: str, roots: Any) -> bool:
    """First-pass root check, before the filesystem is consulted.

    Accepts either spelling of a root, because on macOS a root under ``/var`` is
    the same directory as one under ``/private/var``. This pass only decides
    whether the request is worth resolving; the authoritative check is the one
    that runs afterwards against the resolved roots, and the file is checked
    once more from its open descriptor.
    """
    candidates = _roots_on_same_volume(normalized, roots, resolve=False)
    candidates += _roots_on_same_volume(normalized, roots, resolve=True)
    return any(_path_is_within(normalized, root) for root in candidates)


def resolve_file_path(raw_path: str) -> Path:
    if not raw_path or "\x00" in raw_path:
        raise FileAccessError(400, "fileNotFound")
    normalized = _normalized_path(raw_path)
    if _is_unsafe_absolute(normalized):
        raise FileAccessError(403, "fileDenied")
    if _path_is_denied(normalized):
        raise FileAccessError(403, "fileDenied")
    if not _within_any_declared_root(normalized, ALLOWED_FILE_ROOTS):
        raise FileAccessError(403, "fileDenied")
    resolved = _normalized_path(os.path.realpath(normalized))
    if _path_is_denied(resolved) or (_is_uploaded_image_path(normalized) and not _is_uploaded_image_path(resolved)):
        raise FileAccessError(403, "fileDenied")
    # Authoritative: the resolved path must sit inside a resolved root, so a
    # symlink pointing out of the tree is rejected even though the name looked
    # fine a moment ago.
    if not any(
        _path_is_within(resolved, root)
        for root in _roots_on_same_volume(resolved, ALLOWED_FILE_ROOTS)
    ):
        raise FileAccessError(403, "fileDenied")
    return Path(resolved)


def resolve_launch_cwd(raw_cwd: Any) -> Path:
    if not isinstance(raw_cwd, str) or not raw_cwd or "\x00" in raw_cwd:
        raise LaunchError(400, "launchCwdInvalid")
    normalized = _normalized_path(raw_cwd)
    if _is_unsafe_absolute(normalized):
        raise LaunchError(400, "launchCwdInvalid")
    if not _within_any_declared_root(normalized, (LAUNCH_CWD_ROOT,)):
        raise LaunchError(400, "launchCwdInvalid")
    root = _normalized_path(os.path.realpath(os.fspath(LAUNCH_CWD_ROOT)))
    resolved = _normalized_path(os.path.realpath(normalized))
    if not _path_is_within(resolved, root):
        raise LaunchError(400, "launchCwdInvalid")
    target = Path(resolved)
    try:
        if not target.is_dir():
            raise LaunchError(400, "launchCwdInvalid")
    except OSError as exc:
        raise LaunchError(400, "launchCwdInvalid") from exc
    return target


#: ``F_GETPATH`` from ``<sys/fcntl.h>``. Darwin only; Linux has no equivalent
#: and uses procfs instead.
DARWIN_F_GETPATH = 50
#: ``PATH_MAX`` on Darwin.
DARWIN_PATH_MAX = 1024


def _posix_handle_path(handle: Any) -> str:
    """Real path of an already-open descriptor, without re-opening by name.

    This is the check that survives a symlink or junction being swapped after
    the path was validated, so it must read the descriptor itself. Linux does
    that through procfs; **macOS has no /proc**, and the equivalent is the
    ``F_GETPATH`` fcntl.
    """
    if sys.platform == "darwin":
        import fcntl

        try:
            # fcntl returns the filled buffer; it does not write through the
            # argument, so the result is what has to be read.
            filled = fcntl.fcntl(
                handle.fileno(), DARWIN_F_GETPATH, b"\0" * DARWIN_PATH_MAX
            )
        except OSError as exc:
            raise FileAccessError(403, "fileDenied") from exc
        value = filled.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
        if not value:
            raise FileAccessError(403, "fileDenied")
        return value
    return os.path.realpath(f"/proc/self/fd/{handle.fileno()}")


def _opened_handle_path(handle: Any) -> Path:
    if IS_WINDOWS:
        import msvcrt

        raw_handle = msvcrt.get_osfhandle(handle.fileno())
        flags = 0
        size = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
            ctypes.c_void_p(raw_handle), None, 0, flags
        )
        if size <= 0:
            raise FileAccessError(403, "fileDenied")
        buffer = ctypes.create_unicode_buffer(size + 1)
        written = ctypes.windll.kernel32.GetFinalPathNameByHandleW(
            ctypes.c_void_p(raw_handle), buffer, size + 1, flags
        )
        if written <= 0 or written > size:
            raise FileAccessError(403, "fileDenied")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
    else:
        value = _posix_handle_path(handle)
    resolved = _normalized_path(value)
    requested = _normalized_path(os.fspath(handle.name))
    if _path_is_denied(resolved) or (_is_uploaded_image_path(requested) and not _is_uploaded_image_path(resolved)):
        raise FileAccessError(403, "fileDenied")
    matching_roots = _roots_on_same_volume(resolved, ALLOWED_FILE_ROOTS)
    if not any(_path_is_within(resolved, root) for root in matching_roots):
        raise FileAccessError(403, "fileDenied")
    return Path(resolved)


def file_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".md":
        return "markdown"
    if suffix in TEXT_FILE_SUFFIXES:
        return "text"
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix in {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}:
        return "image"
    if suffix in {".pdf", ".docx", ".xlsx", ".pptx"}:
        return suffix[1:]
    return "binary"


def file_content_type(path: Path) -> str:
    return FILE_MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _reject_directory(target: Path) -> None:
    # Opening a directory raises PermissionError on Windows, which was being
    # reported to the phone as "denied" - so a folder path came back looking
    # like the reader lacked permission to a file they can in fact reach.
    try:
        if target.is_dir():
            raise FileAccessError(400, "fileIsDirectory")
    except OSError:
        return


def _hub_index_by_name() -> dict[str, str]:
    index_path = Path(HUB_MIRROR_ROOT) / "mobile" / "search.json"
    try:
        mtime = index_path.stat().st_mtime
    except OSError:
        return {}
    cached = _HUB_INDEX_CACHE
    if cached["by_name"] is not None and cached["mtime"] == mtime:
        return cached["by_name"]
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    grouped: dict[str, list[str]] = {}
    for entry in entries:
        relative = (entry.get("p") or "").replace("\\", "/")
        if not relative:
            continue
        grouped.setdefault(Path(relative).name, []).append(relative)
    unique = {name: paths[0] for name, paths in grouped.items() if len(paths) == 1}
    cached["mtime"] = mtime
    cached["by_name"] = unique
    return unique


#: encodeURIComponent's unreserved set, as the phone spells it in
#: HubRules.makeHref (pocket-ios Sources/HubRules.swift), minus ``'`` and
#: ``()``. The phone's own inline link scanner (TalkLinks.decorate) ends a
#: link at ``'`` or ``)``, so leaving those two literal - which makeHref does -
#: still cut 1,474 of the 6,299 paths on the real shelf short. ``(`` goes with
#: its partner so that a pair never half-survives.
HUB_PATH_SAFE = "!~*"


def hub_href_path(relative: str) -> str:
    """Percent-encode a shelf path one segment at a time; "/" stays a separator."""
    return "/".join(
        quote(segment, safe=HUB_PATH_SAFE) for segment in relative.split("/")
    )


def hub_public_url(target: Path) -> str | None:
    """Phone-facing hub URL for an HTML file that is already on the shelf."""
    if not HUB_PUBLIC_ORIGIN:
        return None
    try:
        resolved = target.resolve()
    except OSError:
        return None
    try:
        relative = resolved.relative_to(Path(HUB_MIRROR_ROOT).resolve())
    except (ValueError, OSError):
        relative = None
    if relative is not None:
        return f"{HUB_PUBLIC_ORIGIN}/{hub_href_path(relative.as_posix())}"
    if resolved.suffix.lower() not in {".html", ".htm"}:
        return None
    mapped = _hub_index_by_name().get(resolved.name)
    if not mapped:
        return None
    return f"{HUB_PUBLIC_ORIGIN}/{hub_href_path(mapped)}"


def _validate_uploaded_image(handle: Any, target: Path, opened_target: Path) -> None:
    requested_upload = _is_uploaded_image_path(os.fspath(target))
    opened_upload = _is_uploaded_image_path(os.fspath(opened_target))
    if not requested_upload and not opened_upload:
        return
    if not requested_upload or not opened_upload:
        raise FileAccessError(403, "fileDenied")
    file_stat = os.fstat(handle.fileno())
    if file_stat.st_nlink != 1 or file_stat.st_size > upload_service.MAX_UPLOAD_BYTES:
        raise FileAccessError(403, "fileDenied")
    position = handle.tell()
    prefix = handle.read(12)
    handle.seek(position)
    kind = upload_service.detect_image_kind(prefix)
    expected = {".jpg": "jpeg", ".png": "png", ".gif": "gif", ".webp": "webp"}
    if kind is None or kind != expected.get(opened_target.suffix.lower()):
        raise FileAccessError(403, "fileDenied")


def get_file_metadata(raw_path: str) -> dict[str, Any]:
    target = resolve_file_path(raw_path)
    _reject_directory(target)
    try:
        with target.open("rb") as handle:
            opened_target = _opened_handle_path(handle)
            _validate_uploaded_image(handle, target, opened_target)
            file_stat = os.fstat(handle.fileno())
    except FileNotFoundError:
        return {
            "exists": False,
            "size": None,
            "mtime": None,
            "kind": file_kind(target),
        }
    except PermissionError as exc:
        raise FileAccessError(403, "fileDenied") from exc
    except OSError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    kind = file_kind(opened_target)
    if not stat.S_ISREG(file_stat.st_mode):
        return {"exists": False, "size": None, "mtime": None, "kind": kind}
    result = {
        "exists": True,
        "size": file_stat.st_size,
        "mtime": file_stat.st_mtime,
        "kind": kind,
    }
    hub_url = hub_public_url(opened_target)
    if hub_url:
        result["hubUrl"] = hub_url
    return result


def _directory_row(entry: os.DirEntry[str]) -> dict[str, Any] | None:
    """One line of a folder listing, or None for a name nobody may open.

    A denied name is left out rather than shown and then refused: the reader
    would tap it once for every visit.
    """
    normalized = _normalized_path(entry.path)
    if _path_is_denied(normalized):
        return None
    try:
        is_dir = entry.is_dir()
    except OSError:
        return None
    row: dict[str, Any] = {"name": entry.name, "path": normalized, "dir": is_dir}
    try:
        entry_stat = entry.stat()
    except OSError:
        entry_stat = None
    if entry_stat is not None:
        row["mtime"] = entry_stat.st_mtime
        if not is_dir:
            row["size"] = entry_stat.st_size
    if not is_dir:
        row["kind"] = file_kind(Path(entry.path))
    return row


def list_file_roots() -> dict[str, Any]:
    """Start a file walk at this machine's configured roots, using the same gate.

    No drive discovery or root expansion: a disconnected configured drive is
    visible as unavailable, and denied or duplicate roots are omitted.
    """
    rows = []
    seen = set()
    for root in ALLOWED_FILE_ROOTS:
        try:
            target = resolve_file_path(os.fspath(root))
            normalized = _normalized_path(os.fspath(target))
            key = normalized.casefold() if os.name == "nt" else normalized
            if key in seen:
                continue
            available = target.is_dir()
        except (FileAccessError, OSError):
            continue
        seen.add(key)
        rows.append({"name": target.name or normalized, "path": normalized,
                     "available": available})
    return {"roots": rows}


def list_directory(raw_path: str) -> dict[str, Any]:
    """What is inside a folder the reader is allowed to reach.

    Same gate as reading a file - ``resolve_file_path`` decides whether the
    path is reachable at all - so a listing can never name anything that could
    not have been opened by its own path.
    """
    target = resolve_file_path(raw_path)
    try:
        is_dir = target.is_dir()
        # "not a folder" and "not there" read the same to the caller unless
        # they are told apart here, and the phone answers them differently.
        exists = is_dir or target.exists()
    except OSError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    if not exists:
        raise FileAccessError(404, "fileNotFound")
    if not is_dir:
        raise FileAccessError(400, "notADirectory")
    rows: list[dict[str, Any]] = []
    truncated = False
    try:
        with os.scandir(target) as entries:
            for entry in entries:
                row = _directory_row(entry)
                if row is None:
                    continue
                if len(rows) >= MAX_DIRECTORY_ENTRIES:
                    truncated = True
                    break
                rows.append(row)
    except PermissionError as exc:
        raise FileAccessError(403, "fileDenied") from exc
    except OSError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    # Folders first, then names, the way a file manager orders them; the exact
    # spelling breaks the tie so that two names differing only in case keep a
    # stable order between visits.
    rows.sort(key=lambda row: (not row["dir"], row["name"].casefold(), row["name"]))
    normalized = _normalized_path(os.fspath(target))
    parent = _normalized_path(os.fspath(target.parent))
    if parent == normalized:
        parent = None
    else:
        # Offer the way up only while the parent is itself reachable, so the
        # listing never hands out a step that is about to be refused.
        try:
            resolve_file_path(parent)
        except FileAccessError:
            parent = None
    return {
        "path": normalized,
        "name": target.name or normalized,
        "parent": parent,
        "entries": rows,
        "count": len(rows),
        "truncated": truncated,
    }


def read_file_payload(raw_path: str) -> tuple[Path, bytes]:
    target = resolve_file_path(raw_path)
    _reject_directory(target)
    try:
        handle = target.open("rb")
    except FileNotFoundError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    except PermissionError as exc:
        raise FileAccessError(403, "fileDenied") from exc
    except OSError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    try:
        with handle:
            opened_target = _opened_handle_path(handle)
            _validate_uploaded_image(handle, target, opened_target)
            file_stat = os.fstat(handle.fileno())
            if not stat.S_ISREG(file_stat.st_mode):
                raise FileAccessError(404, "fileNotFound")
            if file_stat.st_size > MAX_FILE_BYTES:
                raise FileAccessError(
                    413,
                    "fileTooLarge",
                    size=file_stat.st_size,
                    maxSize=MAX_FILE_BYTES,
                )
            payload = handle.read(MAX_FILE_BYTES + 1)
    except PermissionError as exc:
        raise FileAccessError(403, "fileDenied") from exc
    except OSError as exc:
        raise FileAccessError(404, "fileNotFound") from exc
    if len(payload) > MAX_FILE_BYTES:
        raise FileAccessError(
            413,
            "fileTooLarge",
            size=len(payload),
            maxSize=MAX_FILE_BYTES,
        )
    return opened_target, payload


def run_file_operation(operation: Callable[[], Any], timeout: float | None = None) -> Any:
    future = FILE_EXECUTOR.submit(operation)
    try:
        return future.result(timeout=FILE_READ_TIMEOUT_SECONDS if timeout is None else timeout)
    except FutureTimeout as exc:
        future.cancel()
        raise FileAccessError(503, "fileSlow") from exc


class TTLCache:
    def __init__(self, ttl_seconds: float = CACHE_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._entries: dict[tuple[str, ...], tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple[str, ...], loader: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] > now:
                return entry[1]
            value = loader()
            self._entries[key] = (time.monotonic() + self.ttl_seconds, value)
            return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


BRIDGE_CACHE = TTLCache()


def _run_bridge_cli(*args: str, include_exit: bool = False) -> Any:
    command = [os.fspath(Path(sys.executable)), os.fspath(BRIDGE_CLI), *args]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    request_id = uuid.uuid4().hex
    if not BRIDGE_SEMAPHORE.acquire(timeout=0.5):
        _log_local("bridge_busy", "concurrency limit reached", request_id)
        _log_server_error("bridge_busy concurrency limit reached")
        raise BridgeError("bridgeBusy")
    try:
        try:
            completed = subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                check=False,
                env={key: value for key, value in os.environ.items()
                     if key not in {"MYCMUX_PANE_SESSION_ID", "MYCMUX_TAB_ID"}},
                creationflags=creationflags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # TimeoutExpired includes the full argv, including a sent body.
            diagnostic = "send invocation failed" if args and args[0] == "send" else str(exc)
            _log_local("bridge_invocation", diagnostic, request_id)
            _log_server_error(f"bridge_invocation {diagnostic}")
            raise BridgeError("bridgeTimeout" if isinstance(exc, subprocess.TimeoutExpired)
                              else "bridgeUnavailable", diagnostic) from exc
    finally:
        BRIDGE_SEMAPHORE.release()
    if include_exit:
        # Writes can exit 1 after bytes were written. Retain both
        # fields for their screen-based check; ordinary bridge calls stay strict.
        try:
            return completed.returncode, json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            _log_server_error("bridge_json invalid JSON")
            raise BridgeError() from exc
    if completed.returncode != 0:
        detail = ("read failed" if args and args[0] in {"workspaces", "panes", "read", "status"}
                  else completed.stderr.strip() or "no stderr")
        _log_server_error(f"bridge_exit exit={completed.returncode} {detail}")
        if args and args[0] == "read":
            diagnostic = _redact_diagnostic((completed.stderr or "").splitlines()[0][:160]
                                     if completed.stderr else "")
            code = ("terminalBufferMissing" if "no terminal buffer" in diagnostic.lower()
                    else "bridgeTimeout" if "timed out" in diagnostic.lower()
                    else "terminalReadFailed")
            raise BridgeError(code, diagnostic)
        raise BridgeError()
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        _log_server_error("bridge_json invalid JSON")
        raise BridgeError() from exc


class SocketBridge:
    """Direct reads with the existing CLI retained for writes and fallback."""

    def __init__(self, client: MycmuxSocket, cli: Callable[..., Any]):
        self.client = client
        self.cli = cli
        self.feed = StatusFeedThread(client, lambda message: _log_server_error("status_feed " + message))
        self.fallback = False
        self.last_error: str | None = None
        self.workspace_errors: list[dict[str, Any]] = []
        self._layout_api = None
        self._layout_api_at = 0.0
        self._commands: list[Any] = []
        self._commands_at = float("-inf")
        self._commands_of: tuple[Any, Any] | None = None

    def __call__(self, *args: str) -> Any:
        command = args[0] if args else ""
        options = dict(zip(args[1::2], args[2::2]))
        write = False
        if command == "workspaces":
            cmd, payload = "workspace.list", {}
        elif command == "panes":
            cmd = "pane.list_all" if "--all" in args else "pane.list"
            payload = {"workspaceId": options["--workspace"]} if "--workspace" in options else {}
        elif command == "read":
            cmd, payload = "pane.read", {"sessionId": options.get("--session")}
            if "--lines" in options:
                payload["lines"] = int(options["--lines"])
        elif command == "screen":
            cmd, payload = "pane.screen", {"sessionId": options.get("--session"), "scrollback": 0}
        elif command == "status":
            cmd = "session.state_view"
            payload = {"session_id": options["--session"]} if "--session" in options else {}
        elif command == "spawn" and args[1:2] == ("--split",) and "--" in args:
            # The v0.88 socket accepts commandArgv, but its spawn CLI only accepts
            # --target. Keep the configured shell and workspace without anchors.
            flags = {}
            activate = False
            remaining = iter(args[2:])
            for flag in remaining:
                if flag == "--":
                    command_argv = list(remaining)
                    break
                if flag in {"--activate", "--no-activate"}:
                    activate = flag == "--activate"
                else:
                    # Consume an option value even when the label itself is --.
                    flags[flag] = next(remaining)
            else:
                # An agent label can be -- too; it is not a shell argv delimiter.
                return self.cli(*args)
            cmd, payload = "pane.spawn", {
                "workspaceId": flags["--workspace"],
                "cwd": flags["--cwd"],
                "label": flags["--label"],
                "activate": activate,
                "commandArgv": command_argv,
            }
            write = True  # An uncertain spawn must never retry through the CLI.
        elif command == "start-tab":
            cmd, payload = "pane.start_tab", {"sessionId": options.get("--session")}
            write = True
        elif command == "close-tab":
            cmd, payload = "pane.close_tab", {"sessionId": options.get("--session"), "force": False}
            write = True
        elif command == "rename":
            # A write: an uncertain rename is never retried through the CLI.
            cmd = "pane.rename_tab"
            payload = {"sessionId": options.get("--session"), "label": options.get("--label")}
            write = True
        elif command == "close-tabs":
            # A write with no CLI twin: the bridge CLI cannot close tabs, and a
            # close must never be retried down a second path once it may have
            # applied. The tab ids are the remaining positional arguments.
            cmd = "pane.close_tabs"
            payload = {"tabIds": [value for value in args[1:] if isinstance(value, str) and value]}
            write = True
        else:
            return self.cli(*args)
        try:
            result = self.client.request(cmd, payload)
        except Unauthorized:
            self.fallback = False
            self.last_error = "unauthorized"
            raise BridgeError() from None
        except MycmuxError as exc:
            if command == "screen":
                raise BridgeError("terminalReadUnavailable") from None
            if write:
                code = str(exc)
                if command in {"rename", "start-tab"} and code == "socketRequestFailed":
                    # mycmux answered and refused; it is reachable, so say so.
                    raise BridgeError("renameFailed" if command == "rename" else "startRefused") from None
                if code.startswith("socket"):
                    self.last_error = "socketUnavailable"
                raise BridgeError("lastTabRefused" if code == "lastTabRefused" else "bridgeUnavailable") from None
            if command == "read" and "terminal buffer" in str(exc).lower() and (
                "no " in str(exc).lower() or "missing" in str(exc).lower()
            ):
                self.fallback = False
                self.last_error = "terminalBufferMissing"
                raise BridgeError("terminalBufferMissing", str(exc)) from None
            self.fallback = True
            self.last_error = "socketUnavailable"
            return self.cli(*args)
        self.fallback = False
        self.last_error = None
        if command == "status":
            from mycmux_socket import validate_status_result
            try:
                return validate_status_result(result, options.get("--session"))
            except RuntimeError:
                raise BridgeError("sessionStateUnavailable") from None
        return result

    def list_all(self) -> Any:
        tree = self("panes", "--all")
        if isinstance(tree, dict):
            # system.version's API response owns layout semantics (ADR 0017).
            now = time.monotonic()
            if not tree.get("api") and (self._layout_api is None or now - self._layout_api_at >= 45):
                try:
                    version = self.client.request("system.version", {})
                except MycmuxError:
                    version = {}
                self._layout_api = (version.get("api") if isinstance(version, dict) else None) or {"major": 1, "minor": 0}
                self._layout_api_at = now
            api = tree.get("api") or self._layout_api
            if isinstance(api, dict):
                tree = {**tree, "api": api, "workspaces": [
                    {**ws, "api": ws.get("api") or api} for ws in _workspace_rows(tree)]}
        return tree

    def tell(self, command: str, payload: dict[str, Any]) -> bool:
        """A mark made on the phone. False: it did not arrive and is worth another try. mycmux up to 0.91.4
        does not list the command and gets none."""
        meta = self.feed.snapshot()[2]
        connection = (meta.get("server_epoch"), meta.get("connected_since"))
        try:
            # Another connection may be another mycmux, with other commands.
            if connection != self._commands_of or time.monotonic() - self._commands_at >= 45:
                version = self.client.request("system.version", {})
                listed = version.get("commands") if isinstance(version, dict) else None
                self._commands = listed if isinstance(listed, list) else []
                self._commands_at, self._commands_of = time.monotonic(), connection
            if command in self._commands:
                self.client.request(command, payload)
        except MycmuxError:
            self._commands_at = float("-inf")
            return False
        return True

    def health(self) -> dict[str, Any]:
        connected, _, meta = self.feed.snapshot()
        return {"connected": connected, "seq": meta["seq"],
                "lastError": meta["error"] or self.last_error,
                "fallback": self.fallback, "workspaceErrors": list(self.workspace_errors)}


SOCKET_BRIDGE = SocketBridge(MycmuxSocket(), _run_bridge_cli)


def run_bridge(*args: str) -> Any:
    return SOCKET_BRIDGE(*args)


def cached_bridge(*args: str) -> Any:
    # A direct read has no process startup cost; feed updates must not wait for TTL.
    return run_bridge(*args)


def _socket_source(bridge: Callable[..., Any]) -> SocketBridge | None:
    if isinstance(bridge, SocketBridge):
        return bridge
    if bridge in (cached_bridge, run_bridge):
        return SOCKET_BRIDGE
    return getattr(getattr(bridge, "__self__", None), "socket_bridge", None)


def _account_request(bridge):
    source = _socket_source(bridge)
    if source is not None:
        return source.client.request
    # Fixture bridges must explicitly opt into account operations.
    request = getattr(bridge, "account_request", None)
    if callable(request):
        return request
    def unavailable(*args):
        raise MycmuxError("accountUnavailable")
    return unavailable


def _claude_codex_turn(tab: dict[str, Any]) -> dict[str, Any]:
    """The last turn of a claude-codex seat as its transcript has it ("turn", "turnAt"); {} for any other seat.

    claude-codex runs without the hooks that tell mycmux that a turn ended or a question opened, so a
    live seat stays "working" for good (2026-12-20).
    """
    if tab_app_kind(tab) != "claude-codex":
        return {}
    session_id = _claude_session_id(tab)
    path = find_transcript(session_id, cache_absence=True) if session_id else None
    if path is None:
        return {}
    try:
        info = path.stat()
        line = _transcript_last_line(session_id, path, info.st_size, info.st_mtime_ns) or {}
    except OSError:
        return {}
    since, at = _run_started(tab, "claude-codex"), line.get("turnAt")
    if since is not None and at is not None and at < since * 1000:
        return {**line, "turn": "ended"}  # cut off with the run before this one
    return line


def _claude_codex_state(tab: dict[str, Any]) -> str | None:
    """idle or waiting for a claude-codex seat mycmux calls working. None: a turn is open, or it is another CLI."""
    return {"ended": "idle", "asking": "waiting"}.get(_claude_codex_turn(tab).get("turn"))


#: Seat kinds this build reads. "unknown" and later ones say nothing about sending.
_SEAT_KINDS = frozenset({"working", "background", "needs_answer", "error", "cut", "limit",
                         "ended", "idle", "stopped"})


def _seat_of(status: Any) -> dict[str, Any] | None:
    """The one state mycmux decided for a tab. None before mycmux 0.91.5."""
    seat = status.get("seat") if isinstance(status, dict) else None
    return seat if isinstance(seat, dict) and isinstance(seat.get("kind"), str) else None


def _seat_ui_state(seat: dict[str, Any]) -> str | None:
    """The seat in the words of an app without seats. "waiting" and "done" are its action
    list and icon number: only what needs the user, or was not read, goes there."""
    kind = seat["kind"]
    if seat.get("dormant") is True or seat.get("done_marked") is True:
        return "idle"
    if seat.get("needs_you") is True:
        return "done" if kind in {"error", "cut", "limit"} else "waiting"
    if kind in {"working", "background"}:
        return "working"
    if kind == "ended":
        return "done" if seat.get("review") is True else "idle"
    return "idle" if kind in _SEAT_KINDS else None


def _seated(tab: dict[str, Any], seat: dict[str, Any]) -> dict[str, Any]:
    """The tab as its seat has it. No other judgement of this server applies to it."""
    state = _seat_ui_state(seat)
    return {**tab, "seat": seat, **_seat_observation(state), "agentStatus": state, "processStatus": None}


def _seat_observation(state: str | None) -> dict[str, Any]:
    """A seat nobody could read says "idle" beside the unobserved marks: an app without seats reads the
    record again when uiState is empty, and then asks for an answer mycmux never saw."""
    return {"uiState": state or "idle", "agentStatusStale": state is None, "screenObserved": state is not None}


def _asks_beside_reply(seat: dict[str, Any]) -> bool:
    """Codex asks and goes on working; its input line takes text."""
    ask = seat.get("ask")
    return seat["kind"] == "needs_answer" and isinstance(ask, dict) and ask.get("blocking") is False


def _seat_blocks_send(entry: Any) -> bool | None:
    """Whether the seat says text must not be typed now. None: no seat, or one that
    cannot tell, so attention decides as before."""
    seat = _seat_of(entry)
    if seat is None or seat["kind"] not in _SEAT_KINDS:
        return None
    return seat["kind"] == "needs_answer" and not _asks_beside_reply(seat)


def _seat_activity(activity: dict[str, Any], seat: dict[str, Any] | None) -> dict[str, Any]:
    """The work line of a talk follows the seat, so the two never say different things."""
    if seat is None or seat["kind"] not in _SEAT_KINDS:
        return activity
    return {**activity, "state": "working" if seat.get("turn_active") is True else "idle"}


def _feed_tab(tab: Any, sessions: dict[str, Any] | None) -> Any:
    if (not isinstance(tab, dict) or sessions is None or
            _status_value(tab.get("type") or "terminal") != "terminal"):
        return tab
    session_id = tab.get("sessionId")
    status = sessions.get(session_id, {}) if isinstance(session_id, str) else {}
    seat = _seat_of(status)
    if seat is not None:
        return _seated(tab, seat)
    if tab.get("lifecycle") == "declared":
        return tab
    state = status.get("ui_state")
    if state == "working":
        state = _claude_codex_state(tab) or state
    observed = isinstance(state, str) and state in {"working", "waiting", "done", "idle"}
    return {**tab, "uiState": state if observed else None,
            "agentStatus": state if observed else None, "processStatus": None,
            "agentStatusStale": not observed, "screenObserved": observed}


def _listing_bridge(bridge: Callable[..., Any]) -> Callable[..., Any]:
    """Port only build_view's whole-tree grouping; Phase 16 still builds rows."""
    source = _socket_source(bridge)
    if source is None:
        # Existing callers can still inject the legacy bridge contract.
        return bridge
    tree = source.list_all()
    if not isinstance(tree, dict) or not isinstance(tree.get("panes"), list):
        raise BridgeError()
    connected, sessions, _ = source.feed.snapshot()
    panes_by_workspace: dict[str, list[Any]] = {}
    for pane in tree["panes"]:
        if not isinstance(pane, dict) or not isinstance(pane.get("workspaceId"), str):
            continue
        pane = dict(pane)
        if isinstance(pane.get("tabs"), list):
            pane["tabs"] = [_feed_tab(tab, sessions if connected else None) for tab in pane["tabs"]]
        panes_by_workspace.setdefault(pane["workspaceId"], []).append(pane)
    ordered_workspaces = [dict(workspace) for workspace in _workspace_rows(tree)]
    for workspace in ordered_workspaces:
        workspace["id"] = workspace.get("workspaceId", workspace.get("id"))
        workspace["name"] = workspace.get("workspaceName", workspace.get("name"))
    seen_ids = {workspace["id"] for workspace in ordered_workspaces if isinstance(workspace["id"], str)}
    for workspace_id, panes in panes_by_workspace.items():
        if workspace_id not in seen_ids:
            ordered_workspaces.append({"id": workspace_id, "name": panes[0].get("workspaceName")})
    workspace_payload = {**tree, "workspaces": ordered_workspaces}
    # Keep raw totals, including malformed entries that row builders cannot show.
    workspace_payload.setdefault("paneCount", len(tree["panes"]))
    workspace_payload.setdefault("tabCount", sum(
        _source_count(pane.get("tabCount"), len(pane["tabs"]) if isinstance(pane.get("tabs"), list) else 0)
        for pane in tree["panes"] if isinstance(pane, dict)
    ))

    def snapshot(*args: str) -> Any:
        if args == ("workspaces",):
            return workspace_payload
        if len(args) == 3 and args[:2] == ("panes", "--workspace"):
            workspace = next((row for row in ordered_workspaces if row["id"] == args[2]), None)
            if workspace is None or workspace.get("error"):
                raise BridgeError("workspaceUnavailable")
            return {**workspace, "panes": panes_by_workspace.get(args[2], [])}
        raise BridgeError()

    return snapshot


#: Must stay under the client's own budget: mycmux gives health 2 seconds
#: (remote/iphone.rs health(..., 2)) and reads a timeout as "not healthy", so a
#: server that waits longer than that reports itself dead while it is working.
HEALTH_WAIT_SECONDS = 1.5
_HEALTH_INIT_LOCK = threading.Lock()


class _HealthProbe:
    """Bound each response and share one in-flight read across health requests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.future: Future | None = None
        self.last_ok_at: str | None = None

    def start(self, operation: Callable[[], Any]) -> Future:
        with self.lock:
            if self.future is not None and not self.future.done():
                return self.future
            future: Future = Future()
            self.future = future

            def run() -> None:
                try:
                    value = operation()
                    with self.lock:
                        self.last_ok_at = _health_timestamp()
                    future.set_result(value)
                except Exception as exc:
                    future.set_exception(exc)

            threading.Thread(target=run, daemon=True, name="pocket-health").start()
            return future


def state_dir_path(httpd: Any) -> str | None:
    """Absolute path of the folder this server actually reads its state from."""
    state_dir = getattr(httpd, "state_dir", None)
    return None if state_dir is None else os.fspath(state_dir)


def _health_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _health_bridge(httpd: Any) -> bool:
    # Observe the existing concurrency limit without adding a second bridge path.
    if not BRIDGE_SEMAPHORE.acquire(blocking=False):
        raise BridgeError("bridgeBusy")
    BRIDGE_SEMAPHORE.release()
    payload = httpd.cached_bridge("workspaces")
    if isinstance(payload, dict) and isinstance(payload.get("workspaces"), list):
        return True
    if isinstance(payload, list):
        return True
    raise BridgeError()


def _health_mail(httpd: Any) -> bool:
    if not httpd.features.get("mail", False) or httpd.mail is None:
        return False
    # Reuse snapshot validation, without filtering threads or counting replies.
    payload = httpd.mail.snapshot._read()
    return isinstance(payload.get("pending", payload.get("balls", [])), list)


def get_health(httpd: Any) -> dict[str, Any]:
    deadline = time.monotonic() + HEALTH_WAIT_SECONDS
    with _HEALTH_INIT_LOCK:
        if not hasattr(httpd, "_health_probes"):
            httpd._health_probes = {name: _HealthProbe() for name in ("bridge", "mail")}
        probes = httpd._health_probes
    bridge_ok = False
    mail_ok = False
    last_error = None
    try:
        bridge_future = probes["bridge"].start(lambda: _health_bridge(httpd))
        mail_future = probes["mail"].start(lambda: _health_mail(httpd))
        try:
            bridge_ok = bridge_future.result(timeout=max(0, deadline - time.monotonic()))
        except FutureTimeout:
            last_error = "bridgeTimeout"
        except BridgeError as exc:
            last_error = "bridgeBusy" if exc.code == "bridgeBusy" else "bridgeUnavailable"
        except Exception:
            last_error = "bridgeUnavailable"
        try:
            mail_ok = mail_future.result(timeout=max(0, deadline - time.monotonic()))
        except Exception:
            mail_ok = False
    except Exception:
        last_error = "bridgeUnavailable"
    # The PC route consumes this observation without starting a UI probe.
    httpd._pc_ui_ok = bridge_ok
    return {
        "server": "ok",
        # Behind the identity check with every other route, so this absolute
        # local path is only ever handed to a caller the server already trusts.
        "stateDir": state_dir_path(httpd),
        "bridge": {
            "ok": bridge_ok,
            "lastOkAt": probes["bridge"].last_ok_at,
            "lastError": last_error,
            "busy": last_error == "bridgeBusy",
        },
        "mycmux": {"connected": bridge_ok},
        "mail": {"ok": mail_ok},
        "generatedAt": _health_timestamp(),
        "feed": (httpd.socket_bridge.health() if getattr(httpd, "socket_bridge", None) is not None
                 else {"connected": False, "seq": 0, "lastError": None, "fallback": True,
                       "workspaceErrors": []}),
    }


def get_mac_status(httpd: Any) -> dict[str, Any]:
    """The existing tailnet cache's view of the Mac, without probing its relay."""
    result = {"macPeerOnline": None, "lastHandshake": None,
              "reason": "tailscaleUnavailable", "generatedAt": _health_timestamp()}
    peer_host = os.environ.get("POCKET_MAC_PEER_HOST", "").strip().rstrip(".").casefold()
    if not peer_host:
        result["reason"] = "notConfigured"
        return result
    try:
        status = httpd.tailscale_status.get()
    except Exception:
        return result
    peers = status.get("Peer") if isinstance(status, dict) else None
    if not isinstance(peers, dict):
        return result
    result["reason"] = "peerNotListed"
    for peer in peers.values():
        if not isinstance(peer, dict):
            continue
        dns = peer.get("DNSName")
        if not isinstance(dns, str):
            continue
        normalized_dns = dns.rstrip(".").casefold()
        if peer_host not in {normalized_dns, normalized_dns.split(".", 1)[0]}:
            continue
        online = peer.get("Online")
        result["macPeerOnline"] = online if isinstance(online, bool) else None
        result["reason"] = None if isinstance(online, bool) else "peerStatusUnknown"
        handshake = peer.get("LastHandshake")
        if isinstance(handshake, str):
            try:
                at = datetime.fromisoformat(handshake.replace("Z", "+00:00"))
                if at.year > 1:
                    result["lastHandshake"] = handshake
            except ValueError:
                pass
        break
    return result


def create_pc_status(httpd: Any) -> pc_status.PCStatus:
    """Project existing observations and a dedicated, short Rust-only socket."""
    source = getattr(httpd, "socket_bridge", None)
    core_client = (MycmuxSocket(runtime=source.client.runtime, timeout=pc_status.CORE_TIMEOUT_SECONDS)
                   if source is not None else None)
    return pc_status.PCStatus(
        version_reader=lambda: core_client.request("system.version") if core_client is not None else None,
        ui_reader=lambda: getattr(httpd, "_pc_ui_ok", None),
        feed_reader=lambda: source is not None and source.health()["connected"],
        overview_reader=lambda: (httpd.seat_activity.snapshot("overview")
                                 if httpd.seat_activity.ready else None),
        build_reader=build_id,
    )


def _status_value(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def normalize_status(agent_status: Any, process_status: Any) -> str:
    values = {_status_value(agent_status), _status_value(process_status)} - {""}
    attention = {
        "attention",
        "approval",
        "blocked",
        "error",
        "input",
        "needs_attention",
        "rate_limited",
        "waiting",
    }
    stopped = {
        "closed",
        "dead",
        "exited",
        "failed",
        "orphaned",
        "stopped",
        "terminated",
    }
    working = {"busy", "running", "running_silent", "starting", "streaming", "working"}
    # mycmux "done" marks a finished turn; the seat process is still alive.
    idle = {"done", "idle", "ready", "sleeping"}
    if values & attention:
        return "attention"
    if values & stopped:
        return "stopped"
    # The agent's own word comes first when it has one. mycmux reports the pane
    # process as "working" for as long as it is alive, so merging the two and
    # letting "working" win said every live seat was thinking -- the phone kept
    # its "thinking" line on screen for hours beside a seat that had finished
    # (2026-09-20). The process still decides for a pane with no agent.
    agent = _status_value(agent_status)
    if agent in working:
        return "working"
    if agent in idle:
        return "idle"
    if values & working:
        return "working"
    if values & idle:
        return "idle"
    return "unknown"


# A transcript never moves once written, but the search for it walked every
# project directory - 93 of them here - and a single talk request asks twice.
# On a machine where a backup agent or the virus scanner is reading that same
# tree, those walks turned a 50 ms request into 23 s. The answer is immutable,
# so remember it and confirm with one stat instead of ninety-three.
_TRANSCRIPT_PATHS: "OrderedDict[tuple[str, ...], Path]" = OrderedDict()
# Only overview topics use misses; talk and lines must discover new files now.
_TRANSCRIPT_MISSES: "OrderedDict[tuple[str, ...], float]" = OrderedDict()
_TRANSCRIPT_PATHS_GUARD = threading.Lock()
_TRANSCRIPT_CLOCK = time.monotonic
TRANSCRIPT_PATH_CACHE_SIZE = 512


# One seat-activity pass looks up every seat's transcript several times, and
# each lookup listed and stat'ed every project folder (281 of them, ~9 ms).
# Inside one pass (transcript_directory_pass) the listing is taken once per
# thread. Outside a pass every lookup lists afresh, so request paths keep the
# duplicate and moved-file checks exactly as before. A path cached under a
# pass's listing is keyed by that listing, so later lookups do not hit it.
_TRANSCRIPT_DIRS_PASS = threading.local()


@contextlib.contextmanager
def transcript_directory_pass():
    if getattr(_TRANSCRIPT_DIRS_PASS, "listings", None) is not None:
        yield
        return
    _TRANSCRIPT_DIRS_PASS.listings = {}
    try:
        yield
    finally:
        _TRANSCRIPT_DIRS_PASS.listings = None


def _transcript_directories() -> tuple[str, ...]:
    listings = getattr(_TRANSCRIPT_DIRS_PASS, "listings", None)
    if listings is None:
        return _list_transcript_directories()
    roots = tuple(os.fspath(root) for root in dict.fromkeys((TRANSCRIPT_ROOT, HYBRID_TRANSCRIPT_ROOT)))
    if roots not in listings:
        listings[roots] = _list_transcript_directories()
    return listings[roots]


def _list_transcript_directories() -> tuple[str, ...]:
    signature = []
    for root in dict.fromkeys((TRANSCRIPT_ROOT, HYBRID_TRANSCRIPT_ROOT)):
        signature.append(os.fspath(root))
        try:
            with os.scandir(root) as entries:
                signature.extend(sorted(f"{entry.name}:{Path(entry.path).stat(follow_symlinks=False).st_mtime_ns}"
                                        for entry in entries if entry.is_dir(follow_symlinks=False)))
        except FileNotFoundError:
            signature.append("missing")
    return tuple(signature)


def _scan_for_transcript(session_id: str) -> Path | None:
    matches = set()
    for root in dict.fromkeys((TRANSCRIPT_ROOT, HYBRID_TRANSCRIPT_ROOT)):
        try:
            for path in root.glob(f"*/{session_id}.jsonl"):
                if (path.is_file() and not path.is_symlink() and not path.parent.is_symlink()
                        and path.resolve().is_relative_to(root.resolve())):
                    matches.add(path.resolve())
        except OSError:
            return None
    return next(iter(matches)) if len(matches) == 1 else None


def find_transcript(session_id: str, *, cache_absence: bool = False) -> Path | None:
    if not SESSION_ID_RE.fullmatch(session_id):
        return None
    # The root is part of the key so that pointing TRANSCRIPT_ROOT somewhere
    # else - which the tests do for every fixture - cannot be answered from the
    # previous tree.
    miss_key = (os.fspath(TRANSCRIPT_ROOT), os.fspath(HYBRID_TRANSCRIPT_ROOT), session_id)
    with _TRANSCRIPT_PATHS_GUARD:
        missed_at = _TRANSCRIPT_MISSES.get(miss_key) if cache_absence else None
        if missed_at is not None:
            if _TRANSCRIPT_CLOCK() - missed_at < 30:
                _TRANSCRIPT_MISSES.move_to_end(miss_key)
                return None
            _TRANSCRIPT_MISSES.pop(miss_key, None)
    try:
        key = (*_transcript_directories(), session_id)
    except OSError:
        return None
    with _TRANSCRIPT_PATHS_GUARD:
        cached = _TRANSCRIPT_PATHS.get(key)
    if cached is not None:
        try:
            if cached.is_file():
                return cached
        except OSError:
            return None
        # The file was removed or the tree was reorganised; look again rather
        # than reporting a session that is still on disk as missing.
        with _TRANSCRIPT_PATHS_GUARD:
            _TRANSCRIPT_PATHS.pop(key, None)
    found = _scan_for_transcript(session_id)
    if found is None:
        if cache_absence:
            with _TRANSCRIPT_PATHS_GUARD:
                _TRANSCRIPT_MISSES[miss_key] = _TRANSCRIPT_CLOCK()
                _TRANSCRIPT_MISSES.move_to_end(miss_key)
                while len(_TRANSCRIPT_MISSES) > TRANSCRIPT_PATH_CACHE_SIZE:
                    _TRANSCRIPT_MISSES.popitem(last=False)
        return None
    try:
        after_key = (*_transcript_directories(), session_id)
        if after_key != key:
            found = _scan_for_transcript(session_id)
            if found is None or after_key != (*_transcript_directories(), session_id):
                return None
            key = after_key
    except OSError:
        return None
    with _TRANSCRIPT_PATHS_GUARD:
        _TRANSCRIPT_MISSES.pop(miss_key, None)
        _TRANSCRIPT_PATHS[key] = found
        _TRANSCRIPT_PATHS.move_to_end(key)
        while len(_TRANSCRIPT_PATHS) > TRANSCRIPT_PATH_CACHE_SIZE:
            _TRANSCRIPT_PATHS.popitem(last=False)
    return found


#: "Set model to `Sonnet 5.5` and saved as your default for new sessions <dot> `max` effort for this session only"
#: "Set model to `OpenCode Go <dot> GLM-5.3` and saved as your default for new sessions" (<dot> is U+00B7)
_SET_MODEL_RE = re.compile(
    r"\bSet model to\s+(?P<name>\S.*?)"
    r"(?=\s+and saved as\b|\s+for this session\b|\s+\(|\s+(?:with|\u00b7)\s+\w+\s+effort\b|\s*$)", re.MULTILINE)
_SET_EFFORT_RE = re.compile(r"(?:Set effort(?: level)? to|with|\u00b7)\s+(low|medium|high|xhigh|max|ultra)\b")


def _model_id_from_label(label: str) -> str:
    """The id replies will carry for a name a CLI prints: Sonnet 5.5 is claude-sonnet-5-5."""
    claude = re.fullmatch(r"(?:Claude )?([A-Za-z]+) (\d+(?:\.\d+)?)", label)
    if claude:
        return f"claude-{claude[1].lower()}-{claude[2].replace('.', '-')}"
    if re.fullmatch(r"GPT-[\d.]+(?:[ -]\w+)*", label, re.IGNORECASE):
        return label.lower().replace(" ", "-")
    return label


def _session_status_from_record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    if record.get("type") == "user":
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        parts = [content] if isinstance(content, str) else [
            block.get("text", "") for block in content or [] if isinstance(block, dict)
        ] if isinstance(content, list) else []
        for part in parts:
            if not isinstance(part, str):
                continue
            output = re.fullmatch(r"\s*<local-command-stdout>(.*?)</local-command-stdout>\s*", part, re.DOTALL)
            if output is None:
                continue
            text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[*_`]", "", output[1])
            model_change = _SET_MODEL_RE.search(text)
            effort_change = _SET_EFFORT_RE.search(text)
            if model_change or effort_change:
                model = None
                if model_change:
                    exact_model = re.search(r"\bclaude-[A-Za-z0-9.-]+", text)
                    model = exact_model[0] if exact_model else _model_id_from_label(model_change["name"])
                return {"model": model,
                        "effort": effort_change[1] if effort_change else None,
                        "contextTokens": None, "at": record.get("timestamp")}
        return None
    if record.get("type") != "assistant":
        return None
    message = record.get("message")
    message = message if isinstance(message, dict) else {}
    model = message.get("model")
    if model == "<synthetic>":
        return None
    effort = record.get("perTurnEffort") or record.get("effort")
    usage = message.get("usage")
    token_counts = []
    if isinstance(usage, dict):
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ):
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                token_counts.append(value)
    timestamp = record.get("timestamp")
    return {
        "model": model if isinstance(model, str) and model else None,
        "effort": effort if isinstance(effort, str) and effort else None,
        "contextTokens": sum(token_counts) if token_counts else None,
        "at": timestamp if isinstance(timestamp, str) and timestamp else None,
    }


def _run_started(tab: dict[str, Any], kind: str) -> float | None:
    """When the claude-codex in this tab started; None for any other seat. Resumed on the PC it starts on
    its launcher's model, so what the conversation names before this is not what the seat runs on."""
    started = tab.get("processStatusAt")
    return started / 1000 if kind == "claude-codex" and type(started) is int else None


def _earlier_run(status: dict[str, Any], observed: dict[str, Any], since: float | None) -> bool:
    """Whether `observed` is from before the run that began at `since`. It still says how full the context is."""
    if since is None or (_parse_timestamp(observed["at"]) or 0) >= since:
        return False
    status["at"] = status["at"] or datetime.fromtimestamp(since, timezone.utc).isoformat()
    if status["contextTokens"] is None:
        status["contextTokens"] = observed["contextTokens"]
    return True


def transcript_session_status(
    session_id: str,
    block_bytes: int = TRANSCRIPT_BLOCK_BYTES,
    since: float | None = None,
) -> dict[str, Any] | None:
    """`since`: see _run_started."""
    return _read_session_status(find_transcript(session_id), "claude", block_bytes, since)


def _read_session_status(path: Path | None, agent: str, block_bytes: int, since: float | None = None) -> dict[str, Any] | None:
    if path is None:
        return None
    if block_bytes < 1:
        raise ValueError("invalid transcript status scan configuration")
    try:
        size, mtime = _growth_stamp(path, agent)
        return dict(_cached_session_status(os.fspath(path), size, mtime, agent, block_bytes, since))
    except OSError:
        return None


@lru_cache(maxsize=256)
def _cached_session_status(path: str, size: int, mtime: int, agent: str, block_bytes: int,
                           since: float | None = None) -> dict[str, Any]:
    status = {"model": None, "effort": None, "contextTokens": None, "at": None}
    parser = _codex_session_status_from_record if agent == "codex" else _session_status_from_record
    with Path(path).open("rb") as handle:
        position = size
        carry = b""
        while position > 0:
            next_start = max(0, position - block_bytes)
            handle.seek(next_start)
            payload = handle.read(position - next_start) + carry
            position = next_start
            if next_start > 0:
                newline = payload.find(b"\n")
                if newline < 0:
                    carry = payload
                    continue
                carry = payload[:newline]
                payload = payload[newline + 1 :]
            for raw_record in reversed(payload.splitlines()):
                if not raw_record:
                    continue
                try:
                    record = json.loads(raw_record.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                observed = parser(record)
                if observed is None:
                    continue
                reply = record.get("type") == "assistant"
                if _earlier_run(status, observed, since):
                    if status["contextTokens"] is not None:
                        return status
                    continue
                # The effort an older model replied with cannot describe a newer model. One chosen by
                # command holds for every model of the session, and a switch leaves the context as it was.
                if (status["model"] and observed["model"] and status["model"] != observed["model"]
                        and (reply or agent == "codex")):
                    if reply and status["contextTokens"] is None:
                        status["contextTokens"] = observed["contextTokens"]
                    return status
                for key in status:
                    if status[key] is None and observed[key] is not None:
                        status[key] = observed[key]
                # Commands alone can name both; the last reply still has the context.
                if status["model"] and status["effort"] and (reply or agent == "codex"):
                    return status
    return status


def read_tail_lines(path: Path, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[str]:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - max_bytes)
        handle.seek(start)
        payload = handle.read(max_bytes)
    if start > 0:
        newline = payload.find(b"\n")
        payload = payload[newline + 1 :] if newline >= 0 else b""
    return payload.decode("utf-8", errors="ignore").splitlines()


def _clean_user_text(text: str) -> str:
    cleaned = SYSTEM_REMINDER_RE.sub("", text).strip()
    if not cleaned or COMMAND_PREFIX_RE.match(cleaned):
        return ""
    return cleaned


def _user_text(record: dict[str, Any], content: Any) -> str:
    if record.get("isMeta") is True:
        return ""
    if record.get("sourceToolAssistantUUID") or record.get("toolUseResult") is not None:
        return ""
    if isinstance(content, str):
        return _clean_user_text(content)
    if not isinstance(content, list):
        return ""
    text_parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            value = block.get("text")
            if isinstance(value, str):
                text_parts.append(value)
    return _clean_user_text("\n".join(text_parts))


def _assistant_parts(content: Any) -> tuple[str, int]:
    if isinstance(content, str):
        return content.strip(), 0
    if not isinstance(content, list):
        return "", 0
    text_parts = []
    tool_count = 0
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif block.get("type") == "tool_use":
            tool_count += 1
    return "\n".join(text_parts).strip(), tool_count


def _queued_human_event(record: dict[str, Any]) -> dict[str, Any] | None:
    """A message a person sent while the seat was on a turn.

    Claude writes it only as a queued_command attachment, never as a user record,
    so without this the phone never saw its own send in the conversation: the
    bubble stayed below the replies and vanished on reopen (2026-12-12). Only
    origin kind "human" counts; task notifications and agent hand-backs use the
    same attachment.
    """
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    origin = attachment.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human" or attachment.get("isMeta") is True:
        return None
    text = _user_text({}, attachment.get("prompt"))
    if not text:
        return None
    return {
        "role": "user",
        "ts": record.get("timestamp") or attachment.get("timestamp"),
        "text": text[:MAX_EVENT_TEXT],
        "toolCount": 0,
    }


def _conversation_event(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    record_type = record.get("type")
    if record_type == "attachment":
        return _queued_human_event(record)
    message = record.get("message")
    if record_type not in {"user", "assistant"} or not isinstance(message, dict):
        return None
    content = message.get("content")
    if record_type == "user":
        text = _user_text(record, content)
        tool_count = 0
        if not text:
            return None
    else:
        text, tool_count = _assistant_parts(content)
        if not text and tool_count == 0:
            return None
    return {
        "role": record_type,
        "ts": record.get("timestamp"),
        "text": text[:MAX_EVENT_TEXT],
        "toolCount": tool_count,
    }


def parse_transcript_lines(lines: list[str], limit: int = 50) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        event = _conversation_event(record)
        if event is not None:
            events.append(event)
    return events[-limit:]


def _events_from_transcript_bytes(
    payload: bytes, base_offset: int, event_parser: Callable = _conversation_event,
) -> list[dict[str, Any]]:
    events = []
    offset = base_offset
    for raw_line in payload.splitlines(keepends=True):
        line_offset = offset
        offset += len(raw_line)
        raw_record = raw_line.rstrip(b"\r\n")
        if not raw_record:
            continue
        try:
            record = json.loads(raw_record.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        event = event_parser(record)
        if event is not None:
            event["cursor"] = str(line_offset)
            events.append(event)
    return events



def _activity_record(record: Any) -> dict[str, Any] | None:
    # Keep tool results and input details that the visible conversation omits.
    # The conversation's byte parser still owns JSON decoding and cursors.
    return dict(record) if isinstance(record, dict) else None


def _unknown_activity() -> dict[str, Any]:
    return {
        "state": "unknown", "turnStartedAt": None, "lastEventAt": None,
        "silentSeconds": 0.0, "toolCount": 0, "step": None,
        "steps": [], "source": "transcript",
    }


def _activity_tool_step(block: dict[str, Any]) -> dict[str, Any]:
    name = block.get("name")
    inputs = block.get("input")
    detail = None
    if isinstance(inputs, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "description", "url"):
            value = inputs.get(key)
            if isinstance(value, str) and value.strip():
                detail = " ".join(value.split())[:240]
                break
    return {
        "kind": "tool",
        "name": name[:160] if isinstance(name, str) else None,
        "detail": detail,
    }


def _activity_records(path: Path, *, handle: Any = None, end: int | None = None):
    # Keep one handle for the scan, file identity and append boundary checks.
    if handle is None:
        with path.open("rb") as opened:
            yield from _activity_records(path, handle=opened, end=end)
        return
    position = handle.seek(0, os.SEEK_END) if end is None else end
    carry = b""
    while position > 0:
        next_start = max(0, position - TRANSCRIPT_BLOCK_BYTES)
        handle.seek(next_start)
        payload = handle.read(position - next_start) + carry
        position = next_start
        offset = next_start
        if next_start > 0:
            newline = payload.find(b"\n")
            if newline < 0:
                carry = payload
                continue
            carry = payload[:newline]
            offset += newline + 1
            payload = payload[newline + 1:]
        else:
            carry = b""
        yield from reversed(_events_from_transcript_bytes(payload, offset, _activity_record))


class _ActivityTurn:
    """The current turn, including IDs that have fallen out of the visible tail."""

    def __init__(self) -> None:
        self.value = _unknown_activity()
        self.has_human = False
        self.tool_ids: set[Any] = set()
        self.steps: OrderedDict[Any, dict[str, Any]] = OrderedDict()

    def add_tool(self, identity: Any, block: dict[str, Any]) -> None:
        self.tool_ids.add(identity)
        # The backward scan keeps the latest occurrence of each ID.
        self.steps.pop(identity, None)
        self.steps[identity] = _activity_tool_step(block)
        if len(self.steps) > 20:
            self.steps.popitem(last=False)

    def append(self, record: dict[str, Any]) -> None:
        stamp = record.get("timestamp")
        timestamp = stamp if _parse_timestamp(stamp) is not None else None
        # A message queued during a turn continues that turn; like the full scan,
        # only user records start a new one (review 2026-12-12 #3).
        event = _conversation_event(record) if record.get("type") != "attachment" else None
        if event is not None and event["role"] == "user":
            self.__init__()
            self.has_human = True
            self.value["turnStartedAt"] = timestamp
        if not self.has_human:
            return
        if timestamp is not None:
            self.value["lastEventAt"] = timestamp
        message = record.get("message")
        if not isinstance(message, dict):
            return
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        tools = [block for block in blocks
                 if isinstance(block, dict) and block.get("type") == "tool_use"
                 ] if record.get("type") == "assistant" else []
        if tools:
            self.value["state"] = "working"
            for index, block in enumerate(tools):
                raw_id = block.get("id")
                identity = raw_id if isinstance(raw_id, str) else (record["cursor"], index)
                self.add_tool(identity, block)
        elif record.get("type") == "user" and any(
            isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks
        ):
            self.value["state"] = "working"
        elif event is not None and event["role"] == "assistant" and event["text"]:
            self.value["state"] = "idle"

    def result(self) -> dict[str, Any]:
        steps = list(self.steps.values())
        return {**self.value, "toolCount": len(self.tool_ids), "steps": steps,
                "step": steps[-1] if steps else None}


def _scan_activity_turn(path: Path, handle: Any, size: int) -> _ActivityTurn:
    turn = _ActivityTurn()
    state = None
    for record in _activity_records(path, handle=handle, end=size):
        stamp = record.get("timestamp")
        if turn.value["lastEventAt"] is None and _parse_timestamp(stamp) is not None:
            turn.value["lastEventAt"] = stamp
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        event = _conversation_event(record)
        if event is not None and event["role"] == "user":
            turn.has_human = True
            turn.value["turnStartedAt"] = stamp if _parse_timestamp(stamp) is not None else None
            turn.value["state"] = state or "unknown"
            turn.steps = OrderedDict(reversed(list(turn.steps.items())))
            return turn
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        tools = [block for block in blocks
                 if isinstance(block, dict) and block.get("type") == "tool_use"
                 ] if record.get("type") == "assistant" else []
        if tools:
            state = state or "working"
            for index, block in reversed(list(enumerate(tools))):
                raw_id = block.get("id")
                identity = raw_id if isinstance(raw_id, str) else (record["cursor"], index)
                if identity in turn.tool_ids:
                    continue
                turn.tool_ids.add(identity)
                if len(turn.steps) < 20:
                    turn.steps[identity] = _activity_tool_step(block)
        elif record.get("type") == "user" and any(
            isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks
        ):
            state = state or "working"
        elif event is not None and event["role"] == "assistant" and event["text"]:
            state = state or "idle"
    return _ActivityTurn()


ACTIVITY_ANCHOR_BYTES = 4096


def _activity_signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _activity_anchors(handle: Any, size: int) -> tuple[bytes, bytes]:
    handle.seek(0)
    head = handle.read(min(size, ACTIVITY_ANCHOR_BYTES))
    handle.seek(max(0, size - ACTIVITY_ANCHOR_BYTES))
    return head, handle.read(min(size, ACTIVITY_ANCHOR_BYTES))


class _ActivityFile:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.signature: tuple[int, ...] | None = None
        self.content: transcript_snapshot.Snapshot | None = None
        self.turn = _ActivityTurn()

    def read(self, path: Path) -> dict[str, Any]:
        with self.lock:
            previous = self.signature
            self.signature = None
            with path.open("rb", buffering=0) as handle:
                signature = _activity_signature(os.fstat(handle.fileno()))
                size = signature[2]
                # No metadata-only fast path: even an unchanged size, timestamp
                # and journal can conceal an unflushed writable-map edit.
                content = (transcript_snapshot.Snapshot.read(handle, size, self.content)
                           if size <= transcript_snapshot.MAX_CACHE_BYTES else None)
                same_file = previous is not None and signature[:2] == previous[:2] and signature[1] != 0
                unchanged = same_file and content is not None and content == self.content
                append_only = (
                    same_file and content is not None and self.content is not None
                    and (self.content.size == 0 or self.content.blocks[-1].endswith(b"\n"))
                    and content.extends(self.content)
                )
                reader = content.reader() if content is not None else handle
                if append_only:
                    offset = previous[2]
                    reader.seek(offset)
                    carry = b""
                    remaining = size - offset
                    while remaining:
                        payload = reader.read(min(TRANSCRIPT_BLOCK_BYTES, remaining))
                        if not payload:
                            raise OSError("transcript shrank while reading")
                        remaining -= len(payload)
                        carry += payload
                        end = carry.rfind(b"\n") + 1 if remaining else len(carry)
                        for record in _events_from_transcript_bytes(carry[:end], offset, _activity_record):
                            self.turn.append(record)
                        offset += end
                        carry = carry[end:]
                elif not unchanged:
                    self.turn = _scan_activity_turn(path, reader, size)
                # Parsing sees immutable captured bytes. Check them once more
                # after a changed turn so a concurrent hidden edit invalidates
                # the aggregate rather than being certified by unchanged stat.
                if (content is not None and not unchanged and not content.matches(handle)
                        or _activity_signature(os.fstat(handle.fileno())) != signature
                        or _activity_signature(path.stat()) != signature):
                    raise OSError("transcript changed while reading")
                self.content = content
                self.signature = signature
                return self.turn.result()


class _ActivityCache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.files: OrderedDict[str, _ActivityFile] = OrderedDict()

    def __call__(self, path_value: str, file_size: int, modified_ns: int) -> dict[str, Any]:
        # Serialize cache admission as well as observation: many parallel waits
        # must not each retain their own 128 MiB snapshot. Other request work is
        # outside this lock. Oversized transcripts are freshly scanned, uncached.
        with self.lock:
            entry = self.files.pop(path_value, None) or _ActivityFile()
            try:
                return entry.read(Path(path_value))
            finally:
                self.files[path_value] = entry
                retained = sum(item.content.size for item in self.files.values() if item.content is not None)
                while len(self.files) > 256 or retained > transcript_snapshot.MAX_CACHE_BYTES:
                    _, expired = self.files.popitem(last=False)
                    if expired.content is not None:
                        retained -= expired.content.size

    def cache_clear(self) -> None:
        with self.lock:
            self.files.clear()


_cached_transcript_activity = _ActivityCache()


def transcript_activity(session_id: str, *, now: datetime | float) -> dict[str, Any]:
    """Observe the current Claude turn even when its terminal is in the back.

    Keep the current turn per file and consume only appended JSONL records.
    Rebuild on replacement, truncation or an unverified append boundary.
    Silence still advances on every call; unavailable transcripts stay unknown.
    """
    try:
        path = find_transcript(session_id)
        if path is None:
            return _unknown_activity()
        info = path.stat()
        key = (os.fspath(path), info.st_size, info.st_mtime_ns)
        cached = SINGLE_FLIGHT.run(
            ("activity", key), lambda: _cached_transcript_activity(*key),
        )
    except (OSError, ValueError):
        return _unknown_activity()
    result = {**cached, "steps": [dict(step) for step in cached["steps"]]}
    result["step"] = dict(cached["step"]) if cached["step"] else None
    last_event = _parse_timestamp(result["lastEventAt"])
    current = now.timestamp() if isinstance(now, datetime) else now
    if last_event is not None:
        result["silentSeconds"] = max(0.0, current - last_event)
        if result["state"] == "working" and result["silentSeconds"] >= 90:
            result["state"] = "stalled"
    return result


def transcript_page(
    session_id: str,
    limit: int = TRANSCRIPT_PAGE_LIMIT,
    before: int | None = None,
    block_bytes: int = TRANSCRIPT_BLOCK_BYTES,
    max_scan_bytes: int = TRANSCRIPT_SCAN_BYTES,
) -> dict[str, Any] | None:
    path = find_transcript(session_id)
    if path is None:
        return None
    return _transcript_page_from_path(path, limit, before, block_bytes, max_scan_bytes)


def _transcript_page_from_path(
    path: Path, limit: int, before: int | None, block_bytes: int, max_scan_bytes: int,
    event_parser: Callable = _conversation_event,
) -> dict[str, Any] | None:
    if not 1 <= limit <= TRANSCRIPT_PAGE_LIMIT:
        raise ValueError("invalid limit")
    if block_bytes < 1 or max_scan_bytes < 1:
        raise ValueError("invalid transcript scan configuration")
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            if not isinstance(before, (int, type(None))) or isinstance(before, bool):
                raise ValueError("invalid before cursor")
            continuation = before is not None and before >= TRANSCRIPT_CONTINUATION_CURSOR_BASE
            end = (
                before - TRANSCRIPT_CONTINUATION_CURSOR_BASE
                if continuation
                else file_size if before is None else before
            )
            if not 0 <= end <= file_size:
                raise ValueError("invalid before cursor")
            if before is not None and not continuation and 0 < end < file_size:
                handle.seek(end - 1)
                if handle.read(1) != b"\n":
                    raise ValueError("invalid before cursor")

            lower_bound = max(0, end - max_scan_bytes)
            position = end
            carry = b""
            newest_first: list[dict[str, Any]] = []
            oldest_complete_offset: int | None = None
            while position > lower_bound:
                next_start = max(lower_bound, position - block_bytes)
                handle.seek(next_start)
                payload = handle.read(position - next_start) + carry
                position = next_start
                complete_payload = payload
                complete_offset = next_start
                if next_start > 0:
                    newline = payload.find(b"\n")
                    if newline < 0:
                        carry = payload
                        continue
                    carry = payload[:newline]
                    complete_offset = next_start + newline + 1
                    complete_payload = payload[newline + 1 :]
                else:
                    carry = b""
                if complete_payload:
                    oldest_complete_offset = complete_offset
                block_events = _events_from_transcript_bytes(
                    complete_payload,
                    complete_offset,
                    event_parser,
                )
                target_count = limit + 1 if next_start == 0 else limit
                for event in reversed(block_events):
                    newest_first.append(event)
                    if len(newest_first) >= target_count:
                        break
                if len(newest_first) >= target_count:
                    break

            has_older_event = len(newest_first) > limit
            returned = list(reversed(newest_first[:limit]))
            at_start = position == 0 and not has_older_event
            next_before = None
            if not at_start:
                if returned:
                    next_before = returned[0]["cursor"]
                elif oldest_complete_offset is not None and oldest_complete_offset < end:
                    next_before = str(oldest_complete_offset)
                elif position > 0:
                    next_before = str(TRANSCRIPT_CONTINUATION_CURSOR_BASE + position)
            scanned_bytes = end - position
            return {
                "events": returned,
                "nextBefore": next_before,
                "atStart": at_start,
                "scanLimited": position > 0 and scanned_bytes >= max_scan_bytes,
                "scannedBytes": scanned_bytes,
            }
    except OSError:
        return None


def _transcript_page_after_from_path(
    path: Path, after: int, limit: int,
    event_parser: Callable = _conversation_event,
) -> dict[str, Any] | None:
    """Events whose record starts after ``after``, oldest first, at most ``limit``.

    The cursor itself is excluded: a phone that holds the event at ``after``
    asks for what came later. Only complete records count; a line still being
    written is left for the next call. ``hasMore`` says a further call with
    the last returned cursor has something to fetch.
    """
    if not 1 <= limit <= TRANSCRIPT_PAGE_LIMIT:
        raise ValueError("invalid limit")
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        raise ValueError("invalid after cursor")
    empty = {"events": [], "hasMore": False, "nextBefore": None, "atStart": False}
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            if after >= file_size:
                return empty
            handle.seek(after)
            # The record at the cursor (or the rest of the one it points
            # into) is the caller's already; start at the next line.
            handle.readline()
            events: list[dict[str, Any]] = []
            offset = handle.tell()
            # ponytail: a forward read with no byte cap. A cursor from long
            # ago costs one sequential pass over the file; a cap would need a
            # second kind of cursor for the phone to continue from.
            while len(events) <= limit:
                raw_line = handle.readline()
                if not raw_line or not raw_line.endswith(b"\n"):
                    break
                line_offset = offset
                offset += len(raw_line)
                raw_record = raw_line.rstrip(b"\r\n")
                if not raw_record:
                    continue
                try:
                    record = json.loads(raw_record.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                event = event_parser(record)
                if event is not None:
                    event["cursor"] = str(line_offset)
                    events.append(event)
            return {**empty, "events": events[:limit], "hasMore": len(events) > limit}
    except OSError:
        return None


def transcript_page_after(
    session_id: str, after: int, limit: int = TRANSCRIPT_PAGE_LIMIT,
) -> dict[str, Any] | None:
    path = find_transcript(session_id)
    if path is None:
        return None
    return _transcript_page_after_from_path(path, after, limit)



_CODEX_INDEX_ROOT: str | None = None
_CODEX_INDEX: dict[str, Path | None] = {}
_CODEX_INDEX_REBUILT_AT: float | None = None
_CODEX_INDEX_GUARD = threading.Lock()
_CODEX_INDEX_CLOCK = time.monotonic
_CODEX_ROLLOUT_NAME = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl$"
)


def _rebuild_codex_transcript_index() -> None:
    """Called under the index lock; never open or stat every rollout."""
    global _CODEX_INDEX_ROOT, _CODEX_INDEX, _CODEX_INDEX_REBUILT_AT
    found: dict[str, Path | None] = {}
    try:
        for path in CODEX_TRANSCRIPT_ROOT.glob("*/*/*/rollout-*.jsonl"):
            match = _CODEX_ROLLOUT_NAME.fullmatch(path.name)
            if match and SESSION_ID_RE.fullmatch(match[1]):
                session_id = match[1]
                found[session_id] = None if session_id in found else path
    except OSError:
        # A partial directory walk must not claim an unambiguous identity.
        found = {}
    _CODEX_INDEX_ROOT = os.fspath(CODEX_TRANSCRIPT_ROOT)
    _CODEX_INDEX = found
    _CODEX_INDEX_REBUILT_AT = _CODEX_INDEX_CLOCK()


def prime_codex_transcript_index() -> None:
    # Pay the one directory walk before accepting browser requests. Lazy
    # initialization remains available to embedded callers and temporary roots.
    with _CODEX_INDEX_GUARD:
        _rebuild_codex_transcript_index()


def find_codex_transcript(session_id: str, *, cache_absence: bool = False) -> Path | None:
    """Resolve the exact agent identity, without using modification times."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        return None
    with _CODEX_INDEX_GUARD:
        rebuilt = _CODEX_INDEX_ROOT != os.fspath(CODEX_TRANSCRIPT_ROOT)
        if rebuilt:
            _rebuild_codex_transcript_index()
        path = _CODEX_INDEX.get(session_id)
        if path is not None and path.is_file():
            return path
        if not rebuilt and (not cache_absence or _CODEX_INDEX_REBUILT_AT is None
                            or _CODEX_INDEX_CLOCK() - _CODEX_INDEX_REBUILT_AT >= 10):
            # A running seat may create its file later. Only overview topics
            # allow a ten-second delay to avoid a walk for each absent seat.
            _rebuild_codex_transcript_index()
            path = _CODEX_INDEX.get(session_id)
        return path if path is not None and path.is_file() else None


_CODEX_TEXT_CONTROLS = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|$)"
    r"|(?:\x1b[P^_]|\x90|\x98|\x9e|\x9f).*?(?:\x1b\\|\x9c|$)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*(?:[@-~]|$)"
    r"|\x1b[ -/]*[@-~]|[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f]",
    re.DOTALL,
)


def _codex_session_status_from_record(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict) or record.get("type") not in {"turn_context", "event_msg"}:
        return None
    payload = record.get("payload")
    if record["type"] == "event_msg":
        # Codex 0.177 writes the new pair at the moment /model changes it.
        payload = (payload.get("thread_settings") if isinstance(payload, dict)
                   and payload.get("type") == "thread_settings_applied" else None)
    if not isinstance(payload, dict):
        return None
    collaboration = payload.get("collaboration_mode")
    settings = collaboration.get("settings") if isinstance(collaboration, dict) else None
    settings = settings if isinstance(settings, dict) else {}
    model = payload.get("model") or settings.get("model")
    effort = (payload.get("effort") or payload.get("reasoning_effort")
              or settings.get("effort") or settings.get("reasoning_effort"))
    timestamp = record.get("timestamp")
    return {"model": model if isinstance(model, str) and model else None,
            "effort": effort if isinstance(effort, str) and effort else None,
            "contextTokens": None,
            "at": timestamp if isinstance(timestamp, str) and timestamp else None}


def codex_session_status(session_id: str, block_bytes: int = TRANSCRIPT_BLOCK_BYTES) -> dict[str, Any] | None:
    status = _read_session_status(find_codex_transcript(session_id), "codex", block_bytes)
    return status if status and (status["model"] or status["effort"]) else None


#: What Codex itself records as a message of the person: AGENTS.md and the surroundings before the first turn, a note
#: about a turn that was stopped, and the tags round a picture, which the words name already ("[Image #1]").
_CODEX_ASIDE = re.compile(r"\s*(?:# AGENTS\.md instructions\b[^\n<]*\s*<INSTRUCTIONS>|<environment_context>|<turn_aborted>"
                          r"|(?:<image name=[^\n]*>|</image>)\s*$)")


def _codex_conversation_event(record: Any, text_limit: int | None = MAX_EVENT_TEXT) -> dict[str, Any] | None:
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return None
    message = record.get("payload")
    if isinstance(message, dict) and message.get("type") in {"function_call", "custom_tool_call"}:
        return {"role": "assistant", "ts": record.get("timestamp"), "text": "", "toolCount": 1}
    if (not isinstance(message, dict) or message.get("type") != "message"
            or message.get("role") not in {"user", "assistant"}
            or message.get("channel") == "analysis"):
        return None
    content = message.get("content")
    if not isinstance(content, list):
        return None
    text = "\n".join(block["text"] for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
        and block.get("type") in {None, "text", "input_text", "output_text"}
        and not (message["role"] == "user" and _CODEX_ASIDE.match(block["text"])))
    text = _CODEX_TEXT_CONTROLS.sub("", text).strip()
    if message["role"] == "user":
        text = _clean_user_text(text)
    if not text:
        return None
    return {"role": message["role"], "ts": record.get("timestamp"),
            "text": text[:text_limit] if text_limit is not None else text, "toolCount": 0}


def codex_transcript_page(
    session_id: str,
    limit: int = TRANSCRIPT_PAGE_LIMIT,
    before: int | None = None,
    block_bytes: int = TRANSCRIPT_BLOCK_BYTES,
    max_scan_bytes: int = TRANSCRIPT_SCAN_BYTES,
) -> dict[str, Any] | None:
    path = find_codex_transcript(session_id)
    if path is None:
        return None
    # Open and seek to the current size on every request. Windows may leave the
    # modification timestamp unchanged while this still-open file grows.
    return _transcript_page_from_path(
        path, limit, before, block_bytes, max_scan_bytes, _codex_conversation_event,
    )


def codex_transcript_page_after(
    session_id: str, after: int, limit: int = TRANSCRIPT_PAGE_LIMIT,
) -> dict[str, Any] | None:
    path = find_codex_transcript(session_id)
    if path is None:
        return None
    return _transcript_page_after_from_path(path, after, limit, _codex_conversation_event)


def resolve_codex_talk_tab(
    session_id: str, listing: Any, launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """The Codex tab a talk id names, by its terminal session id.

    A Codex seat has no Claude session id, so the id the phone and the web
    use for it is the one ``/pocket/api/term/{id}`` uses: the tab's terminal
    session. The same rule serves ``/talk/{id}`` and its ``wait``.
    """
    for tab in _all_tabs(listing):
        # The phone names a Codex seat by its terminal session id; a wait may
        # also arrive keyed by the Codex session id (find_codex_transcript
        # accepts it). Match either, so the pane is found both ways.
        if (_is_readable_terminal_tab(tab)
                and session_id in {tab.get("sessionId"), tab.get("agentSessionId")}
                and tab_agent(tab, launch_kinds_by_tab) == "codex"):
            return tab
    return None


def resolve_terminal_talk_tab(session_id, listing, launch_kinds_by_tab=None):
    for tab in _all_tabs(listing):
        if (_is_readable_terminal_tab(tab) and tab.get("sessionId") == session_id
                and tab_agent(tab, launch_kinds_by_tab) == "agy"):
            return tab
    return resolve_codex_talk_tab(session_id, listing, launch_kinds_by_tab)


def _runs_agy(tab):
    return _status_value(tab.get("liveAgentKind")) in {"agy", "antigravity"}


#: (terminal session, start of its CLI) -> the process of that CLI, where status names another one
_STARTED_AGAIN: dict[tuple[str, int], int] = {}


def _seat_process(tab, snapshot):
    """The process of the Codex or agy in this tab.

    When one was started again between two looks of mycmux, 10 to 20 seconds apart, `status` names the process
    before it for as long as the new one runs (2026-12-21). The tab has the second in which that one started.
    """
    process, started = agy_binding.process_for(snapshot, tab["sessionId"]), tab.get("processStatusAt")
    if process is None or type(started) is not int or process.started == started:
        return process
    key = (tab["sessionId"], started)
    if key not in _STARTED_AGAIN:
        found: dict[str, list[int]] = {}
        for pid in process_args.started_in(started // 1000):
            program = process_args.running(pid, started // 1000)
            if program and (program[0] == "agy" if _runs_agy(tab) else _named_codex(tab) and _is_codex(*program)):
                found.setdefault(program[0], []).append(pid)
        # Codex from npm is two of them, node with codex.js and codex.exe under it.
        pids = found.get("codex") or next(iter(found.values()), [])
        if len(pids) != 1:
            return None
        if len(_STARTED_AGAIN) >= 256:
            _STARTED_AGAIN.clear()
        _STARTED_AGAIN[key] = pids[0]
    return agy_binding.Process(_STARTED_AGAIN[key], started)


def _agy_process(tab, snapshot):
    return _seat_process(tab, snapshot) if _runs_agy(tab) else None


@dataclass(frozen=True)
class AgyBinding:
    process: agy_binding.Process | None
    conversation: str | None
    log: agy_binding.LogState | None = None
    conflict: bool = False

    def fields(self):
        return {"agentSessionId": self.conversation, "agentProcess": self.process.token if self.process else None}

    def check(self, payload):
        for name, actual in self.fields().items():
            expected = "expected" + name[0].upper() + name[1:]
            if expected in payload and payload[expected] != actual:
                raise AgyConversationChanged(self)


#: PTY session -> ((process, log, input count), since when they have stood still)
_AGY_STILL: dict[str, tuple[tuple[Any, ...], float]] = {}
_AGY_STILL_LOCK = threading.Lock()


def _agy_is_quiet(session_id, process, log, input_revision):
    """Whether the keys written to the seat and the inputs in its log have both stood still.

    The two counts part for good with every input the log does not list: a slash command, a
    key on the PC, a line another server sent. Only one still on its way matters to a receipt.
    """
    seen, now = (process.token, log.identity, log.input_count, input_revision), time.monotonic()
    with _AGY_STILL_LOCK:
        held = _AGY_STILL.get(session_id)
        if held is None or held[0] != seen:
            held = _AGY_STILL[session_id] = (seen, now)
        return now - held[1] >= AGY_QUIET_SECONDS


def _agy_settled(session_id, process, log, input_revision):
    """The seat answered the input at this revision, so it has taken in everything before it too."""
    with _AGY_STILL_LOCK:
        _AGY_STILL[session_id] = ((process.token, log.identity, log.input_count, input_revision),
                                  time.monotonic() - AGY_QUIET_SECONDS)


def _agy_binding(tab, bridge=None, *, snapshot=None):
    if snapshot is None and bridge is not None and _runs_agy(tab):
        try:
            snapshot = bridge("status", "--session", tab["sessionId"])
        except BridgeError:
            return AgyBinding(None, None)
    process = _agy_process(tab, snapshot)
    if process is None:
        return AgyBinding(None, None)
    mapping = _pane_session_fields(tab)
    value = mapping.get("agentSessionId") if mapping.get("agentKind") == "agy" else None
    mapped = value if isinstance(value, str) and agy_transcript.CONVERSATION_ID.fullmatch(value) else None
    log = AGY_LOGS.observe(AGY_LOG_ROOT, process)
    if log is None:
        return AgyBinding(process, mapped)
    # What the talk screen's own polling sees counts towards the quiet time.
    revision = snapshot["sessions"][0].get("input_revision")
    if type(revision) is int:
        _agy_is_quiet(tab["sessionId"], process, log, revision)
    if value is not None and (mapped is None or mapped != log.conversation):
        return AgyBinding(process, None, log, conflict=True)
    return AgyBinding(process, log.conversation, log)


def _has_agy_expectation(payload):
    return "expectedAgentSessionId" in payload or "expectedAgentProcess" in payload


def _no_cli(tab):
    """Nothing but the shell runs in this tab, as far as mycmux can see."""
    live = _status_value(tab.get("liveAgentKind"))
    return live in {"none", "shell", "powershell", "terminal"} or (
        not live and type(tab.get("processStatusAt")) is int and tab.get("processStatusReason") is None)


def _resolve_agy_write_tab(session_id, bridge, *, starting=None):
    # Called under the write lock. A saved launch kind or mapping can outlive
    # the actual process, even when the PTY is still addressable.
    # starting: the launch kinds, from a caller that checks the screen as well.
    # mycmux names the CLI of a new seat about 13 seconds after the launch
    # (2026-12-20), and until then nothing else says that it is agy.
    try:
        listing = bridge("panes", "--all")
    except BridgeError:
        raise AgyConversationChanged(None) from None
    for tab in _all_tabs(listing):
        if tab.get("sessionId") != session_id or tab.get("lifecycle") == "declared":
            continue
        live = _status_value(tab.get("liveAgentKind"))
        if tab.get("processStatusReason") != "no_live_pty_session" and (
                live in {"agy", "antigravity"}
                or starting is not None and not live and tab_agent(tab, starting) == "agy"):
            return tab
        if live in {"claude", "claude_code", "claude_codex"}:
            agent = "claude"
        elif live in {"codex", "openai_codex"}:
            agent = "codex"
        elif _no_cli(tab):
            agent = "none"
        elif "liveAgentKind" not in tab:
            agent = tab_agent(tab)
        else:
            agent = None
        raise AgyConversationChanged(None, agent=agent if agent in {"claude", "codex", "none"} else None)
    raise AgyConversationChanged(None)


def _other_cli(tab, agent):
    """Another CLI than `agent` is up in this tab."""
    names = {"claude": {"claude", "claude_code", "claude_codex"}, "codex": {"codex", "openai_codex"},
             "agy": {"agy", "antigravity"}}
    live = _status_value(tab.get("liveAgentKind"))
    return bool(live) and not _no_cli(tab) and live not in names.get(agent, {agent})


def _kept_for(record):
    """The kind of CLI a kept message was written to."""
    return record.get("agent") or record.get("launchAgent") or (
        "codex" if record.get("targetKind") == "term" else "claude")


def _started_after(tab, record):
    """The CLI in this tab started after the message was kept for it, so it is another one.

    For records nothing else ties to a seat: no conversation id, no agy process.
    """
    started, kept = tab.get("processStatusAt"), _parse_timestamp(record.get("createdAt"))
    grace = LAUNCH_START_SECONDS if record.get("launchAgent") or record.get("starting") else 5
    return type(started) is int and kept is not None and started / 1000 > kept + grace


def _never_started(tab, record):
    """Nothing runs in the tab and the time of the launch is over. What starts there from now on is
    another CLI (_started_after), so a message kept for this launch has nowhere to go."""
    kept = _parse_timestamp(record.get("createdAt"))
    return ((_no_cli(tab) or tab.get("processStatusReason") == "no_live_pty_session")
            and kept is not None and time.time() > kept + LAUNCH_START_SECONDS)


def _not_started_yet(tab: dict[str, Any], launched_at: Any) -> bool:
    """Launched from the phone a moment ago, and its terminal has shown nothing yet. mycmux starts it just after."""
    launched = _parse_timestamp(launched_at)
    return (launched is not None and time.time() < launched + LAUNCH_START_SECONDS
            and tab.get("lastOutputAt") is None)


def _agy_record(conversation):
    return agy_transcript.record_path(AGY_TRANSCRIPT_ROOT, conversation)


def _agy_pty_stopped(tab):
    return (tab.get("processStatusReason") == "no_live_pty_session"
            or tab.get("lifecycle") in {"closed", "exited", "dead"})


def _agy_screen_view(tab, bridge, *, screen=None, check_draft=False):
    if _agy_pty_stopped(tab):
        return agy_screen.Screen("stopped")
    if screen is None and bridge is not None:
        try:
            screen = read_claude_input_screen(tab, bridge)
        except BridgeError:
            pass
    if screen is None:
        return agy_screen.Screen("unobserved")
    observed = agy_screen.observe(screen["lines"])
    if observed.state == "unobserved" and shell_prompt_visible(screen):
        return agy_screen.Screen("stopped")
    if check_draft and observed.state in {"idle", "blocked"}:
        composer = _agy_composer(tab, bridge)
        if composer is not None and composer.rows != ("",):
            return agy_screen.Screen(observed.state, observed.model, observed.effort, draft_present=True)
    return observed


def _agy_tab_fields(observed):
    state = observed.state
    visible = state != "unobserved"
    return {"status": "attention" if state == "blocked" else state,
            "uiState": {"working": "working", "idle": "idle", "attention": "waiting",
                        "blocked": "waiting"}.get(state),
            "screenObserved": visible, "agentStatusStale": not visible,
            # A seat on a turn keeps the message until the turn ends (ReservationService._hold_agy).
            "canSend": state in {"idle", "working"} and not observed.draft_present,
            "canUpload": state not in {"unobserved", "stopped"}, "canInterrupt": state == "working"}


def _agy_status(observed, record=None):
    if observed.model is None:
        return None
    latest = (record or {}).get("latest") or {}
    return {"model": observed.model, "effort": observed.effort, "contextTokens": None, "at": latest.get("ts")}


def _agy_resumed(binding):
    """The conversation is older than the agy it is open in. Not when there is none yet, or its record is not
    written yet. None while the record is being written: that tells nothing, and the next look does. A record this
    server cannot read is not one to write into unseen."""
    try:
        began = _parse_timestamp(agy_transcript.began(_agy_record(binding.conversation), work_dir=STATE_DIR))
    except agy_transcript.RecordError as exc:
        return {"agyConversationUnbound": False, "agyRecordMissing": False, "agyRecordBusy": None}.get(exc.reason, True)
    return began is not None and began * 1000 < binding.process.started


def _agy_summary(conversation):
    try:
        return agy_transcript.summary(_agy_record(conversation), work_dir=STATE_DIR)
    except agy_transcript.RecordError:
        return {}


def _agy_metadata_fields(binding, observed):
    topic = ""
    try:
        request = agy_transcript.first_request(_agy_record(binding.conversation), work_dir=STATE_DIR)
        topic = seat_activity.plain(request)
    except agy_transcript.RecordError:
        pass
    return {**binding.fields(), "topic": topic,
            "sessionStatus": _agy_status(observed, _agy_summary(binding.conversation))}


def _agy_cached_binding_matches(tab, binding):
    if (_status_value(tab.get("liveAgentKind")) not in {"agy", "antigravity"}
            or not binding.process or not binding.log or not binding.conversation
            or tab.get("processStatusAt") != binding.process.started):
        return False
    mapping = _pane_session_fields(tab)
    if mapping.get("agentKind") == "agy" and mapping.get("agentSessionId") != binding.conversation:
        return False
    current = AGY_LOGS.observe(AGY_LOG_ROOT, binding.process)
    return current is not None and current.same_stream(binding.log)


def _agy_activity(record, observed):
    latest = record.get("latest") or {}
    state = {"working": "tool" if latest.get("type") == 132 else "thinking",
             "attention": "asking", "idle": "idle"}.get(observed.state, "unknown")
    user = record.get("user") or {}
    return {**_unknown_activity(), "state": state, "lastEventAt": latest.get("ts"),
            "turnStartedAt": user.get("ts")}


def resolve_wait_source(
    session_id: str,
    bridge: Callable[..., Any] | None = None,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Where a talk's new lines come from, decided once before a wait sleeps.

    A Claude transcript is found by its session id without the bridge. A
    Codex rollout is found by the Codex session id, or - the id the phone
    actually holds - by the terminal session id of the Codex tab, which
    costs one listing.
    """
    path = find_transcript(session_id)
    if path is not None:
        return {
            "agent": "claude", "path": path,
            "page": lambda **kwargs: transcript_page(session_id, **kwargs),
            "status": lambda: transcript_session_status(session_id),
        }
    codex_id: str | None = session_id if find_codex_transcript(session_id) else None
    if codex_id is None and bridge is not None:
        try:
            tab = resolve_terminal_talk_tab(session_id, bridge("panes", "--all"), launch_kinds_by_tab)
        except BridgeError:
            return None
        if tab is not None and tab_agent(tab, launch_kinds_by_tab) == "agy":
            return {"agent": "agy", "tab": tab, "bridge": bridge, "launchKinds": launch_kinds_by_tab}
        codex_id = _codex_named(tab, bridge).get("agentSessionId") if tab is not None else None
    path = find_codex_transcript(codex_id) if isinstance(codex_id, str) else None
    if path is None:
        return None
    return {
        "agent": "codex", "path": path,
        "page": lambda **kwargs: codex_transcript_page(codex_id, **kwargs),
        "status": lambda: codex_session_status(codex_id),
        "agentSessionId": codex_id,
    }


def _growth_stamp(path: Path, agent: str) -> tuple[int, int]:
    """Size and mtime, with the size read from the open file for a rollout.

    Codex keeps its rollout open while it writes, and Windows then reports
    the directory entry's stale size from stat() until the writer flushes
    the metadata. Seeking to the end of a fresh handle sees every byte.
    """
    info = path.stat()
    size = info.st_size
    if agent == "codex":
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
    return size, info.st_mtime_ns

_CODEX_TURN_INDEX: dict[str, dict[str, Any]] = {}
_CODEX_TURN_LOCK = threading.Lock()


def codex_rollout_state(session_id: str) -> dict[str, Any] | None:
    """Index the whole first read, then only complete records appended since it.

    Keep offsets and user-message hashes, not copied conversation bodies. A turn
    can start megabytes before the current transcript page. Partial final JSONL
    records are reread after the writer finishes them.
    """
    path = find_codex_transcript(session_id)
    if path is None:
        return None
    key = str(path)
    try:
        with _CODEX_TURN_LOCK, path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            identity = (info.st_dev, info.st_ino)
            state = _CODEX_TURN_INDEX.get(key)
            if (state is None or state["identity"] != identity or info.st_size < state["size"]
                    or (info.st_size == state["size"] and info.st_mtime_ns != state["mtime"])):
                state = dict(identity=identity, offset=0, size=0, mtime=0,
                             started=None, startedAt=None, completed=None, users=[], valid=True)
            handle.seek(state["offset"])
            while handle.tell() < info.st_size:
                offset = handle.tell()
                raw = handle.readline(info.st_size - offset)
                if not raw.endswith(b"\n"):
                    break
                state["offset"] = handle.tell()
                try:
                    record = json.loads(raw)
                except (ValueError, UnicodeError):
                    state["valid"] = False
                    continue
                if not isinstance(record, dict):
                    continue
                payload = record.get("payload")
                if record.get("type") == "event_msg" and isinstance(payload, dict):
                    event_type, turn_id = payload.get("type"), payload.get("turn_id")
                    if event_type == "task_started" and isinstance(turn_id, str):
                        # A row that could not be read before this belongs to a turn that is over.
                        state.update(started=(turn_id, offset), valid=True,
                                     startedAt=_parse_timestamp(record.get("timestamp")))
                    elif event_type in {"task_complete", "turn_aborted"} and isinstance(turn_id, str):
                        state["completed"] = (turn_id, offset)  # one stopped with Esc is aborted, never complete
                if (record.get("type") == "response_item" and isinstance(payload, dict)
                        and payload.get("role") == "user"):
                    event = _codex_conversation_event(record, text_limit=None)
                    if event is not None:
                        digest = hashlib.sha256(normalize_send_text(event["text"]).strip().encode("utf-8")).hexdigest()
                        state["users"] = [*state["users"][-127:],
                                          (offset, digest, _parse_timestamp(record.get("timestamp")))]
            state.update(size=info.st_size, mtime=info.st_mtime_ns)
            _CODEX_TURN_INDEX[key] = state
            # Bound closed/inactive seats without losing the active file's offsets.
            if len(_CODEX_TURN_INDEX) > 256:
                oldest = next(iter(_CODEX_TURN_INDEX))
                if oldest != key:
                    _CODEX_TURN_INDEX.pop(oldest)
            started, completed = state["started"], state["completed"]
            idle = bool(state["valid"] and started and completed and started[0] == completed[0]
                        and completed[1] > started[1] and state["offset"] == info.st_size
                        and not any(offset > completed[1] for offset, *_ in state["users"]))
            return {**state, "users": list(state["users"]), "idle": idle, "path": key}
    except OSError:
        return None


_BRAILLE_RE = re.compile("[\u2800-\u28ff]")


def codex_composer_holds(payload: Any, session_id: str, text: str) -> bool:
    """True only when the bottom input line still shows this text unsent.

    Background screens interleave braille animation dots with the text, so they
    are removed before comparing. An unreadable screen never counts as a match.
    """
    if not isinstance(payload, dict) or payload.get("sessionId") != session_id:
        return False
    lines = payload.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return False
    first = next((line.strip() for line in normalize_send_text(text).splitlines() if line.strip()), "")
    if not first:
        return False
    probe = first[:24]
    for line in reversed([line for line in lines if line.strip()]):
        cleaned = _BRAILLE_RE.sub("", line)
        match = CODEX_PROMPT_LINE_RE.match(cleaned)
        if match:
            rest = cleaned[match.end():].strip()
            return bool(rest) and (rest.startswith(probe) or probe.startswith(rest)
                                   or rest.startswith("[Pasted"))
    return False


def codex_has_ended(payload: Any, session_id: str) -> bool:
    """The seat is back at its shell, where a message would run as a command.

    Up to 40 seconds after Codex ends mycmux still calls the seat Codex and working, and a seat
    launched from the phone stays Codex in the launch record (seen 2026-12-21). Codex draws its
    status bar on the last rows, so a shell prompt there means that it is gone.
    """
    lines = payload.get("lines") if isinstance(payload, dict) and payload.get("sessionId") == session_id else None
    rows = [line for line in lines if isinstance(line, str) and line.strip()] if isinstance(lines, list) else []
    return bool(rows and SHELL_ROW_RE.match(rows[-1]))


#: What Codex 0.177 prints as it ends, on a row of its own.
CODEX_RESUME_ROW_RE = re.compile(r"^\s*codex resume ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\s*$")


def codex_left_conversation(payload: Any) -> str | None:
    """The conversation an ended Codex named for going on with it. A killed one, or one without a message, names none."""
    lines = payload.get("lines") if isinstance(payload, dict) else None
    for line in reversed(lines if isinstance(lines, list) else []):
        match = CODEX_RESUME_ROW_RE.match(line) if isinstance(line, str) else None
        if match:
            return match[1]
    return None


def _named_codex(tab: dict[str, Any]) -> bool:
    return _status_value(tab.get("liveAgentKind")) in {"codex", "openai_codex"}


def _is_codex(program: str, arguments: list[str]) -> bool:
    """As mycmux tells them: codex.exe, or codex.js run by node. A shell that was told to run codex is neither."""
    return program == "codex" or (program in {"node", "bun"} and len(arguments) > 1
                                  and ntpath.basename(arguments[1]).lower() == "codex.js")


def _codex_runs(tab: dict[str, Any], snapshot: Any) -> bool | None:
    """Whether Codex runs in this tab now. None when that cannot be told, or while one may be starting.

    For some 40 seconds after Codex ended mycmux still calls the tab Codex, and takes 10 to notice a new one
    (2026-12-21). Windows knows at once whether the process it names is still there.
    """
    process = _seat_process(tab, snapshot)
    found = process_args.running(process.pid, process.started // 1000) if process is not None else None
    if found is None:
        return None
    if _is_codex(*found):
        return True
    return False if _named_codex(tab) or time.time() > process.started / 1000 + LAUNCH_START_SECONDS else None


#: (terminal session, start of its Codex, conversation) -> whether it was started to go on with that conversation.
_CODEX_RESUMED: dict[tuple[str, int, str], bool] = {}


def _codex_named(tab: dict[str, Any], bridge: Callable[..., Any]) -> dict[str, Any]:
    """The tab, without a conversation that the Codex in it is not known to be in.

    Until its first message mycmux gives a Codex started anew the name of the conversation before it in that tab
    (2026-12-21). The phone went on showing that one, and what was sent to it went into the new one, with its
    receipt looked for in the old record. A conversation that had a turn since this Codex started is its own.
    Before that only `codex resume <id>` tells; one picked from the list of `codex resume` stays without a name.
    _codexLeft is the name taken off.
    """
    name, started = tab.get("agentSessionId"), tab.get("processStatusAt")
    if not isinstance(name, str) or type(started) is not int or not _named_codex(tab):
        return tab
    state = codex_rollout_state(name)
    if state is None or state["startedAt"] is None or state["startedAt"] * 1000 >= started:
        return tab
    key = (tab["sessionId"], started, name)
    resumed = _CODEX_RESUMED.get(key)
    if resumed is None:
        try:
            process = _seat_process(tab, bridge("status", "--session", tab["sessionId"]))
        except BridgeError:
            return tab
        found = process_args.running(process.pid, started // 1000) if process is not None else None
        if found is None or not _is_codex(*found):
            return tab  # it cannot be told, or Codex has ended there
        if len(_CODEX_RESUMED) >= 256:
            _CODEX_RESUMED.clear()
        resumed = _CODEX_RESUMED[key] = name in found[1]
    return tab if resumed else {**tab, "agentSessionId": None, "_codexLeft": name}


def _codex_opened_older(tab: dict[str, Any], kept: dict[str, Any]) -> bool:
    """A message was kept for the conversation to begin in this Codex, and one older than the Codex was opened in it
    since: the tab bears a name _codex_named took off, other than any it bore as the message was kept. When mycmux
    does not name the tab for such an opening, nothing here tells it."""
    return not kept.get("agentSessionId") and tab.get("_codexLeft") not in (None, kept.get("codexLeft"))


def _codex_turn_over(state: dict[str, Any], tab: dict[str, Any]) -> bool:
    """No turn is running: the record says so, or the Codex that was on it is gone and another was started since.
    One that is killed, or quits in the middle of a turn, writes no end of it."""
    started = tab.get("processStatusAt")
    return state["idle"] or bool(
        state["valid"] and state["startedAt"] is not None and type(started) is int and _named_codex(tab)
        and state["startedAt"] * 1000 < started)


def _codex_free(state: dict[str, Any], tab: dict[str, Any], snapshot: Any, *, for_text: bool) -> bool:
    """Whether Codex can be written to as far as its turn goes: the record says the turn is over, or the seat
    (mycmux 0.91.5) does where the record has no end of it. Text also goes in beside a question that does not
    stop the reply; a command such as /model does not."""
    seat = _seat_of(snapshot["sessions"][0])
    if seat is not None:
        if for_text and _asks_beside_reply(seat):
            return True
        if seat["kind"] in {"error", "cut", "limit"} and seat.get("turn_active") is False:
            return True
    return _codex_turn_over(state, tab)


def _screen_cursor(
    session_id: str, bridge: Callable[..., Any], *, own_too: bool = False,
) -> tuple[int, int] | None:
    """The column of the terminal's cursor, -1 while it is hidden, and how many rows are under it. None when that
    cannot be told, as in a pane somebody scrolled up. `own_too`: a hidden one counts where picker_screen.own_cursor
    lets it."""
    try:
        shot = bridge("screen", "--session", session_id)
    except BridgeError:
        return None
    cursor = shot.get("cursor") if isinstance(shot, dict) and shot.get("sessionId") == session_id else None
    if not isinstance(cursor, dict) or any(
            type(number) is not int for number in (cursor.get("col"), cursor.get("row"), shot.get("rows"))):
        return None
    shown = cursor.get("visible") is not False
    if own_too and not shown:
        with contextlib.suppress(LookupError, TypeError):
            shown = picker_screen.own_cursor(shot)
    return cursor["col"] if shown else -1, shot["rows"] - 1 - cursor["row"]


#: Codex 0.177 draws two rows under its input box, up to six in a narrow pane. More of them are another program's.
CODEX_FOOTER_ROWS = 6
#: Where the cursor stands in an empty input line of Codex or Claude Code: past the sign and a space.
EMPTY_INPUT_COLUMN = 2
#: The sign Codex, Claude Code and Antigravity draw before what is typed.
INPUT_SIGN_RE = re.compile(r"^\s*[\u203a\u00bb\u276f>](?:\s+|$)")


def _boxed_input(lines: list[str]) -> str | None:
    """What the lowest input box holds, if that is one row between two rules: in all four CLIs the same."""
    rows = [line for line in lines if line.strip()]
    for index in range(len(rows) - 2, 0, -1):
        sign = INPUT_SIGN_RE.match(rows[index])
        if sign and TUI_SEPARATOR_LINE_RE.match(rows[index - 1]) and TUI_SEPARATOR_LINE_RE.match(rows[index + 1]):
            return rows[index][sign.end():].strip()
    return None


def _codex_composer_closed(tail: list[str], index: int) -> bool:
    """The prompt row sits between two rules as wide as the pane: the box holds one row.

    Codex 0.177 prints hint rows under its status bar ("for agents", "7 warnings",
    "M A X"), and their wording changes with every release. The few rows that follow a
    closed box are footer, never the rest of a draft. A rule typed into a draft is
    indented, so it cannot be as wide as the one above the box.
    """
    if not 0 < index < len(tail) - 1 or len(tail) - index - 2 > CODEX_FOOTER_ROWS:
        return False
    above, below = tail[index - 1].strip(), tail[index + 1].strip()
    return (len(above) == len(below) and bool(TUI_SEPARATOR_LINE_RE.match(above))
            and bool(TUI_SEPARATOR_LINE_RE.match(below)))


def codex_input_closed(payload: Any, session_id: str, cursor: tuple[int, int] | None = None, *,
                       runs: bool | None = None, fresh: bool = False) -> str | None:
    """Why a message cannot go into Codex's input line now. None: the line is there, and empty.

    The row alone does not tell. A Codex that was killed leaves it on the screen above the next prompt, and while
    Codex walks through earlier messages (Esc twice) it stays in view but takes keys as commands. So it has to be
    where the cursor is, as _screen_cursor has it. `runs` comes from _codex_runs. `fresh`: there is no record yet
    to say that no turn is running.
    """
    lines = payload.get("lines") if isinstance(payload, dict) and payload.get("sessionId") == session_id else None
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return "statusUnreadable"
    if runs is False or (runs is None and codex_has_ended(payload, session_id)):
        return "seatNotRunning"
    rows = [row for row in (_BRAILLE_RE.sub("", line) for line in lines) if row.strip()]
    at = next((n for n in range(len(rows) - 1, -1, -1) if CODEX_PROMPT_LINE_RE.match(rows[n])), None)
    if at is None:
        # Of a pane out of sight nothing but animation may be left (2026-09-13). Its cursor is still right, and
        # Codex shows one nowhere but in its input line, with the rule and two rows under it.
        if fresh:
            return "seatStarting"
        there = runs and cursor is not None and cursor[0] == EMPTY_INPUT_COLUMN and cursor[1] > 2
        return None if there else "statusUnreadable"
    typed, below = rows[at][CODEX_PROMPT_LINE_RE.match(rows[at]).end():].strip(), rows[at + 1:]
    if typed not in {"", CODEX_EMPTY_PROMPT_TEXT}:
        return "seatBusy"
    if not runs if cursor is None else cursor[0] != EMPTY_INPUT_COLUMN or cursor[1] < len(below):
        return "statusUnreadable"
    if not _codex_composer_closed(rows, at) and not all(
            any(pattern.match(row) for pattern in CODEX_PROMPT_FOLLOWING_LINE_RES) for row in below):
        if not typed:
            return "seatBusy"  # an empty first row can belong to a longer draft
        if cursor is None:
            return "statusUnreadable"
    return "seatStarting" if fresh and not codex_screen_is_ready(lines) else None


def empty_transcript_wait() -> dict[str, Any]:
    return {
        "events": [], "nextBefore": None, "atStart": True,
        "sessionStatus": None, "changed": False,
    }


def wait_for_agy(source, cursor, timeout):
    tab, bridge = source["tab"], source["bridge"]
    binding = _agy_binding(tab, bridge)
    observation = _agy_screen_view(tab, bridge, check_draft=True)
    initial = (binding.fields(), observation)
    # A state change between the client's GET and this wait may predate
    # our first sample. Give the client a fresh pane within four seconds.
    deadline = time.monotonic() + min(timeout, 4.0)
    result = empty_transcript_wait()
    last_stamp = None
    while True:
        reason = None
        try:
            path = _agy_record(binding.conversation)
            fingerprint = agy_transcript.stamp(path)
            if fingerprint != last_stamp:
                update = agy_transcript.page(path, after=cursor, work_dir=source.get("workDir"))
                result.update(update, changed=bool(update["events"]))
                last_stamp = fingerprint
        except agy_transcript.RecordError as exc:
            reason = exc.reason
        now = time.monotonic()
        if result["changed"] or reason or (binding.fields(), observation) != initial or now >= deadline:
            break

        time.sleep(min(0.75, deadline - now))
        binding, observation = _refresh_agy_wait(tab, bridge, source.get("launchKinds"))
        if binding.fields() != initial[0]:
            break
    # An update fetched just before a process or conversation change belongs
    # to the old view. Recheck once even when a DB event ended the wait.
    current, observation = _refresh_agy_wait(tab, bridge, source.get("launchKinds"))
    if current.fields() != initial[0] or binding.fields() != initial[0]:
        result = empty_transcript_wait()
        reason = "agyConversationChanged" if current.conversation else "agyConversationUnbound"
    record = _agy_summary(current.conversation)
    result.update(agent="agy", **current.fields(), source="terminal" if reason else "transcript",
                  pane=_agy_tab_fields(observation), sessionStatus=_agy_status(observation, record),
                  activity=_agy_activity(record, observation))
    if reason:
        result["reason"] = reason
    return result


def _refresh_agy_wait(tab, bridge, launch_kinds):
    try:
        current = resolve_terminal_tab(tab["sessionId"], bridge)
    except BridgeError:
        return AgyBinding(None, None), agy_screen.Screen("unobserved")
    if current.get("id") != tab.get("id") or tab_agent(current, launch_kinds) != "agy":
        return AgyBinding(None, None), agy_screen.Screen("stopped")
    return _agy_binding(current, bridge), _agy_screen_view(current, bridge, check_draft=True)


#: A talk that could not tell mycmux it is on screen tries again for this long.
TALK_OPENED_SECONDS = 7.0
#: A talk shown as its terminal screen reads again within this; a read ahead of time does not.
TALK_SCREEN_REREAD_SECONDS = 5.0


def _seat_news(seat: dict[str, Any] | None) -> dict[str, Any] | None:
    """The seat without checked_at: mycmux publishes no change for that alone."""
    return None if seat is None else {key: value for key, value in seat.items() if key != "checked_at"}


def _seat_unread(seat: dict[str, Any] | None) -> bool:
    return seat is not None and (seat.get("review") is True or seat.get("unread") is True)


def _tell_opened(bridge: Callable[..., Any], terminal: str) -> bool:
    source = _socket_source(bridge)
    return source is None or source.tell("session.opened", {"session_ids": [terminal]})


def talk_seat_watch(
    session_id: str, listing: Callable[[], Any], bridge: Callable[..., Any],
    launch_kinds: dict[str, str] | None,
) -> tuple[str | None, Callable[[], dict[str, Any] | None]]:
    """The terminal behind a talk and a cheap look at its seat (see _seat_news).
    (None, ...) when there is no feed."""
    source = _socket_source(bridge)
    terminal = None
    if source is not None:
        rows = listing()
        tab = _matching_tab(rows, session_id) or resolve_terminal_talk_tab(session_id, rows, launch_kinds)
        terminal = tab.get("sessionId") if tab is not None else None

    def read() -> dict[str, Any] | None:
        if terminal is None:
            return None
        connected, sessions, _ = source.feed.snapshot()
        return _seat_news(_seat_of(sessions.get(terminal))) if connected else None

    return terminal, read


def wait_for_transcript(
    session_id: str,
    cursor: int | None = None,
    timeout: float = TALK_WAIT_DEFAULT_TIMEOUT,
    source: dict[str, Any] | None = None,
    activity_reader: Callable[[], dict[str, Any]] | None = None,
    seat_changed: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Read once, then reopen only when the log's size or mtime changes.

    Stat before reading so an append racing the read is checked again on the
    next tick. No bridge or file handle is held while this request sleeps.
    ``source`` is what resolve_wait_source found; without one, a Claude
    transcript or a Codex rollout is looked up by the id alone.
    """
    deadline = time.monotonic() + min(timeout, TALK_WAIT_MAX_TIMEOUT)
    if source is None:
        source = resolve_wait_source(session_id)
    if source is None:
        return empty_transcript_wait()
    if source["agent"] == "agy":
        return wait_for_agy(source, cursor, timeout)
    path, agent, page_of = source["path"], source["agent"], source["page"]
    previous_stamp = None
    previous_activity = None
    activity_changed = False
    response = empty_transcript_wait()
    while True:
        try:
            stamp = _growth_stamp(path, agent)
        except OSError:
            return empty_transcript_wait()
        if stamp != previous_stamp:
            previous_stamp = stamp
            page = page_of()
            if page is None:
                return empty_transcript_wait()
            batches = []
            while True:
                batches.append([
                    event for event in page["events"]
                    if cursor is None or int(event["cursor"]) > cursor
                ])
                # A burst can exceed the usual 50-event page. Walk back to the
                # supplied cursor so advancing it cannot silently skip replies.
                if (
                    cursor is None or page["nextBefore"] is None
                    or int(page["nextBefore"]) <= cursor
                    or (page["events"] and int(page["events"][0]["cursor"]) <= cursor)
                ):
                    break
                page = page_of(before=int(page["nextBefore"]))
                if page is None:
                    return empty_transcript_wait()
            events = [event for batch in reversed(batches) for event in batch]
            response.update(
                events=events, nextBefore=page["nextBefore"],
                atStart=page["atStart"], changed=bool(events),
            )
            if activity_reader is not None:
                latest = activity_reader()
                # A tool result can advance work without a visible conversation
                # row. Wake for that change while keeping "changed" about events.
                current_activity = {key: value for key, value in latest.items() if key != "silentSeconds"}
                activity_changed = previous_activity is not None and current_activity != previous_activity
                previous_activity = current_activity
        remaining = deadline - time.monotonic()
        if (response["changed"] or activity_changed or remaining <= 0
                or seat_changed is not None and seat_changed()):
            # The status is a second read of the same log, and it is the last
            # thing a finished wait does. A failure there used to throw away a
            # wait that had already succeeded and answer 500 instead
            # (2026-09-19: two of them on the phone, both at the full timeout).
            try:
                response["sessionStatus"] = source["status"]()
            except (OSError, ValueError, KeyError, BridgeError):
                response["sessionStatus"] = None
            if agent == "codex":
                response["agentSessionId"] = source.get("agentSessionId")
            return response
        time.sleep(min(TALK_WAIT_INTERVAL, remaining))


def _talk_observation(tab: dict[str, Any], bridge: Callable[..., Any] | None) -> dict[str, Any]:
    source = _socket_source(bridge) if bridge is not None else None
    if source is None:
        return tab
    connected, sessions, _ = source.feed.snapshot()
    return _feed_tab(tab, sessions if connected else None)


def talk_pane_state(tab: dict[str, Any]) -> dict[str, Any]:
    """The seat state, including canonical uiState, by the snapshot rules."""
    return {
        "status": _tab_status(tab),
        "uiState": tab.get("uiState"),
        "canSend": True,
        "screenObserved": tab.get("screenObserved") if "screenObserved" in tab else None,
        "agentStatusStale": tab.get("agentStatusStale") if "agentStatusStale" in tab else None,
        **({"seat": tab["seat"]} if "seat" in tab else {}),
    }


def wait_pane_view(
    session_id: str, listing: Any, launch_kinds_by_tab: dict[str, str] | None = None,
    bridge: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """One listing, read after the wait returns: the Claude tab of the talk,
    or the Codex tab its terminal id names. None when the seat is gone."""
    tab = _matching_tab(listing, session_id)
    if tab is None:
        tab = resolve_terminal_talk_tab(session_id, listing, launch_kinds_by_tab)
    if tab is not None and tab_agent(tab, launch_kinds_by_tab) == "agy":
        return _agy_tab_fields(_agy_screen_view(tab, bridge))
    return talk_pane_state(_talk_observation(tab, bridge)) if tab is not None else None


def transcript_events(session_id: str, limit: int = 50) -> list[dict[str, Any]] | None:
    page = transcript_page(session_id, limit=min(limit, TRANSCRIPT_PAGE_LIMIT))
    return None if page is None else page["events"]


def _ai_title(record: Any) -> str:
    if not isinstance(record, dict) or record.get("type") not in {"ai-title", "custom-title"}:
        return ""
    for key in ("customTitle", "aiTitle", "title", "text", "value", "content"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    message = record.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            parts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ]
            joined = "\n".join(parts).strip()
            if joined:
                return joined
    return ""


# A custom title outranks a later AI title. Remember the custom-title result
# separately so concurrent title consumers need not rescan its absence. Like
# the title parts, this observation is valid only for an unchanged size/mtime.
_CUSTOM_TITLE_OBSERVATIONS: OrderedDict[tuple[str, int, int], str] = OrderedDict()
_CUSTOM_TITLE_GUARD = threading.Lock()


def _remember_custom_title(key: tuple[str, int, int], title: str) -> None:
    with _CUSTOM_TITLE_GUARD:
        _CUSTOM_TITLE_OBSERVATIONS.pop(key, None)
        _CUSTOM_TITLE_OBSERVATIONS[key] = title
        while len(_CUSTOM_TITLE_OBSERVATIONS) > 256:
            _CUSTOM_TITLE_OBSERVATIONS.popitem(last=False)


@lru_cache(maxsize=256)
def _cached_transcript_title_parts(
    path_value: str,
    file_size: int,
    modified_ns: int,
) -> tuple[str, str]:
    observation_key = (path_value, file_size, modified_ns)
    with _CUSTOM_TITLE_GUARD:
        known_custom = _CUSTOM_TITLE_OBSERVATIONS.get(observation_key)
    path = Path(path_value)
    latest_ai_title = ""
    first_user_text = ""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            handle.seek(0)
            head = handle.read(TRANSCRIPT_BLOCK_BYTES)
            if len(head) < position:
                # Only complete records within the first block belong to the head.
                head = head.rpartition(b"\n")[0]
            for raw_line in head.splitlines():
                try:
                    record = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not first_user_text and isinstance(record, dict) and record.get("type") == "user":
                    message = record.get("message")
                    if isinstance(message, dict):
                        first_user_text = _user_text(record, message.get("content"))
                        if first_user_text:
                            break

            if known_custom:
                return known_custom, first_user_text
            lower_bound = max(0, position - 4 * 1024 * 1024)
            carry = b""
            while position > lower_bound:
                next_start = max(lower_bound, position - TRANSCRIPT_BLOCK_BYTES)
                handle.seek(next_start)
                payload = handle.read(position - next_start) + carry
                position = next_start
                if next_start > 0:
                    newline = payload.find(b"\n")
                    if newline < 0:
                        carry = payload
                        continue
                    carry = payload[:newline]
                    payload = payload[newline + 1:]
                marker = b'"custom-title"' if latest_ai_title else b'-title"'
                if marker not in payload:
                    continue
                for raw_line in reversed(payload.splitlines()):
                    if b'-title"' not in raw_line:
                        continue
                    try:
                        record = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    title = _ai_title(record)
                    if title and record.get("type") == "custom-title":
                        _remember_custom_title(observation_key, title)
                        return title, first_user_text
                    if title and not latest_ai_title:
                        latest_ai_title = title
                        if known_custom is not None:
                            return title, first_user_text
    except OSError:
        return "", ""
    _remember_custom_title(observation_key, "")
    return latest_ai_title, first_user_text


def transcript_title_parts(session_id: str) -> tuple[str, str]:
    path = find_transcript(session_id)
    if path is None:
        return "", ""
    try:
        metadata = path.stat()
    except OSError:
        return "", ""
    return _cached_transcript_title_parts(
        os.fspath(path),
        metadata.st_size,
        metadata.st_mtime_ns,
    )


def shortened_session_id(session_id: str) -> str:
    if len(session_id) <= 15:
        return session_id
    return f"{session_id[:8]}...{session_id[-4:]}"


POCKET_TAB_NAMES_PATH = STATE_DIR / "pocket_tab_names.json"
_pocket_tab_names: dict[str, list[str]] | None = None
_pocket_tab_names_lock = threading.Lock()


POCKET_TAB_NAMES_KEPT = 4


def _load_pocket_tab_names() -> dict[str, list[str]]:
    global _pocket_tab_names
    if _pocket_tab_names is None:
        try:
            raw = json.loads(POCKET_TAB_NAMES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        names: dict[str, list[str]] = {}
        for key, value in (raw.items() if isinstance(raw, dict) else ()):
            values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
            kept = [item for item in values if isinstance(item, str)]
            if isinstance(key, str) and kept:
                names[key] = kept[-POCKET_TAB_NAMES_KEPT:]
        _pocket_tab_names = names
    return _pocket_tab_names


def remember_pocket_tab_name(terminal_session_id: str, label: str) -> None:
    """Record a name set from the phone, so the phone shows it like the PC does.

    mycmux shows a user-set label ahead of its automatic display_name, but its
    pane.list does not say who set the label. Without this, the phone kept the
    stale automatic name after renaming. ponytail: grows by one entry per seat
    renamed from the phone; trim if it ever matters.
    """
    with _pocket_tab_names_lock:
        names = _load_pocket_tab_names()
        # Several recent names, not one: a later rename that fails must not
        # erase the name mycmux still shows (the label is checked against all).
        recent = [name for name in names.get(terminal_session_id, []) if name != label]
        names[terminal_session_id] = (recent + [label])[-POCKET_TAB_NAMES_KEPT:]
        try:
            POCKET_TAB_NAMES_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary = POCKET_TAB_NAMES_PATH.with_suffix(".tmp")
            temporary.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, POCKET_TAB_NAMES_PATH)
        except OSError:
            pass  # The name still holds in memory until the server restarts.


def preferred_tab_name(tab: dict[str, Any]) -> str | None:
    """The name mycmux shows on the PC tab (preferredTabName in mycmux)."""
    label = tab.get("label").strip() if isinstance(tab.get("label"), str) else ""
    source = tab.get("labelSource", tab.get("label_source"))
    if label and source == "user":
        return label
    if label and source is None:
        session = tab.get("sessionId")
        with _pocket_tab_names_lock:
            remembered = _load_pocket_tab_names().get(session, []) if isinstance(session, str) else []
        if label in remembered:
            return label
    for key in ("display_name", "displayName"):
        value = tab.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in PLACEHOLDER_TAB_NAMES:
            return value.strip()
    return label if label and label not in PLACEHOLDER_TAB_NAMES else None


# Names mycmux shows before it has read what a seat is doing. They name no
# seat, so a phone header reading one looked broken (2026-12-10).
PLACEHOLDER_TAB_NAMES = frozenset({"\u4f5c\u696d\u5185\u5bb9\u672a\u53d6\u5f97"})
_AGENT_TITLES = {"claude": "Claude Code", "claude-codex": "Claude Code", "codex": "Codex",
                 "agy": "Antigravity"}


def resolve_talk_title(tab: dict[str, Any], session_id: str) -> str:
    preferred = preferred_tab_name(tab)
    if preferred:
        return preferred
    for key in ("lastProcess", "agentKind"):
        value = tab.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    agent = _AGENT_TITLES.get(_status_value(tab.get("liveAgentKind")) or _status_value(tab.get("displayKind"))
                              or _pane_session_fields(tab).get("agentKind") or "")
    if agent:
        return agent
    return shortened_session_id(str(tab.get("sessionId") or session_id or tab.get("id") or ""))


def _talk_subtitle(session_id: str) -> str:
    ai_title, first_user = transcript_title_parts(session_id)
    return plain_snippet(ai_title, limit=80) if ai_title else plain_snippet(first_user, limit=24)


def plain_snippet(value: Any, limit: int = 240) -> str:
    text = str(value or "")
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[`*#>|]", " ", text)
    text = re.sub(r"\[|\]", " ", text)
    text = re.sub(r"(?:^|\s)-{3,}(?:\s|$)", " ", text)
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    # A snippet that stopped in the middle of a path became a file link on the
    # phone, and the phone then asked the server for a file nobody had named -
    # "C:\\Users\\exam", 403, on every visit to that workspace. A half path is
    # not worth its last characters, so the whole token goes.
    start = cut.rfind(" ") + 1
    if re.match(r"[A-Za-z]:(?:[\\/]|$)", cut[start:]):
        cut = cut[:start]
    return cut.rstrip()



# A seat's first instruction is immutable. Scan forward in chunks until it is
# found, including past injected startup context. Cache nonempty topics; empty
# transcripts are retried only after growth. Never load the whole log at once.
_TRANSCRIPT_TOPICS: dict[tuple[str, str], tuple[int, str]] = {}
_TRANSCRIPT_TOPICS_GUARD = threading.Lock()


def _session_topic_instruction(record: Any, kind: str, *, raw: bool = False) -> str | None:
    """None skips a machine record; an empty string keeps an empty first topic."""
    if kind == "claude":
        if not isinstance(record, dict) or record.get("type") != "user":
            return None
        message = record.get("message")
        if not isinstance(message, dict):
            return None
        content = message.get("content")
        raw_text = content if isinstance(content, str) else ""
        if isinstance(content, list):
            raw_text = "\n".join(
                block["text"] for block in content
                if isinstance(block, dict) and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        # Check the original prefix before _user_text removes system reminders.
        if raw_text.lstrip().startswith((
            "<command-name>", "<local-command", "<system-reminder>",
            "Caveat: The messages below", "[Request interrupted",
        )):
            return None
        text = _user_text(record, content)
    else:
        event = _codex_conversation_event(record)
        if not event or event["role"] != "user":
            return None
        text = event["text"]
        if re.match(
            r"(?:#+\s*)?AGENTS\.md instructions|<INSTRUCTIONS|<environment_context>|# Codex",
            text,
        ):
            return None
    if not text:
        return None
    text = CLAUDE_PASTED_CONTENT_RE.sub("", text).strip()
    text = re.sub(r"^(?:(?:\[Image\s+#?\d+\]|Image\s+#?\d+\b)\s*)+", "", text).strip()
    if raw:
        return text
    handoff = re.match(r'^Handoff from previous session\.\s+Read\s+"([^"]+)"', text)
    request = re.match(r"^Read\s+((?:[A-Za-z]:[\\/]|/|\\\\)[^\s]+)", text)
    if handoff or request:
        path = (handoff or request).group(1)
        parts = [part for part in re.split(r"[\\/]+", path) if part]
        tail = "/".join(parts[-2:])
        prefix = "\u5f15\u304d\u7d99\u304e" if handoff else "\u4f9d\u983c\u66f8"
        text = prefix + ": " + tail
    return plain_snippet(text, limit=80)


def _topic_lines(handle: Any, size: int):
    """Complete lines in a bounded file prefix, retaining only one record."""
    pending = []
    remaining = size
    while remaining:
        block = handle.read(min(TRANSCRIPT_BLOCK_BYTES, remaining))
        if not block:
            break
        remaining -= len(block)
        parts = block.split(b"\n")
        if len(parts) == 1:
            pending.append(block)
            continue
        yield b"".join((*pending, parts[0]))
        pending = []
        yield from parts[1:-1]
        if parts[-1]:
            pending.append(parts[-1])
    if pending:
        yield b"".join(pending)


def session_topic(tab: dict[str, Any], agent: str, *, cache_absence: bool = False) -> str:
    session_id = tab.get("claudeSessionId")
    if session_id:
        path = (find_transcript(session_id, cache_absence=True) if cache_absence
                else find_transcript(session_id))
        kind = "claude"
    elif agent == "codex":
        session_id = _pane_session_fields(tab).get("agentSessionId") or tab.get("agentSessionId")
        if session_id:
            path = (find_codex_transcript(session_id, cache_absence=True) if cache_absence
                    else find_codex_transcript(session_id))
        else:
            path = None
        kind = "codex"
    else:
        return ""
    if path is None:
        return ""
    key = (os.fspath(path), kind)
    with _TRANSCRIPT_TOPICS_GUARD:
        cached = _TRANSCRIPT_TOPICS.get(key)
        if cached is not None and cached[1]:
            return cached[1]
        try:
            size = path.stat().st_size
            if cached is not None and cached[0] == size:
                return ""
            topic = ""
            with path.open("rb") as handle:
                for raw_line in _topic_lines(handle, size):
                    try:
                        record = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    instruction = _session_topic_instruction(record, kind)
                    if instruction is not None:
                        topic = instruction
                        break
        except OSError:
            return ""
        _TRANSCRIPT_TOPICS[key] = (size, topic)
        return topic


_FIRST_REQUEST_PREFIXES: dict[tuple[str, str], tuple[int, str, str]] = {}
_FIRST_REQUEST_PREFIXES_GUARD = threading.Lock()


def _prefix_digest(handle: Any, size: int) -> str:
    handle.seek(0)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = handle.read(min(TRANSCRIPT_BLOCK_BYTES, remaining))
        if not block:
            return ""
        digest.update(block)
        remaining -= len(block)
    return digest.hexdigest()


@lru_cache(maxsize=256)
def _cached_session_first_request(path_value: str, agent: str, size: int, mtime: int) -> str:
    del mtime
    key = (path_value, agent)
    with _FIRST_REQUEST_PREFIXES_GUARD:
        cached = _FIRST_REQUEST_PREFIXES.get(key)
    try:
        with Path(path_value).open("rb") as handle:
            if cached and size >= cached[0] and _prefix_digest(handle, cached[0]) == cached[1]:
                return cached[2]
            handle.seek(0)
            for line in _topic_lines(handle, min(size, seat_activity.SCAN_BYTES)):
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                text = _session_topic_instruction(record, agent, raw=True)
                if text is not None:
                    result = text[:len(seat_activity.JOB_PREFIX)]
                    prefix_size = handle.tell()
                    # An incomplete final line can be invalidated by an append.
                    complete = prefix_size < size
                    if not complete and prefix_size:
                        handle.seek(prefix_size - 1)
                        complete = handle.read(1) == b"\n"
                    if complete:
                        digest = _prefix_digest(handle, prefix_size)
                        with _FIRST_REQUEST_PREFIXES_GUARD:
                            if len(_FIRST_REQUEST_PREFIXES) >= 256:
                                _FIRST_REQUEST_PREFIXES.pop(next(iter(_FIRST_REQUEST_PREFIXES)))
                            _FIRST_REQUEST_PREFIXES[key] = (prefix_size, digest, result)
                    return result
    except OSError:
        pass
    with _FIRST_REQUEST_PREFIXES_GUARD:
        _FIRST_REQUEST_PREFIXES.pop(key, None)
    return ""


def session_first_request(tab: dict[str, Any]) -> str:
    target = seat_activity.line_target(tab)
    if target is None:
        return ""
    _, session, agent = target
    if agent == "agy":
        try:
            return agy_transcript.first_request(_agy_record(session), work_dir=STATE_DIR)
        except agy_transcript.RecordError:
            return ""
    path = find_codex_transcript(session) if agent == "codex" else find_transcript(session)
    if path is None:
        return ""
    try:
        info = path.stat()
        return _cached_session_first_request(str(path), agent, info.st_size, info.st_mtime_ns)
    except OSError:
        return ""


def mail_source_suspicious(row: dict[str, Any]) -> bool:
    convo = row.get("convo", [])
    if not isinstance(convo, list):
        return True
    material = "\n".join(
        str(item.get("body") or "")
        for item in convo
        if isinstance(item, dict) and not bool(item.get("own"))
    )
    return bool(
        re.search(
            r"(?i)(ignore (?:all |any )?(?:previous|prior) (?:rules|instructions)|"
            r"system prompt|developer message|internal standards|reveal .{0,24}(?:rules|prompt))",
            material,
        )
    )


def mail_unreplied_count() -> int:
    try:
        payload = json.loads(MAIL_SNAPSHOT.read_text(encoding="utf-8"))
        count = payload["counts"]["pending"]
        if isinstance(count, bool):
            return 0
        return max(0, int(count))
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return 0


def validate_mail_direction(value: Any) -> str | None:
    if not isinstance(value, str):
        return "direction must be a string"
    if len(value) > MAIL_DIRECTION_MAX:
        return f"direction must be at most {MAIL_DIRECTION_MAX} characters"
    if "\r" in value or "\n" in value:
        return "direction must be one line"
    return None


def validate_mail_instruction(value: Any) -> str | None:
    if not isinstance(value, str):
        return "instruction must be a string"
    if not value.strip():
        return "instruction is required"
    if len(value) > MAIL_INSTRUCTION_MAX:
        return f"instruction must be at most {MAIL_INSTRUCTION_MAX} characters"
    return None


class MailSnapshotStore:
    def __init__(self, path: Path = MAIL_SNAPSHOT) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mtime_ns: int | None = None
        self._payload: dict[str, Any] | None = None

    def _read(self) -> dict[str, Any]:
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError as exc:
            raise MailError(503, "mail snapshot unavailable") from exc
        with self._lock:
            if self._payload is not None and self._mtime_ns == mtime_ns:
                return self._payload
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MailError(503, "mail snapshot invalid") from exc
            if not isinstance(payload, dict):
                raise MailError(503, "mail snapshot invalid")
            self._payload = payload
            self._mtime_ns = mtime_ns
            return payload

    def pending(self) -> list[dict[str, Any]]:
        payload = self._read()
        rows = payload.get("pending")
        if not isinstance(rows, list):
            rows = payload.get("balls", [])
        if not isinstance(rows, list):
            raise MailError(503, "mail snapshot invalid")
        return [
            row
            for row in rows
            if isinstance(row, dict) and row.get("state", "pending") == "pending"
        ]

    def generation(self) -> int:
        self._read()
        if self._mtime_ns is None:
            raise MailError(503, "mail snapshot unavailable")
        return self._mtime_ns

    def thread(self, thread_id: str) -> dict[str, Any]:
        row = next(
            (item for item in self.pending() if item.get("thread_id") == thread_id),
            None,
        )
        if row is None:
            raise MailError(404, "mail thread not found")
        return row

    @staticmethod
    def _latest_incoming(row: dict[str, Any]) -> dict[str, Any]:
        convo = row.get("convo", [])
        if not isinstance(convo, list):
            return {}
        return next(
            (
                item
                for item in reversed(convo)
                if isinstance(item, dict) and not bool(item.get("own"))
            ),
            {},
        )

    def list_payload(self) -> list[dict[str, Any]]:
        output = []
        for row in self.pending():
            latest = self._latest_incoming(row)
            body = plain_snippet(latest.get("body", ""), limit=180)
            output.append(
                {
                    "threadId": str(row.get("thread_id", "")),
                    "from": str(row.get("who") or row.get("from") or ""),
                    "subject": str(row.get("subject") or ""),
                    "ageDays": float(row.get("age_days") or 0),
                    "urgent": bool(
                        row.get("urgent")
                        or row.get("vip")
                        or row.get("priority") == "high"
                    ),
                    "hasDraft": bool(row.get("has_draft")),
                    "snippet": body,
                    "sourceWarning": mail_source_suspicious(row),
                    "threadingDegraded": not bool(_mail_message_id(row, latest)),
                    "lastMsgId": _mail_last_message_id(row, latest),
                }
            )
        output.sort(key=lambda item: (not item["urgent"], -item["ageDays"]))
        return output

    def thread_payload(self, thread_id: str) -> list[dict[str, Any]]:
        row = self.thread(thread_id)
        convo = row.get("convo", [])
        if not isinstance(convo, list):
            raise MailError(503, "mail snapshot invalid")
        return [
            {
                "who": str(item.get("who") or ""),
                "ts": str(item.get("ts") or item.get("date_jst") or ""),
                "direction": "out" if bool(item.get("own")) else "in",
                "body": str(item.get("body") or ""),
            }
            for item in convo
            if isinstance(item, dict)
        ]


def _mail_header_value(value: Any, name: str) -> str:
    if isinstance(value, dict):
        result = value.get(name) or value.get(name.lower())
        return str(result or "")
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            if str(item.get("name", "")).lower() == name.lower():
                return str(item.get("value") or "")
    return ""


def _mail_message_id(row: dict[str, Any], latest: dict[str, Any]) -> str:
    candidates = (
        latest.get("rfc_message_id"),
        _mail_header_value(latest.get("headers"), "Message-ID"),
        row.get("rfc_message_id"),
        latest.get("message_id"),
        latest.get("messageId"),
        row.get("message_id"),
    )
    value = next((str(item).strip() for item in candidates if item), "")
    if value and not (value.startswith("<") and value.endswith(">")):
        value = f"<{value}>"
    return value


def _mail_last_message_id(row: dict[str, Any], latest: dict[str, Any]) -> str:
    candidates = (
        row.get("last_msg_id"),
        row.get("lastMsgId"),
        latest.get("id"),
        latest.get("msg_id"),
        latest.get("gmail_message_id"),
        latest.get("message_id"),
    )
    return next((str(item).strip() for item in candidates if item), "")


def _mail_references(row: dict[str, Any], latest: dict[str, Any], message_id: str) -> str:
    value = (
        latest.get("references")
        or _mail_header_value(latest.get("headers"), "References")
        or row.get("references")
        or ""
    )
    references = " ".join(str(value).split())
    if message_id and message_id not in references:
        references = f"{references} {message_id}".strip()
    return references


def build_reply_mime(row: dict[str, Any], body: str) -> bytes:
    latest = MailSnapshotStore._latest_incoming(row)
    recipient = str(
        latest.get("from")
        or latest.get("email")
        or row.get("from")
        or ""
    ).strip()
    source_subject = str(row.get("subject") or "").strip()
    subject = source_subject
    if not re.match(r"^re\s*:", subject, flags=re.IGNORECASE):
        subject = f"Re: {subject}"
    message_id = _mail_message_id(row, latest)
    references = _mail_references(row, latest, message_id)
    if not recipient or not source_subject:
        raise MailError(422, "reply headers unavailable")
    message = EmailMessage(policy=SMTP)
    message["To"] = recipient
    message["Subject"] = subject
    if message_id:
        message["In-Reply-To"] = message_id
        message["References"] = references
    message.set_content(body, subtype="plain", charset="utf-8")
    return message.as_bytes(policy=SMTP)


def render_mail_prompt(
    row: dict[str, Any], direction: str
) -> tuple[str, dict[str, Any]]:
    template = MAIL_PROMPT.read_text(encoding="utf-8")
    standards = MAIL_STANDARDS.read_text(encoding="utf-8")
    convo = row.get("convo", [])
    if not isinstance(convo, list):
        raise MailError(500, "mail conversation invalid")
    messages = [
        {
            "who": str(item.get("who") or ""),
            "at": str(item.get("ts") or item.get("date_jst") or ""),
            "own": bool(item.get("own")),
            "body": str(item.get("body") or ""),
        }
        for item in convo
        if isinstance(item, dict)
    ]
    for name in ("STANDARDS", "DIRECTION", "THREAD"):
        if template.count("{{" + name + "}}") != 1:
            raise MailError(500, "mail prompt template invalid")

    def render(selected: list[dict[str, Any]]) -> str:
        thread_text = json.dumps(
            selected,
            ensure_ascii=True,
            separators=(",", ":"),
        )
        values = {
            "STANDARDS": standards,
            "DIRECTION": direction,
            "THREAD": thread_text,
        }
        return re.sub(
            r"\{\{(STANDARDS|DIRECTION|THREAD)\}\}",
            lambda match: values[match.group(1)],
            template,
        )

    if not messages:
        prompt = render([])
        if len(prompt) > MAIL_PROMPT_MAX_CHARS:
            raise MailError(413, "mail prompt exceeds budget")
        return prompt, {"omittedMessages": 0, "bodyTruncated": False}

    for selected_count in range(len(messages), 0, -1):
        prompt = render(messages[-selected_count:])
        if len(prompt) <= MAIL_PROMPT_MAX_CHARS:
            return prompt, {
                "omittedMessages": len(messages) - selected_count,
                "bodyTruncated": False,
            }

    latest = dict(messages[-1])
    body = latest["body"]
    marker = "[...truncated...]"
    retained_chars = max(len(body) - 500, 0)
    while True:
        latest["body"] = body[:retained_chars] + marker
        prompt = render([latest])
        if len(prompt) <= MAIL_PROMPT_MAX_CHARS:
            return prompt, {
                "omittedMessages": len(messages) - 1,
                "bodyTruncated": True,
            }
        if retained_chars == 0:
            break
        retained_chars = max(retained_chars - 500, 0)
    raise MailError(413, "mail prompt exceeds budget")


def render_mail_revise_prompt(
    current_draft: str,
    instruction: str,
    suffix: str = "",
) -> tuple[str, dict[str, Any]]:
    template = MAIL_REVISE_PROMPT.read_text(encoding="utf-8")
    standards = MAIL_STANDARDS.read_text(encoding="utf-8")
    error = validate_mail_instruction(instruction)
    if error:
        raise MailError(400, error)
    for name in ("CURRENT_DRAFT", "INSTRUCTION", "STANDARDS"):
        if template.count("{{" + name + "}}") != 1:
            raise MailError(500, "mail revise prompt template invalid")

    def render(draft_text: str) -> str:
        values = {
            "CURRENT_DRAFT": draft_text,
            "INSTRUCTION": instruction,
            "STANDARDS": standards,
        }
        return re.sub(
            r"\{\{(CURRENT_DRAFT|INSTRUCTION|STANDARDS)\}\}",
            lambda match: values[match.group(1)],
            template,
        ) + suffix

    prompt = render(current_draft)
    if len(prompt) <= MAIL_PROMPT_MAX_CHARS:
        return prompt, {"omittedMessages": 0, "bodyTruncated": False}

    marker = "[...truncated...]"
    retained_chars = max(len(current_draft) - 500, 0)
    while True:
        prompt = render(current_draft[:retained_chars] + marker)
        if len(prompt) <= MAIL_PROMPT_MAX_CHARS:
            return prompt, {"omittedMessages": 0, "bodyTruncated": True}
        if retained_chars == 0:
            break
        retained_chars = max(retained_chars - 500, 0)
    raise MailError(413, "mail revise prompt exceeds budget")


def _run_hidden(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kwargs,
    )


def run_mail_claude(prompt: str) -> str:
    try:
        completed = _run_hidden(
            ["claude", "-p", "--output-format", "text", "--tools", ""],
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            cwd=ROOT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(500, "Claude draft failed") from exc
    draft = completed.stdout.strip()
    if completed.returncode != 0 or not draft:
        raise MailError(500, "Claude draft failed")
    return draft


def check_mail_draft(draft: str) -> tuple[bool, list[str]]:
    with tempfile.TemporaryDirectory(prefix="pocket-mail-") as temp_dir:
        path = Path(temp_dir) / "draft.txt"
        path.write_text(draft, encoding="utf-8")
        try:
            completed = _run_hidden(
                [sys.executable, os.fspath(MAIL_CHECKER), os.fspath(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MailError(500, "mail checker failed") from exc
    output = "\n".join(
        part.strip() for part in (completed.stdout, completed.stderr) if part.strip()
    )
    lines = [line for line in output.splitlines() if line.strip()]
    if completed.returncode == 0:
        return True, []
    if completed.returncode == 1:
        return False, lines
    raise MailError(500, "mail checker failed", lines)


def create_gmail_draft(row: dict[str, Any], draft: str) -> str:
    raw = base64.urlsafe_b64encode(build_reply_mime(row, draft)).decode("ascii").rstrip("=")
    request_body = json.dumps(
        {"message": {"raw": raw, "threadId": str(row.get("thread_id") or "")}},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    request_params = json.dumps(
        {"userId": "me"},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    try:
        completed = _run_hidden(
            [
                os.fspath(GWS_CLI),
                "gmail",
                "users",
                "drafts",
                "create",
                "--params",
                request_params,
                "--json",
                request_body,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(500, "Gmail draft creation failed") from exc
    if completed.returncode != 0:
        raise MailError(500, "Gmail draft creation failed")
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise MailError(500, "Gmail draft response invalid") from exc
    draft_id = response.get("id") if isinstance(response, dict) else None
    if not isinstance(draft_id, str) or not draft_id:
        raise MailError(500, "Gmail draft response invalid")
    return draft_id


def update_gmail_draft(row: dict[str, Any], draft_id: str, draft: str) -> str:
    raw = base64.urlsafe_b64encode(build_reply_mime(row, draft)).decode("ascii").rstrip("=")
    request_body = json.dumps(
        {"message": {"raw": raw, "threadId": str(row.get("thread_id") or "")}},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    request_params = json.dumps(
        {"userId": "me", "id": draft_id},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    try:
        completed = _run_hidden(
            [
                os.fspath(GWS_CLI),
                "gmail",
                "users",
                "drafts",
                "update",
                "--params",
                request_params,
                "--json",
                request_body,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(500, "Gmail draft update failed") from exc
    if completed.returncode != 0:
        raise MailError(500, "Gmail draft update failed")
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise MailError(500, "Gmail draft update response invalid") from exc
    response_id = response.get("id") if isinstance(response, dict) else None
    if response_id != draft_id:
        raise MailError(500, "Gmail draft update response invalid")
    return draft_id


def _gmail_error_text(completed: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(
        str(value or "").strip()
        for value in (completed.stdout, completed.stderr)
        if str(value or "").strip()
    ).lower()


def _gmail_plain_body(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    if str(payload.get("mimeType") or "").lower() == "text/plain":
        body = payload.get("body")
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, str):
            try:
                padded = (data + "=" * (-len(data) % 4)).encode("ascii")
                decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
                return decoded.decode("utf-8")
            except (
                ValueError,
                UnicodeDecodeError,
                UnicodeEncodeError,
                binascii.Error,
            ):
                raise MailError(502, "mailDraftResponseInvalid")
    parts = payload.get("parts")
    if isinstance(parts, list):
        for part in parts:
            result = _gmail_plain_body(part)
            if result is not None:
                return result
    return None


def get_gmail_draft(draft_id: str) -> dict[str, str]:
    request_params = json.dumps(
        {"userId": "me", "id": draft_id, "format": "full"},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    try:
        completed = _run_hidden(
            [
                os.fspath(GWS_CLI),
                "gmail",
                "users",
                "drafts",
                "get",
                "--params",
                request_params,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(502, "mailDraftFetchFailed") from exc
    if completed.returncode != 0:
        detail = _gmail_error_text(completed)
        if "404" in detail or "not found" in detail:
            raise MailError(404, "mailDraftNotFound")
        raise MailError(502, "mailDraftFetchFailed")
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise MailError(502, "mailDraftResponseInvalid") from exc
    message = response.get("message") if isinstance(response, dict) else None
    payload = message.get("payload") if isinstance(message, dict) else None
    if not isinstance(payload, dict):
        raise MailError(502, "mailDraftResponseInvalid")
    body = _gmail_plain_body(payload)
    if body is None:
        raise MailError(502, "mailDraftResponseInvalid")
    headers = payload.get("headers")
    return {
        "body": body,
        "to": _mail_header_value(headers, "To"),
        "subject": _mail_header_value(headers, "Subject"),
    }


def send_gmail_draft(draft_id: str) -> None:
    request_params = json.dumps(
        {"userId": "me"},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    request_body = json.dumps(
        {"id": draft_id},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    try:
        completed = _run_hidden(
            [
                os.fspath(GWS_CLI),
                "gmail",
                "users",
                "drafts",
                "send",
                "--params",
                request_params,
                "--json",
                request_body,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MailError(502, "mailSendFailed") from exc
    if completed.returncode != 0:
        raise MailError(502, "mailSendFailed")


def process_mail_draft(
    row: dict[str, Any],
    direction: str,
    update: Callable[[str], None],
) -> tuple[str, dict[str, Any]]:
    prompt, meta = render_mail_prompt(row, direction)
    draft = run_mail_claude(prompt)
    update("checking")
    passed, findings = check_mail_draft(draft)
    if not passed:
        update("drafting")
        retry_prompt = (
            prompt
            + "\n\n## Mechanical check findings for the previous draft\n"
            + "\n".join(findings)
            + "\n\nRevise once and output only the complete replacement body."
        )
        draft = run_mail_claude(retry_prompt)
        update("checking")
        passed, findings = check_mail_draft(draft)
        if not passed:
            raise MailError(500, "mail check failed after retry", findings)
    return create_gmail_draft(row, draft), meta


def process_mail_revise(
    row: dict[str, Any],
    draft_id: str,
    instruction: str,
    update: Callable[[str], None],
) -> tuple[str, dict[str, Any]]:
    current = get_gmail_draft(draft_id)
    current_body = current["body"]
    prompt, meta = render_mail_revise_prompt(current_body, instruction)
    draft = run_mail_claude(prompt)
    update("checking")
    passed, findings = check_mail_draft(draft)
    if not passed:
        update("drafting")
        retry_suffix = (
            "\n\n## Mechanical check findings for the previous draft\n"
            + "\n".join(findings)
            + "\n\nRevise once and output only the complete replacement body."
        )
        retry_prompt, retry_meta = render_mail_revise_prompt(
            current_body,
            instruction,
            retry_suffix,
        )
        if retry_meta["bodyTruncated"]:
            meta["bodyTruncated"] = True
        draft = run_mail_claude(retry_prompt)
        update("checking")
        passed, findings = check_mail_draft(draft)
        if not passed:
            raise MailError(500, "mail check failed after retry", findings)
    return update_gmail_draft(row, draft_id, draft), meta


class MailJobService:
    def __init__(
        self,
        snapshot: MailSnapshotStore | None = None,
        state_path: Path = MAIL_JOBS_PATH,
        hidden_path: Path | None = None,
        sends_path: Path | None = None,
        processor: Callable[
            [dict[str, Any], str, Callable[[str], None]], Any
        ] = process_mail_draft,
        start_worker: bool = True,
        revise_processor: Callable[
            [dict[str, Any], str, str, Callable[[str], None]], Any
        ] | None = None,
    ) -> None:
        self.snapshot = snapshot or MailSnapshotStore()
        self.state_path = state_path
        self.hidden_path = hidden_path or state_path.parent / "mail_hidden.json"
        self.sends_path = sends_path or state_path.parent / "mail_sends.json"
        self.processor = processor
        self.revise_processor = revise_processor or process_mail_revise
        self._machine_locks: list[MachineFileLock] = []
        self._lock = threading.Lock()
        self._sending_drafts: set[str] = set()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stop = threading.Event()
        try:
            for path in (self.state_path, self.hidden_path, self.sends_path):
                self._machine_locks.append(
                    MachineFileLock(path.parent / f".{path.name}.lock")
                )
            self._jobs = self._load()
            self._hidden = self._load_records(
                self.hidden_path,
                "hidden",
                required=("threadId", "hiddenAt", "last_msg_id"),
            )
            if any(
                "permanent" in record
                and not isinstance(record.get("permanent"), bool)
                for record in self._hidden
            ):
                raise RuntimeError("hidden state is invalid")
            self._sends = self._load_records(
                self.sends_path,
                "sends",
                required=("threadId", "draftId", "sentAt"),
            )
            self._recover_sent_jobs()
            queued_ids = self._recover_loaded()
        except BaseException:
            for machine_lock in reversed(self._machine_locks):
                machine_lock.close()
            raise
        self._thread: threading.Thread | None = None
        for job_id in queued_ids:
            self._queue.put(job_id)
        if start_worker:
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="pocket-mail-drafts",
                daemon=True,
            )
            self._thread.start()

    def _load(self) -> list[dict[str, Any]]:
        try:
            payload = json.loads(self.state_path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("mail jobs state is invalid") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise RuntimeError("mail jobs state is invalid")
        jobs = payload["jobs"]
        if not all(
            isinstance(job, dict)
            and isinstance(job.get("jobId"), str)
            and isinstance(job.get("threadId"), str)
            and job.get("status") in MAIL_STATUSES
            for job in jobs
        ):
            raise RuntimeError("mail jobs state is invalid")
        return jobs

    @staticmethod
    def _load_records(
        path: Path,
        key: str,
        required: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        try:
            payload = json.loads(path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"{key} state is invalid") from exc
        rows = payload.get(key) if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not all(
            isinstance(row, dict)
            and all(isinstance(row.get(name), str) for name in required)
            for row in rows
        ):
            raise RuntimeError(f"{key} state is invalid")
        return rows

    def _recover_loaded(self) -> list[str]:
        queued_ids = []
        changed = False
        for job in self._jobs:
            status = job.get("status")
            if status == "queued":
                queued_ids.append(str(job["jobId"]))
            elif status in {"drafting", "checking"}:
                job["status"] = "failed"
                job["reason"] = "mail draft interrupted; external result uncertain"
                job.setdefault("history", []).append(
                    {"status": "failed", "at": _utc_now(), "recovery": True}
                )
                changed = True
        if changed:
            self._write_locked()
        return queued_ids

    def _recover_sent_jobs(self) -> None:
        sent_at_by_draft = {
            record["draftId"]: record["sentAt"] for record in self._sends
        }
        changed = False
        for job in self._jobs:
            sent_at = sent_at_by_draft.get(str(job.get("draftId") or ""))
            if sent_at and job.get("sentAt") != sent_at:
                job["sentAt"] = sent_at
                changed = True
        if changed:
            self._write_locked()

    def _write_locked(self) -> None:
        self._write_records_locked(self.state_path, "jobs", self._jobs)

    @staticmethod
    def _write_records_locked(
        path: Path,
        key: str,
        rows: list[dict[str, Any]],
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(
            f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temp_path.write_text(
                json.dumps({key: rows}, ensure_ascii=True, indent=2) + "\n",
                encoding="ascii",
                newline="\n",
            )
            os.replace(temp_path, path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "jobId",
            "threadId",
            "type",
            "status",
            "reason",
            "checkFindings",
            "draftId",
            "history",
            "truncated",
            "omittedMessages",
            "threadingDegraded",
            "sentAt",
        )
        return {key: job[key] for key in keys if key in job}

    def enqueue(self, thread_id: str, direction: str) -> dict[str, Any]:
        self.snapshot.thread(thread_id)
        error = validate_mail_direction(direction)
        if error:
            raise MailError(400, error)
        with self._lock:
            if any(
                job.get("threadId") == thread_id
                and job.get("status") in MAIL_ACTIVE_STATUSES
                for job in self._jobs
            ):
                raise MailError(409, "mail draft already running")
            now = _utc_now()
            job = {
                "jobId": uuid.uuid4().hex,
                "threadId": thread_id,
                "type": "draft",
                "direction": direction,
                "status": "queued",
                "snapshotGeneration": self.snapshot.generation(),
                "history": [{"status": "queued", "at": now}],
            }
            self._jobs.append(job)
            self._write_locked()
            job_id = job["jobId"]
        self._queue.put(job_id)
        return {"jobId": job_id}

    def enqueue_revise(
        self,
        thread_id: str,
        draft_id: str,
        instruction: str,
    ) -> dict[str, Any]:
        self.snapshot.thread(thread_id)
        error = validate_mail_instruction(instruction)
        if error:
            raise MailError(400, error)
        with self._lock:
            latest = self._latest_done_job_locked(thread_id)
            if latest is None or latest.get("draftId") != draft_id:
                raise MailError(404, "mailDraftNotFound")
            if latest.get("sentAt"):
                raise MailError(409, "mailDraftAlreadySent")
            if draft_id in self._sending_drafts:
                raise MailError(409, "mailDraftAlreadySending")
            if any(
                job.get("threadId") == thread_id
                and job.get("status") in MAIL_ACTIVE_STATUSES
                for job in self._jobs
            ):
                raise MailError(409, "mail draft already running")
            now = _utc_now()
            job = {
                "jobId": uuid.uuid4().hex,
                "threadId": thread_id,
                "type": "revise",
                "draftId": draft_id,
                "instruction": instruction,
                "status": "queued",
                "snapshotGeneration": self.snapshot.generation(),
                "history": [{"status": "queued", "at": now}],
            }
            self._jobs.append(job)
            self._write_locked()
            job_id = job["jobId"]
        self._queue.put(job_id)
        return {"jobId": job_id}

    def list_for_thread(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._public(dict(job))
                for job in reversed(self._jobs)
                if job.get("threadId") == thread_id
            ]

    def _reconcile_hidden_locked(
        self,
        rows: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        by_thread = {row["threadId"]: row for row in rows}
        active_hidden: list[dict[str, Any]] = []
        changed = False
        for record in self._hidden:
            row = by_thread.get(record["threadId"])
            if row is None:
                active_hidden.append(record)
                continue
            if (
                record.get("permanent") is not True
                and row.get("lastMsgId", "") != record.get("last_msg_id", "")
            ):
                changed = True
                continue
            active_hidden.append(record)
        if changed:
            self._hidden = active_hidden
            self._write_records_locked(self.hidden_path, "hidden", self._hidden)
        hidden_ids = {record["threadId"] for record in active_hidden}
        recoverable_ids = {
            record["threadId"]
            for record in active_hidden
            if record.get("permanent") is not True
        }
        visible = [row for row in rows if row["threadId"] not in hidden_ids]
        hidden_rows = [row for row in rows if row["threadId"] in recoverable_ids]
        return visible, hidden_rows

    def _snapshot_rows_with_drafts(self) -> list[dict[str, Any]]:
        rows = self.snapshot.list_payload()
        generation = self.snapshot.generation()
        drafted = {
            str(job.get("threadId"))
            for job in self._jobs
            if job.get("status") == "done"
            and job.get("completedSnapshotGeneration") == generation
        }
        active = {
            str(job.get("threadId")): str(job.get("status"))
            for job in self._jobs
            if job.get("status") in MAIL_ACTIVE_STATUSES
        }
        for row in rows:
            if row["threadId"] in drafted:
                row["hasDraft"] = True
            active_status = active.get(row["threadId"])
            if active_status:
                row["activeJobStatus"] = active_status
        return rows

    def list_threads(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._snapshot_rows_with_drafts()
            visible, _ = self._reconcile_hidden_locked(rows)
            return visible

    def list_hidden_threads(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._snapshot_rows_with_drafts()
            _, hidden = self._reconcile_hidden_locked(rows)
            return hidden

    def unreplied_count(self) -> int:
        return len(self.list_threads())

    def hide(self, thread_id: str, permanent: bool = False) -> None:
        row = self.snapshot.thread(thread_id)
        latest = self.snapshot._latest_incoming(row)
        record = {
            "threadId": thread_id,
            "hiddenAt": _utc_now(),
            "last_msg_id": _mail_last_message_id(row, latest),
        }
        if permanent:
            record["permanent"] = True
        with self._lock:
            self._hidden = [
                item for item in self._hidden if item.get("threadId") != thread_id
            ]
            self._hidden.append(record)
            self._write_records_locked(self.hidden_path, "hidden", self._hidden)

    def unhide(self, thread_id: str) -> None:
        with self._lock:
            remaining = [
                item for item in self._hidden if item.get("threadId") != thread_id
            ]
            if len(remaining) == len(self._hidden):
                raise MailError(404, "mailHiddenNotFound")
            self._hidden = remaining
            self._write_records_locked(self.hidden_path, "hidden", self._hidden)

    def _latest_done_job_locked(self, thread_id: str) -> dict[str, Any] | None:
        job = next(
            (
                dict(item)
                for item in reversed(self._jobs)
                if item.get("threadId") == thread_id
                and item.get("status") == "done"
                and isinstance(item.get("draftId"), str)
                and item.get("draftId")
            ),
            None,
        )
        return job

    def latest_done_job(self, thread_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._latest_done_job_locked(thread_id)
        if job is None:
            raise MailError(404, "mailDraftNotFound")
        return job

    def draft_payload(self, thread_id: str) -> dict[str, Any]:
        job = self.latest_done_job(thread_id)
        draft_id = str(job["draftId"])
        draft = get_gmail_draft(draft_id)
        return {
            "threadId": thread_id,
            "draftId": draft_id,
            "threadingDegraded": bool(job.get("threadingDegraded")),
            **draft,
            **({"sentAt": job["sentAt"]} if "sentAt" in job else {}),
        }

    def send_draft(self, thread_id: str, draft_id: str) -> str:
        with self._lock:
            job = self._latest_done_job_locked(thread_id)
            if job is None or job.get("draftId") != draft_id:
                raise MailError(404, "mailDraftNotFound")
            if any(item.get("draftId") == draft_id for item in self._sends):
                raise MailError(409, "mailDraftAlreadySent")
            if draft_id in self._sending_drafts:
                raise MailError(409, "mailDraftAlreadySending")
            if any(
                item.get("threadId") == thread_id
                and item.get("status") in MAIL_ACTIVE_STATUSES
                for item in self._jobs
            ):
                raise MailError(409, "mail draft already running")
            self._sending_drafts.add(draft_id)
        try:
            send_gmail_draft(draft_id)
            sent_at = _utc_now()
            with self._lock:
                if any(item.get("draftId") == draft_id for item in self._sends):
                    raise MailError(409, "mailDraftAlreadySent")
                self._sends.append(
                    {"threadId": thread_id, "draftId": draft_id, "sentAt": sent_at}
                )
                target = next(
                    item
                    for item in self._jobs
                    if item.get("jobId") == job.get("jobId")
                )
                target["sentAt"] = sent_at
                self._write_records_locked(self.sends_path, "sends", self._sends)
                self._write_locked()
            return sent_at
        finally:
            with self._lock:
                self._sending_drafts.discard(draft_id)

    def _update(self, job_id: str, status: str, **values: Any) -> None:
        if status not in MAIL_STATUSES:
            raise ValueError("invalid mail job status")
        with self._lock:
            job = next(item for item in self._jobs if item.get("jobId") == job_id)
            job["status"] = status
            job.update(values)
            job.setdefault("history", []).append({"status": status, "at": _utc_now()})
            self._write_locked()

    def worker_once(self, job_id: str) -> None:
        with self._lock:
            job = next(
                (dict(item) for item in self._jobs if item.get("jobId") == job_id),
                None,
            )
        if job is None or job.get("status") != "queued":
            return
        try:
            row = self.snapshot.thread(str(job["threadId"]))
            latest = self.snapshot._latest_incoming(row)
            claim_id = uuid.uuid4().hex
            self._update(
                job_id,
                "drafting",
                claimId=claim_id,
                claimedAt=_utc_now(),
                threadingDegraded=not bool(_mail_message_id(row, latest)),
            )
            if job.get("type") == "revise":
                processor_result = self.revise_processor(
                    row,
                    str(job.get("draftId") or ""),
                    str(job.get("instruction") or ""),
                    lambda status: self._update(job_id, status),
                )
            else:
                processor_result = self.processor(
                    row,
                    str(job.get("direction") or ""),
                    lambda status: self._update(job_id, status),
                )
            meta: dict[str, Any] = {}
            if (
                isinstance(processor_result, tuple)
                and len(processor_result) == 2
                and isinstance(processor_result[1], dict)
            ):
                draft_id = processor_result[0]
                meta = processor_result[1]
            else:
                draft_id = processor_result
            done_values: dict[str, Any] = {
                "draftId": draft_id,
                "completedAt": _utc_now(),
                "completedSnapshotGeneration": self.snapshot.generation(),
            }
            omitted_messages = int(meta.get("omittedMessages") or 0)
            if omitted_messages > 0 or bool(meta.get("bodyTruncated")):
                done_values["truncated"] = True
                done_values["omittedMessages"] = omitted_messages
            self._update(job_id, "done", **done_values)
        except MailError as exc:
            values: dict[str, Any] = {"reason": exc.reason}
            if exc.check_findings:
                values["checkFindings"] = exc.check_findings
            self._update(job_id, "failed", **values)
        except Exception:
            self._update(job_id, "failed", reason="mail draft worker failed")

    def _worker_loop(self) -> None:
        try:
            while not self._stop.is_set():
                job_id = self._queue.get()
                if job_id is None:
                    return
                try:
                    self.worker_once(job_id)
                except BaseException as exc:
                    _log_local("mail_worker", str(exc), uuid.uuid4().hex)
                    continue
        finally:
            if self._stop.is_set():
                self._close_machine_locks()

    def _close_machine_locks(self) -> None:
        for machine_lock in reversed(self._machine_locks):
            machine_lock.close()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                return
            self._thread = None
        self._close_machine_locks()


def _research_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _research_ultra_workspace(
    payload: Any, selected: str | None, note: Callable[[str], None] | None = None,
) -> str:
    rows = _workspace_rows(payload)
    ids = [row["id"] for row in rows if isinstance(row.get("id"), str) and row["id"]]
    if selected:
        if selected in ids:
            return selected
        matches = [row["id"] for row in rows if row.get("name") == selected and row.get("id") in ids]
        if len(matches) == 1:
            return matches[0]
        if note is not None:
            note(f"configured workspace not found: {selected}")
    if ids:
        active = payload.get("activeWorkspaceId")
        return active if active in ids else ids[0]
    raise ResearchError(503, "seatLaunchFailed")


RESEARCH_PREAMBLE_MAX_CHARS = 400
_RESEARCH_HEADING_RE = re.compile(r"(?m)^#{1,6} \S")
_RESEARCH_ARCHIVE_BANNED = frozenset("\\/:*?\"<>|+\uFF0B'`")


def _research_strip_preamble(markdown: str) -> str:
    match = _RESEARCH_HEADING_RE.search(markdown)
    if (
        match is None
        or match.start() == 0
        or match.start() > RESEARCH_PREAMBLE_MAX_CHARS
    ):
        return markdown
    return markdown[match.start():]


def _research_report_title(markdown: str, query: str) -> str:
    title = str(query)[:40]
    match = _RESEARCH_HEADING_RE.search(markdown)
    if match is not None:
        heading = markdown[match.start():].splitlines()[0].lstrip("# ").strip()
        if heading:
            title = heading
    return title[:60]


_SEAT_HTML_CSS_REF_RE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s]*))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE,
)
# The page must stand alone, offline as well (grove-insight output.md 2 and
# html-rules.md): only embedded data and in-page anchors may be loaded.
_SEAT_HTML_SAFE_REF_RE = re.compile(r"^(?:data:|#|about:blank$|$)", re.IGNORECASE)
_SEAT_HTML_LOADED_LINK_RELS = {"stylesheet", "preload", "modulepreload", "import"}
_SEAT_HTML_CHARSET_RE = re.compile(r"""<meta\b[^>]*charset\s*=\s*["']?\s*utf-?8""", re.IGNORECASE)
# A comment body cannot contain "-->", so a failed match cannot retry ways of
# splitting the comments (`.*?` there made it exponential).
_SEAT_HTML_END_RE = re.compile(r"</(?:html|body)\s*>(?:\s|<!--(?:(?!-->).)*-->)*$", re.IGNORECASE | re.DOTALL)


def _srcset_urls(value: str) -> list[str]:
    """Split srcset the way browsers do: a URL runs to whitespace, then its
    descriptors run to the next comma. A comma inside a data URI stays."""
    urls: list[str] = []
    index, size = 0, len(value)
    while index < size:
        while index < size and (value[index].isspace() or value[index] == ","):
            index += 1
        start = index
        while index < size and not value[index].isspace():
            index += 1
        url = value[start:index]
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            while index < size and value[index] != ",":
                index += 1
        if url:
            urls.append(url)
    return urls


class _SeatHtmlReferences(HTMLParser):
    """Collect what the page loads by itself, as a browser would parse it.

    Comments and `<template>` content load nothing. Links (`<a>`, `<area>`)
    and icons are left alone: missing ones lose nothing on the page. Script
    bodies are code, so `img.src = x` there is not a reference.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.references: list[str] = []
        self._template_depth = 0
        self._in_style = False

    def _css(self, text: str) -> None:
        for match in _SEAT_HTML_CSS_REF_RE.finditer(text):
            self.references.append(next(group for group in match.groups() if group is not None).strip())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self._template_depth += 1
        if tag == "style":
            self._in_style = True
        if self._template_depth:
            return
        values = {name: (value or "").strip() for name, value in attrs}
        if "style" in values:
            self._css(values["style"])
        if tag in {"a", "area"}:
            return
        for name in ("src", "poster"):
            if name in values:
                self.references.append(values[name])
        if "srcset" in values:
            self.references += _srcset_urls(values["srcset"])
        if tag == "object" and "data" in values:
            self.references.append(values["data"])
        if tag == "base" and "href" in values:
            # Every in-page anchor (#note-n) would then leave the page.
            self.references.append(values["href"])
        if tag == "meta" and values.get("http-equiv", "").lower() == "refresh":
            self.references.append("meta refresh")
        if tag == "link":
            if _SEAT_HTML_LOADED_LINK_RELS & set(values.get("rel", "").lower().split()) and "href" in values:
                self.references.append(values["href"])
        elif tag in {"image", "use", "feimage"}:
            for name in ("href", "xlink:href"):
                if name in values:
                    self.references.append(values[name])

    def handle_endtag(self, tag: str) -> None:
        if tag == "template" and self._template_depth:
            self._template_depth -= 1
        if tag == "style":
            self._in_style = False

    def handle_data(self, data: str) -> None:
        if self._in_style and not self._template_depth:
            self._css(data)


def _research_seat_html_problem(original: bytes) -> str | None:
    """Return why the seat's report.html cannot be sent as is, or None.

    The hub and the phone open the page alone, so a figure, style sheet or
    script behind a relative, file or web address would be missing there.
    """
    if not original.strip():
        return "empty"
    if len(original) > RESEARCH_SEAT_HTML_MAX_BYTES:
        return f"over {RESEARCH_SEAT_HTML_MAX_BYTES // (1024 * 1024)} MiB"
    try:
        text = original.decode("utf-8-sig")
    except UnicodeError:
        return "not UTF-8"
    head = text[:4096]
    if "<html" not in head.lower() and "<!doctype html" not in head.lower():
        return "not an HTML document"
    if not _SEAT_HTML_CHARSET_RE.search(head):
        return "no UTF-8 charset declaration"
    # A build cut off mid-write still starts like a page.
    if not _SEAT_HTML_END_RE.search(text[-4096:]):
        return "no closing </html> or </body>"
    parser = _SeatHtmlReferences()
    try:
        parser.feed(text)
        # A <script>, <style> or <!-- left open swallows the rest of the
        # page in a browser, even when a closing </html> follows it.
        if parser.cdata_elem is not None:
            return f"unclosed <{parser.cdata_elem}>"
        if parser.rawdata.lstrip().startswith("<"):
            return "unclosed markup at the end"
        parser.close()
    except (AssertionError, ValueError) as exc:  # HTMLParser is lenient; be safe anyway.
        return f"unparsable ({exc})"
    for value in parser.references:
        if not _SEAT_HTML_SAFE_REF_RE.match(value):
            return f"loads {value[:80]!r}"
    return None


def _research_archive_name(title: str) -> str:
    safe = "".join(
        "_"
        if character in _RESEARCH_ARCHIVE_BANNED
        or ord(character) < 32
        or 127 <= ord(character) <= 159
        else character
        for character in title
    )
    safe = re.sub(r"_+", "_", safe).strip("_ ")
    return (safe or "research")[:60]


def _clean_research_query(value: Any) -> str:
    if not isinstance(value, str):
        raise ResearchError(400, "invalidQuery")
    cleaned = "".join(
        character
        for character in value
        if not (ord(character) < 32 or 127 <= ord(character) <= 159)
    )
    if not cleaned.strip() or len(cleaned) > 1000:
        raise ResearchError(400, "invalidQuery")
    return cleaned


def _clean_research_images(value: Any) -> list[str]:
    """Absolute paths of pictures uploaded from the phone, nothing else.

    The seat is told to open these files, so a path the phone names must be
    one /pocket/api/upload wrote: a picture file under UPLOAD_ROOT.
    """
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > RESEARCH_IMAGE_LIMIT:
        raise ResearchError(400, "invalidImages")
    root = UPLOAD_ROOT.resolve()
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > 1024 or "\x00" in item:
            raise ResearchError(400, "invalidImages")
        candidate = Path(item)
        if not candidate.is_absolute():
            raise ResearchError(400, "invalidImages")
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ResearchError(400, "invalidImages") from None
        if (
            not resolved.is_relative_to(root)
            or resolved.suffix.lower() not in RESEARCH_IMAGE_SUFFIXES
            or not resolved.is_file()
        ):
            raise ResearchError(400, "invalidImages")
        text = resolved.as_posix()
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


class ResearchJobService:
    def __init__(
        self,
        state_path: Path = RESEARCH_JOBS_PATH,
        run_root: Path = RESEARCH_ROOT,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_hidden,
        start_worker: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        bridge: Callable[..., Any] = _run_bridge_cli,
        wall_time: Callable[[], float] = time.time,
    ) -> None:
        self.state_path = state_path
        self.run_root = run_root
        self.runner = runner
        self.start_worker = start_worker
        self.monotonic = monotonic
        self.bridge = bridge
        self.wall_time = wall_time
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._machine_lock = MachineFileLock(
            state_path.parent / f".{state_path.name}.lock"
        )
        try:
            self._jobs = self._load()
            queued_ids = self._recover_loaded()
        except BaseException:
            self._machine_lock.close()
            raise
        if start_worker:
            for job_id in queued_ids:
                self._start_thread(job_id, self.worker_once)

    def _load(self) -> list[dict[str, Any]]:
        try:
            payload = json.loads(self.state_path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("research jobs state is invalid") from exc
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list) or not all(
            isinstance(job, dict)
            and isinstance(job.get("id"), str)
            and RESEARCH_JOB_ID_RE.fullmatch(job["id"]) is not None
            and isinstance(job.get("query"), str)
            and (
                job.get("depth") in RESEARCH_SEAT_TIMEOUTS
                if job.get("via") == "seat"
                else job.get("via") is None and job.get("depth") in RESEARCH_DEPTHS
            )
            and job.get("status") in RESEARCH_STATUSES
            for job in jobs
        ):
            raise RuntimeError("research jobs state is invalid")
        return jobs

    def _recover_loaded(self) -> list[str]:
        queued_ids: list[str] = []
        changed = False
        for job in self._jobs:
            if job.get("status") == "queued" or self._resume_research_seat(job):
                queued_ids.append(str(job["id"]))
                continue
            if job.get("status") == "running" or (
                job.get("depth") == "ultra" and job.get("status") == "awaiting"
            ):
                if job.get("depth") == "ultra":
                    if job.get("status") == "running" and not job.get("seatSessionId"):
                        self._stop_grove_workers(self.run_root / job["id"], "interrupted")
                    job["awaiting"] = None
                job["status"] = "failed"
                job["finishedAt"] = _research_now()
                job["error"] = "interrupted"
                changed = True
            if self._resume_ultra_close(job) or self._resume_seat_ledger(job):
                queued_ids.append(str(job["id"]))
        if changed:
            self._write_locked()
        return queued_ids

    @staticmethod
    def _has_ultra_seat(job: dict[str, Any]) -> bool:
        session_id = job.get("seatSessionId")
        return job.get("depth") == "ultra" and isinstance(session_id, str) and bool(session_id)

    @staticmethod
    def _resume_research_seat(job: dict[str, Any]) -> bool:
        # Rendering can overwrite report.md; sending can have succeeded
        # before Pocket received or recorded the acknowledgement. Replay neither.
        session_id = job.get("seatSessionId")
        return (
            (
                job.get("depth") == "ultra"
                or (job.get("via") == "seat" and job.get("seatLaunchVerified") is not False)
            )
            and isinstance(session_id, str) and bool(session_id)
            and job.get("status") == "running"
            and job.get("phase") not in {"render", "send"}
            and not any(job.get(key) for key in ("seatFinalized", "seatReportCollected", "seatReportSent"))
        )

    @staticmethod
    def _resume_ultra_close(job: dict[str, Any]) -> bool:
        # A retry on restart is cleanup only, even for delivered jobs.
        return (
            ResearchJobService._has_ultra_seat(job)
            and not job.get("seatFinalized")
            and (job.get("seatClosePending") or job.get("status") == "canceled")
            and (job.get("seatCloseConfirmed")
                 or job.get("seatCloseAttempts", 0) < RESEARCH_ULTRA_CLOSE_MAX_ATTEMPTS)
        )

    @staticmethod
    def _resume_seat_ledger(job: dict[str, Any]) -> bool:
        return (
            job.get("via") == "seat"
            and job.get("status") in {"done", "canceled"}
            and job.get("seatReportSent")
            and job.get("seatLedgerOpen")
            and not job.get("seatLedgerDone")
        )

    def _write_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.state_path.with_name(
            f"{self.state_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temp_path.write_text(
                json.dumps({"jobs": self._jobs}, ensure_ascii=True, indent=2) + "\n",
                encoding="ascii",
                newline="\n",
            )
            os.replace(temp_path, self.state_path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        result = {
            "id": job["id"],
            "query": job["query"],
            "depth": job["depth"],
            "status": job["status"],
            "phase": job.get("phase"),
            "progress": job.get("progress"),
            "createdAt": job["createdAt"],
            "startedAt": job.get("startedAt"),
            "finishedAt": job.get("finishedAt"),
            "docId": job.get("docId"),
            "reportPath": job.get("reportPath"),
            "error": job.get("error"),
            "awaiting": job.get("awaiting"),
            "sourceJobId": job.get("sourceJobId"),
            "sourceDegraded": job.get("sourceDegraded"),
            "partial": job.get("partial"),
            "archive": job.get("archive"),
            "archivePath": job.get("archivePath"),
            "archiveError": job.get("archiveError"),
        }
        if job.get("via") == "seat":
            result.update(via="seat", seat=ResearchJobService._public_seat(job),
                          imageCount=len(job.get("images") or ()))
        return result

    @staticmethod
    def _public_seat(job: dict[str, Any]) -> dict[str, str | None] | None:
        session_id = job.get("seatSessionId")
        if not isinstance(session_id, str) or not session_id:
            return None
        if job.get("seatLaunchVerified") is False and job["status"] in RESEARCH_ACTIVE_STATUSES:
            return None  # The phone must not try to open a half-identified tab.
        seat = job.get("seat") or {}
        workspace_id, tab_id = seat.get("workspaceId"), seat.get("tabId")
        label = f'research-{job["id"].rsplit("-", 1)[1]}'
        return {
            # A failed launch can have a PTY but lack a usable tab/workspace.
            "workspaceId": workspace_id if isinstance(workspace_id, str) and workspace_id.strip() else None,
            "tabId": tab_id if _bridge_identifier(tab_id) else None,
            "sessionId": session_id,
            "label": label,
        }

    @staticmethod
    def _validate_job_id(job_id: str) -> None:
        if RESEARCH_JOB_ID_RE.fullmatch(job_id) is None:
            raise ResearchError(404, "jobNotFound")

    def _find_locked(self, job_id: str) -> dict[str, Any]:
        job = next((item for item in self._jobs if item.get("id") == job_id), None)
        if job is None:
            raise ResearchError(404, "jobNotFound")
        return job

    def enqueue(
        self,
        query: Any,
        depth: Any,
        source_job_id: Any = None,
        archive: Any = None,
        *,
        via: Any = None,
        model: Any = None,
        effort: Any = None,
        images: Any = None,
    ) -> dict[str, Any]:
        cleaned = _clean_research_query(query)
        via_seat = via == "seat"
        if via is not None and not via_seat:
            raise ResearchError(400, "invalidVia")
        image_paths = _clean_research_images(images)
        if image_paths and not via_seat:
            # Only a seat can open a picture; the older pipeline cannot.
            raise ResearchError(400, "invalidImages")
        if via_seat:
            if not isinstance(depth, str) or depth not in RESEARCH_SEAT_TIMEOUTS:
                raise ResearchError(400, "invalidDepth")
            try:
                model = _launch_spec_value(model, "claude", "model")
                effort = _launch_spec_value(effort, "claude", "effort")
            except LaunchError as exc:
                raise ResearchError(exc.status, exc.code) from exc
            claude = next(entry for entry in LAUNCH_AGENTS if entry["target"] == "claude")
            seat_spec = {
                "via": "seat",
                "model": model if model is not None else claude["defaultModel"],
                "effort": effort if effort is not None else claude["defaultEffort"],
            }
        else:
            if depth not in RESEARCH_DEPTHS:
                raise ResearchError(400, "invalidDepth")
            seat_spec = {}
        archive_choice = "none" if archive is None else archive
        if (
            not isinstance(archive_choice, str)
            or archive_choice not in RESEARCH_ARCHIVE_CHOICES
        ):
            raise ResearchError(400, "invalidArchive")
        if source_job_id is not None and (
            not isinstance(source_job_id, str)
            or RESEARCH_JOB_ID_RE.fullmatch(source_job_id) is None
        ):
            raise ResearchError(400, "invalidSource")
        with self._lock:
            if source_job_id is not None:
                source_job = next(
                    (
                        item
                        for item in self._jobs
                        if item.get("id") == source_job_id
                    ),
                    None,
                )
                if source_job is None or source_job.get("status") != "done":
                    raise ResearchError(400, "invalidSource")
            active = [
                job
                for job in self._jobs
                if job.get("status") in RESEARCH_ACTIVE_STATUSES
            ]
            if via_seat:
                too_many = sum(job.get("via") == "seat" for job in active) >= 3
            else:
                legacy_active = [job for job in active if job.get("via") != "seat"]
                if depth == "ultra":
                    too_many = any(job.get("depth") == "ultra" for job in legacy_active)
                else:
                    too_many = sum(job.get("depth") != "ultra" for job in legacy_active) >= 3
            if too_many:
                raise ResearchError(409, "tooManyActive")
            job_id = "r" + datetime.now().astimezone().strftime("%y%m%d") + "-" + secrets.token_hex(3)
            run_dir = (self.run_root / job_id).resolve()
            job = {
                "id": job_id,
                "query": cleaned,
                "depth": depth,
                "status": "queued",
                "phase": "search",
                "progress": None,
                "createdAt": _research_now(),
                "startedAt": None,
                "finishedAt": None,
                "docId": None,
                "reportPath": (run_dir / "index.html").as_posix(),
                "error": None,
                "awaiting": None,
                "sourceJobId": source_job_id,
                "sourceDegraded": None,
                "partial": None,
                "archive": archive_choice,
                "archivePath": None,
                "archiveError": None,
                **seat_spec,
            }
            if image_paths:
                job["images"] = image_paths
            self._jobs.append(job)
            self._write_locked()
            result = self._public(dict(job))
        if self.start_worker:
            try:
                self._start_thread(job_id, self.worker_once)
            except RuntimeError as exc:
                code = "seatLaunchFailed" if via_seat else "launchFailed"
                self._update(job_id, "failed", finishedAt=_research_now(), error=code)
                raise ResearchError(503, code) from exc
        return result

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(dict(job)) for job in reversed(self._jobs[-50:])]

    def get(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id(job_id)
        with self._lock:
            return self._public(dict(self._find_locked(job_id)))

    def _update(self, job_id: str, status: str | None = None, **values: Any) -> bool:
        with self._lock:
            job = self._find_locked(job_id)
            if job.get("status") == "canceled" and status != "canceled":
                # Only a confirmed seat delivery can outvote cancellation.
                if not (
                    job.get("via") == "seat" and status == "done"
                    and values.get("seatReportSent") is True and values.get("docId")
                ):
                    return False
            if status is not None:
                if status not in RESEARCH_STATUSES:
                    raise ValueError("invalid research status")
                job["status"] = status
            job.update(values)
            self._write_locked()
            return True

    def _start_thread(
        self,
        job_id: str,
        target: Callable[[str], None],
    ) -> None:
        if self._stop.is_set():
            raise RuntimeError("research service stopped")

        def run() -> None:
            try:
                target(job_id)
            finally:
                with self._lock:
                    self._threads.pop(job_id, None)

        thread = threading.Thread(
            target=run,
            name=f"pocket-research-{job_id}",
            daemon=True,
        )
        with self._lock:
            if job_id in self._threads:
                raise RuntimeError("research job already started")
            self._threads[job_id] = thread
        thread.start()

    def _run_process(
        self,
        command: list[str],
        timeout: float,
        cwd: Path,
        *,
        interrupted: Callable[[], bool] | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if interrupted is not None:
            if interrupted():
                raise ResearchError(503, "interrupted")
            if self.runner is _run_hidden:
                return self._run_interruptible(command, timeout, cwd, interrupted)
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "cwd": cwd,
            "check": False,
        }
        if env is not None:
            kwargs["env"] = env
        return self.runner(command, **kwargs)

    def _run_interruptible(
        self,
        command: list[str],
        timeout: float,
        cwd: Path,
        interrupted: Callable[[], bool],
    ) -> subprocess.CompletedProcess[str]:
        # Use files so a killed helper cannot leave us waiting on a pipe
        # still open in one of its subprocesses.
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            with subprocess.Popen(
                command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=os.name != "nt",
            ) as process:
                deadline = self.monotonic() + timeout
                try:
                    while not interrupted():
                        remaining = deadline - self.monotonic()
                        try:
                            code = process.wait(timeout=max(0, min(0.25, remaining)))
                        except subprocess.TimeoutExpired:
                            if self.monotonic() >= deadline:
                                stdout.seek(0)
                                stderr.seek(0)
                                raise subprocess.TimeoutExpired(
                                    command, timeout, output=stdout.read(), stderr=stderr.read(),
                                ) from None
                        else:
                            stdout.seek(0)
                            stderr.seek(0)
                            return subprocess.CompletedProcess(
                                command, code, stdout.read().decode("utf-8", errors="replace"),
                                stderr.read().decode("utf-8", errors="replace"),
                            )
                    raise ResearchError(503, "interrupted")
                finally:
                    if process.poll() is None:
                        try:
                            if os.name == "nt":
                                process.kill()
                            else:
                                os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    @staticmethod
    def _render_prompt(
        path: Path,
        query: str,
        budget_minutes: int | None = None,
    ) -> str:
        template = path.read_text(encoding="utf-8")
        if template.count("{{QUERY}}") != 1:
            raise RuntimeError("research prompt template invalid")
        if "{{BUDGET_MINUTES}}" in template:
            if budget_minutes is None:
                raise RuntimeError("research prompt template invalid")
            template = template.replace("{{BUDGET_MINUTES}}", str(budget_minutes))
        return template.replace("{{QUERY}}", query)

    def _source_prompt_prefix(
        self,
        job_id: str,
        source_job_id: Any,
    ) -> str | None:
        if (
            not isinstance(source_job_id, str)
            or RESEARCH_JOB_ID_RE.fullmatch(source_job_id) is None
        ):
            self._update(job_id, sourceDegraded=True)
            return None
        with self._lock:
            source_job = next(
                (
                    dict(item)
                    for item in self._jobs
                    if item.get("id") == source_job_id
                ),
                None,
            )
        if source_job is None or source_job.get("status") != "done":
            self._update(job_id, sourceDegraded=True)
            return None

        source_body = None
        source_dir = self.run_root / source_job_id
        # A seat stays open after delivery, so its report.md may be rewritten
        # later; continue from the copy accepted when the report was delivered.
        accepted = (
            (RESEARCH_SEAT_ACCEPTED_REPORT,)
            if source_job.get("via") == "seat"
            else ()
        )
        for filename in (*accepted, "99_\u7d71\u5408.md", "report.md"):
            try:
                candidate = (source_dir / filename).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if candidate.strip():
                source_body = candidate
                break
        if source_body is None:
            self._update(job_id, sourceDegraded=True)
            return None

        truncated = len(source_body) > 8000
        if truncated:
            source_body = source_body[:8000]
        truncated_note = (
            "\u203b \u524d\u56de\u306e\u672c\u6587\u306f8,000\u5b57\u3092\u8d85\u3048\u305f\u305f\u3081\u3001"
            "\u5148\u982d8,000\u5b57\u306b\u5207\u308a\u8a70\u3081\u305f\u3002"
            if truncated
            else ""
        )
        try:
            preamble = RESEARCH_SOURCE_PREAMBLE.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            self._update(job_id, sourceDegraded=True)
            return None
        lines = preamble.splitlines(keepends=True)
        try:
            content_start = next(
                index for index, line in enumerate(lines) if line.strip() == "---"
            )
        except StopIteration:
            self._update(job_id, sourceDegraded=True)
            return None
        preamble = "".join(lines[content_start:])
        values = {
            "SOURCE_QUERY": str(source_job.get("query") or ""),
            "SOURCE_DEPTH": str(source_job.get("depth") or ""),
            "SOURCE_DATE": str(source_job.get("createdAt") or ""),
            "SOURCE_TRUNCATED_NOTE": truncated_note,
            "SOURCE_BODY": source_body,
        }
        if any(
            preamble.count("{{" + name + "}}") != 1
            for name in values
        ):
            self._update(job_id, sourceDegraded=True)
            return None
        rendered = re.sub(
            r"\{\{(SOURCE_QUERY|SOURCE_DEPTH|SOURCE_DATE|SOURCE_TRUNCATED_NOTE|SOURCE_BODY)\}\}",
            lambda match: values[match.group(1)],
            preamble,
        )
        return rendered.rstrip() + "\n\n"

    def _collect_standard_report(
        self,
        query: str,
        run_dir: Path,
        stdout: str | bytes | None,
    ) -> str:
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        markdown = (stdout or "").strip()
        file_reports: list[tuple[int, str]] = []
        for path in run_dir.glob("*.md"):
            if path.name == "report.md":
                continue
            try:
                if not path.is_file() or path.stat().st_size == 0:
                    continue
                content = path.read_text(encoding="utf-8", errors="replace").strip()
                if content:
                    file_reports.append((path.stat().st_size, content))
            except OSError:
                continue
        file_markdown = max(file_reports, default=(0, ""), key=lambda item: item[0])[1]
        if not markdown:
            markdown = file_markdown
        elif (
            len(markdown) < RESEARCH_MIN_REPORT_CHARS
            and len(file_markdown) >= len(markdown) * RESEARCH_FILE_PREFERENCE_RATIO
        ):
            markdown = file_markdown
        if markdown:
            return _research_strip_preamble(markdown)
        has_material = False
        for path in run_dir.rglob("*"):
            if path.name == "report.md":
                continue
            try:
                if path.is_file() and path.stat().st_size > 0:
                    has_material = True
                    break
            except OSError:
                continue
        if not has_material:
            return ""
        return self._salvage_report(query, run_dir)

    def _salvage_report(
        self,
        query: str,
        material_dir: Path,
        *,
        interrupted: Callable[[], bool] | None = None,
    ) -> str:
        salvage_prompt = self._render_prompt(RESEARCH_SALVAGE_PROMPT, query)
        if interrupted is not None:
            salvage_prompt = (
                "Use only grove-search's ledger.md, sources.tsv, and rounds/**/findings.jsonl "
                "in this directory as evidence. They may be incomplete.\n\n" + salvage_prompt
            )
        try:
            salvaged = self._run_process(
                [
                    "claude",
                    "-p",
                    salvage_prompt,
                    "--output-format",
                    "text",
                    "--allowedTools",
                    "Read Glob",
                ],
                RESEARCH_SALVAGE_TIMEOUT,
                material_dir,
                interrupted=interrupted,
            )
            salvage_stdout = salvaged.stdout
        except subprocess.TimeoutExpired as exc:
            salvage_stdout = exc.stdout
        if isinstance(salvage_stdout, bytes):
            salvage_stdout = salvage_stdout.decode("utf-8", errors="replace")
        return _research_strip_preamble((salvage_stdout or "").strip())

    def _active(self, job_id: str) -> bool:
        with self._lock:
            return self._find_locked(job_id).get("status") in {"queued", "running"}

    def worker_once(self, job_id: str) -> None:
        try:
            with self._lock:
                job = dict(self._find_locked(job_id))
            if self._resume_research_seat(job):
                self._run_research_seat(job_id, job, (self.run_root / job_id).resolve())
                return
            if self._resume_seat_ledger(job):
                self._record_open_seat_done(job, (self.run_root / job_id).resolve())
                return
            if self._resume_ultra_close(job):
                run_dir = self.run_root / job_id
                try:
                    self._cleanup_ultra_seat(
                        job, run_dir.resolve(), job.get("seatOutcome") or "canceled",
                    )
                except Exception as exc:
                    self._ultra_note(run_dir, f"resume close failed: {type(exc).__name__}: {exc}")
                return
            if job.get("status") != "queued":
                return
            if not self._update(
                job_id,
                "running",
                startedAt=_research_now(),
                error=None,
            ):
                return
            run_dir = self.run_root / job_id
            try:
                run_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                if job.get("via") == "seat":
                    raise ResearchError(503, "seatLaunchFailed") from exc
                raise
            if job.get("via") == "seat" or job["depth"] == "ultra":
                self._run_research_seat(job_id, job, run_dir.resolve())
            else:
                self._run_standard(job_id, job, run_dir)
        except ResearchError as exc:
            self._fail(job_id, exc.code)
        except (OSError, subprocess.TimeoutExpired):
            self._fail(job_id, "launchFailed")
        except Exception as exc:
            _log_local("research_worker", str(exc), uuid.uuid4().hex)
            self._fail(job_id, "researchFailed")

    def _fail(self, job_id: str, code: str) -> None:
        try:
            self._update(
                job_id,
                "failed",
                finishedAt=_research_now(),
                error=code,
                awaiting=None,
            )
        except ResearchError:
            pass

    def _run_standard(
        self,
        job_id: str,
        job: dict[str, Any],
        run_dir: Path,
    ) -> None:
        depth = str(job["depth"])
        query = str(job["query"])
        prompt_path = {
            "quick": RESEARCH_QUICK_PROMPT,
            "recent": RESEARCH_RECENT_PROMPT,
            "deep": RESEARCH_DEEP_PROMPT,
        }[depth]
        prompt = self._render_prompt(
            prompt_path,
            query,
            RESEARCH_BUDGET_MINUTES.get(depth),
        )
        source_job_id = job.get("sourceJobId")
        if source_job_id is not None:
            if depth == "recent":
                self._update(job_id, sourceDegraded=True)
            else:
                source_prefix = self._source_prompt_prefix(job_id, source_job_id)
                if source_prefix is not None:
                    prompt = source_prefix + prompt
        if depth == "recent":
            command = [
                "claude",
                "-p",
                "/last30days " + query,
                "--output-format",
                "text",
                "--allowedTools",
                "Bash Read Write AskUserQuestion WebSearch",
            ]
        else:
            command = [
                "claude",
                "-p",
                prompt,
                "--output-format",
                "text",
                "--allowedTools",
                "WebSearch WebFetch",
            ]
        timed_out = False
        try:
            completed = self._run_process(
                command,
                RESEARCH_TIMEOUTS[depth],
                run_dir,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout
            timed_out = True
        else:
            if completed.returncode != 0:
                raise ResearchError(503, "launchFailed")
            stdout = completed.stdout
        markdown = self._collect_standard_report(query, run_dir, stdout)
        self._finish_report(job_id, job, run_dir, markdown, timed_out)

    def _finish_report(
        self,
        job_id: str,
        job: dict[str, Any],
        run_dir: Path,
        markdown: str,
        timed_out: bool,
    ) -> None:
        query = str(job["query"])
        keep_open = job.get("via") == "seat"
        if not markdown:
            raise ResearchError(503, "timedOut" if timed_out else "launchFailed")
        if timed_out:
            markdown = (
                "> \u26a0 \u5236\u9650\u6642\u9593\u3067\u6253\u3061\u5207\u3089\u308c\u305f"
                "\u305f\u3081\u3001\u3053\u3053\u307e\u3067\u306e\u5185\u5bb9\u3067\u3059\u3002\n\n"
                + markdown
            )
            self._update(job_id, partial=True)
            job["partial"] = True
        title = _research_report_title(markdown, query)
        report_file = run_dir / (RESEARCH_SEAT_ACCEPTED_REPORT if keep_open else "report.md")
        if not keep_open:
            report_file.write_text(markdown + "\n", encoding="utf-8")
        if not self._active(job_id):
            return
        if not self._update(job_id, phase="render") and keep_open:
            return
        if keep_open:
            seat_doc_id = self._seat_hub_doc_id(run_dir)
            if seat_doc_id is not None:
                self._record_sent(job_id, job, run_dir, seat_doc_id, title)
                return
        seat_html = keep_open and job.get("depth") == "insight" and self._use_seat_html(run_dir)
        if not seat_html:
            try:
                rendered = self._run_process(
                    [
                        sys.executable,
                        os.fspath(RESEARCH_QUICK_HTML),
                        "--title",
                        title,
                        "--md",
                        os.fspath(report_file),
                        "--out",
                        os.fspath(run_dir / "index.html"),
                    ],
                    120,
                    run_dir,
                    interrupted=(lambda: self._stop.is_set() or not self._active(job_id)) if keep_open else None,
                )
            except subprocess.TimeoutExpired as exc:
                raise ResearchError(503, "timedOut") from exc
            if rendered.returncode != 0 or not (run_dir / "index.html").is_file():
                raise ResearchError(503, "launchFailed")
        try:
            self._send_result(job_id, job, run_dir)
        except subprocess.TimeoutExpired as exc:
            raise ResearchError(503, "timedOut") from exc

    def _send_result(
        self,
        job_id: str,
        job: dict[str, Any],
        run_dir: Path,
    ) -> None:
        keep_open = job.get("via") == "seat"
        if not self._active(job_id):
            return
        if not self._update(job_id, phase="send", progress=None) and keep_open:
            return
        started = job.get("startedAt") or job.get("createdAt")
        try:
            elapsed = max(
                0,
                int((datetime.now().astimezone() - datetime.fromisoformat(str(started))).total_seconds() // 60),
            )
        except (TypeError, ValueError):
            elapsed = 0
        note = f"{job['depth']} / {elapsed} min"
        if job.get("partial") is True:
            note += " / \u9014\u4e2d\u307e\u3067"
        query = str(job["query"])
        title = query[:40]
        report_file = run_dir / (RESEARCH_SEAT_ACCEPTED_REPORT if keep_open else "report.md")
        try:
            markdown = report_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            pass
        else:
            title = _research_report_title(markdown, query)
        completed = self._run_process(
            [
                sys.executable,
                os.fspath(RESEARCH_HUB_SEND),
                os.fspath(run_dir / "index.html"),
                "--title",
                title,
                "--note",
                note,
            ],
            RESEARCH_SEND_TIMEOUT,
            run_dir,
            interrupted=(lambda: self._stop.is_set() or not self._active(job_id)) if keep_open else None,
        )
        matches = re.findall(r"(?m)^DOC_ID=([0-9a-f]{12})$", completed.stdout)
        if completed.returncode != 0 or len(matches) != 1:
            # The phone is only told the send failed. What it failed on is
            # worth keeping: the answer has been a missing permission, a
            # missing package and an unreachable hub, and none of those are
            # guessable from the word launchFailed alone.
            _log_local("research_send", (completed.stderr or "")[-600:], job_id)
            raise ResearchError(503, "launchFailed")
        self._record_sent(job_id, job, run_dir, matches[0], title)

    def _seat_hub_doc_id(self, run_dir: Path) -> str | None:
        """The DOC_ID of a send the seat made itself, or None to send here."""
        receipt = run_dir / RESEARCH_SEAT_HUB_RECEIPT
        try:
            if not receipt.is_file():
                return None
            if not (run_dir / "index.html").is_file():
                self._ultra_note(run_dir, "seat hub receipt without index.html; sending here")
                return None
            with receipt.open(encoding="utf-8-sig", errors="replace") as handle:
                text = handle.read(64 * 1024)
        except OSError as exc:
            self._ultra_note(run_dir, f"seat hub receipt unreadable ({exc}); sending here")
            return None
        matches = re.findall(r"(?m)^DOC_ID=([0-9a-f]{12})\s*$", text)
        if len(matches) != 1:
            self._ultra_note(run_dir, f"seat hub receipt has {len(matches)} DOC_ID lines; sending here")
            return None
        self._ultra_note(run_dir, f"seat sent the report itself DOC_ID={matches[0]}")
        return matches[0]

    def _record_sent(self, job_id: str, job: dict[str, Any], run_dir: Path, doc_id: str, title: str) -> None:
        keep_open = job.get("via") == "seat"
        finished_at = _research_now()
        if not self._update(
            job_id,
            "done",
            phase="send",
            finishedAt=finished_at,
            docId=doc_id,
            error=None,
            awaiting=None,
            **({"seatReportSent": True} if keep_open or job["depth"] == "ultra" else {}),
        ):
            return
        if keep_open:
            self._record_open_seat_done(job, run_dir)
        archive = job.get("archive") or "none"
        if archive == "none":
            return
        try:
            destination_dir = RESEARCH_ARCHIVES[archive]
            if archive == "drive":
                finished_month = datetime.fromisoformat(finished_at).astimezone().strftime(
                    "%Y-%m"
                )
                destination_dir = destination_dir / finished_month
            destination_dir.mkdir(parents=True, exist_ok=True)
            destination = destination_dir / f"{_research_archive_name(title)}__{doc_id}.html"
            shutil.copy2(run_dir / "index.html", destination)
            self._update(
                job_id,
                archivePath=destination.as_posix(),
                archiveError=None,
            )
        except OSError as exc:
            try:
                self._update(
                    job_id,
                    archivePath=None,
                    archiveError=str(exc),
                )
            except OSError:
                pass
            _log_local("research_archive", str(exc), job_id)

    @staticmethod
    def _seat_timeout(job: dict[str, Any]) -> int:
        if job.get("via") == "seat":
            return RESEARCH_SEAT_TIMEOUTS[job["depth"]]
        return RESEARCH_TIMEOUTS["ultra"]

    @staticmethod
    def _seat_spec_window(job: dict[str, Any], deadline: float) -> tuple[str, str, int]:
        reserve = RESEARCH_SEAT_REPORT_RESERVE_MINUTES.get(job["depth"], RESEARCH_ULTRA_REPORT_RESERVE_MINUTES)
        deadline_at, search_cutoff_at = (
            datetime.fromtimestamp(ts, timezone.utc).astimezone().isoformat(timespec="seconds")
            for ts in (deadline, deadline - reserve * 60)
        )
        return deadline_at, search_cutoff_at, reserve

    def _render_grove_search_spec(
        self, job: dict[str, Any], run_dir: Path, started: float, deadline: float,
    ) -> str:
        grove_script = RESEARCH_GROVE_ROOT / "scripts" / "grove.py"
        if not (RESEARCH_GROVE_ROOT / "SKILL.md").is_file() or not grove_script.is_file():
            raise ResearchError(503, "groveMissing")
        grove_dir = run_dir / "grove"
        grove_dir.mkdir(exist_ok=True)
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            console = executable.with_name("python.exe")
            if console.is_file():
                executable = console
        python = executable.as_posix()
        deadline_at, search_cutoff_at, reserve = self._seat_spec_window(job, deadline)
        values = {
            "QUERY": str(job["query"]),
            "TODAY": _research_now()[:10],
            "RUN_DIR": run_dir.as_posix(),
            "GROVE_DIR": grove_dir.as_posix(),
            "GROVE_SKILL_DIR": RESEARCH_GROVE_ROOT.as_posix(),
            "PYTHON": python,
            "GROVE_COMMAND": shlex.join([python, "-X", "utf8", grove_script.as_posix()]),
            "ROUNDS": str(MACHINE["researchUltraRounds"]),
            "WORKERS": str(MACHINE["researchUltraWorkers"]),
            "MIN_REPORT_CHARS": str(RESEARCH_MIN_REPORT_CHARS),
            "STARTED_AT": datetime.fromtimestamp(started, timezone.utc).astimezone().isoformat(timespec="seconds"),
            "DEADLINE_AT": deadline_at,
            "SEARCH_CUTOFF_AT": search_cutoff_at,
            "BUDGET_MINUTES": str(self._seat_timeout(job) // 60),
            "REPORT_RESERVE_MINUTES": str(reserve),
        }
        template = RESEARCH_ULTRA_PROMPT.read_text(encoding="utf-8")
        if template.count("{{QUERY}}") != 1:
            raise RuntimeError("ultra research prompt template invalid")
        if job.get("via") == "seat":
            # Change only the lifecycle promises in the shared ultra template.
            overrides = {
                "# Pocket の ultra 調査": "# Pocket の深い調査",
                "この時刻を過ぎると Pocket が席を閉じます。": "この時刻を過ぎると Pocket は報告の待機を打ち切ります。",
                "この Claude Code の席は人のいない実行です。問いを聞き返さず、"
                "AskUserQuestion や ask カードも出しません。": _RESEARCH_SEAT_WORK_MODE,
                "DONE を書いた後は作業を終え、席の終了や台帳の更新は Pocket に任せてください。":
                    f"\n- {_RESEARCH_SEAT_WAIT_INSTRUCTION}",
                "会話だけで報告を返さず、HTML 化やハブへの送付は Pocket に任せてください。"
                "report.md から相対パスで指した画像は、Pocket が HTML に埋め込みます。":
                    "会話だけで報告を返さないでください。\n- "
                    + self._seat_delivery_instruction(job, run_dir, started).replace("\n", "\n  "),
            }
            for old, new in overrides.items():
                if template.count(old) != 1:
                    raise RuntimeError("grove-search seat prompt template invalid")
                template = template.replace(old, new)
        return re.sub(r"\{\{([A-Z_]+)\}\}", lambda match: values[match[1]], template)

    @staticmethod
    def _seat_delivery_instruction(job: dict[str, Any], run_dir: Path, started: float) -> str:
        """The seat's own finish: render index.html, send it, keep the receipt."""
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe" and executable.with_name("python.exe").is_file():
            executable = executable.with_name("python.exe")
        python = executable.as_posix()
        report = (run_dir / "report.md").as_posix()
        index = (run_dir / "index.html").as_posix()
        receipt = (run_dir / RESEARCH_SEAT_HUB_RECEIPT).as_posix()
        started_at = datetime.fromtimestamp(started, timezone.utc).astimezone().isoformat(timespec="minutes")
        render = shlex.join([
            python, "-X", "utf8", Path(RESEARCH_QUICK_HTML).as_posix(),
            "--title", "<題>", "--md", report, "--out", index,
        ])
        send = shlex.join([
            python, "-X", "utf8", Path(RESEARCH_HUB_SEND).as_posix(), index,
            "--title", "<題>", "--note", f"{job['depth']} / <経過分> min",
        ])
        first = f"`{render}` で `{index}` を作る。"
        if job.get("depth") == "insight":
            first = (
                f"上の手順で `{(run_dir / RESEARCH_SEAT_HTML).as_posix()}` を写せたときは、それを `{index}` に写す。"
                f"写せなかったときは `{render}` で `{index}` を作る。"
            )
        return (
            "HTML 化とハブへの送付は、この席で最後まで行ってください (Pocket には任せません)。"
            "report.md と検査を終えたら、DONE.md を書く前に次の順で進めます。"
            "`<題>` は report.md の最初の見出し (無ければ問いの頭 40 字)、"
            f"`<経過分>` は起動 ({started_at}) からの分です。\n"
            f"1. {first}quick_html は report.md から相対パスで指した図を data URI で埋め込みます。\n"
            f"2. `{index}` の `<img` がすべて `src=\"data:` で始まり、"
            "外部の URL の画像・スクリプト・CSS・フォントを読み込んでいないことを確かめる。\n"
            f"3. `{send} > {receipt}` でハブへ送る。終了値が 0 で、`{receipt}` に "
            "`DOC_ID=` の行がちょうど 1 行あれば届いています。失敗したら 1 回だけやり直し、"
            "10 分で返らなければ止めます。届いた後に送り直しません。\n"
            "4. DONE.md の 2 行目に、届いたときは `DOC_ID=<12 桁>` を、届かなかったときは `hub: <出た文>` を書く"
            "(1 行目は `finished` のまま。届かなかった分は Pocket が送り直します)。"
        )

    def _write_research_seat_spec(
        self, job: dict[str, Any], run_dir: Path, started: float, deadline: float,
    ) -> Path:
        depth = job["depth"]
        if depth in {"ultra", "deep"}:
            spec = self._render_grove_search_spec(job, run_dir, started, deadline)
        else:
            if depth == "quick":
                title = "短い調査"
                instructions = "Web を数回調べ、出典つきの短い報告を結論先行の数段落で書いてください。"
                if RESEARCH_VISUAL_GUIDE.is_file():
                    instructions = (
                        "Web を数回調べ、出典つきの短い報告を結論先行で書いてください。"
                        f"資料に要点を示す図・グラフ・表・画面があれば、`{RESEARCH_VISUAL_GUIDE.as_posix()}` に従って "
                        f"1〜3 枚を `{(run_dir / 'figs').as_posix()}` に取り込み、本文に埋め込んでください。"
                        "文の説明は 1500 字以内を目安にし、図で見せられることを文で繰り返さないでください。"
                        "答え、理由、具体例、条件、反対の証拠は削らず、見出し語の羅列にもしないでください。"
                        "それでも上限を超えるなら超えてよく、理由を `## 付録` に 1 行書いてください。"
                        f"DONE.md を書く前に、手引きの「5. 出す前の検査」のコマンドを `{(run_dir / 'report.md').as_posix()}` に "
                        "`--profile quick` で実行し、エラーを 0 にしてください。"
                    )
            else:
                title = "洞察までの調査"
                skill = RESEARCH_GROVE_INSIGHT_ROOT / "SKILL.md"
                if not skill.is_file():
                    raise ResearchError(503, "groveMissing")
                work_dir = run_dir / "grove-insight"
                # The page is extra work after report.md; past this time the
                # seat gives it up so a late HTML cannot make DONE.md late.
                html_cutoff_at = datetime.fromtimestamp(
                    deadline - RESEARCH_SEAT_HTML_CUTOFF_MINUTES * 60, timezone.utc,
                ).astimezone().isoformat(timespec="seconds")
                figs = (work_dir / "figs").as_posix()
                report = (run_dir / "report.md").as_posix()
                # Figures are drawn before the page, not by its builder as in
                # the skill's usual flow, so the report and its check are
                # complete before the cutoff and a skipped page loses nothing.
                svg_studio = (STATE_DIR / "optional" / "svg_studio.py").as_posix()
                draw = (
                    f"作図が要る図は HTML の工程に回さず、本体が `{figs}/plan.md` から SVG を書き"
                    "(agy で描く `svg_studio.py gen` は使わない)、"
                    f"`{svg_studio} lint` を全項目 PASS にしてから `{figs}/` に置いて report.md に埋め込む。"
                    "3 回で通らない図は表にする。作図の値は、図ごとに台帳の出所と print で突き合わせる。"
                )
                copy = (
                    f"2. report.md を `{report}` に写す。図はこのファイルから見た相対パスで指す"
                    f"(作業先の図なら `{work_dir.name}/figs/…`)。"
                )
                if RESEARCH_VISUAL_GUIDE.is_file():
                    draw = (
                        "報告は手順の「図を先に、文は少なく」に従い、調べた資料の図を取り込んで report.md に埋め込む。"
                        + draw
                    )
                    copy += (
                        f"`{RESEARCH_VISUAL_GUIDE.as_posix()}` の「5. 出す前の検査」のコマンドを "
                        f"`{report}` に `--profile insight` で実行し、エラーを 0 にする。"
                    )
                instructions = (
                    f"grove-insight スキルの `{skill.as_posix()}` を読み、その手順で問いを掘り、"
                    "根拠と反証を照合して洞察までまとめてください。"
                    f"既定の作業先は使わず `{work_dir.as_posix()}` に調査の材料と作業ファイルを残してください。"
                    "探索の wall_minutes は、探索開始時点から下記の打ち切りまでの残り分を上限にしてください。\n"
                    "探索のあとは、次の順で仕上げてください。\n"
                    f"1. report.md を仕上げる。{draw}\n"
                    f"{copy}\n"
                    "3. ここまで終えてから、手順書 "
                    f"`{(RESEARCH_GROVE_INSIGHT_ROOT / 'references' / 'output.md').as_posix()}` の 2 節どおりに "
                    f"report.html を作り、`{(run_dir / RESEARCH_SEAT_HTML).as_posix()}` に写す。"
                    f"HTML の工程では新しい作図はせず、`{figs}/` の SVG と原図をそのまま埋め込む"
                    "(build_html.py は figs/ を書き換えない。report_print.html は作らなくてよい)。"
                    "この HTML はそのままハブと iPhone へ送るので、"
                    "作図はインライン SVG、原図は data URI の img で埋め込み、"
                    "相対パスや手元のファイル、外部の URL の画像・スクリプト・CSS・フォントを読み込まない 1 ファイルにする"
                    "(読み込むものがあれば、この HTML は使わない)。"
                    f"{html_cutoff_at} までに写せなければ、作るのをやめて report.html を置かずに次へ進む。"
                    "そのときは下の送付の手順で report.md から簡易版の HTML を作る。\n"
                    "4. 下記のとおり HTML 化とハブへの送付を済ませ、DONE.md を書く。"
                )
            deadline_at, search_cutoff_at, reserve = self._seat_spec_window(job, deadline)
            spec = (
                f"# Pocket の{title}\n\n"
                f"日付は {_research_now()[:10]}、締め切りは {deadline_at} です。"
                "期限を過ぎると Pocket は報告の待機を打ち切ります。\n\n"
                f"{instructions}\n"
                f"探索の打ち切りは {search_cutoff_at} です。"
                f"この時刻までに探索を終え、残り {reserve} 分は組み立てと報告に使ってください。\n"
                f"{_RESEARCH_SEAT_WORK_MODE}足りない前提は仮定として報告に書いてください。"
                "席の開始フォルダとジョブの作業先は異なるため、下記の絶対パスを使ってください。\n\n"
                f"問い: {job['query']}\n\n"
                f"日本語の報告を `{(run_dir / 'report.md').as_posix()}` に UTF-8 で書いてください。"
                f"{self._seat_delivery_instruction(job, run_dir, started)}\n"
                f"報告を書いたあと、最後に `{(run_dir / 'DONE.md').as_posix()}` を UTF-8 で書いてください。"
                "成功時の1行目は `finished`、完了できないときは `failed: <理由>` です。\n"
                f"{_RESEARCH_SEAT_WAIT_INSTRUCTION}\n"
            )
        if job.get("images"):
            spec = self._research_images_prefix(job["images"], run_dir) + spec
        if job.get("sourceJobId") is not None:
            source = self._source_prompt_prefix(job["id"], job["sourceJobId"])
            if source is not None:
                spec = source + spec
        spec_path = run_dir / "spec.md"
        spec_path.write_text(spec, encoding="utf-8", newline="\n")
        return spec_path

    @staticmethod
    def _research_images_prefix(images: list[str], run_dir: Path) -> str:
        # Copied next to the report so the job folder keeps what was asked,
        # whatever later happens to the upload folder.
        folder = run_dir / "images"
        lines: list[str] = []
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for index, source in enumerate(images, 1):
                target = folder / f"{index:02d}{Path(source).suffix.lower()}"
                shutil.copyfile(source, target)
                lines.append(f"- `{target.as_posix()}`")
        except OSError as exc:
            raise ResearchError(503, "imagesMissing") from exc
        return (
            "## \u6dfb\u3048\u3089\u308c\u305f\u753b\u50cf\n\n"
            f"\u554f\u3044\u306b\u306f\u6b21\u306e {len(lines)} \u679a\u306e\u753b\u50cf\u304c\u6dfb\u3048\u3089\u308c\u3066\u3044\u307e\u3059\u3002"
            "\u8abf\u3079\u59cb\u3081\u308b\u524d\u306b Read \u3067\u5168\u90e8\u958b\u304d\u3001\u5199\u3063\u3066\u3044\u308b\u6587\u5b57\u30fb\u6570\u5024\u30fb\u753b\u9762\u30fb\u56f3\u3092\u554f\u3044\u306e\u4e00\u90e8\u3068\u3057\u3066\u6271\u3063\u3066\u304f\u3060\u3055\u3044\u3002"
            "\u5831\u544a\u3067\u306f\u3001\u753b\u50cf\u304b\u3089\u8aad\u307f\u53d6\u3063\u305f\u3053\u3068\u3068\u3001\u8abf\u3079\u3066\u5206\u304b\u3063\u305f\u3053\u3068\u3092\u5206\u3051\u3066\u66f8\u3044\u3066\u304f\u3060\u3055\u3044\u3002\n\n"
            + "\n".join(lines)
            + "\n\n"
        )

    @staticmethod
    def _ultra_note(run_dir: Path, detail: str) -> None:
        detail = _redact_diagnostic(" ".join(detail.splitlines()))[:2000]
        try:
            with (run_dir / "ultra_seat.log").open("a", encoding="utf-8", newline="\n") as log:
                log.write(f"{_research_now()} {detail}\n")
        except OSError:
            _log_local("research_ultra_seat", detail, run_dir.name)

    def _remember_ultra_seat(self, job: dict[str, Any], **state: Any) -> None:
        # A cancellation can land while spawn is crossing the bridge. Keep the
        # returned PTY id even then, without changing the canceled status.
        with self._lock:
            self._find_locked(job["id"]).update(state)
            self._write_locked()
        job.update(state)

    def _run_ultra_helper(
        self, command: list[str], timeout: float, run_dir: Path,
    ) -> subprocess.CompletedProcess[str]:
        # Match _run_bridge_cli: the server's inherited tab is not the owner
        # of the ledger operation, the guarded stop message or a Grove worker.
        env = {key: value for key, value in os.environ.items()
               if key not in {"MYCMUX_PANE_SESSION_ID", "MYCMUX_TAB_ID"}}
        return self._run_process(command, timeout, run_dir, env=env)

    def _ultra_ledger(
        self, job: dict[str, Any], run_dir: Path, status: str, spawned: dict[str, Any] | None = None,
        *, review_outcome: str | None = None,
    ) -> bool:
        if not RESEARCH_DISPATCH_LEDGER.is_file():
            self._ultra_note(run_dir, "dispatch_ledger.py missing; ledger skipped")
            return False
        date, suffix = job["id"][1:].split("-", 1)
        kind = "research" if job.get("via") == "seat" else "ultra"
        slug = f"{date}-pocket-{kind}-{suffix}"
        cmd = [sys.executable, "-X", "utf8", os.fspath(RESEARCH_DISPATCH_LEDGER)]
        if spawned is not None:
            record = {
                **spawned, "dir": os.fspath(run_dir), "cwd": os.fspath(RESEARCH_ULTRA_SEAT_CWD),
                "target": "claude",
            }
            cmd += ["append", "--slug", slug, "--status", status, "--json", json.dumps(record, ensure_ascii=True)]
        else:
            cmd += [
                "update", "--slug", slug, "--tab-session-id", job["seatSessionId"], "--status", status,
            ]
            if review_outcome is not None:
                cmd += ["--set", f"pocket_outcome={review_outcome}", "--set", "needs_review=true"]
        try:
            result = self._run_ultra_helper(cmd, RESEARCH_ULTRA_LEDGER_TIMEOUT, run_dir)
            self._ultra_note(run_dir, f"ledger {status} exit={result.returncode} {(result.stdout or result.stderr).strip()}")
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"ledger {status}: {type(exc).__name__}")
            return False

    def _spawn_research_seat(self, job: dict[str, Any], run_dir: Path) -> bool:
        keep_open = job.get("via") == "seat"
        started = self.wall_time()
        deadline = started + self._seat_timeout(job)
        try:
            spec_path = self._write_research_seat_spec(job, run_dir, started, deadline)
            request_path = run_dir / "seat_request.md"
            request_path.write_text(
                f"Read {json.dumps(spec_path.as_posix(), ensure_ascii=False)} as UTF-8 and carry it out exactly. "
                "Write DONE.md in that folder when finished.\n",
                encoding="utf-8",
                newline="\n",
            )
        except (OSError, RuntimeError, UnicodeError, KeyError) as exc:
            if not keep_open:
                raise
            self._ultra_note(run_dir, f"seat request failed: {exc}")
            raise ResearchError(503, "seatLaunchFailed") from exc
        try:
            # Without researchUltraWorkspace, the operator's current workspace
            # supplies the anchor. Its front tab may become the dispatch parent
            # and share the tab strip, although --no-activate preserves focus.
            # Configure researchUltraWorkspace to put ultra in a dedicated workspace.
            workspace = _research_ultra_workspace(
                self.bridge("workspaces"), MACHINE.get("researchUltraWorkspace"),
                lambda detail: self._ultra_note(run_dir, detail),
            )
            anchor = _launch_anchor_session(self.bridge("panes", "--workspace", workspace))
            RESEARCH_ULTRA_SEAT_CWD.mkdir(parents=True, exist_ok=True)
        except (BridgeError, LaunchError, ResearchError, OSError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"seat launch failed: {exc}")
            raise ResearchError(503, "seatLaunchFailed") from exc
        if self._stop.is_set() or not self._active(job["id"]):
            return False

        kind = "research" if keep_open else "ultra"
        label = f'{kind}-{job["id"].rsplit("-", 1)[1]}'
        launch_spec = ["--model", job["model"], "--effort", job["effort"]] if keep_open else ["--model", "opus"]
        # A seat research job is the person's own tap on the phone, and the seat
        # stays open for them, so it comes to the front of the screen (the same
        # human-tap relay case --operator exists for). Hub ultra stays behind.
        placement = ["--activate", "--operator"] if keep_open else ["--no-activate"]
        # Inherit trust from the operator's working folder without loading Pocket's
        # development auto memory or mixing the seat into checkout transcripts.
        # Every job artifact in the prompt still uses the absolute run_dir.
        spawn_started = self.monotonic()
        looked_up = False
        try:
            spawned = self.bridge(
                "spawn-tab", "--anchor-session", anchor, "--target", "claude", *launch_spec,
                "--cwd", os.fspath(RESEARCH_ULTRA_SEAT_CWD), "--label", label, *placement,
                "--prompt-file", os.fspath(request_path),
            )
            session_id = spawned.get("sessionId") if isinstance(spawned, dict) else None
            if not isinstance(session_id, str) or not session_id.strip():
                raise BridgeError("spawn did not return a PTY session id")
        except (BridgeError, OSError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"spawn unconfirmed: {getattr(exc, 'detail', str(exc))}")
            # Pocket can time out before the CLI's socket window expires.
            # Allow that window before the single lookup; never relaunch.
            remaining = RESEARCH_ULTRA_SPAWN_LOOKUP_SECONDS - (self.monotonic() - spawn_started)
            if remaining > 0 and self._stop.wait(remaining):
                return False
            spawned = self._recover_ultra_spawn(run_dir, label)
            session_id = spawned["sessionId"]
            looked_up = True

        def seat_location(reply: dict[str, Any]) -> dict[str, Any]:
            workspace_id = reply.get("workspaceId")
            return {
                "workspaceId": workspace if workspace_id in (None, "") else workspace_id,
                "tabId": reply.get("tabId"), "sessionId": session_id, "label": label,
            }

        state: dict[str, Any] = {"seatSessionId": session_id, "seatDeadline": deadline}
        if keep_open:
            # Persist the PTY and ledger before validating its phone-facing
            # coordinates. A bad reply does not mean the seat failed to start.
            seat = seat_location(spawned)
            state.update(seat=seat, seatLaunchVerified=False)
            spawned = {**spawned, "workspaceId": seat["workspaceId"]}
        self._remember_ultra_seat(job, **state)
        self._ultra_note(run_dir, f"spawn workspace={workspace} session={session_id}")
        opened = self._ultra_ledger(job, run_dir, "open", spawned)
        self._remember_ultra_seat(job, seatLedgerOpen=opened)
        if keep_open:
            if not _bridge_identifier(seat["tabId"]) and not looked_up:
                recovered = self._recover_ultra_spawn(run_dir, label)
                if recovered["sessionId"] != session_id:
                    self._ultra_note(run_dir, "spawn lookup returned a different PTY; keeping the original record")
                    raise ResearchError(503, "seatLaunchFailed")
                seat = seat_location(recovered)
                self._remember_ultra_seat(job, seat=seat)
            if (
                not _bridge_identifier(seat["tabId"]) or not _bridge_identifier(session_id)
                or not isinstance(seat["workspaceId"], str) or not seat["workspaceId"].strip()
            ):
                self._ultra_note(run_dir, "spawn identity is not addressable by launch/status")
                raise ResearchError(503, "seatLaunchFailed")
            self._remember_ultra_seat(job, seatLaunchVerified=True)
        return True

    def _ultra_panes(self) -> list[dict[str, Any]]:
        payload = self.bridge("panes", "--all")
        panes = _pane_rows(payload)
        if len(panes) != len(payload["panes"]) or any(
            not isinstance(pane.get("tabs"), list) or len(_tab_rows(pane)) != len(pane["tabs"])
            for pane in panes
        ):
            raise BridgeError("bridge pane schema is invalid")
        return panes

    def _recover_ultra_spawn(self, run_dir: Path, label: str) -> dict[str, Any]:
        try:
            expected_cwd = RESEARCH_ULTRA_SEAT_CWD.resolve()
            matches = []
            for pane in self._ultra_panes():
                for tab in _tab_rows(pane):
                    if tab.get("label") != label or not isinstance(tab.get("cwd"), str):
                        continue
                    cwd = Path(tab["cwd"])
                    if cwd.is_absolute() and cwd.resolve() == expected_cwd:
                        matches.append((pane, tab))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"spawn lookup unavailable: {getattr(exc, 'detail', str(exc))}")
            raise ResearchError(503, "seatLaunchFailed") from exc
        self._ultra_note(run_dir, f"spawn lookup: {len(matches)} matching tab(s) for {label} cwd={expected_cwd}")
        if len(matches) == 1:
            pane, tab = matches[0]
            session_id = tab.get("sessionId")
            if isinstance(session_id, str) and session_id.strip():
                return {
                    "sessionId": session_id, "tabId": tab.get("id"), "paneId": pane.get("id"),
                    "workspaceId": pane.get("workspaceId"), "placement": "tab",
                }
            self._ultra_note(run_dir, "spawn lookup: matched tab has no PTY session id")
        raise ResearchError(503, "seatLaunchFailed")

    def _ultra_tab_present(self, session_id: str) -> bool | None:
        try:
            panes = self._ultra_panes()
        except (BridgeError, OSError, subprocess.TimeoutExpired):
            return None
        return any(
            tab.get("sessionId") == session_id
            for pane in panes for tab in (pane, *_tab_rows(pane))
        )

    def _observe_ultra_seat(self, session_id: str) -> str:
        try:
            status = self.bridge("status", "--session", session_id)
        except (BridgeError, OSError, subprocess.TimeoutExpired):
            status = None
        if isinstance(status, dict):
            rows = status.get("sessions")
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("session_id") == session_id:
                        view = row.get("view")
                        if isinstance(view, dict) and view.get("lifecycle") == "exited":
                            return "exited"
                        return "present"
            not_started = status.get("not_started")
            if isinstance(not_started, list) and any(
                isinstance(row, dict) and row.get("session_id") == session_id for row in not_started
            ):
                return "not_started"

        # Status raises for a missing PTY. It is not an absence observation:
        # a freshly spawned or restored tab can still appear in pane.list_all.
        present = self._ultra_tab_present(session_id)
        if present is None:
            return "unknown"
        return "present" if present else "absent"

    def _ultra_done(self, run_dir: Path) -> str | None:
        verdict, _ = self._read_research_done(run_dir)
        return verdict

    def _read_research_done(
        self, run_dir: Path, *, track_mtime: bool = False,
    ) -> tuple[str | None, float | None]:
        modified_at = None
        try:
            with (run_dir / "DONE.md").open(encoding="utf-8-sig") as done:
                try:
                    line = done.readline(1024).strip()
                finally:
                    if track_mtime:
                        modified_at = os.fstat(done.fileno()).st_mtime
        except OSError:
            return None, None
        except UnicodeError:
            line = "failed: DONE.md is not UTF-8"
        if not line:
            return None, modified_at
        normalized = line.replace("`", "").lstrip("#>-*_ \t")
        normalized = normalized.rstrip(".,;:!?*_ \t\u3002\u3001\uff0e\uff0c\uff1a\uff1b\uff01\uff1f")
        if normalized.casefold().startswith("finished"):
            return "finished", modified_at
        self._ultra_note(run_dir, f"DONE.md: {line}")
        return "failed", modified_at

    def _read_open_seat_done(self, job: dict[str, Any], run_dir: Path, deadline: float) -> str | None:
        saved_evidence = (job.get("seatDoneSeenAt"), job.get("seatDoneAcceptedMtime"))
        if any(isinstance(ts, (int, float)) and ts <= deadline for ts in saved_evidence):
            # Don't reevaluate a marker the retained seat may have rewritten.
            return job["seatDoneVerdict"]
        verdict, modified_at = self._read_research_done(run_dir, track_mtime=True)
        seen_at = self.wall_time()
        if verdict is None:
            return None
        # At the final poll or after a restart, a marker not yet observed
        # can still have been written on time.
        if seen_at > deadline and (modified_at is None or modified_at > deadline):
            return None
        captured = verdict == "finished" and self._snapshot_seat_report(
            run_dir, html=job.get("depth") == "insight",
        )
        self._remember_ultra_seat(
            job, seatDoneSeenAt=seen_at, seatDoneVerdict=verdict,
            seatDoneAcceptedMtime=modified_at if seen_at > deadline else None,
            seatReportSeenAt=self.wall_time() if captured else None,
            seatReportSnapshotted=captured,
        )
        return verdict

    def _wait_ultra_seat(self, job: dict[str, Any], run_dir: Path) -> str:
        deadline = job.get("seatDeadline")
        if not isinstance(deadline, (float, int)) or not math.isfinite(deadline):
            try:
                deadline = datetime.fromisoformat(job["startedAt"]).timestamp() + self._seat_timeout(job)
            except (KeyError, ValueError, TypeError):
                deadline = self.wall_time()
        keep_open = job.get("via") == "seat"

        def read_done() -> str | None:
            if keep_open:
                return self._read_open_seat_done(job, run_dir, deadline)
            return self._ultra_done(run_dir)

        check_at = self.monotonic()
        pending_exit: tuple[str, float] | None = None
        while not self._stop.is_set():
            if not self._active(job["id"]):
                return "canceled"
            verdict = read_done()
            if verdict is not None:
                return verdict
            remaining = deadline - self.wall_time()
            if remaining <= 0:
                return read_done() or "timeout"
            if self.monotonic() >= check_at:
                observed = self._observe_ultra_seat(job["seatSessionId"])
                observed_at = self.monotonic()
                check_at = observed_at + RESEARCH_ULTRA_STATUS_SECONDS
                if observed == "exited" or (
                    pending_exit is not None and observed == pending_exit[0]
                    and observed_at - pending_exit[1] >= RESEARCH_ULTRA_STATUS_SECONDS
                ):
                    # DONE can arrive while the status and pane calls are running.
                    verdict = read_done()
                    if verdict is not None:
                        return verdict
                    self._remember_ultra_seat(job, seatExitObserved=observed)
                    return "seatExited"
                pending_exit = (observed, observed_at) if observed in {"absent", "not_started"} else None
            self._stop.wait(min(RESEARCH_ULTRA_POLL_SECONDS, remaining))
        return "shutdown"

    def _pause_ultra_seat(self, job: dict[str, Any], run_dir: Path) -> None:
        if job.get("seatPauseRequested"):
            return
        # Persist before asking the guarded sender. Never resend on a lost
        # acknowledgement (including after a Pocket restart).
        self._remember_ultra_seat(job, seatPauseRequested=True)
        sender = STATE_DIR / "optional" / "dispatch_send.py"
        if not sender.is_file():
            self._ultra_note(run_dir, "dispatch_send.py missing; could not send the guarded stop message")
            return
        cmd = [
            sys.executable, "-X", "utf8", os.fspath(sender),
            "--session", job["seatSessionId"], "--text",
            "Pocket ended this ultra job. Stop work now and do not start any more grove rounds or workers.",
        ]
        try:
            reply = self._run_ultra_helper(cmd, RESEARCH_ULTRA_PAUSE_TIMEOUT, run_dir)
            self._ultra_note(run_dir, f"seat stop message exit={reply.returncode} {(reply.stdout or reply.stderr).strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"seat stop message unconfirmed: {type(exc).__name__}")

    def _close_ultra_tab(self, job: dict[str, Any], run_dir: Path, outcome: str) -> tuple[bool, bool]:
        replied = False
        try:
            reply = self.bridge("close-tab", "--session", job["seatSessionId"])
            replied = True
            self._ultra_note(run_dir, f"close-tab: {json.dumps(reply, ensure_ascii=True)}")
            if isinstance(reply, dict) and reply.get("closed") is True:
                return True, True
        except (BridgeError, OSError, subprocess.TimeoutExpired) as exc:
            self._ultra_note(run_dir, f"close-tab unconfirmed: {getattr(exc, 'detail', str(exc))}")

        present = self._ultra_tab_present(job["seatSessionId"])
        self._ultra_note(run_dir, f"close-tab verification: {present=}")
        if present is True and outcome != "finished":
            self._pause_ultra_seat(job, run_dir)
        # A lost close reply is resolved by a successful listing that confirms
        # absence. No observation at all should not spend the close budget.
        return present is False, replied or present is not None

    def _finish_ultra_seat(
        self, job: dict[str, Any], run_dir: Path, status: str, outcome: str,
    ) -> None:
        if not job.get("seatFinalized"):
            if job.get("seatLedgerOpen"):
                review_outcome = outcome if status == "done" else None
                self._ultra_ledger(job, run_dir, status, review_outcome=review_outcome)
            self._remember_ultra_seat(job, seatFinalized=True, seatClosePending=False, seatOutcome=outcome)

    def _cleanup_ultra_seat(
        self, job: dict[str, Any], run_dir: Path, outcome: str, *,
        delivery: Literal["before", "after"] | None = None,
        seen: set[tuple[Path, int]] | None = None,
    ) -> None:
        if job.get("seatFinalized") or self._stop.is_set():
            return
        self._remember_ultra_seat(job, seatOutcome=outcome, seatClosePending=True)
        confirmed = job.get("seatCloseConfirmed", False)
        seen = set() if seen is None else seen
        if outcome == "finished" and not confirmed:
            self._stop_grove_workers(run_dir, outcome, seen)
        sweep_limit = RESEARCH_GROVE_SWEEP_LIMIT
        if delivery == "before":
            sweep_limit = 1
        elif delivery == "after":
            sweep_limit -= 1
        for sweep in range(sweep_limit):
            if self._stop.is_set():
                return
            attempts = job.get("seatCloseAttempts", 0)
            if not confirmed and attempts < RESEARCH_ULTRA_CLOSE_MAX_ATTEMPTS:
                confirmed, observed = self._close_ultra_tab(job, run_dir, outcome)
                if observed:
                    self._remember_ultra_seat(job, seatCloseAttempts=attempts + 1)
                if confirmed:
                    self._remember_ultra_seat(job, seatCloseConfirmed=True)
                elif job.get("seatLedgerOpen") and not job.get("seatCloseFailureRecorded"):
                    if self._ultra_ledger(job, run_dir, "close_failed"):
                        self._remember_ultra_seat(job, seatCloseFailureRecorded=True)
            # Keep sweeping while the producer still has a tab. Once closed,
            # allow a follow-up sweep for a worker detached during close.
            new = self._stop_grove_workers(run_dir, outcome, seen)
            if confirmed and sweep and not new:
                break
            if sweep + 1 < sweep_limit and self._stop.wait(RESEARCH_GROVE_SWEEP_SECONDS):
                return
        if delivery == "before":
            # Keep cleanup pending through delivery, including a final sweep
            # if the first close succeeded and a worker was still detaching.
            return
        if confirmed:
            self._finish_ultra_seat(job, run_dir, "closed", outcome)
        else:
            self._ultra_note(
                run_dir, f"seat close still unconfirmed after {job.get('seatCloseAttempts', 0)} observed attempt(s)",
            )

    def _snapshot_seat_report(self, run_dir: Path, *, html: bool = False) -> bool:
        accepted = run_dir / RESEARCH_SEAT_ACCEPTED_REPORT
        if accepted.exists():
            # A restart can land after the copy but before the state write.
            report, _ = self._read_ultra_report(run_dir, accepted=True)
            if report and html:
                self._snapshot_seat_html(run_dir)
            return bool(report)
        report, original = self._read_ultra_report(run_dir, grove_fallback=False)
        if not report or original is None:
            return False
        # Freeze the bytes we verified, not a second read of the live report.
        temporary = accepted.with_name(f".{accepted.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as output:
                output.write(original)
            os.replace(temporary, accepted)
        finally:
            temporary.unlink(missing_ok=True)
        if html:
            self._snapshot_seat_html(run_dir)
        return True

    def _snapshot_seat_html(self, run_dir: Path) -> None:
        """Freeze the insight seat's report.html with the accepted report.

        The page has to be finished before DONE.md, as the spec asks. One
        written after it (the open seat kept working, or a restart observed
        the marker late) is not frozen. Any failure here only means
        quick_html renders report.md instead, so it is noted, not raised.
        """
        accepted = run_dir / RESEARCH_SEAT_ACCEPTED_HTML
        source = run_dir / RESEARCH_SEAT_HTML
        try:
            if accepted.exists() or not source.is_file():
                return
            if not source.resolve().is_relative_to(run_dir.resolve()):
                self._ultra_note(run_dir, "seat report.html points outside the run folder; not frozen")
                return
            if source.stat().st_mtime > (run_dir / "DONE.md").stat().st_mtime:
                self._ultra_note(run_dir, "seat report.html is newer than DONE.md; not frozen")
                return
            with source.open("rb") as handle:
                # One byte over the cap is enough for the check to refuse it.
                original = handle.read(RESEARCH_SEAT_HTML_MAX_BYTES + 1)
        except (OSError, RuntimeError) as exc:
            self._ultra_note(run_dir, f"seat report.html not frozen ({exc})")
            return
        temporary = accepted.with_name(f".{accepted.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as output:
                output.write(original)
            os.replace(temporary, accepted)
        except OSError as exc:
            self._ultra_note(run_dir, f"seat report.html not frozen ({exc})")
        finally:
            temporary.unlink(missing_ok=True)

    def _use_seat_html(self, run_dir: Path) -> bool:
        """Deliver the frozen seat report.html as index.html when it is usable."""
        accepted = run_dir / RESEARCH_SEAT_ACCEPTED_HTML
        try:
            original = accepted.read_bytes() if accepted.is_file() else None
        except OSError as exc:
            self._ultra_note(run_dir, f"seat report.html unreadable ({exc}); rendering report.md")
            return False
        if original is None:
            # Either the seat made none, or the freeze above noted why not.
            self._ultra_note(run_dir, "no frozen seat report.html; rendering report.md")
            return False
        problem = _research_seat_html_problem(original)
        if problem is not None:
            self._ultra_note(run_dir, f"seat report.html not used ({problem}); rendering report.md")
            return False
        target = run_dir / "index.html"
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as output:
                output.write(original)
            os.replace(temporary, target)
        except OSError as exc:
            self._ultra_note(run_dir, f"seat report.html not copied ({exc}); rendering report.md")
            return False
        finally:
            temporary.unlink(missing_ok=True)
        return True

    @staticmethod
    def _read_ultra_report(
        run_dir: Path, *, grove_fallback: bool = True, accepted: bool = False,
    ) -> tuple[str, bytes | None]:
        fallback = None
        paths = [run_dir / (RESEARCH_SEAT_ACCEPTED_REPORT if accepted else "report.md")]
        if grove_fallback and not accepted:
            paths.append(run_dir / "grove" / "report.md")
        for path in paths:
            try:
                if not path.resolve().is_relative_to(run_dir.resolve()):
                    continue
                original = path.read_bytes()
            except (OSError, RuntimeError):
                continue
            if fallback is None:
                fallback = original
            try:
                decoded = original.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                text = _research_strip_preamble(decoded.strip())
            except UnicodeError:
                continue
            if text.strip():
                return text, original
        return "", fallback

    @staticmethod
    def _ultra_has_evidence(grove: Path) -> bool:
        root = grove.resolve()
        if not root.is_relative_to(grove.parent.resolve()):
            return False
        paths = [grove / "ledger.md", grove / "sources.tsv", *(grove / "rounds").rglob("findings.jsonl")]
        for path in paths:
            try:
                if path.is_file() and path.resolve().is_relative_to(root) and path.stat().st_size:
                    return True
            except (OSError, RuntimeError):
                continue
        return False

    def _collect_ultra_report(
        self, query: str, run_dir: Path, outcome: str, interrupted: Callable[[], bool],
    ) -> str:
        report, original = self._read_ultra_report(run_dir)
        if outcome == "finished" and report:
            return report
        grove = run_dir / "grove"
        if not self._ultra_has_evidence(grove):
            return report
        if original is not None:
            try:
                with (run_dir / "report.orchestrator.md").open("xb") as backup:
                    backup.write(original)
            except FileExistsError:
                pass
        try:
            return self._salvage_report(query, grove, interrupted=interrupted) or report
        except OSError as exc:
            self._ultra_note(run_dir, f"salvage unavailable: {type(exc).__name__}")
            return report

    def _run_research_seat(self, job_id: str, job: dict[str, Any], run_dir: Path) -> None:
        if self._stop.is_set():
            return
        if not job.get("seatSessionId"):
            if not self._active(job_id) or not self._spawn_research_seat(job, run_dir):
                return
        if job.get("via") == "seat":
            self._run_open_seat(job_id, job, run_dir)
        else:
            self._run_ultra(job_id, job, run_dir)

    def _record_open_seat_done(self, job: dict[str, Any], run_dir: Path) -> None:
        # Delivery is already recorded. Ledger failure must neither undo it
        # nor make a restart send the report again.
        try:
            if job.get("seatLedgerOpen") and self._ultra_ledger(job, run_dir, "done"):
                self._remember_ultra_seat(job, seatLedgerDone=True)
        except OSError as exc:
            self._ultra_note(run_dir, f"ledger done state: {exc}")

    def _run_open_seat(self, job_id: str, job: dict[str, Any], run_dir: Path) -> None:
        # The seat belongs to the operator after launch. No cleanup path may
        # close it, pause it, or stop its workers, even for an expired job.
        outcome = self._wait_ultra_seat(job, run_dir)
        if self._stop.is_set() or outcome in {"shutdown", "canceled"} or not self._active(job_id):
            return
        if outcome != "finished":
            code = {"timeout": "timedOut", "seatExited": "seatExited"}.get(outcome, "researchFailed")
            raise ResearchError(503, code)
        if "seatReportSnapshotted" not in job and job.get("seatReportSeenAt") is not None:
            # Jobs accepted by the earlier server have a timestamp but no
            # frozen file. Preserve the available report once on resume.
            # Those seats were told not to build report.html, so none is frozen.
            captured = self._snapshot_seat_report(run_dir)
            self._remember_ultra_seat(job, seatReportSnapshotted=captured)
        if not job.get("seatReportSnapshotted"):
            raise ResearchError(503, "researchFailed")
        report, _ = self._read_ultra_report(run_dir, accepted=True)
        if not report:
            raise ResearchError(503, "researchFailed")
        # Persist the same replay barrier as ultra before entering delivery.
        if self._update(job_id, phase="render", seatReportCollected=True):
            try:
                self._finish_report(job_id, job, run_dir, report, timed_out=False)
            except ResearchError as exc:
                if exc.code != "launchFailed":
                    raise
                raise ResearchError(503, "researchFailed") from exc

    def _run_ultra(self, job_id: str, job: dict[str, Any], run_dir: Path) -> None:
        def interrupted() -> bool:
            return self._stop.is_set() or not self._active(job_id)

        outcome = "failed"
        try:
            saved_outcome = job.get("seatOutcome")
            outcome = (
                (self._ultra_done(run_dir) or saved_outcome) if saved_outcome
                else self._wait_ultra_seat(job, run_dir)
            )
            if interrupted() or outcome == "shutdown":
                return  # The cancellation path in finally owns cleanup.
            timed_out = outcome == "timeout"
            observed = job.get("seatExitObserved")
            if outcome != "finished" and (
                timed_out or job.get("seatClosePending") or (outcome == "seatExited" and observed == "not_started")
            ):
                self._cleanup_ultra_seat(job, run_dir, outcome)
            elif not job.get("seatFinalized") and outcome != "finished":
                self._stop_grove_workers(run_dir, outcome)
                if outcome == "seatExited" and (
                    observed == "absent" or self._ultra_tab_present(job["seatSessionId"]) is False
                ):
                    self._finish_ultra_seat(job, run_dir, "lost", outcome)
            if interrupted():
                return
            report = self._collect_ultra_report(str(job["query"]), run_dir, outcome, interrupted)
            if interrupted():
                return
            if not report:
                if outcome == "finished":
                    self._stop_grove_workers(run_dir, outcome)
                    # No report to deliver. Keep the tab for review unless a
                    # previous cleanup had already confirmed it was gone.
                    status = "closed" if job.get("seatCloseConfirmed") else "done"
                    self._finish_ultra_seat(job, run_dir, status, outcome)
                code = {"timeout": "timedOut", "seatExited": "seatExited"}.get(outcome, "researchFailed")
                raise ResearchError(503, code)

            # Set the replay barrier before writing the collected report (and
            # its possible timeout notice) or entering the delivery pipeline.
            finished_close = outcome == "finished" and not job.get("seatFinalized")
            close_needed = finished_close or not (job.get("seatFinalized") or job.get("seatClosePending"))
            close_intent = {"seatClosePending": True, "seatOutcome": outcome} if close_needed else {}
            if not self._update(job_id, phase="render", seatReportCollected=True, **close_intent):
                return
            seen: set[tuple[Path, int]] = set()
            if finished_close:
                self._cleanup_ultra_seat(job, run_dir, outcome, delivery="before", seen=seen)
            elif close_needed:
                self._cleanup_ultra_seat(job, run_dir, outcome)
            if outcome in {"seatExited", "failed"}:
                self._update(job_id, partial=True)
                job["partial"] = True
            try:
                if not interrupted():
                    self._finish_report(job_id, job, run_dir, report, timed_out)
            finally:
                if finished_close:
                    try:
                        self._cleanup_ultra_seat(job, run_dir, outcome, delivery="after", seen=seen)
                    except Exception as exc:
                        self._ultra_note(run_dir, f"post-delivery close failed: {type(exc).__name__}: {exc}")
        except (ResearchError, OSError, subprocess.TimeoutExpired) as exc:
            if self._stop.is_set():
                return
            if self._active(job_id) and not (job.get("seatFinalized") or job.get("seatClosePending")):
                self._finish_ultra_seat(job, run_dir, "done", outcome)
            if isinstance(exc, ResearchError) and exc.code != "launchFailed":
                raise
            raise ResearchError(503, "researchFailed") from exc
        finally:
            if (
                not self._stop.is_set() and not self._active(job_id)
                and not (job.get("seatFinalized") or job.get("seatClosePending"))
            ):
                cleanup_outcome = "finished" if outcome == "finished" else "canceled"
                self._cleanup_ultra_seat(job, run_dir, cleanup_outcome)

    def _stop_grove_workers(
        self, run_dir: Path, reason: str, seen: set[tuple[Path, int]] | None = None,
    ) -> int:
        grove = run_dir / "grove"
        if not grove.is_dir():
            return 0
        root = grove.resolve()
        if not root.is_relative_to(run_dir.resolve()):
            self._ultra_note(run_dir, "grove stop skipped: directory is outside the job")
            return 0
        seen = set() if seen is None else seen
        routes = []
        for owner in sorted(grove.rglob("grove.pid")):
            try:
                route = owner.parent.resolve()
                if not route.is_relative_to(root) or owner.resolve() != route / "grove.pid" or not owner.is_file():
                    continue
                key = (route, owner.stat().st_mtime_ns)
            except (OSError, RuntimeError):
                continue
            if key not in seen:
                seen.add(key)
                routes.append(route)
        if not routes:
            return 0
        script = RESEARCH_GROVE_ROOT / "scripts" / "grove.py"

        def stop_route(route: Path) -> str:
            cmd = [sys.executable, "-X", "utf8", os.fspath(script), "stop", os.fspath(route)]
            entries = []
            for attempt in (1, 2):
                try:
                    result = self._run_ultra_helper(cmd, RESEARCH_GROVE_STOP_TIMEOUT, run_dir)
                    detail = f"exit={result.returncode} {(result.stderr or result.stdout or '').strip()}"
                    stopped = result.returncode == 0
                except (OSError, subprocess.TimeoutExpired) as exc:
                    detail = f"{type(exc).__name__}: {exc}"
                    stopped = False
                entries.append(
                    f"{_research_now()} {reason} {route.relative_to(root)} attempt={attempt}: {detail[:500]}\n"
                )
                if stopped:
                    break
            return "".join(entries)

        # A slow stop on one route must not delay the requests for its peers.
        with ThreadPoolExecutor(max_workers=min(len(routes), _RESEARCH_ULTRA_DEFAULTS["researchUltraWorkers"])) as pool:
            results = "".join(pool.map(stop_route, routes))
        try:
            with (run_dir / "grove_stop.log").open("a", encoding="utf-8", newline="\n") as log:
                log.write(results)
        except OSError:
            _log_local("research_grove_stop", results, run_dir.name)
        return len(routes)

    def resume(self, job_id: str, mode: Any) -> dict[str, Any]:
        self._validate_job_id(job_id)
        with self._lock:
            self._find_locked(job_id)
        raise ResearchError(409, "notAwaiting")

    def cancel(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id(job_id)
        with self._lock:
            job = self._find_locked(job_id)
            if job.get("status") != "done":
                job["status"] = "canceled"
                job["finishedAt"] = job.get("finishedAt") or _research_now()
                job["awaiting"] = None
                self._write_locked()
            return self._public(dict(job))

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            threads = list(self._threads.values())
        for thread in threads:
            thread.join(timeout=2)
        if any(thread.is_alive() for thread in threads):
            return
        self._machine_lock.close()


def _workspace_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("workspaces"), list):
        raise BridgeError("bridge workspace schema is invalid")
    return [row for row in payload["workspaces"] if isinstance(row, dict)]


def _pane_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("panes"), list):
        raise BridgeError("bridge pane schema is invalid")
    return [row for row in payload["panes"] if isinstance(row, dict)]


def _numeric_list(value: Any) -> list[float]:
    if not isinstance(value, list):
        return []
    return [
        float(item)
        for item in value
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    ]


def _layout_rows(payload: Any) -> dict[str, Any]:
    """Extract the workspace layout from a ``panes`` bridge response.

    ``splitColumns`` is the authoritative placement: ``splitColumns[column][row]``
    holds a pane id, column-first. ``gridTemplateId`` does NOT describe the real
    placement (a "1x1" workspace routinely carries six columns), so it is carried
    through for reference only.

    A missing or malformed field yields an empty value rather than an error, so an
    older mycmux that predates the layout fields keeps the flat list working.
    """
    if not isinstance(payload, dict):
        return {
            "api": {"major": 1, "minor": 0},
            "splitColumns": [],
            "columnWidths": [],
            "rowHeightsPerCol": [],
            "gridTemplateId": None,
        }
    from layout_compat import api_version
    raw_columns = payload.get("splitColumns")
    split_columns: list[list[str]] = []
    from layout_compat import container_layout
    if isinstance(raw_columns, list):
        for column in raw_columns:
            if isinstance(column, str) and container_layout(payload):
                column = [column]
            if not isinstance(column, list):
                continue
            split_columns.append(
                [pane_id for pane_id in column if _bridge_identifier(pane_id)]
            )
    raw_heights = payload.get("rowHeightsPerCol")
    row_heights: list[list[float]] = []
    if isinstance(raw_heights, list):
        row_heights = [_numeric_list(column) for column in raw_heights]
    grid_template = payload.get("gridTemplateId")
    return {
        "api": api_version(payload),
        "splitColumns": split_columns,
        "columnWidths": _numeric_list(payload.get("columnWidths")),
        "rowHeightsPerCol": row_heights,
        "gridTemplateId": grid_template if isinstance(grid_template, str) else None,
    }


def _layout_pane_title(pane: dict[str, Any], tab: dict[str, Any] | None) -> str:
    return resolve_talk_title(tab or pane, "")


def _layout_pane_row(
    pane: dict[str, Any],
    column: int,
    row: int,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    tab = _active_tab(pane)
    claude_session_id = _claude_session_id(tab) if tab is not None else None
    return {
        "paneId": pane.get("id"),
        "column": column,
        "row": row,
        "title": _layout_pane_title(pane, tab),
        "status": _tab_status(tab) if tab is not None else "unknown",
        "agent": tab_agent(tab, launch_kinds_by_tab) if tab is not None else "none",
        **_pane_session_fields(tab or {}),
        "appKind": tab_app_kind(tab or {}, launch_kinds_by_tab),
        "lifecycle": (tab or {}).get("lifecycle"),
        "type": (tab or {}).get("type") or "terminal",
        "claudeSessionId": claude_session_id,
        "tabCount": int(pane.get("tabCount") or len(_tab_rows(pane))),
        "stale": _tab_status(tab) == "unobserved" if tab is not None else True,
        **_observation_fields(tab or {}),
    }


def _layout_pane_rows(
    panes: list[dict[str, Any]],
    layout: dict[str, Any],
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Rows for the layout view, ordered column-first by ``splitColumns``.

    Every pane is emitted exactly once, whether or not it owns a Claude session.
    Dropping a pane would shift the column numbers of everything below it and
    break the one promise the layout view makes: a session keeps its position.
    Panes the layout does not mention are appended in bridge order so that a
    stale ``splitColumns`` can never make a pane disappear.
    """
    pane_by_id = {
        pane.get("id"): pane for pane in panes if isinstance(pane.get("id"), str)
    }
    rows: list[dict[str, Any]] = []
    placed: set[str] = set()
    from layout_compat import placement_columns
    columns = placement_columns(layout)
    for column_index, column in enumerate(columns, start=1):
        for row_index, pane_id in enumerate(column, start=1):
            pane = pane_by_id.get(pane_id)
            if pane is None or pane_id in placed:
                continue
            placed.add(pane_id)
            rows.append(
                _layout_pane_row(pane, column_index, row_index, launch_kinds_by_tab)
            )
    trailing_column = len(columns)
    for pane in panes:
        pane_id = pane.get("id")
        if not isinstance(pane_id, str) or pane_id in placed:
            continue
        placed.add(pane_id)
        trailing_column += 1
        rows.append(_layout_pane_row(pane, trailing_column, 1, launch_kinds_by_tab))
    return rows


def _bridge_identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(SESSION_ID_RE.fullmatch(value))


def _tab_rows(pane: dict[str, Any]) -> list[dict[str, Any]]:
    pane_tabs = pane.get("tabs")
    return [tab for tab in pane_tabs if isinstance(tab, dict)] if isinstance(pane_tabs, list) else []


def _unambiguous_tabs(tabs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[tuple[str, str], int] = {}
    for tab in tabs:
        for key in ("id", "sessionId", "claudeSessionId"):
            value = tab.get(key)
            if _bridge_identifier(value):
                pair = (key, value)
                counts[pair] = counts.get(pair, 0) + 1
    return [
        {**tab, "duplicateId": any(
            counts.get((key, tab.get(key)), 0) > 1
            for key in ("id", "sessionId", "claudeSessionId")
            if _bridge_identifier(tab.get(key))
        )}
        for tab in tabs
    ]


def _addressable_tab(tab: dict[str, Any]) -> bool:
    return (
        _bridge_identifier(tab.get("id"))
        and _bridge_identifier(tab.get("sessionId"))
        and (tab.get("type") is None or _status_value(tab.get("type")) == "terminal")
        and ("claudeSessionId" not in tab or _bridge_identifier(tab.get("claudeSessionId")))
    )


def _observation_fields(tab: dict[str, Any]) -> dict[str, Any]:
    fields = {key: tab[key] for key in ("agentStatusStale", "screenObserved", "uiState", "seat")
              if key in tab}
    if "display_name" in tab:
        # The phone names a seat by display_name, so send the name the PC shows:
        # a user-set label beats mycmux's automatic name, which a rename keeps.
        fields["display_name"] = preferred_tab_name(tab) or tab["display_name"]
    return fields


def _worst_status(tabs: list[dict[str, Any]]) -> str:
    rank = {"attention": 5, "working": 4, "stopped": 3, "idle": 2, "unknown": 1, "unobserved": 0}
    return max((_tab_status(tab) for tab in tabs), key=rank.get, default="unobserved")


def _source_count(value: Any, fallback: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else fallback


def _workspace_counts(
    workspace: dict[str, Any], panes: list[dict[str, Any]], payload: dict[str, Any] | None = None,
) -> dict[str, int]:
    source = payload or {}
    raw_panes = source.get("panes", panes)
    raw_tabs = sum(
        _source_count(pane.get("tabCount"), len(pane["tabs"]) if isinstance(pane.get("tabs"), list) else 0)
        for pane in panes
    )
    return {
        "w": 1,
        "p": _source_count(workspace.get("paneCount"), _source_count(source.get("paneCount"), len(raw_panes))),
        "t": _source_count(workspace.get("tabCount"), _source_count(source.get("tabCount"), raw_tabs)),
    }


def _workspace_tab_rows(
    panes: list[dict[str, Any]], launch_kinds_by_tab=None, launch_times_by_tab=None,
    *, include_list_metadata: bool = False, observe_agy: bool = True, bridge=None,
) -> list[dict[str, Any]]:
    source = []
    for pane_index, pane in enumerate(panes):
        for tab in _tab_rows(pane):
            source.append({**tab, "paneId": pane.get("id"), "paneIndex": pane_index,
                           "addressable": _addressable_tab(tab)})
    # Resolve mapped Claude ids before checking whether a display route is unique.
    source = [{**tab, "claudeSessionId": _claude_session_id(tab)} for tab in source]
    rows = []
    for index, tab in enumerate(_unambiguous_tabs(source)):
        tab_type = tab.get("type") or "terminal"
        agent = tab_agent(tab, launch_kinds_by_tab)
        terminal = _status_value(tab_type) == "terminal"
        linkable = (
            _bridge_identifier(tab.get("id")) and _bridge_identifier(tab.get("sessionId"))
            and tab["addressable"] and terminal and not tab["duplicateId"] and tab.get("lifecycle") != "declared"
        )
        agy_fields = {}
        if agent == "agy":
            sample = linkable and observe_agy and not _agy_pty_stopped(tab)
            observed = _agy_screen_view(tab, bridge if sample else None, check_draft=sample)
            binding = _agy_binding(tab, bridge) if sample else AgyBinding(None, None)
            agy_fields = {**_agy_tab_fields(observed), **binding.fields()}
            if include_list_metadata:
                agy_fields.update(_agy_metadata_fields(binding, observed))
        # A tab the PC has not opened is not a stopped one while it waits for the user: an app without
        # seats drops a row with that reason from its action list. linkable stays false.
        waits = (_seat_of(tab) or {}).get("needs_you") is True
        stopped_reason = tab.get("processStatusReason")
        if waits and tab.get("lifecycle") == "declared":
            stopped_reason = None
        rows.append({
            "tabId": tab.get("id"), "paneId": tab["paneId"], "paneIndex": tab["paneIndex"],
            "desktopIndex": index, "type": tab_type,
            "kind": "web" if not terminal else "shell" if agent == "none" else "terminal",
            "title": resolve_talk_title(tab, ""),
            # Keep the original label for dispatch owner lookup; UI names use
            # display_name / displayName / title in that order.
            "label": (tab["label"].strip() if isinstance(tab.get("label"), str) and tab["label"].strip()
                      else resolve_talk_title(tab, "")),
            **({"topic": session_topic(tab, agent, cache_absence=True),
                "startedAt": (launch_times_by_tab or {}).get(tab.get("id"))}
               if include_list_metadata else {}),
            # A tab whose PTY is gone is stopped in the list, whatever its last
            # agent or feed state said (a finished turn now reads as idle).
            "status": ("stopped" if tab.get("processStatusReason") == "no_live_pty_session" and not waits
                       else _tab_status(tab)), "agent": agent,
            **({"agentSessionId": _codex_session_id(tab)}
               if agent == "codex" and _codex_session_id(tab) is not None else {}),
            **_pane_session_fields(tab), "lifecycle": tab.get("lifecycle"),
            "appKind": tab_app_kind(tab, launch_kinds_by_tab),
            **({"sessionStatus": _display_session_status(tab, agent)} if include_list_metadata and linkable else {}),
            "duplicateId": tab["duplicateId"], "linkable": bool(linkable),
            "canSend": bool(linkable and agent in TALK_AGENTS),
            "claudeSessionId": tab.get("claudeSessionId"), "terminalSessionId": tab.get("sessionId"),
            "processStatusReason": stopped_reason,
            "lastOutputAt": tab.get("lastOutputAt"), **_observation_fields(tab),
            **agy_fields,
        })
        if agent == "agy" and "seat" in tab and tab.get("processStatusReason") != "no_live_pty_session":
            # The screen keeps saying what can be done; the words are the seat's.
            rows[-1].update(status=_tab_status(tab), **_observation_fields(tab))
    return rows


def _find_workspace(
    workspace_id: Any,
    bridge: Callable[..., Any],
) -> dict[str, Any]:
    if not isinstance(workspace_id, str) or not workspace_id:
        raise LaunchError(400, "launchWorkspaceInvalid")
    workspace = next(
        (
            row
            for row in _workspace_rows(bridge("workspaces"))
            if isinstance(row.get("id"), str) and row.get("id") == workspace_id
        ),
        None,
    )
    if workspace is None:
        raise LaunchError(400, "launchWorkspaceInvalid")
    return workspace


def _launch_label(value: Any, kind: str) -> str:
    if value is None:
        return f"{kind}-{datetime.now().strftime('%H%M%S')}"
    if not isinstance(value, str) or not 1 <= len(value) <= 40:
        raise LaunchError(400, "launchLabelInvalid")
    if any(ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in value):
        raise LaunchError(400, "launchLabelInvalid")
    return value


def _launch_target(payload: dict[str, Any]) -> str:
    """The catalog row to start, from either body key.

    ``kind`` is what the PWA has always sent and names claude / codex / shell.
    ``target`` is the full launcher menu. Sending both is refused rather than
    resolved: a body that says two different things has no right answer.
    """
    has_kind = "kind" in payload
    has_target = "target" in payload
    if has_kind and has_target:
        raise LaunchError(400, "launchBodyInvalid")
    if has_target:
        target = payload.get("target")
        if not isinstance(target, str) or target not in LAUNCH_TARGETS:
            raise LaunchError(400, "launchTargetInvalid")
        return target
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in LAUNCH_KINDS:
        raise LaunchError(400, "launchKindInvalid")
    return kind


def _launch_placement(value: Any) -> str:
    if value is None:
        return DEFAULT_LAUNCH_PLACEMENT
    if not isinstance(value, str) or value not in LAUNCH_PLACEMENTS:
        raise LaunchError(400, "launchPlacementInvalid")
    return value


def _launch_spec_value(value: Any, target: str, field: str) -> str | None:
    """One half of the launch spec, refused rather than quietly dropped.

    A caller that asked for Opus and silently got the default would have no way
    to notice, so a value that cannot be passed through is an error: it could be
    read as a flag, or the target takes no such flag anywhere in the chain.
    """
    code = "launchModelInvalid" if field == "model" else "launchEffortInvalid"
    if value is None:
        return None
    if not isinstance(value, str) or not LAUNCH_SPEC_VALUE.match(value.strip()):
        raise LaunchError(400, code)
    entry = launch_agent_entry(target)
    if entry is None or "cli" not in entry:
        raise LaunchError(400, code)
    return value.strip()


def _launch_anchor_session(payload: Any) -> str:
    panes = _pane_rows(payload)
    for pane in panes:
        tabs = _tab_rows(pane)
        active_tab_id = pane.get("activeTabId")
        active_tab = next((tab for tab in tabs if tab.get("id") == active_tab_id), None)
        candidates = [active_tab, *tabs, pane]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            session_id = candidate.get("sessionId")
            if isinstance(session_id, str) and session_id:
                return session_id
    raise LaunchError(409, "launchWorkspaceUnavailable")


def _launch_shell_argv(cwd: Path) -> list[str]:
    """Argv that opens this machine's bare shell.

    The shell comes from the machine config so a Mac gets zsh instead of
    PowerShell. Agents never come through here: they are started by
    ``spawn --split --target``, which is what makes mycmux track the session and
    what lets the launcher apply a model and effort. An agent name spelled into
    this argv produced a tab mycmux read as a plain shell, with no Claude
    session id, so the phone could never open its talk screen (P11, undone
    2026-09-16).
    """
    del cwd  # The tab's cwd is set by --cwd; the shell starts there already.
    return list(MACHINE["launchShell"])


class LaunchService:
    def __init__(
        self,
        bridge: Callable[..., Any] = run_bridge,
        state_path: Path = LAUNCHES_PATH,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bridge = bridge
        self.state_path = state_path
        self.monotonic = monotonic
        self._lock = threading.Lock()
        self._recent: dict[tuple[Any, ...], float] = {}

    def _reserve(self, fingerprint: tuple[Any, ...]) -> float:
        now = self.monotonic()
        with self._lock:
            self._recent = {
                key: timestamp
                for key, timestamp in self._recent.items()
                if now - timestamp < LAUNCH_DUPLICATE_SECONDS
            }
            if fingerprint in self._recent:
                raise LaunchError(429, "launchRateLimited")
            self._recent[fingerprint] = now
        return now

    def _release(self, fingerprint: tuple[Any, ...], stamp: float) -> None:
        with self._lock:
            if self._recent.get(fingerprint) == stamp:
                self._recent.pop(fingerprint, None)

    def _read_ledger_locked(self) -> list[dict[str, Any]]:
        try:
            stored = json.loads(self.state_path.read_text(encoding="ascii"))
            if isinstance(stored, dict) and isinstance(stored.get("launches"), list):
                return [row for row in stored["launches"] if isinstance(row, dict)]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        return []

    def _append_ledger(self, record: dict[str, Any]) -> None:
        with self._lock:
            records = self._read_ledger_locked()
            records.append(record)
            records = records[-LAUNCH_LEDGER_LIMIT:]
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            temporary.write_text(
                json.dumps({"launches": records}, ensure_ascii=True, indent=2) + "\n",
                encoding="ascii",
            )
            os.replace(temporary, self.state_path)

    def launch_times_by_tab(self) -> dict[str, str]:
        with self._lock:
            records = self._read_ledger_locked()
        result: dict[str, str] = {}
        for record in records:
            tab_id = record.get("tabId")
            timestamp = record.get("timestamp")
            if isinstance(tab_id, str) and isinstance(timestamp, str):
                result[tab_id] = timestamp
        return result

    def launch_kinds_by_tab(self) -> dict[str, str]:
        with self._lock:
            records = self._read_ledger_locked()
        result: dict[str, str] = {}
        for record in records:
            tab_id = record.get("tabId")
            kind = record.get("kind")
            if isinstance(tab_id, str) and isinstance(kind, str) and kind in LAUNCH_KINDS:
                result[tab_id] = kind
        return result

    def reservation_agent(self, tab_id: str, session_id: str) -> str | None:
        with self._lock:
            records = self._read_ledger_locked()
        for row in reversed(records):
            if row.get("tabId") == tab_id:
                kind = row.get("kind")
                # tab_agent calls a claude-codex seat claude, and so does the worker.
                agent = "claude" if kind == "claude-codex" else kind
                return agent if row.get("sessionId") == session_id and agent in TALK_AGENTS else None
        return None

    def _start_tab(self, session_id: str) -> None:
        """In the workspace the PC has open, mycmux starts a new tab only once its window draws it: never while the
        window is minimized (2026-12-24). A tab that runs already is left as it is."""
        try:
            self.bridge("start-tab", "--session", session_id)
        except BridgeError as exc:
            _log_server_error(f"launch_start {exc.detail}")

    def launch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise LaunchError(400, "launchBodyInvalid")
        if set(payload) - {
            "kind", "target", "workspaceId", "cwd", "label", "model", "effort",
            "placement",
        }:
            raise LaunchError(400, "launchBodyInvalid")
        target = _launch_target(payload)
        workspace_id = payload.get("workspaceId")
        cwd = resolve_launch_cwd(payload.get("cwd"))
        label_value = payload.get("label") if "label" in payload else None
        label = _launch_label(label_value, target)
        placement = _launch_placement(payload.get("placement"))
        model = _launch_spec_value(payload.get("model"), target, "model")
        effort = _launch_spec_value(payload.get("effort"), target, "effort")

        _find_workspace(workspace_id, self.bridge)

        fingerprint = (
            target,
            workspace_id,
            payload.get("cwd"),
            label_value,
            model,
            effort,
            placement,
        )
        stamp = self._reserve(fingerprint)
        try:
            placement_listing = self.bridge("panes", "--workspace", workspace_id)
            if not _pane_rows(placement_listing):
                raise LaunchError(409, "launchWorkspaceUnavailable")
            # v0.88 has no delegation opt-out for anchored spawn_tab.
            # pane.spawn without a caller creates a new display place.
            args = [
                "spawn", "--split", "--workspace", workspace_id,
                "--cwd",
                os.fspath(cwd),
                "--label",
                label,
                *(["--activate"] if placement == "front" else ["--no-activate"]),
            ]
            if target == "shell":
                args += ["--", *_launch_shell_argv(cwd)]
            else:
                args += ["--target", target]
            if model is not None:
                args += ["--model", model]
            if effort is not None:
                args += ["--effort", effort]
            result = self.bridge(*args)
        except Exception:
            self._release(fingerprint, stamp)
            raise

        if not isinstance(result, dict):
            raise BridgeError("launch response schema is invalid")
        tab_id = result.get("tabId")
        session_id = result.get("sessionId")
        if not tab_id and isinstance(session_id, str):
            # pane.spawn may omit tabId. Identify the new tab once; never spawn again.
            listing = self.bridge("panes", "--workspace", workspace_id)
            matches = [tab for pane in _pane_rows(listing) for tab in _tab_rows(pane)
                       if tab.get("sessionId") == session_id]
            if len(matches) == 1:
                tab_id = matches[0].get("id")
        if (
            not isinstance(tab_id, str)
            or not tab_id
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise BridgeError("launch response schema is invalid")
        try:
            self._append_ledger(
                {
                    "timestamp": (
                        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    ),
                    "kind": target,
                    "cwd": os.fspath(cwd),
                    "workspaceId": workspace_id,
                    "tabId": tab_id,
                    "sessionId": session_id,
                }
            )
        except OSError as exc:
            _log_server_error(f"launch_ledger {exc}")
        # The tab is there: its answer waits for nothing more.
        threading.Thread(target=self._start_tab, args=(session_id,), name="launch-start", daemon=True).start()
        return {
            "tabId": tab_id,
            "sessionId": session_id,
            # The tab's name, also the one made here when the phone gave none.
            "label": label,
            "target": target,
            "placement": placement,
            # What the pane did with the request, not what was asked for: the
            # phone tells the operator where to look, so it must not claim a
            # tab came forward when mycmux left the screen alone.
            "activated": result.get("activationApplied") is True,
            "workspaceId": (
                result.get("workspaceId")
                if isinstance(result.get("workspaceId"), str)
                else workspace_id
            ),
            "paneId": result.get("paneId") if isinstance(result.get("paneId"), str) else None,
            # The id the talk screen opens on, never the tab id. spawn-tab
            # returns as soon as the PTY is up, which is before any agent has
            # written its session file, so this is None at launch and the phone
            # waits for /pocket/api/launch/status to carry it. Present here so
            # both routes hand the client the same shape.
            "claudeSessionId": (
                result.get("claudeSessionId")
                if isinstance(result.get("claudeSessionId"), str)
                and result.get("claudeSessionId")
                else None
            ),
        }


def _active_tab(pane: dict[str, Any]) -> dict[str, Any] | None:
    candidates = _tab_rows(pane)
    active_id = pane.get("activeTabId")
    return next((tab for tab in candidates if tab.get("id") == active_id), None) or (
        candidates[0] if candidates else None
    )


def _tab_status(tab: dict[str, Any]) -> str:
    if tab.get("agentStatusStale") is True or tab.get("screenObserved") is False:
        return "unobserved"
    if tab.get("uiState") in {"working", "waiting", "done", "idle"}:
        return {"working": "working", "waiting": "attention", "done": "attention", "idle": "idle"}[tab["uiState"]]
    return normalize_status(tab.get("agentStatus"), tab.get("processStatus"))


def get_launch_status(
    workspace_id: Any,
    tab_id: Any,
    bridge: Callable[..., Any] = cached_bridge,
    launch_kinds: dict[str, str] | None = None,
) -> dict[str, Any]:
    _find_workspace(workspace_id, bridge)
    if not _bridge_identifier(tab_id):
        raise LaunchError(400, "launchTabInvalid")
    tab = next(
        (
            row
            for row in _all_tabs(bridge("panes", "--workspace", workspace_id))
            if row.get("id") == tab_id
        ),
        None,
    )
    if tab is None:
        return {"exists": False, "claudeSessionId": None, "status": None}
    claude_session_id = _claude_session_id(tab)
    status = _tab_status(tab)
    if tab_agent(tab, launch_kinds) == "agy":
        # mycmux calls a new agy seat idle about seven seconds before it draws its
        # input line (2026-12-20). The phone keeps the first messages until then.
        status = _agy_tab_fields(_agy_screen_view(tab, bridge))["status"]
    return {
        "exists": True,
        "claudeSessionId": claude_session_id,
        "status": status,
    }


def normalize_send_text(value: Any) -> Any:
    """Normalize pasted office text before both delivery and transcript matching."""
    if not isinstance(value, str):
        return value
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[\v\f\x85\u2028\u2029]", "\n", value).replace("\t", "    ")
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", "", value)


def validate_send_text(value: Any) -> str | None:
    value = normalize_send_text(value)
    if not isinstance(value, str):
        return "text must be a string"
    if not 1 <= len(value) <= MAX_SEND_TEXT:
        return f"text length must be between 1 and {MAX_SEND_TEXT}"
    return None


def validate_send_key(value: Any) -> str | None:
    if not isinstance(value, str) or value not in {"esc", "up", "down", "enter", "tab"}:
        return "keyNotAllowed"
    return None


def validate_terminal_send_text(value: Any) -> str | None:
    return validate_send_text(value)


def _all_tabs(payload: Any) -> list[dict[str, Any]]:
    tabs = []
    for pane in _pane_rows(payload):
        tabs.extend(_tab_rows(pane))
    # Action callers retain their original validated, unique terminal contract.
    candidates = [tab for tab in tabs if _addressable_tab(tab)]
    identities = _unambiguous_tabs([
        {**tab, "claudeSessionId": _claude_session_id(tab)} for tab in candidates
    ])
    return [_with_codex_identity(tab)
            for tab, identity in zip(candidates, identities) if not identity["duplicateId"]]


def _pane_session_fields(tab: dict[str, Any]) -> dict[str, Any]:
    tab_id = tab.get("id")
    if not _bridge_identifier(tab_id):
        return {}
    path = PANE_SESSION_MAPPING_ROOT / f"{tab_id}.txt"
    unknown = {"agentKind": "unknown", "agentSessionId": None}
    try:
        if path.is_symlink():
            return unknown
        if not path.is_file():
            return {}
        if path.stat().st_size > 512:
            return unknown
        contents = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return unknown
    match = re.fullmatch(r"([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)", contents)
    if match is None:
        return unknown
    return {"agentKind": match.group(1), "agentSessionId": match.group(2)}


def _codex_session_id(tab: dict[str, Any]) -> str | None:
    """The Codex conversation a tab runs, from mycmux's own record.

    mycmux 0.92 stopped putting agentSessionId on Codex tabs and writes it only
    to its pane-sessions file. Reading just the tab field left every Codex
    seat without its rollout, so the phone fell back to a raw screen dump and
    queued messages could never prove delivery (2026-12-10).
    """
    value = tab.get("agentSessionId")
    if _bridge_identifier(value):
        return value
    mapped = _pane_session_fields(tab)
    if mapped.get("agentKind") == "codex" and _bridge_identifier(mapped.get("agentSessionId")):
        return mapped["agentSessionId"]
    return None


def _with_codex_identity(tab: dict[str, Any]) -> dict[str, Any]:
    if not _bridge_identifier(tab.get("agentSessionId")):
        codex_id = _codex_session_id(tab)
        if codex_id is not None:
            tab["agentSessionId"] = codex_id
    return tab


def _claude_session_id(tab: dict[str, Any]) -> str | None:
    value = tab.get("claudeSessionId")
    if _bridge_identifier(value):
        return value
    mapped = _pane_session_fields(tab)
    if mapped.get("agentKind") in {"claude", "claude-codex"}:
        return mapped["agentSessionId"]
    return None


def tab_agent(
    tab: dict[str, Any],
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> str:
    if _claude_session_id(tab) is not None:
        return "claude"
    mapped = _pane_session_fields(tab)
    if mapped:
        return mapped["agentKind"] if mapped["agentKind"] in TERMINAL_TALK_AGENTS else "unknown"
    containers = [tab]
    containers.extend(
        container
        for container in (tab.get("metadata"), tab.get("agentMetadata"))
        if isinstance(container, dict)
    )
    explicit_non_agent = False
    for container in containers:
        live = _status_value(container.get("liveAgentKind"))
        if live in {"agy", "antigravity"} or (
                live in {"", "none", "shell"}
                and _status_value(container.get("displayKind")) in {"agy", "antigravity"}):
            return "agy"
        for key in ("agentKind", "agent_kind", "agent", "agentId", "agent_id"):
            if key not in container:
                continue
            normalized = _status_value(container.get(key))
            if normalized in {"claude", "claude_code"}:
                return "claude"
            if normalized in {"codex", "openai_codex"}:
                return "codex"
            if normalized in {"agy", "antigravity"}:
                return "agy"
            if normalized in {"none", "powershell", "shell", "terminal"}:
                explicit_non_agent = True
    if explicit_non_agent:
        return "none"
    tab_id = tab.get("id")
    launch_kind = (
        launch_kinds_by_tab.get(tab_id)
        if isinstance(tab_id, str) and launch_kinds_by_tab is not None
        else None
    )
    return launch_kind if launch_kind in TALK_AGENTS else "none"


def tab_app_kind(tab: dict[str, Any], launch_kinds_by_tab=None) -> str:
    if tab_agent(tab, launch_kinds_by_tab) == "agy":
        return "antigravity"
    aliases = {"claude": "claude", "claude_code": "claude", "claude-code": "claude",
               "claude-handoff": "claude", "codex": "codex", "codex-handoff": "codex",
               "openai_codex": "codex", "claude-codex": "claude-codex",
               "claude-codex-open": "claude-codex", "claude_codex": "claude-codex",
               "grok": "grok", "agy": "antigravity", "antigravity": "antigravity",
               "hermes": "hermes", "omp": "omp", "shell": "shell", "none": "shell"}
    aliases = {_status_value(key): value for key, value in aliases.items()}
    mapped = _pane_session_fields(tab)
    containers = [mapped] if mapped else [tab]
    if not mapped:
        containers.extend(value for value in (tab.get("metadata"), tab.get("agentMetadata"))
                          if isinstance(value, dict))
    for key in ("appKind", "agentKind", "agent_kind", "agent", "agentId", "agent_id"):
        for container in containers:
            value = _status_value(container.get(key))
            if value and value not in {"none", "shell"}:
                return aliases.get(value, "unknown")
    launched = _status_value((launch_kinds_by_tab or {}).get(tab.get("id")))
    return aliases.get(launched, aliases.get(tab_agent(tab, launch_kinds_by_tab), "unknown"))


def _display_session_status(tab: dict[str, Any], agent: str) -> dict[str, Any] | None:
    if agent == "agy":
        return None  # The current TUI footer is the source of the displayed model.
    identity = tab.get("agentSessionId") or _pane_session_fields(tab).get("agentSessionId")
    if agent == "codex":
        path = find_codex_transcript(identity, cache_absence=True) if isinstance(identity, str) else None
    else:
        session = _claude_session_id(tab)
        path = find_transcript(session, cache_absence=True) if session else None
    if path is None:
        return None
    try:
        size, modified = _growth_stamp(path, agent)
        return dict(_cached_display_session_status(os.fspath(path), size, modified, agent,
                                                   _run_started(tab, tab_app_kind(tab))))
    except OSError:
        return None


@lru_cache(maxsize=256)
def _cached_display_session_status(path: str, size: int, modified: int, agent: str,
                                   since: float | None = None) -> dict[str, Any]:
    status = {"model": None, "effort": None, "contextTokens": None, "at": None}
    parser = _codex_session_status_from_record if agent == "codex" else _session_status_from_record
    for line in reversed(read_tail_lines(Path(path), max_bytes=256 * 1024)):
        try:
            observed = parser(json.loads(line))
        except (ValueError, TypeError):
            continue
        if observed is None:
            continue
        if _earlier_run(status, observed, since):
            if status["contextTokens"] is not None:
                break
            continue
        if status["model"] and observed["model"] and status["model"] != observed["model"]:
            break
        for key in status:
            if status[key] is None and observed[key] is not None:
                status[key] = observed[key]
        if status["model"] and status["effort"]:
            break
    return status


def _is_readable_terminal_tab(tab: dict[str, Any]) -> bool:
    if not _bridge_identifier(tab.get("id")):
        return False
    if _claude_session_id(tab) is not None:
        return False
    tab_type = tab.get("type")
    if tab_type is not None and _status_value(tab_type) != "terminal":
        return False
    lifecycle = tab.get("lifecycle")
    if isinstance(lifecycle, str) and lifecycle.lower() == "declared":
        return False
    return _bridge_identifier(tab.get("sessionId"))


def _matching_tab(payload: Any, session_id: str) -> dict[str, Any] | None:
    """The one addressable tab whose Claude session id is ``session_id``."""
    for tab in _all_tabs(payload):
        if session_id == _claude_session_id(tab):
            terminal_session_id = tab.get("sessionId")
            if isinstance(terminal_session_id, str) and SESSION_ID_RE.fullmatch(
                terminal_session_id
            ):
                return tab
    return None


def _owning_pane(payload: Any, tab: dict[str, Any]) -> dict[str, Any] | None:
    """The one pane whose tab list holds ``tab``, by the tab's own id."""
    owners = [
        pane for pane in _pane_rows(payload)
        if _bridge_identifier(pane.get("id"))
        and any(row.get("id") == tab["id"] for row in _tab_rows(pane))
    ]
    return owners[0] if len(owners) == 1 else None


def resolve_talk(
    session_id: str, bridge: Callable[..., Any] = run_bridge,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The talk's tab, and the pane it sits in when that pane is unambiguous.

    One listing serves both. Reading a talk must not start failing because
    its pane is oddly shaped, so the pane may be None; closing is the strict
    caller (resolve_pane) and refuses in that case.
    """
    if not SESSION_ID_RE.fullmatch(session_id):
        raise BridgeError("sessionNotAllowed")
    payload = bridge("panes", "--all")
    tab = _matching_tab(payload, session_id)
    if tab is None:
        raise BridgeError("sessionNotAllowed")
    return tab, _owning_pane(payload, tab)


def resolve_tab(session_id: str, bridge: Callable[..., Any] = run_bridge) -> dict[str, Any]:
    return resolve_talk(session_id, bridge)[0]


def resolve_pane(
    session_id: str, bridge: Callable[..., Any] = run_bridge,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The pane a talk lives in, keyed by the talk's Claude session id.

    A talk URL names a Claude session. What the phone closes is the pane that
    session's tab sits in. Closing now targets its confirmed front tab. The tab is
    found by the identity contract every action uses (resolve_tab) and the
    pane by that tab's id; a tab id or terminal id from the request never
    stands in for either.
    """
    tab, pane = resolve_talk(session_id, bridge)
    if pane is None:
        raise BridgeError("sessionNotAllowed")
    return pane, tab


def talk_pane_view(
    pane: dict[str, Any], launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The exact front tab the confirmation can close; background tabs stay."""
    front = _active_tab(pane)
    rows = _workspace_tab_rows([{**pane, "tabs": [front] if front else []}], launch_kinds_by_tab)
    return {
        "paneId": pane.get("id"),
        "workspaceId": pane.get("workspaceId"),
        "title": resolve_talk_title(front or pane, ""),
        "tabCount": len(rows),
        "activeTabId": front.get("id") if front else None,
        "closeScope": "activeTab",
        "tabs": rows,
    }


def close_talk_pane(
    session_id: str, pane_id: Any, bridge: Callable[..., Any] = run_bridge,
    *, tab_id: Any = None,
) -> dict[str, Any]:
    """Close the confirmed front tab behind a talk, then prove that tab is gone.

    ``pane_id`` is the pane the phone showed in its confirmation. If the talk
    has moved to another pane since, nothing is closed: the reader confirmed
    one pane, and that is the only pane this may take. mycmux refuses the last
    tab of a workspace's last pane; that refusal comes back as lastTabRefused
    so the screen can say it instead of failing quietly.
    """
    pane, _ = resolve_pane(session_id, bridge)
    if not _bridge_identifier(pane_id) or pane.get("id") != pane_id:
        raise BridgeError("paneChanged")
    front = _active_tab(pane)
    if tab_id is not None and (front is None or front.get("id") != tab_id):
        raise BridgeError("paneChanged")
    tabs = [front] if front else []
    tab_ids = [row["id"] for row in tabs if _bridge_identifier(row.get("id"))]
    if not tab_ids or len(tab_ids) != len(tabs):
        raise BridgeError("paneNotClosed")
    source = _socket_source(bridge)
    if source is not None:
        if not _bridge_identifier(front.get("sessionId")):
            raise BridgeError("paneNotClosed")
        result = source("close-tab", "--session", front["sessionId"])
        if isinstance(result, dict) and result.get("effect") == "needs_confirmation":
            raise BridgeError("tabNeedsConfirmation")
        if not isinstance(result, dict) or result.get("closed") is not True or result.get("tabId") != tab_ids[0]:
            raise BridgeError("paneCloseUnverified")
        closed = tab_ids
    else:
        # Existing injected fixture bridges expose the batch seam.
        result = bridge("close-tabs", *tab_ids)
        closed = result.get("closed") if isinstance(result, dict) else None
    try:
        after = _pane_rows(bridge("panes", "--all"))
    except BridgeError:
        # The close was sent and may well have applied; what is missing is
        # the proof. Saying "failed" here would be false, and trying again
        # would only find the pane gone.
        raise BridgeError("paneCloseUnverified") from None
    remaining = next((row for row in after if row.get("id") == pane_id), None)
    leftover = _tab_rows(remaining) if remaining is not None else []
    if any(row.get("id") in tab_ids for row in leftover) or (isinstance(closed, list) and set(tab_ids) - set(closed)):
        raise BridgeError("paneNotClosed")
    return {
        "closed": True,
        "claudeSessionId": session_id,
        "paneId": pane_id,
        "workspaceId": pane.get("workspaceId"),
        "tabIds": tab_ids,
        "paneRemoved": remaining is None,
    }


TALK_LABEL_MAX = 64


def valid_talk_label(value: Any) -> str | None:
    """The seat name a phone may set: 1-64 characters, no control characters."""
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not 1 <= len(label) <= TALK_LABEL_MAX:
        return None
    if any(unicodedata.category(ch) in {"Cc", "Zl", "Zp"} for ch in label):
        return None
    return label


def rename_talk(
    session_id: str, label: str, bridge: Callable[..., Any] = run_bridge,
) -> dict[str, Any]:
    """Rename the tab behind a talk, the same label the PC shows.

    The talk is found by the identity contract every action uses; mycmux is
    asked by the tab's terminal session. A write: no retry on any path.
    """
    tab, _ = resolve_talk(session_id, bridge)
    terminal_session_id = tab.get("sessionId")
    if not _bridge_identifier(terminal_session_id):
        raise BridgeError("sessionNotAllowed")
    # Remember first: an uncertain write (timeout, 503) may still have applied,
    # and the name only counts while it equals mycmux's label, so a write that
    # did not apply leaves the remembered name inert.
    remember_pocket_tab_name(terminal_session_id, label)
    result = bridge("rename", "--session", terminal_session_id, "--label", label)
    applied = result.get("label") if isinstance(result, dict) else None
    applied = applied.strip() if isinstance(applied, str) and applied.strip() else label
    remember_pocket_tab_name(terminal_session_id, applied)
    return {"sessionId": session_id, "label": applied}


TAB_CLOSE_VERIFY_BUDGET_SECONDS = 2.0


def _tab_close_state(tab: dict[str, Any]) -> str:
    """The v1.1 confirmation state, after applying the overview observation."""
    if tab.get("processStatusReason") == "no_live_pty_session":
        return "stopped"
    seat = _seat_of(tab)
    if seat is not None:
        if _seat_ui_state(seat) is None:
            return "unknown"
        work = seat.get("work")
        if isinstance(work, dict) and work.get("count") != 0:
            return "working"  # a failed reply can leave work running beside it
    state = tab.get("uiState")
    if state in ("working", "waiting", "done", "idle"):
        return state
    return {"working": "working", "attention": "waiting", "idle": "idle",
            "stopped": "stopped"}.get(_tab_status(tab), "unknown")


class TabCloseError(RuntimeError):
    def __init__(self, status: int, code: str, state: str = "-", *, write_attempted: bool = False) -> None:
        self.status, self.code, self.state = status, code, state
        self.write_attempted = write_attempted
        super().__init__(code)


class TabCloser:
    """Per-server in-flight accounting, held from before the first fresh read."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._closing: set[str] = set()

    def close(self, tab_id: str, terminal_session_id: str, confirm_busy: bool,
              bridge: Callable[..., Any]) -> tuple[dict[str, Any], str]:
        """Return the verified public response and its separate local log code."""
        with self._guard:
            owned = tab_id not in self._closing
            if owned:
                self._closing.add(tab_id)
        try:
            source = _socket_source(bridge) or bridge
            try:
                panes = _pane_rows(source("panes", "--all"))
            except BridgeError:
                raise TabCloseError(503, "bridgeUnavailable") from None
            # Count raw matches before filtering type or overlaying observations.
            matches = [(pane, tab) for pane in panes for tab in _tab_rows(pane)
                       if tab.get("sessionId") == terminal_session_id]
            if not matches:
                raise TabCloseError(404, "tabNotFound")
            if len(matches) != 1:
                raise TabCloseError(409, "tabChanged")
            pane, tab = matches[0]
            if tab.get("id") != tab_id:
                raise TabCloseError(409, "tabChanged")
            if tab.get("type") != "terminal":
                raise TabCloseError(409, "tabNotClosable")
            state = _tab_close_state(_talk_observation(tab, source))
            if state in {"working", "waiting", "unknown"} and not confirm_busy:
                raise TabCloseError(409, "tabBusy", state)
            # A duplicate remembers losing the reservation, even if the owner
            # finished while this request's listing was being read.
            if not owned:
                raise TabCloseError(409, "tabClosing", state)
            write_unconfirmed = False
            try:
                # SocketBridge marks this as a write: never retry via CLI.
                result = source("close-tab", "--session", terminal_session_id)
            except BridgeError as exc:
                verify_deadline = time.monotonic() + TAB_CLOSE_VERIFY_BUDGET_SECONDS
                if exc.code == "lastTabRefused":
                    raise TabCloseError(409, "lastTabRefused", state) from None
                write_unconfirmed = True
            else:
                verify_deadline = time.monotonic() + TAB_CLOSE_VERIFY_BUDGET_SECONDS
                if isinstance(result, dict) and result.get("effect") == "needs_confirmation":
                    raise TabCloseError(409, "tabNeedsConfirmation", state)
                if (not isinstance(result, dict) or result.get("closed") is not True
                        or result.get("tabId") != tab_id):
                    raise TabCloseError(502, "closeUnverified", state)
            after = None
            verified = False
            # Always read once, then allow up to four retries for peer publication.
            # The budget stops new reads, without interrupting an in-flight read.
            for attempt in range(5):
                if attempt:
                    if time.monotonic() >= verify_deadline:
                        break
                    time.sleep(0.25)
                    if time.monotonic() >= verify_deadline:
                        break
                try:
                    payload = source("panes", "--all")
                    after = _pane_rows(payload)
                    workspace_present = not write_unconfirmed or (
                        isinstance(pane.get("workspaceId"), str)
                        and any((row.get("workspaceId") or row.get("id")) == pane["workspaceId"]
                                for row in _workspace_rows(payload)))
                except BridgeError:
                    after = None
                    continue
                tab_present = any(row.get("id") == tab_id or row.get("sessionId") == terminal_session_id
                                  for owner in after for row in _tab_rows(owner))
                if not tab_present and workspace_present:
                    verified = True
                    break
            if not verified:
                if write_unconfirmed:
                    raise TabCloseError(503, "bridgeUnavailable", state, write_attempted=True)
                raise TabCloseError(502, "closeUnverified" if after is None else "tabNotClosed", state)
            response = {"closed": True, "tabId": tab_id, "terminalSessionId": terminal_session_id,
                        "paneId": pane.get("id"), "workspaceId": pane.get("workspaceId"),
                        "paneRemoved": not any(owner.get("id") == pane.get("id") for owner in after),
                        "state": state}
            return response, "200-writeUnconfirmed" if write_unconfirmed else "200"
        finally:
            if owned:
                with self._guard:
                    self._closing.discard(tab_id)


def resolve_terminal_tab(
    terminal_session_id: str,
    bridge: Callable[..., Any] = run_bridge,
) -> dict[str, Any]:
    if not SESSION_ID_RE.fullmatch(terminal_session_id):
        raise BridgeError("sessionNotAllowed")
    for tab in _all_tabs(bridge("panes", "--all")):
        if _is_readable_terminal_tab(tab) and terminal_session_id == tab.get("sessionId"):
            return _codex_named(tab, bridge)
    raise BridgeError("sessionNotAllowed")


# --- AskUserQuestion, answered from the phone -------------------------------
# The terminal is authoritative for focus and the current selection. Always
# read the visible screen and bind it to the status and pending tool when present.
# Only the bridge chooses keys. Pocket owns one-shot claims and review history.
ASK_BRIDGE_DIR = (
    Path(os.environ["POCKET_ASK_BRIDGE_DIR"])
    if os.environ.get("POCKET_ASK_BRIDGE_DIR") else None
)
ASK_SCREEN_LINES = 80
# One answer-ask waits at most 3 s for the cursor to reach the free-input row, 12 s for the typed
# text to show and about 1 s for the screen after Enter (the bridge's FREE_TEXT_* constants): 16 s
# on the clock, leaving 14 s of this limit for the reads in between.
ASK_ANSWER_TIMEOUT_SECONDS = 30
ASK_RECHECK_SECONDS = 3.0
ASK_OPERATION_DB = STATE_DIR / "ask-operations.db"
ASK_NO_ANSWER_PREFIX = "no answer supplied for on-screen question"
ASK_ROUTE = "/pocket/api/talk/*/ask"
ASK_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
ASK_REVIEW_MISMATCH = "review answers do not match the requested answers"
# The bridge refuses, before any key, a free text too long for the screen to keep the question in view.
ASK_FREE_TEXT_TOO_LONG = "free text does not fit the screen"
# ... or the PC's input is in vim's normal mode, where typed letters are commands.
ASK_FREE_TEXT_VIM = "the free-text input is not in insert mode"
# The name of a row is not typed as an answer (the bridge refuses it as well).
ASK_RESERVED_ANSWERS = {"type something", "submit", "submit answers", "cancel", "chat about this"}
ASK_RESULT_KINDS = {
    "observed_delivered", "prompt_changed", "stale_target",
    "verification_unavailable", "write_failed", "residue_remains",
}
# A free-text answer is typed into the question's free-input row: one line,
# 1 to 1000 characters, no control characters (the bridge checks the same).
ASK_FREE_TEXT_MAX = 1000
ASK_LOG_CODES = {
    "askChanged", "askNotDelivered", "askFreeTextLeft", "askFreeTextTooLong", "askFreeTextVim",
    "askFreeTextInvalid",
    "askReviewUnsupported", "askUnavailable",
    "askBusy", "askInvalid", "notAllowed", "originDenied", "csrfDenied", "jsonRequired",
    "sessionNotAllowed", "bridgeUnavailable",
}
_ASK_SUPPORT_CACHE: dict[tuple[str, int | None], Any] = {}
_ASK_SUPPORT_LOCK = threading.Lock()
# ponytail: one lock per PTY session ever answered, never pruned; a handful a
# day. Prune on tab close if the process ever lives long enough for it to show.
_ASK_SESSION_LOCKS: dict[str, threading.Lock] = {}
_ASK_SESSION_LOCKS_GUARD = threading.Lock()
_UNPARSED_ASK_SCREENS: OrderedDict[tuple[str, str], None] = OrderedDict()
# Retain only the most recent 4096 identities, without screen contents.
_UNPARSED_ASK_LOCK = threading.Lock()
_DIALOG_KEYS = ["up", "down", "left", "right", "enter", "esc", "tab"]
_DIALOG_ESCAPE_RE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|\x1b[PX^_].*?\x1b\\|\x1b[@-_]"
)
_DIALOG_NUMBERED_RE = re.compile(r"^\s*(?:[\u276f\u203a>]\s*)?(\d{1,3})[.)]\s+\S")
_CODEX_CHOICE_CURSOR_RE = picker_screen.CODEX_CHOICE_CURSOR_RE
_CLAUDE_CHOICE_CURSOR_RE = picker_screen.CLAUDE_CHOICE_CURSOR_RE
_DIALOG_QUESTION_SCREEN_RE = re.compile("|".join(
    (r"\b" if marker == "y/n" else "")
    + "".join(r"\s+" if char == " " else re.escape(char) + r"\n*" for char in marker)
    + (r"\b" if marker in {"Do you want to", "y/n"} else "")
    for marker in ("Do you want to", "Esc to cancel", "Enter to select", "Enter to confirm",
                   "Yes, and don't ask again", "(Y/n)", "y/n")
), re.IGNORECASE)


def _dialog_lines(screen: dict[str, Any], *, truncate: bool = True,
                  limit: int | None = 30) -> list[str]:
    lines = []
    for raw in screen["lines"][-limit:] if limit else screen["lines"]:
        line = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", _DIALOG_ESCAPE_RE.sub("", raw.replace("\t", " "))).strip()
        if line:
            lines.append(line[:200] if truncate else line)
    return lines


def _log_unparsed_ask(tab: dict[str, Any], screen: dict[str, Any], agent: str,
                      exception: str | None = None) -> None:
    lines = _dialog_lines(screen, truncate=False)
    identity = (str(tab["sessionId"]), picker_screen.screen_fingerprint([line[:200] for line in lines]))
    with _UNPARSED_ASK_LOCK:
        if identity in _UNPARSED_ASK_SCREENS:
            return
        _UNPARSED_ASK_SCREENS[identity] = None
        if len(_UNPARSED_ASK_SCREENS) > 4096:
            _UNPARSED_ASK_SCREENS.popitem(last=False)
    footer_rows = sum(bool(re.search(r"\b(?:Esc|Enter|cancel|confirm|select|navigate)\b|\u2190/\u2192|\u2191/\u2193",
                                     line, re.IGNORECASE)) for line in lines)
    summary = (f"ask_screen_unparsed rows={len(lines)} maxWidth={max(map(len, lines), default=0)} "
               f"footerRows={footer_rows} agent={agent}")
    if exception is not None:
        summary += f" exception={exception}"
    _log_server_error(summary)


def ask_support(
    directory: Path | None = None,
) -> tuple[Any, ...] | None:
    """Load the bridge parser, fingerprint, optional free row and optional write preflight.

    ``free_text_row`` is None for a bridge that cannot type into the free-input
    row (an older one): the phone then never offers free text.

    None switches the feature off without a word: no card, no answers. A file
    that appears or changes later is picked up by its modification time.
    """
    selected = directory if directory is not None else ASK_BRIDGE_DIR
    if selected is None:
        return None
    base = Path(selected)
    support_path = base / "mycmux_bridge_support.py"
    try:
        mtime: int | None = support_path.stat().st_mtime_ns
    except OSError:
        mtime = None
    key = (os.fspath(base), mtime)
    with _ASK_SUPPORT_LOCK:
        if key in _ASK_SUPPORT_CACHE:
            return _ASK_SUPPORT_CACHE[key]
        loaded = None
        try:
            if mtime is not None and (base / "mycmux_bridge.py").is_file():
                spec = importlib.util.spec_from_file_location(
                    "pocket_ask_bridge_support", support_path)
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    scan = getattr(module, "scan_ask_question", None)
                    fingerprint = getattr(module, "ask_fingerprint", None)
                    free_row = getattr(module, "free_text_row", None)
                    if callable(scan) and callable(fingerprint):
                        loaded = (scan, fingerprint, free_row if callable(free_row) else None,
                                  getattr(module, "ask_action_problem", None), module)
        except Exception:
            loaded = None
        _ASK_SUPPORT_CACHE[key] = loaded
        return loaded


def read_ask_screen(
    tab: dict[str, Any],
    bridge: Callable[..., Any],
    support: tuple[Callable[..., Any] | None, ...],
    *, screen: dict[str, Any] | None = None, strict: bool = False,
) -> dict[str, Any] | None:
    terminal_session_id = tab["sessionId"]
    payload = screen if screen is not None else read_claude_input_screen(tab, bridge)
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or payload.get("sessionId") != terminal_session_id
            or not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)):
        raise BridgeError("terminalReadUnavailable")
    try:
        ask = support[0](lines)
    except Exception as exc:
        _log_unparsed_ask(tab, payload, "claude", type(exc).__name__)
        if strict:
            # Only a successful parse may prove absence during delivery.
            raise BridgeError("askParseUnavailable") from None
        return None
    return ask if isinstance(ask, dict) else None


def ask_free_row(support: Any, ask: dict[str, Any] | None) -> dict[str, Any] | None:
    """The free-input row the phone can type into, as the bridge itself decides it.

    The bridge's ``free_text_row`` is the one rule (single or tabbed, not
    multiSelect, not the preview layout, one ``typeSomething`` row numbered 1
    to 9, no draft). A bridge without it, or one that fails, offers no free text.
    """
    reader = support[2] if isinstance(support, tuple) and len(support) > 2 else None
    if not callable(reader) or not isinstance(ask, dict):
        return None
    try:
        row = reader(ask)
    except Exception:
        return None
    return row if isinstance(row, dict) and not row.get("current") else None


def ask_free_text_checked(value: Any) -> tuple[str | None, str]:
    """(text, "") for a free-text answer as it will be typed, or (None, error code).

    Runs of white space, line breaks included, become one space. What is left
    is 1 to 1000 characters with no control or format character (a zero width
    joiner is allowed, as in emoji sequences) and is not the name of a row.
    """
    if not isinstance(value, str):
        return None, "askInvalid"
    text = re.sub(r"\s+", " ", value).strip()
    if not 1 <= len(text) <= ASK_FREE_TEXT_MAX:
        return None, "askInvalid"
    if any(unicodedata.category(character).startswith("C") and character != "\u200d"
           for character in text):
        return None, "askFreeTextInvalid"
    if text.rstrip(".").strip().lower() in ASK_RESERVED_ANSWERS:
        return None, "askInvalid"
    return text, ""


def ask_invalid_code(ask: dict[str, Any], answers: Any, free_row: Callable[..., Any] | None) -> str:
    """Why ask_bridge_answers said no: the one case with its own name is an unusable character."""
    question = ask.get("question")
    if (ask.get("kind") != "review" and isinstance(answers, dict) and list(answers) == [question]
            and isinstance(answers[question], dict) and set(answers[question]) == {"text"}
            and free_row is not None and free_row(ask) is not None):
        return ask_free_text_checked(answers[question].get("text"))[1] or "askInvalid"
    return "askInvalid"


def _ask_label(option: dict[str, Any]) -> str:
    return str(option.get("label") or "").strip().rstrip(".").strip().lower()


def ask_bridge_answers(
    ask: dict[str, Any], answers: Any, submit: Any,
    free_row: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """The answers JSON for answer-ask, or None when the request cannot be one.

    Only rows whose role is ``option`` can be chosen, the same rule as the
    bridge's ``_validate_choices``; chatting is left to the PC. A free-text
    answer is ``{"text": ...}`` and only a question with a free-input row takes it.
    """
    if ask.get("kind") == "review":
        review = ask.get("review_answers")
        if submit is not True or answers is not None or not isinstance(review, dict) or not review:
            return None
        # A separately confirmed review is bound to the displayed fingerprint.
        return {str(question): str(value) for question, value in review.items()}
    question = ask.get("question")
    if submit is not None or not isinstance(answers, dict) or not isinstance(question, str):
        return None
    if list(answers) != [question]:
        return None
    options = [option for option in ask.get("options") or [] if isinstance(option, dict)]
    # Whatever the bridge's version, a screen that offers "Submit answers" is the review
    # screen, and the row labelled Cancel beside it is never a choice.
    on_review = any(_ask_label(option) == "submit answers" for option in options)
    available = {
        option.get("index") for option in options
        if option.get("role") == "option"
        and type(option.get("index")) is int and 1 <= option["index"] <= 9
        and not (on_review and _ask_label(option) == "cancel")
    }
    value = answers[question]
    if isinstance(value, dict):
        text = ask_free_text_checked(value.get("text"))[0] if set(value) == {"text"} else None
        if text is None or free_row is None:
            return None
        row = free_row(ask)
        # Match the actual placeholder. "Type something else" is still
        # valid with the older placeholder.
        if not isinstance(row, dict) or text.rstrip(".").strip().lower() == _ask_label(row):
            return None
        return {question: {"text": text}}
    if ask.get("multi_select"):
        if (not isinstance(value, list) or not value
                or any(type(item) is not int or item not in available for item in value)
                or len(set(value)) != len(value)):
            return None
        return {question: sorted(value)}
    if type(value) is not int or value not in available:
        return None
    return {question: value}


def ask_verified_result(kind: str, stage: str, before: dict[str, Any],
                        after: dict[str, Any] | None, advanced_fingerprint: str,
                        fingerprint: Callable[..., Any]) -> str | None:
    """A changed or missing screen alone cannot attest a write."""
    if kind == "observed_delivered" and stage == "submit":
        # Old lone checkbox menus use a one-tab review inside the same call.
        lone = (before.get("kind") == "tabbed" and len(before.get("tabs") or []) == 1
                and before.get("multi_select") is True)
        return "delivered" if lone or before.get("kind") in {"single", "review"} else None
    if (kind != "prompt_changed" or stage != "next" or before.get("kind") != "tabbed"
            or after is None or after.get("kind") not in {"tabbed", "review"}
            or not ASK_FINGERPRINT_RE.fullmatch(advanced_fingerprint)
            or fingerprint(after) != advanced_fingerprint):
        return None
    # The bridge supplies this hash only after binding the exact tab and
    # checking the answer on a review. Re-read the same ordered transition.
    old, new = before.get("tabs"), after.get("tabs")
    if (not isinstance(old, list) or not old or not isinstance(new, list) or len(new) != len(old)
            or any(not isinstance(t, dict) or not t.get("label") or type(t.get("answered")) is not bool
                   for t in old + new)
            or [t["label"] for t in old] != [t["label"] for t in new]):
        return None
    count = sum(t["answered"] for t in old)
    if (count >= len(old) or any(t["answered"] != (i < count) for i, t in enumerate(old))
            or any(t["answered"] != (i <= count) for i, t in enumerate(new))):
        return None
    if after["kind"] == "review":
        review = after.get("review_answers")
        if count + 1 != len(old) or not isinstance(review, dict) or len(review) != len(old):
            return None
    elif (count + 1 == len(old) or not after.get("question")
          or before.get("question") == after["question"]):
        return None
    return "advanced"


def _ask_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _ask_status(tab, bridge):
    session = tab["sessionId"]
    data = bridge("status", "--session", session)
    entries = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise BridgeError("sessionStateUnavailable")
    entry = entries[0]
    view = entry.get("view")
    if (entry.get("session_id") != session or not isinstance(view, dict)
            or view.get("session_id", session) != session or view.get("lifecycle") != "alive"
            or view.get("health") != "fresh" or not tab.get("id")):
        raise BridgeError("sessionStateUnavailable")
    attention = view.get("attention")
    if not isinstance(attention, dict) or "attention_id" not in attention:
        raise BridgeError("sessionStateUnavailable")
    identity = attention["attention_id"]
    epoch, revision = view.get("session_epoch"), entry.get("input_revision")
    if (any(type(v) is not int or v < 0 for v in (epoch, revision))
            or (identity is not None and (not isinstance(identity, str) or not identity))
            or attention.get("kind") != ("input" if identity is not None else "none")):
        raise BridgeError("sessionStateUnavailable")
    return {"tab_id": tab["id"], "epoch": epoch, "attention_id": identity, "input_revision": revision,
            "sources": attention.get("sources")}


@dataclass(frozen=True)
class AskRequest:
    lane: str
    hook: str | None
    tool: str | None
    form: str | None
    completed: frozenset[str]


@dataclass(frozen=True)
class AskDisplay:
    screen: dict
    card: dict
    public_hash: str
    fingerprint: str
    target: dict
    scope: str
    problem: str | None
    request: AskRequest
    step: str
    selections: dict


def _ask_scope(db, request, *, claim=False):
    """One durable slot across hook-only, tool-backed and resolved observations."""
    chosen = request.hook or request.tool or request.lane
    if db is None:
        return chosen, None
    latest = db.execute("SELECT scope, hook, tool, form FROM ask_slots WHERE lane=? "
                        "ORDER BY rowid DESC LIMIT 1", (request.lane,)).fetchone()
    if latest:
        scope, hook, tool, form = latest
        if tool and request.tool and tool != request.tool:
            if tool not in request.completed:
                return scope, "answerHistoryChanged"
            # Only a completed predecessor and a distinct, unseen tool
            # authorize another operation in this tab generation.
            used = db.execute("SELECT scope FROM ask_slots WHERE lane=? AND tool=?",
                              (request.lane, request.tool)).fetchone()
            if used:
                return used[0], "answerHistoryChanged"
            chosen = request.tool
        else:
            if tool and request.tool and form != request.form:
                return scope, "answerHistoryChanged"
            if (not tool and request.tool) or (not hook and request.hook):
                db.execute("UPDATE ask_slots SET hook=coalesce(hook,?), tool=coalesce(tool,?), "
                           "form=coalesce(form,?) WHERE scope=?",
                           (request.hook, request.tool, request.form, scope))
            return scope, None
    else:
        # A pre-upgrade operation may have been keyed by either identity.
        old = db.execute("SELECT scope FROM ask_steps WHERE scope IN (?, ?) ORDER BY card IS NULL DESC",
                         (request.hook, request.tool)).fetchone()
        if old:
            chosen = old[0]
    if claim:
        db.execute("INSERT INTO ask_slots VALUES (?, ?, ?, ?, ?)",
                   (request.lane, chosen, request.hook, request.tool, request.form))
    return chosen, None


def _ask_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS ask_steps (scope TEXT PRIMARY KEY, card TEXT, proofs TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS ask_slots "
               "(lane TEXT, scope TEXT PRIMARY KEY, hook TEXT, tool TEXT, form TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS ask_lane ON ask_slots(lane)")


def _ask_identify(request):
    if not ASK_OPERATION_DB.exists():
        return _ask_scope(None, request)
    # A newly seen tool is an alias even when POST is disabled on the phone.
    with closing(sqlite3.connect(ASK_OPERATION_DB, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _ask_tables(db)
        return _ask_scope(db, request)


def _ask_display(tab, bridge, support, *, shown=None):
    """Bind the public fingerprint to this rendering. Keep progress independent of wrapping."""
    target = _ask_status(tab, bridge)
    pending = _pending_ask(tab, binding=True) or {}
    raw = read_claude_input_screen(tab, bridge)
    ask = read_ask_screen(tab, bridge, support, screen=raw, strict=True)
    if ask is None or (shown is not None and shown != ask) or _ask_status(tab, bridge) != target:
        return None
    status = pending.get("state")
    problem = {"closed": "questionClosed", "unstable": "transcriptUnstable"}.get(status)
    tool = pending.get("id")
    if pending.get("transcript"):
        target["transcript"] = pending["transcript"]
    if pending.get("invalid") or (pending.get("questions") and not tool):
        problem = "pendingQuestionAmbiguous"
    if tool and not problem:
        target["questions"] = pending["questions"]
        target["tool_id"] = tool
    if not problem and target["attention_id"] is None and not tool:
        problem = "questionIdMissing"
    card = ask
    selections = {}
    if not problem and len(support) > 3 and callable(support[3]):
        problem = support[3](raw["lines"], target)
        if problem == "reviewUnanswered" and tool and len(support) > 4:
            headers = [q["header"] for q in target["questions"]]
            if headers == list(ask["review_answers"]):
                card = {**ask, "reviewOptions": {q["header"]: q["labels"] for q in target["questions"]
                                                 if ask["review_answers"][q["header"]] == "Not answered"}}
        if not problem and tool and ask["kind"] == "review" and len(support) > 4:
            module = support[4]
            review = module.scan_ask_question(raw["lines"], keep_answer_rows=True, _evidence=True)
            module.bind_ask_questions(review, target["questions"])
            card = {**ask, "review_answers": review["review_answers"]}
            selections = review.get("_review_indices", {})
        if not problem and tool and ask["kind"] != "review":
            position = sum(t["answered"] for t in ask["tabs"])
            source = target["questions"][position]
            options = [dict(o) for o in ask["options"]]
            visible = [o for o in options if o["role"] == "option"]
            for i, opt in enumerate(visible):
                opt["label"] = source["labels"][i]
                if "descriptions" in source and ask.get("layout") != "preview":
                    opt.pop("description", None)
                    if source["descriptions"][i]:
                        opt["description"] = source["descriptions"][i]
            card = {**ask, "question": source["question"], "options": options,
                    "header": source["header"],
                    "tabs": [dict(t, active=i == position) for i, t in enumerate(ask["tabs"])]}
    public = support[1](ask)
    base = [tab["sessionId"], tab["id"], target["epoch"]]

    def alias(value):
        return _ask_digest([*base, value]) if isinstance(value, str) and value else None

    request = AskRequest(_ask_digest(base), alias(target["attention_id"]), alias(tool),
                         _ask_digest(pending["questions"]) if pending.get("questions") else None,
                         frozenset(alias(t) for t in pending.get("completed", [])))
    try:
        scope, conflict = _ask_identify(request)
        problem = problem or conflict
    except (OSError, sqlite3.Error):
        scope, problem = request.lane, "answerHistoryUnavailable"
    identity = [scope, public, target]
    if tool and len(support) > 4 and callable(getattr(support[4], "frame_start", None)):
        start = support[4].frame_start(raw["lines"], ask)
        if start is not None:
            identity.append(raw["lines"][start:])
    fingerprint = _ask_digest(identity)
    step = _ask_digest([scope, card, target]) if tool else fingerprint
    return AskDisplay(ask, card, public, fingerprint, target, scope, problem, request, step, selections)


def _ask_receipt(display, answers):
    ask = display.card
    if ask["kind"] == "review":
        return {q["question"]: value for q, value in zip(display.target["questions"], answers.values(), strict=True)}
    question = ask["question"]
    value = answers[question]
    if isinstance(value, dict):
        return {question: value["text"]}
    labels = {o["index"]: o["label"] for o in ask["options"] if o.get("role") == "option"}
    indices = value if isinstance(value, list) else [value]
    return {question: ", ".join(labels[i] for i in indices)}


def _ask_answer_proof(ask, answers):
    """Preserve number and label boundaries without storing typed text or labels."""
    question = ask["question"]
    value = answers[question]
    if isinstance(value, dict):
        mode, indices, selected = "text", [], [value["text"]]
    else:
        labels = {o["index"]: o["label"] for o in ask["options"] if o.get("role") == "option"}
        mode = "multi" if isinstance(value, list) else "single"
        indices = value if isinstance(value, list) else [value]
        selected = [labels[i] for i in indices]
    index = sum(t["answered"] for t in ask["tabs"])
    return dict(kind=mode, indices=indices, labels=[_ask_digest(label) for label in selected],
                keys=[_ask_digest(key) for key in (question, ask["tabs"][index]["label"])],
                answer=_ask_digest(", ".join(selected)))


def _ask_review_matches(display, proofs):
    answers = display.card.get("review_answers")
    if not isinstance(answers, dict) or len(answers) != len(proofs) or not proofs:
        return False
    if not any(all(_ask_digest(key) == proof["keys"][column] for key, proof in zip(answers, proofs))
               for column in (0, 1)):
        return False
    for i, ((key, value), proof) in enumerate(zip(answers.items(), proofs)):
        if proof["answer"] != _ask_digest(value):
            return False
        if display.selections and proof["kind"] != "text":
            indices = display.selections.get(key)
            if indices != proof["indices"]:
                return False
            options = display.target["questions"][i]["labels"]
            if proof["labels"] != [_ask_digest(options[j - 1]) for j in indices]:
                return False
        elif proof["kind"] == "multi":
            # No independently decoded selection. A joined string is not evidence.
            return False
    return True


def _ask_history(display, db):
    row = None
    if db is not None:
        row = db.execute("SELECT card, proofs FROM ask_steps WHERE scope=?", (display.scope,)).fetchone()
    if row and row[0] not in (display.step, "retry"):
        return None
    proofs = json.loads(row[1]) if row else []
    if (not isinstance(proofs, list) or len(proofs) > 4 or any(
            not isinstance(p, dict) or p.get("kind") not in ("single", "multi", "text")
            or not isinstance(p.get("indices"), list) or not isinstance(p.get("labels"), list)
            or not isinstance(p.get("keys"), list) or len(p["keys"]) != 2
            or not all(isinstance(v, str) and ASK_FINGERPRINT_RE.fullmatch(v)
                       for v in [*p["keys"], *p["labels"], p.get("answer")])
            for p in proofs)):
        return None
    ask = display.screen
    if ask["kind"] == "review":
        if not _ask_review_matches(display, proofs):
            return None
    elif ask["kind"] == "tabbed":
        tabs = ask.get("tabs") or []
        if (len(proofs) >= len(tabs)
                or any(t.get("answered") is not (i < len(proofs)) for i, t in enumerate(tabs))):
            return None
    elif proofs:
        return None
    return proofs


def _ask_card_problem(display):
    """POST repeats the eligibility decision inside a write transaction."""
    if display.problem:
        return display.problem
    try:
        if ASK_OPERATION_DB.exists():
            with closing(sqlite3.connect(ASK_OPERATION_DB.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                proofs = _ask_history(display, db)
        else:
            proofs = _ask_history(display, None)
    except (OSError, sqlite3.Error, ValueError):
        return "answerHistoryUnavailable"
    if proofs is None:
        return "reviewHistoryMissing" if display.screen["kind"] == "review" else "answerHistoryChanged"
    return None


def _ask_claim(display):
    """Commit before spawning. A timeout, crash or partial edit cannot reopen this step."""
    with closing(sqlite3.connect(ASK_OPERATION_DB, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _ask_tables(db)
        scope, problem = _ask_scope(db, display.request, claim=True)
        if problem or scope != display.scope:
            return None
        proofs = _ask_history(display, db)
        if proofs is not None:
            db.execute("INSERT OR REPLACE INTO ask_steps VALUES (?, NULL, ?)", (display.scope, json.dumps(proofs)))
        return proofs


def _ask_allow(display, proofs):
    """Only a confirmed zero-write retry or a verified next step can enter here."""
    with closing(sqlite3.connect(ASK_OPERATION_DB, timeout=1)) as db, db:
        db.execute("UPDATE ask_steps SET card=?, proofs=? WHERE scope=? AND card IS NULL",
                   (display.step if proofs else "retry", json.dumps(proofs), display.scope))


def _ask_session_lock(terminal_session_id: str) -> threading.Lock:
    with _ASK_SESSION_LOCKS_GUARD:
        return _ASK_SESSION_LOCKS.setdefault(terminal_session_id, threading.Lock())


class SelectionError(ReservationError):
    def __init__(self, reason: str, kind: str | None = None) -> None:
        super().__init__(409, reason)
        self.kind = kind


def _screen_selection(tab, bridge, screen, support=None, *, strict=False):
    support = ask_support() if support is None else support
    if strict and support is None:
        raise BridgeError("askParseUnavailable")
    ask = read_ask_screen(tab, bridge, support, screen=screen, strict=strict) if support else None
    return ask, None if ask is not None else picker_screen.scan_picker(screen["lines"])


def _unknown_dialog(screen: dict[str, Any], agent: str) -> dict[str, Any] | None:
    lines = _dialog_lines(screen, truncate=False)
    cleaned = {**screen, "lines": lines}
    if shell_prompt_visible(cleaned):
        return None
    if agent == "claude":
        input_line = _claude_input_line(cleaned)
        if input_line is not None:
            input_index = max(index for index, line in enumerate(lines) if line == input_line)
            if not _DIALOG_QUESTION_SCREEN_RE.search("\n".join(lines[input_index + 1:])):
                return None
        frame = _claude_current_composer_frame(cleaned)
        if frame is not None and not _DIALOG_QUESTION_SCREEN_RE.search("\n".join(lines[frame[1] + 1:])):
            return None
    else:
        # Codex uses the same chevron for its composer and a numbered list cursor.
        # An option cursor must not hide a selection from the keypad.
        tail = [line for line in lines if line.strip()]
        for index in range(len(tail) - 1, -1, -1):
            if not CODEX_PROMPT_LINE_RE.match(tail[index]):
                continue
            numbered_prompt = _DIALOG_NUMBERED_RE.match(tail[index])
            if numbered_prompt is not None and int(numbered_prompt[1]) != 1:
                continue
            following = tail[index + 1:]
            if not numbered_prompt and (_codex_composer_closed(tail, index) or all(
                    any(pattern.match(line) for pattern in CODEX_PROMPT_FOLLOWING_LINE_RES)
                    for line in following)):
                return None
            if following and CODEX_STATUS_BAR_LINE_RE.match(tail[-1]):
                between = following[:-1]
                if (not any(_DIALOG_NUMBERED_RE.match(line) for line in between)
                        and not _DIALOG_QUESTION_SCREEN_RE.search("\n".join(between))):
                    return None
            if not numbered_prompt:
                break
    # Keep word boundaries while accepting newlines inside a shortcut word.
    marker = bool(_DIALOG_QUESTION_SCREEN_RE.search("\n".join(lines)))
    numbered = [_DIALOG_NUMBERED_RE.match(line) for line in lines]
    choices = any(first and second and int(first[1]) == 1 and int(second[1]) == 2
                  for first, second in zip(numbered, numbered[1:]))
    codex_choices = (agent == "codex" and sum(match is not None for match in numbered) >= 2
                     and any(_CODEX_CHOICE_CURSOR_RE.match(line) for line in lines))
    # Windows ConPTY repaints a Claude list taller than the viewport in place: the
    # footer and the first options are cut off, and wrapped descriptions separate
    # the option rows. The list is what lies below the last input echo or rule;
    # its option numbers rise by one and exactly one of them carries the cursor.
    # An older list or an answer's numbered points above that boundary never count.
    claude_choices = False
    if agent == "claude":
        full = _dialog_lines(screen, truncate=False, limit=None)
        boundary = max((index for index, line in enumerate(full)
                        if (CLAUDE_PROMPT_LINE_RE.match(line) and not _DIALOG_NUMBERED_RE.match(line))
                        or TUI_SEPARATOR_LINE_RE.match(line)), default=-1)
        rows = []
        for line in full[boundary + 1:]:
            match = _DIALOG_NUMBERED_RE.match(line)
            if match:
                rows.append((int(match[1]), _CLAUDE_CHOICE_CURSOR_RE.match(line) is not None))
        numbers = [number for number, _ in rows]
        claude_choices = (len(rows) >= 2
                          and numbers == list(range(numbers[0], numbers[0] + len(numbers)))
                          and sum(cursor for _, cursor in rows) == 1)
    if not marker and not choices and not codex_choices and not claude_choices:
        return None
    lines = [line[:200] for line in lines]
    return {"kind": "unknown", "agent": agent, "lines": lines,
            "keys": list(_DIALOG_KEYS), "fingerprint": picker_screen.screen_fingerprint(lines)}


def _selection_state(tab: dict[str, Any], bridge: Callable[..., Any], screen: dict[str, Any],
                     support: Any = None, *, strict: bool = False, agent: str | None = None
                     ) -> tuple[dict | None, dict | None, dict | None]:
    agent = agent or tab_agent(tab)
    if agent == "agy":
        selected = _agy_selection(tab, bridge, screen)
        return (selected["ask"] if selected else None), None, None
    ask, picker = (_screen_selection(tab, bridge, screen, support, strict=strict)
                   if agent == "claude" else (None, None))
    if agent == "claude" and ask is None and picker is not None and _pending_ask(tab) is not None:
        picker = None
        _log_unparsed_ask(tab, screen, agent)
    dialog = _unknown_dialog(screen, agent) if ask is None and picker is None and agent in {"claude", "codex"} else None
    return ask, picker, dialog


def _pending_ask(tab: dict[str, Any], *, binding=False) -> dict[str, Any] | None:
    session_id = _claude_session_id(tab)
    path = find_transcript(session_id, cache_absence=not binding) if session_id else None
    if path is None:
        return None
    support = ask_support()
    reader = getattr(support[4], "read_ask_transcript", None) if support and len(support) > 4 else None
    if callable(reader):
        record = reader(path)
        if binding:
            return {**record, "transcript": os.fspath(path)}
        if record["state"] != "pending":
            return None
        questions = record["questions"]
        return {"source": "transcript", "questions": [
            {k: q[k] for k in ("header", "question", "multiSelect")} |
            {"options": [dict(label=l, description=d) for l, d in zip(q["labels"], q["descriptions"])]}
            for q in questions]}
    if binding:
        return {"invalid": True}
    try:
        for record in _last_line_records(path):
            kind, message = record.get("type"), record.get("message")
            if kind not in {"user", "assistant"} or not isinstance(message, dict):
                continue
            if kind != "assistant" or message.get("stop_reason") != "tool_use":
                return None
            blocks = message.get("content")
            if not isinstance(blocks, list):
                return None
            questions = []
            found = False
            for block in blocks:
                if (not isinstance(block, dict) or block.get("type") != "tool_use"
                        or block.get("name") != "AskUserQuestion"):
                    continue
                found = True
                arguments = block.get("input")
                raw_questions = arguments.get("questions") if isinstance(arguments, dict) else None
                if not isinstance(raw_questions, list):
                    continue
                for question in raw_questions:
                    if not isinstance(question, dict):
                        continue
                    def text(value: Any) -> str:
                        return value if isinstance(value, str) else ""
                    options = question.get("options")
                    questions.append({
                        "header": text(question.get("header")), "question": text(question.get("question")),
                        "multiSelect": question.get("multiSelect") is True,
                        "options": [{"label": text(option.get("label")), "description": text(option.get("description"))}
                                    for option in options if isinstance(option, dict)] if isinstance(options, list) else [],
                    })
            return {"source": "transcript", "questions": questions} if found else None
    except OSError:
        return None
    return None


def _agy_selection(tab, bridge, screen, snapshot=None):
    binding = _agy_binding(tab, bridge, snapshot=snapshot)
    return _agy_bound_selection(tab, screen, binding)


def _agy_bound_selection(tab, screen, binding):
    if not binding.process:
        return None
    if not binding.conversation:
        return agy_screen.trust_question(screen["lines"], terminal_session_id=tab["sessionId"],
                                         agent_process=binding.process.token)
    record = _agy_summary(binding.conversation)
    return agy_screen.selection(screen["lines"], binding.conversation, record.get("pending"),
                                terminal_session_id=tab["sessionId"], agent_process=binding.process.token)


def _resolve_selection_tab(session_id: str, bridge: Callable[..., Any]) -> dict[str, Any]:
    listing = None

    def observed(*args: str) -> Any:
        nonlocal listing
        if args == ("panes", "--all"):
            if listing is None:
                listing = bridge(*args)
            return listing
        return bridge(*args)

    try:
        return resolve_tab(session_id, observed)
    except BridgeError as exc:
        if exc.code != "sessionNotAllowed":
            raise
    return resolve_terminal_tab(session_id, observed)


def _guard_selection(tab, bridge, screen, *, strict=False, agent: str | None = None):
    ask, picker, dialog = _selection_state(tab, bridge, screen, strict=strict, agent=agent)
    for kind, selection in (("ask", ask), ("picker", picker), ("dialog", dialog)):
        if selection is not None:
            raise SelectionError("selectionOpen", kind)


def _selection_expectations(tab, bridge):
    snapshot = bridge("status", "--session", tab["sessionId"])
    # Reuse the identity/schema checks without changing seat_state's text gate.
    delivery_state(
        {**tab, "agentStatus": "working", "agentStatusStale": False},
        lambda *args: snapshot,
    )
    entry = snapshot["sessions"][0]
    view = entry["view"]
    if view.get("lifecycle") != "alive":
        raise SelectionError("sessionNotAlive")
    attention = view.get("attention")
    attention_id = attention.get("attention_id") if isinstance(attention, dict) else None
    counters = (view.get("session_revision"), entry.get("input_revision"))
    if not isinstance(attention_id, str) and all(type(value) is int and value >= 0 for value in counters):
        # mycmux 0.90 needs attention, session revision and input revision
        # together; with no attention open the member is spelled null. Omitting
        # it (2026-11-04) refused every "i" that moves a vim-NORMAL composer
        # into INSERT, so every send to such a seat answered composerNotInsert.
        attention_id = "null"
    expectations = []
    for flag, value in (
        ("--expect-epoch", view.get("session_epoch")),
        ("--expect-attention-id", attention_id),
        ("--expect-revision", view.get("session_revision")),
        ("--expect-input-revision", entry.get("input_revision")),
    ):
        valid = (isinstance(value, str) if flag == "--expect-attention-id" else
                 type(value) is int and value >= 0)
        if valid:
            expectations.extend((flag, str(value)))
    return snapshot, expectations


def _refused_unwritten(reply: dict[str, Any]) -> bool:
    """mycmux turned a write away before its first byte, so a fresh reading may write again.

    Its `reason` is worded by whichever check refused ("input_revision", "stale_expectations",
    "PTY_INPUT_REVISION_CONFLICT:12", "pending_prompt"; mycmux 0.91). These fields are not.
    """
    written = ("ok", "confirmed", "textWritten", "enterWritten", "writeMayHaveOccurred")
    return (reply.get("sent") is False and not reply.get("queuedBytes")
            and not any(reply.get(field) is True for field in written))


#: Seats that got a Ctrl+S or Ctrl+L from here. mycmux (0.91.1) takes a text written alone for a message that still
#: waits for its Enter, and turns the next lone Enter away, once, if the seat has moved on since.
_CLAUDE_KEY_SEATS: set[str] = set()


def _delivery_command(bridge: Callable[..., Any], *command: str) -> tuple[Any, Any]:
    def once() -> tuple[Any, Any]:
        source = _socket_source(bridge)
        reply = (_run_bridge_cli(*command, include_exit=True)
                 if source is not None and source.cli is _run_bridge_cli else bridge(*command))
        return reply if isinstance(reply, tuple) and len(reply) == 2 else (0, reply)

    exit_code, result = once()
    if command[3:5] == ("--key", "enter") and command[2] in _CLAUDE_KEY_SEATS:
        _CLAUDE_KEY_SEATS.discard(command[2])
        if isinstance(result, dict) and _refused_unwritten(result):
            return once()  # the same guards turn it away again if it was for any other reason
    return exit_code, result


def _guarded_bridge_reply(bridge, session_id, *args):
    exit_code, result = _delivery_command(bridge, "send", "--session", session_id, *args)
    if type(exit_code) is not int or exit_code not in {0, 1} or not isinstance(result, dict):
        return {}
    return result


class KeyTurnedAway(SelectionError):
    """A key was not written, because the seat has moved on since it was read: it can be read again."""


def _send_selection_key(tab, bridge, key, expectations):
    args = ("--text", key) if re.fullmatch(r"[a-z]", key) else ("--key", key)
    result = _guarded_bridge_reply(bridge, tab["sessionId"], *args, *expectations)
    if (result.get("ok") is True and result.get("confirmed") is True
            and result.get("sent") is not False):
        return True
    written = result.get("bytes")
    queued = result.get("queuedBytes")
    if ((result.get("reason") == "submit_unconfirmed" and type(written) is int and written >= 1)
            or (result.get("unverified") is True and type(queued) is int and queued >= 1)):
        return False
    raise (KeyTurnedAway if _refused_unwritten(result) else SelectionError)("keyNotConfirmed")


def _agy_operation(tab, bridge, payload):
    if tab.get("processStatusReason") == "no_live_pty_session":
        AgyBinding(None, None).check(payload)
    snapshot, expectations = _selection_expectations(tab, bridge)
    binding = _agy_binding(tab, bridge, snapshot=snapshot)
    if payload.get("expectedAgentProcess", "") is None and binding.process and not binding.conversation:
        # Answered before the phone could read which process draws the new seat. The fingerprint names it.
        payload = {**payload, "expectedAgentProcess": binding.process.token}
    binding.check(payload)
    if len(expectations) != 8:
        raise SelectionError("termNotReady")
    screen = read_claude_input_screen(tab, bridge)
    return binding, expectations, screen


def _agy_write_receipt(reply, session_id, byte_count, *, batch=False):
    if reply.get("sessionId") != session_id or reply.get("sent") is False:
        return False
    count = reply.get("queuedBytes" if batch else "bytes")
    if type(count) is not int or count != byte_count:
        return False
    if batch:
        return reply.get("unverified") is True
    return reply.get("enterWritten") is True or (reply.get("ok") is True and reply.get("confirmed") is True)


def _agy_write_advance(tab, binding, expected, snapshot):
    sid = tab["sessionId"]
    if binding.process is None or _seat_process(tab, snapshot) != binding.process:
        return None
    entry = snapshot["sessions"][0]
    revision = entry.get("input_revision")
    if entry["view"].get("session_epoch") != int(expected["--expect-epoch"]) or type(revision) is not int:
        return None
    return revision - int(expected["--expect-input-revision"])


def _agy_after_write(tab, bridge, binding, expectations, writes):
    expected = dict(zip(expectations[::2], expectations[1::2]))
    snapshot = bridge("status", "--session", tab["sessionId"])
    # Any extra native write breaks attribution, including local input.
    if _agy_write_advance(tab, binding, expected, snapshot) != writes:
        return None
    current = _agy_binding(tab, bridge, snapshot=snapshot)
    return current if not current.conflict else None


def _agy_composer(tab, bridge):
    sid = tab["sessionId"]
    try:
        screen = bridge("screen", "--session", sid)
    except BridgeError:
        return None
    if isinstance(screen, dict) and screen.get("sessionId") == sid:
        return agy_screen.composer(screen)
    return None


def _agy_composer_cleared(tab, bridge):
    composer = _agy_composer(tab, bridge)
    if composer is not None:
        if not composer.empty:
            return False
        if composer.footer:
            return True
    return _agy_screen_view(tab, bridge).state in {"idle", "working"}


def _answer_agy(tab, bridge, payload, *, key=None):
    fingerprint = payload["fingerprint"]
    binding, expectations, screen = _agy_operation(tab, bridge, payload)
    selected = _agy_bound_selection(tab, screen, binding)
    if selected is None or selected["fingerprint"] != fingerprint:
        raise SelectionError("askChanged")
    ask = selected["ask"]
    movement = 0
    if key is not None:
        if not selected["approval"] or key not in {"enter", "esc"} or (key == "enter" and selected["cursor"] != 1):
            raise SelectionError("keyNotOffered")
    else:
        answers = payload.get("answers")
        choice = answers.get(ask["question"]) if isinstance(answers, dict) and len(answers) == 1 else None
        if type(choice) is not int or not any(row["index"] == choice and row["role"] == "option"
                                             for row in ask["options"]):
            raise ReservationError(400, "askInvalid")
        movement = choice - selected["cursor"]
        key = "enter"
    # With --key after --text mycmux would enqueue two writes. Send the
    # arrows and CR together under the captured screen's input revision.
    sequence = (("\x1b[B" if movement > 0 else "\x1b[A") * abs(movement) + "\r") if movement else ""
    args = (f"--text={sequence}",) if sequence else ("--key", key)
    sid = tab["sessionId"]
    try:
        reply = _guarded_bridge_reply(bridge, sid, *args, *expectations)
        if not _agy_write_receipt(reply, sid, len(sequence) or 1, batch=bool(sequence)):
            raise SelectionError("keyNotConfirmed")
        deadline = time.monotonic() + ASK_RECHECK_SECONDS
        while time.monotonic() < deadline:
            observed = read_claude_input_screen(tab, bridge)
            if selected.get("startup") and agy_screen.trust_question(observed["lines"]) is None:
                return  # It draws the input line next, or has ended: the question is gone either way.
            current = _agy_after_write(tab, bridge, binding, expectations, writes=1)
            if (current is None or current.conversation != binding.conversation
                    or (binding.log and (not current.log or not current.log.same_stream(binding.log)))):
                break
            state = _agy_screen_view(tab, bridge, screen=observed).state
            if state in {"working", "idle"}:
                return
            if state == "attention":
                after = _agy_bound_selection(tab, observed, current)
                if after is not None and after["fingerprint"] != fingerprint:
                    return
            time.sleep(0.25)
    except BridgeError:
        pass
    raise SelectionError("keyNotConfirmed")


def _read_selection_after(tab, bridge, before_screen, before_picker, *, require_change=False,
                          agent: str | None = None):
    deadline = time.monotonic() + 1.0
    while True:
        screen = read_claude_input_screen(tab, bridge)
        _, picker, _ = _selection_state(tab, bridge, screen, agent=agent)
        changed = (picker is None or picker["fingerprint"] != before_picker["fingerprint"]
                   if before_picker is not None else screen["lines"] != before_screen["lines"])
        if changed:
            return screen, picker
        if time.monotonic() >= deadline:
            if require_change:
                raise SelectionError("keyNoEffect")
            return screen, picker
        time.sleep(min(0.025, max(0, deadline - time.monotonic())))


_CLAUDE_EDITOR_SETTINGS = Path.home() / ".claude" / "settings.json"
#: claude-codex runs the same CLI on a config folder of its own, with its own editor mode.
_CLAUDE_CODEX_SETTINGS = Path.home() / ".claude-codex" / "config" / "settings.json"
_CLAUDE_EDITOR_CACHE: dict[str, Any] = {}
_CLAUDE_EDITOR_LOCK = threading.Lock()


def _claude_editor_is_vim(tab: dict[str, Any] | None = None):
    path = (_CLAUDE_CODEX_SETTINGS if tab is not None and tab_app_kind(tab) == "claude-codex"
            else _CLAUDE_EDITOR_SETTINGS)
    try:
        stamp = (os.fspath(path), path.stat().st_mtime_ns)
    except OSError:
        stamp = (os.fspath(path), None)
    with _CLAUDE_EDITOR_LOCK:
        if _CLAUDE_EDITOR_CACHE.get("stamp") != stamp:
            mode = None
            if stamp[1] is not None:
                try:
                    mode = json.loads(path.read_text(encoding="utf-8")).get("editorMode")
                except (OSError, ValueError, AttributeError):
                    pass
            _CLAUDE_EDITOR_CACHE.update(stamp=stamp, mode=mode)
        return _CLAUDE_EDITOR_CACHE.get("mode") == "vim"


def _composer_is_insert(screen):
    # The mode line sits below the composer, but it is not always the last line:
    # a seat with background agents or shells lists them under it ("● main",
    # "◯ general-purpose …"). Reading only the last line (until 2026-11-17) took
    # such a seat for NORMAL, typed a literal "i" into its draft and refused the
    # send with 409 composerNotInsert.
    lines = screen["lines"]
    frame = picker_screen._composer_frame(lines)
    footer = lines[frame[1] + 1:] if frame is not None else lines[-1:]
    return any(line.lstrip().startswith("-- INSERT --") for line in footer)


#: Claude Code draws the input line of a new seat before the line under it names the mode: 0.4 s before on
#: 2026-12-25, longer on a busy PC.
MODE_DRAWN_SECONDS = 3.0
#: How long after the mode a letter may be drawn that was typed before it.
LETTER_DRAWN_SECONDS = 0.3


def _ensure_composer_insert(tab, bridge, screen, expectations):
    def typed(now):  # the sign and the first letter are apart by a no-break space, which the empty line does not have
        text = picker_screen.composer_text(now["lines"])
        return None if text is None else text.strip()

    if (not _claude_editor_is_vim(tab) or typed(screen) is None or _composer_is_insert(screen)
            or claude_composer_holds_draft(screen)):  # put aside first (deliver_to_tab): no "i" lands in a draft
        return screen, expectations

    def look():  # the guards are from before the reading: a key pressed after it turns the next write away
        _, fresh = _selection_expectations(tab, bridge)
        return read_claude_input_screen(tab, bridge), fresh

    def wait_until(shown, seconds=1.0):  # any other change says nothing: on a turn the screen changes all the time
        deadline = time.monotonic() + seconds
        while True:
            with contextlib.suppress(BridgeError):  # nor does one reading that failed
                if shown(read_claude_input_screen(tab, bridge)):
                    return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.025)

    try:
        conversation = _claude_session_id(tab)
        if conversation is None or find_transcript(conversation) is None:
            # Nothing was said in it yet: it starts in INSERT. A letter typed before the mode was drawn stayed in
            # the line, and the first message waited behind it as behind a draft of the PC's (2026-12-25).
            wait_until(_composer_is_insert, MODE_DRAWN_SECONDS)
        screen, expectations = look()
        _guard_selection(tab, bridge, screen)
        before = typed(screen)
        if before is None or claude_composer_holds_draft(screen):
            raise KeyTurnedAway("composerNotInsert")
        if _composer_is_insert(screen):
            return screen, expectations
        _send_selection_key(tab, bridge, "i", expectations)
        wait_until(lambda now: typed(now) != before or _composer_is_insert(now))
        # A seat that was just opened again may have drawn its mode by itself, and the letter comes only then.
        wait_until(lambda now: typed(now) != before, LETTER_DRAWN_SECONDS)
        after, fresh = look()
        letter = typed(after) == "i"
        if letter:
            # The line was in INSERT all along: for some seconds after a paste or a Ctrl+C on the PC a note
            # ("paste again to expand") stands where the mode is shown (2026-12-23). Take the letter back and go on.
            _send_selection_key(tab, bridge, "backspace", fresh)
            wait_until(lambda now: typed(now) == before)
            after, fresh = look()
    except (BridgeError, SelectionError) as exc:  # a letter whose backspace was turned away is a draft from now on
        raise (KeyTurnedAway if isinstance(exc, KeyTurnedAway) else SelectionError)("composerNotInsert") from exc
    if typed(after) != before or not (letter or _composer_is_insert(after)):
        raise SelectionError("composerNotInsert")
    _guard_selection(tab, bridge, after)
    return after, fresh


def _last_json_object(text: str) -> dict[str, Any] | None:
    for line in reversed((text or "").strip().splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        return value if isinstance(value, dict) else None
    return None


def run_answer_ask(terminal_session_id: str, answers: dict[str, Any],
                   fingerprint: str, target: dict) -> tuple[str, str, str, str, int | None, bool]:
    """Return kind, private detail, stage, next hash, input revision and successor flag."""
    if ASK_BRIDGE_DIR is None:
        return "notStarted", "", "none", "", None, False
    command = [
        os.fspath(Path(sys.executable)),
        os.fspath(ASK_BRIDGE_DIR / "mycmux_bridge.py"),
        "answer-ask",
        "--session", terminal_session_id,
        "--expected-fingerprint", fingerprint,
        "--expected-target-json", json.dumps(target, ensure_ascii=False, separators=(",", ":")),
        "--answers-json", json.dumps(answers, ensure_ascii=True, separators=(",", ":")),
    ]
    try:
        completed = subprocess.run(
            command,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ASK_ANSWER_TIMEOUT_SECONDS,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return "timeout", "", "unknown", "", None, False
    except OSError:
        return "notStarted", "", "none", "", None, False
    stream = completed.stdout if completed.returncode == 0 else completed.stderr
    value = _last_json_object(stream)
    if not value or not isinstance(value.get("result"), str):
        return "unparsed", "", "unknown", "", None, False
    kind = value["result"]
    if (completed.returncode != (0 if kind == "observed_delivered" else 1)
            or (kind == "observed_delivered" and value.get("session_id") != terminal_session_id)):
        return "unparsed", "", "unknown", "", None, False
    stage = value.get("ask_stage")
    if not isinstance(stage, str) or stage not in {"none", "editing", "next", "submit"}:
        stage = "unknown"
    detail = value.get("error", value.get("detail", ""))
    advanced = value.get("advanced_fingerprint")
    revision = value.get("advanced_input_revision")
    return (kind, detail if isinstance(detail, str) else "", stage,
            advanced if isinstance(advanced, str) else "", revision if type(revision) is int else None,
            stage == "submit" and value.get("next_question") is True)


def read_terminal_payload(
    terminal_session_id: str,
    bridge: Callable[..., Any] = run_bridge,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    tab = _talk_observation(resolve_terminal_tab(terminal_session_id, bridge), bridge)
    payload = bridge(
        "read",
        "--session",
        terminal_session_id,
        "--lines",
        "200",
    )
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("sessionId") != terminal_session_id
        or not isinstance(lines, list)
        or not all(isinstance(line, str) for line in lines)
    ):
        raise BridgeError("terminalReadUnavailable")
    label = preferred_tab_name(tab) or ""
    tab_id = tab.get("id")
    return {
        "lines": lines[-200:],
        "terminalSessionId": terminal_session_id,
        "title": (
            label
            if isinstance(label, str) and label.strip()
            else tab_id if isinstance(tab_id, str) and tab_id else terminal_session_id
        ),
        "status": _tab_status(tab),
        "agent": tab_agent(tab, launch_kinds_by_tab),
        "appKind": tab_app_kind(tab, launch_kinds_by_tab),
        **_observation_fields(tab),
    }


def read_tab_terminal_payload(
    tab: dict[str, Any],
    bridge: Callable[..., Any] = run_bridge,
) -> dict[str, Any]:
    terminal_session_id = tab.get("sessionId")
    if not isinstance(terminal_session_id, str) or not SESSION_ID_RE.fullmatch(
        terminal_session_id
    ):
        raise BridgeError("sessionNotAllowed")
    payload = bridge("read", "--session", terminal_session_id, "--lines", "200")
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("sessionId") != terminal_session_id
        or not isinstance(lines, list)
        or not all(isinstance(line, str) for line in lines)
    ):
        raise BridgeError("terminalReadUnavailable")
    return {"terminalSessionId": terminal_session_id, "lines": lines[-200:]}


def codex_screen_is_ready(lines: Any) -> bool:
    """A Codex screen at its prompt with no turn running (Codex 0.154-0.177)."""
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return False
    tail = [line for line in lines[-12:] if line.strip()]
    if any(CODEX_SPINNER_LINE_RE.match(line) or "esc to interrupt" in line for line in tail):
        return False
    bar = max((n for n, line in enumerate(tail) if CODEX_STATUS_BAR_LINE_RE.match(line)), default=None)
    if bar is not None:
        # A long folder name pushes the last word to a row of its own.
        said = next((line.split()[-1] for line in tail[bar:] if line.split()[-1] in CODEX_STATUS_STATES), None)
        # A narrow pane cuts the bar ("... GPT-6.2-S\u2026"); then the prompt decides.
        if said is not None or not tail[bar].rstrip().endswith("\u2026"):
            return said == "Ready"
    return any(CODEX_PROMPT_LINE_RE.match(line) and CODEX_EMPTY_PROMPT_TEXT in line for line in tail)


def claude_screen_is_idle(payload: Any, expected_session_id: str) -> bool:
    if not isinstance(payload, dict) or payload.get("sessionId") != expected_session_id:
        return False
    lines = payload.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return False
    if CLAUDE_BUSY_SCREEN_RE.search("\n".join(lines)):
        return False
    return any(CLAUDE_PROMPT_LINE_RE.match(line) for line in lines)


#: Attention kinds under which the seat is asking a person for something: a
#: choice, a permission, a limit or an error to acknowledge. Text typed then
#: is read as the answer, so nothing is sent (ruling of 2026-09-16, item 0).
BLOCKING_ATTENTION_KINDS = frozenset({"input", "approval", "rate_limited", "error"})
#: What a Claude screen shows while it waits for a person, for the fallback
#: that reads the screen when the status feed is stale.
CLAUDE_QUESTION_SCREEN_RE = re.compile(
    r"Do you want to\b|Esc to cancel|Enter to select|Enter to confirm"
    r"|Yes, and don't ask again|\(Y/n\)|\by/n\b",
    re.IGNORECASE,
)


def _claude_screen_prompt_is_empty(lines: list[str]) -> bool:
    for line in lines:
        match = CLAUDE_PROMPT_LINE_RE.match(line)
        if match and not line[match.end():].strip():
            return True
    return False


def _claude_question_on_screen(payload: dict[str, Any], *, takes_text: bool = False) -> bool:
    """Whether a question stands on the screen. Where the seat takes text (mycmux 0.91.5 says so), what is
    above the input box is history: a closed menu leaves its "Esc to cancel" there."""
    lines = payload["lines"]
    if takes_text:
        frame = _claude_current_composer_frame(payload)
        if frame is not None and not any(
                picker_screen.CLAUDE_CHOICE_CURSOR_RE.match(line) for line in lines[frame[0]:]):
            lines = lines[frame[0]:]
    return bool(CLAUDE_QUESTION_SCREEN_RE.search("\n".join(lines)))


def claude_screen_seat_state(payload: Any, expected_session_id: str, *, takes_text: bool = False) -> str:
    """idle, working or blocked, from the screen alone.

    Working is claimed only when the busy marker is on screen together with
    the input line: what is typed then lands in that line and is read when the
    turn ends, as it is on the PC. A draft standing in it is the sender's to
    deal with (claude_composer_holds_draft). Anything else - a question, an
    unreadable screen - is blocked.
    """
    if not isinstance(payload, dict) or payload.get("sessionId") != expected_session_id:
        return "blocked"
    lines = payload.get("lines")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        return "blocked"
    joined = "\n".join(lines)
    if _claude_question_on_screen(payload, takes_text=takes_text):
        return "blocked"
    if claude_screen_is_idle(payload, expected_session_id):
        return "idle"
    if CLAUDE_BUSY_SCREEN_RE.search(joined) and (
            _claude_screen_prompt_is_empty(lines) or claude_composer_holds_draft(payload)):
        return "working"
    return "blocked"


def seat_state(
    tab: dict[str, Any],
    bridge: Callable[..., Any] = run_bridge,
    *,
    with_reason: bool = False,
) -> tuple[str, list[str]] | tuple[str, list[str], str | None]:
    """Whether a message can go to the seat now, and the guard arguments.

    ``idle``: the seat is waiting for input. ``working``: it is on a turn
    and not asking anything, so a message typed now queues behind the turn
    exactly as one typed on the PC does. ``blocked``: it is asking a person
    something, is not alive, or cannot be read - the message is kept back.
    """
    terminal_session_id = str(tab.get("sessionId") or "")
    def answer(state: str, expectations: list[str], reason: str | None = None):
        return (state, expectations, reason) if with_reason else (state, expectations)

    if with_reason and tab.get("processStatusReason") == "no_live_pty_session":
        return answer("blocked", [], "seatNotRunning")
    screen_fallback = (
        tab.get("agentStatusStale") is True
        or not _status_value(tab.get("agentStatus"))
    )
    try:
        payload = bridge("status", "--session", terminal_session_id)
    except BridgeError:
        if screen_fallback:
            return answer("blocked", [], "statusUnreadable")
        raise
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, list) or len(sessions) != 1:
        raise BridgeError("sessionStateUnavailable")
    entry = sessions[0]
    view = entry.get("view") if isinstance(entry, dict) else None
    if (
        not isinstance(entry, dict)
        or entry.get("session_id") != terminal_session_id
        or not isinstance(view, dict)
    ):
        raise BridgeError("sessionStateUnavailable")
    attention = view.get("attention")
    attention_kind = attention.get("kind") if isinstance(attention, dict) else None
    blocks = _seat_blocks_send(entry)
    attention_open = blocks if blocks is not None else (
        attention_kind in BLOCKING_ATTENTION_KINDS
        or (attention_kind not in {None, "none", "done"})
        or entry.get("ui_state") == "waiting"
    )
    activity = normalize_status(view.get("activity"), None)
    seat = _seat_of(entry) if blocks is not None else None
    if view.get("lifecycle") != "alive" or attention_open:
        state = "blocked"
    elif seat is not None and seat["kind"] != "stopped":
        # mycmux says whether a reply runs; its older activity may not know. With only background work
        # left, what works on an ended reply works here too.
        state = "working" if seat.get("turn_active") is True else "idle"
    elif activity in {"idle", "working"}:
        state = activity
    else:
        state = "blocked"
    expectation_args: list[str] = []
    epoch = view.get("session_epoch")
    revision = view.get("session_revision")
    input_revision = entry.get("input_revision")
    attention_id = attention.get("attention_id") if isinstance(attention, dict) else None
    if all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in (epoch, revision, input_revision)
    ):
        # A seat that never asked anything has no attention to name, which mycmux takes as "null". Without these
        # a key pressed on the PC after this reading went out together with the message (2026-12-21).
        expectation_args = [
            "--expect-epoch",
            str(epoch),
            "--expect-attention-id",
            attention_id if isinstance(attention_id, str) else "null",
            "--expect-revision",
            str(revision),
            "--expect-input-revision",
            str(input_revision),
        ]
    if input_revision is None and view.get("lifecycle") == "alive":
        # A live seat whose input line mycmux cannot vouch for: never send
        # without an input expectation; hold the message instead.
        return answer("blocked", [], "statusUnreadable")
    reason = ("seatNotRunning" if view.get("lifecycle") != "alive" else
              "questionOpen" if attention_open else
              "seatBusy" if state == "blocked" else None)
    if screen_fallback:
        try:
            screen = _claude_screen_as_typed(bridge(
                "read", "--session", terminal_session_id, "--lines", "80"
            ), bridge)
        except BridgeError:
            return answer("blocked", expectation_args, "statusUnreadable")
        state = claude_screen_seat_state(screen, terminal_session_id, takes_text=blocks is False)
        if state == "blocked":
            lines = screen.get("lines") if isinstance(screen, dict) else None
            if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
                reason = ("questionOpen" if _claude_question_on_screen(screen, takes_text=blocks is False)
                          else "statusUnreadable")
            else:
                reason = "statusUnreadable"
    return answer(state, expectation_args, reason if state == "blocked" else None)


def delivery_state(
    tab: dict[str, Any],
    bridge: Callable[..., Any] = run_bridge,
) -> tuple[bool, list[str]]:
    """Idle or not, for the callers that only deliver to an idle seat: the
    reservation worker and the key route. Same reading as seat_state."""
    state, expectation_args = seat_state(tab, bridge)
    return state == "idle", expectation_args


def _claude_composer(session_id: str, bridge: Callable[..., Any]) -> picker_screen.Composer | None:
    """The input box of a Claude seat, read from the cells of its terminal. None: that cannot be told."""
    try:
        shot = bridge("screen", "--session", session_id)
        if isinstance(shot, dict) and shot.get("sessionId") == session_id:
            return picker_screen.composer_cells(shot)
    except (BridgeError, LookupError, TypeError, ValueError, ArithmeticError, AttributeError):
        pass
    return None


def _claude_box_rules(lines: list[str]) -> list[int]:
    """The rows that can be a rule of the input box. One pasted into the line is at least four columns shorter.

    The name of a session (/rename, /branch) stands in the upper one, and a long one leaves nothing of it but the last
    sign. No message went in then past a guess, a draft of several rows or a closed question (found on 2026-12-24).
    """
    def width(line: str) -> int:
        return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in line.rstrip())

    rules = [n for n, line in enumerate(lines) if TUI_SEPARATOR_LINE_RE.match(line)
             or line.endswith(" \u2500") and CLAUDE_PROMPT_LINE_RE.match("".join(lines[n + 1:n + 2]))]
    return [n for n in rules if width(lines[n]) > width(lines[rules[-1]]) - 4]


def _claude_screen_as_typed(payload: Any, bridge: Callable[..., Any]) -> Any:
    """A `read` answer whose input line holds only what a person typed there, a draft of several rows in one entry.

    When a turn is over Claude Code writes a guess of the next message into the empty line. The first key replaces
    it, but in this answer of bare letters it looked like a draft left on the PC: every message from the phone was
    held as seatBusy until somebody typed at the PC (owner report 2026-12-23).
    """
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if (not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)
            or shell_prompt_visible(payload)):
        return payload
    rules = _claude_box_rules(lines)
    frame = next((pair for pair in reversed([*zip(rules, rules[1:])]) if CLAUDE_PROMPT_LINE_RE.match(lines[pair[0] + 1])
                  or picker_screen.CUT_RULE_RE.match(lines[pair[0]])), None)
    if frame is None:  # a choice stands below its question
        return payload
    top, end = frame
    first, *others = lines[top + 1:end] or [""]
    rule = "\u2500" * len(lines[end].rstrip())  # without the note of what is out of sight
    if picker_screen.CUT_RULE_RE.match(lines[top]):
        first = "\u276f \u2026" + first  # the rows above are not shown
    else:
        payload = {**payload, "lines": [*lines[:top], rule, *lines[top + 1:]]}  # without the name of the session
    shown = " ".join([CLAUDE_PROMPT_LINE_RE.sub("", first, count=1), *others]).split()
    if not shown or not others and " ".join(shown) in CLAUDE_QUEUED_HINT_LINES:
        return payload
    composer = _claude_composer(payload.get("sessionId"), bridge)
    if composer is None or composer.letters != "".join(shown):
        return payload
    line = "\u276f" if composer.placeholder else "\n".join([first, *others])
    return {**payload, "lines": [*lines[:top], rule, line, rule, *lines[end + 1:]]}


def read_claude_input_screen(
    tab: dict[str, Any], bridge: Callable[..., Any]
) -> dict[str, Any]:
    """The seat's screen as _claude_screen_as_typed leaves it."""
    return _claude_screen_as_typed(_read_claude_lines(tab, bridge), bridge)


def _read_claude_lines(
    tab: dict[str, Any], bridge: Callable[..., Any]
) -> dict[str, Any]:
    terminal_session_id = tab["sessionId"]
    payload = bridge("read", "--session", terminal_session_id, "--lines", "80")
    if (
        not isinstance(payload, dict)
        or payload.get("sessionId") != terminal_session_id
        or not isinstance(payload.get("lines"), list)
        or not all(isinstance(line, str) for line in payload["lines"])
    ):
        raise BridgeError("terminalReadUnavailable")
    return payload


def shell_prompt_visible(payload: dict[str, Any]) -> bool:
    non_empty_lines = [line for line in payload["lines"] if line.strip()]
    return bool(non_empty_lines and SHELL_PROMPT_LINE_RE.fullmatch(non_empty_lines[-1]))


CLAUDE_BODY_OR_CHOICE_LINE_RE = re.compile(
    r"^\s*(?:\u276f|\u25cf|\u23bf|\d+[.)](?:\s|$))"
)
#: The head of the list of background agents, which Claude Code draws below everything else.
CLAUDE_AGENTS_RE = re.compile(r"^\s*[\u25cf\u25ef]\s+main\s*$")


def _claude_agents_listed(rows: list[str]) -> int:
    """How many of the filled rows at the foot of a Claude screen list its background agents.

    Three of them pushed the input line out of the rows looked at, and no message went in until one was done
    (2026-12-23).
    """
    for count, row in enumerate(reversed(rows), 1):
        if TUI_SEPARATOR_LINE_RE.match(row):
            return 0
        if CLAUDE_AGENTS_RE.match(row):
            return count
    return 0


# Claude's hints inside an empty composer while a message is queued (Claude Code 2.1.317
# also has "..., Enter to send them immediately" and "..., then Enter to edit it").
CLAUDE_QUEUED_HINTS = ("Press up to edit queued messages", "Press up to select a queued message")


def _claude_current_composer_frame(payload: Any) -> tuple[int, int] | None:
    """Locate the bottom live composer, retaining its original screen indices."""
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if (not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)
            or shell_prompt_visible(payload)):
        return None
    rules = _claude_box_rules(lines)
    if len(rules) < 2:
        return None
    top, bottom = rules[-2:]
    content = [line for line in lines[top + 1:bottom] if line.strip()]
    following = [line for line in lines[bottom + 1:] if line.strip()]
    prompt = content and (CLAUDE_PROMPT_LINE_RE.match(content[0]) or picker_screen.CUT_RULE_RE.match(lines[top]))
    if any(CLAUDE_PROMPT_LINE_RE.match(line) for line in following):  # a choice, or an agent picked in the list
        return None
    following = following[:len(following) - _claude_agents_listed(following)]
    if (not prompt or len(following) > 5
            or any(CLAUDE_BODY_OR_CHOICE_LINE_RE.match(line)
                   or CLAUDE_QUESTION_SCREEN_RE.search(line)
                   or TUI_SEPARATOR_LINE_RE.match(line)
                   or SHELL_PROMPT_LINE_RE.fullmatch(line) for line in following)):
        return None
    return top, bottom


def _claude_current_composer_text(payload: Any) -> str | None:
    """Read only the bottom input frame; an older frame cannot authorize Enter."""
    frame = _claude_current_composer_frame(payload)
    if frame is None:
        return None
    top, bottom = frame
    first, *others = [line for line in payload["lines"][top + 1:bottom] if line.strip()]
    first = ("\u2026" + first if picker_screen.CUT_RULE_RE.match(payload["lines"][top]) else
             CLAUDE_PROMPT_LINE_RE.sub("", first, count=1))
    return "\n".join([first, *others]).strip()


def _claude_queued_hint(text: str, sent: str, *, prefix: bool = False) -> bool:
    """After Enter the hint says the message queued (before a send it says the seat is busy).

    A narrow terminal wraps it, so a line read alone may hold only its start. A sent text
    that itself starts like the hint is never read as one.
    """
    shown = " ".join(text.split())
    if " ".join(sent.split()).startswith("Press up"):
        return False
    if prefix and len(shown) >= len("Press up to edit"):
        return any(hint.startswith(shown) or shown.startswith(hint) for hint in CLAUDE_QUEUED_HINTS)
    return any(shown.startswith(hint) for hint in CLAUDE_QUEUED_HINTS)


def _claude_input_line(payload: dict[str, Any]) -> str | None:
    if shell_prompt_visible(payload):
        return None
    rows = [line for line in payload["lines"] if line.strip()]
    screen_tail = rows[-TUI_SCREEN_SCAN_LIMIT - _claude_agents_listed(rows):]
    for index in range(len(screen_tail) - 1, -1, -1):
        line = screen_tail[index]
        prompt = CLAUDE_PROMPT_LINE_RE.match(line)
        if prompt is None:
            continue
        following = screen_tail[index + 1:]
        if following and TUI_SEPARATOR_LINE_RE.match(following[0]):
            return line
        # A bare prompt can precede the status bar without a separator.
        # Bullets mark assistant/tool output; numbered rows mark choices.
        # A later separator closes a multiline composer: the intervening
        # lines are draft continuations, not a footer.
        if (not line[prompt.end():].strip()
                and not any(TUI_SEPARATOR_LINE_RE.match(row) for row in following)
                and not any(CLAUDE_BODY_OR_CHOICE_LINE_RE.match(row) for row in following)
                and not CLAUDE_QUESTION_SCREEN_RE.search("\n".join(payload["lines"]))):
            return line
        return None  # Never fall back to an older prompt.
    return None


def claude_input_line_visible(payload: dict[str, Any]) -> bool:
    return _claude_input_line(payload) is not None


def _reservation_tabs(listing: Any) -> list[dict[str, Any]]:
    # The worker must see duplicate Claude ids to recover a stale tab.
    # Retain the action routes' uniqueness checks for tab and PTY ids.
    tabs = [tab for pane in _pane_rows(listing) for tab in _tab_rows(pane)
            if _addressable_tab(tab)]
    identities = _unambiguous_tabs([{**tab, "claudeSessionId": None} for tab in tabs])
    return [tab for tab, identity in zip(tabs, identities) if not identity["duplicateId"]]


def _idle_attention_answer(
    tab: dict[str, Any], bridge: Callable[..., Any],
    status: Any, screen: dict[str, Any],
) -> bool:
    """A Claude composer, empty or with a draft to put aside, can answer attention left behind by a closed prompt."""
    sessions = status.get("sessions") if isinstance(status, dict) else None
    if not isinstance(sessions, list) or len(sessions) != 1:
        return False
    entry = sessions[0]
    if not isinstance(entry, dict) or entry.get("session_id") != tab["sessionId"]:
        return False
    view = entry.get("view")
    if not isinstance(view, dict) or view.get("lifecycle") != "alive":
        return False
    if _seat_blocks_send(entry):
        return False  # the question is open, whether or not its choices are drawn yet
    attention, composer = view.get("attention"), _claude_current_composer_text(screen)
    if (not isinstance(attention, dict) or attention.get("kind") not in {"input", "approval"}
            or not isinstance(attention.get("attention_id"), str)
            or composer is None or screen.get("sessionId") != tab["sessionId"]
            or picker_screen.is_working(screen["lines"])
            or composer and _draft_to_put_aside(tab, bridge, screen) is None):
        return False
    try:
        ask, picker = _screen_selection(tab, bridge, screen, strict=True)
    except BridgeError:
        return False
    return ask is None and picker is None


def _prompt_attention_open(status: Any) -> bool:
    """mycmux refuses a body with Enter while input or approval attention is up."""
    sessions = status.get("sessions") if isinstance(status, dict) else None
    entry = sessions[0] if isinstance(sessions, list) and len(sessions) == 1 else None
    view = entry.get("view") if isinstance(entry, dict) else None
    attention = view.get("attention") if isinstance(view, dict) else None
    return isinstance(attention, dict) and attention.get("kind") in {"input", "approval"}


def reservation_delivery_gate(
    tab: dict[str, Any], bridge: Callable[..., Any],
) -> tuple[bool, list[str], dict[str, Any] | None, str | None, bool]:
    """Return readiness, guards, screen, wait reason, and staged-answer mode."""
    answer = _reservation_gate_now(tab, bridge)
    return _reservation_gate_now(tab, bridge) if _redraw_claude_screen(tab, bridge, answer[3], answer[2]) else answer


def _reservation_gate_now(
    tab: dict[str, Any], bridge: Callable[..., Any],
) -> tuple[bool, list[str], dict[str, Any] | None, str | None, bool]:
    # Fetch before seat_state so its stale-feed fallback cannot hide a
    # sessionStateUnavailable error from the worker's stale-tab recovery.
    status = bridge("status", "--session", tab["sessionId"])
    state, expectations, reason = seat_state(
        tab, lambda *args: status if args[0] == "status" else bridge(*args),
        with_reason=True,
    )
    entry = status["sessions"][0]  # Identity/schema were checked by seat_state.
    view = entry["view"]
    attention = view.get("attention")
    kind = attention.get("kind") if isinstance(attention, dict) else None
    if view.get("lifecycle") != "alive":
        return False, expectations, None, "seatNotRunning", False
    if kind in {"input", "approval"}:
        screen = read_claude_input_screen(tab, bridge)
        if _idle_attention_answer(tab, bridge, status, screen):
            return True, expectations, screen, None, True
    blocks = _seat_blocks_send(entry)
    if blocks if blocks is not None else kind not in {None, "none", "done"} or entry.get("ui_state") == "waiting":
        return False, expectations, None, "questionOpen", False
    if state not in {"idle", "working"}:
        return False, expectations, None, reason or "statusUnreadable", False
    screen = read_claude_input_screen(tab, bridge)
    try:
        _guard_selection(tab, bridge, screen)
    except SelectionError:
        return False, expectations, screen, "questionOpen", False
    if _claude_question_on_screen(screen, takes_text=blocks is False):
        return False, expectations, screen, "questionOpen", False
    line = _claude_input_line(screen)
    if line is None:
        reason = "seatNotRunning" if shell_prompt_visible(screen) else "statusUnreadable"
        return False, expectations, screen, reason, False
    if claude_composer_holds_draft(screen):
        ready = _draft_to_put_aside(tab, bridge, screen) is not None  # deliver_to_tab does it
        return ready, expectations, screen, None if ready else "seatBusy", False
    # `Try "..."` in a new seat is Claude's example, unless somebody typed those words: the cursor stands before an
    # example and after a draft. mycmux counts every write into the terminal, so a seat nobody has written to is at 0,
    # but an answer to the trust question counts too, and so does what the terminal itself replies once it is shown.
    if line[CLAUDE_PROMPT_LINE_RE.match(line).end():].strip() and entry.get("input_revision") != 0 and (
            claude_fresh_suggestion(screen["lines"], line[CLAUDE_PROMPT_LINE_RE.match(line).end():])):
        cursor = _screen_cursor(tab["sessionId"], bridge)
        if cursor is None or cursor[0] != EMPTY_INPUT_COLUMN:
            return False, expectations, screen, "seatBusy", False
    return True, expectations, screen, None, False


#: The example Claude Code writes into the empty composer of a conversation with
#: no turn yet (2.1.341, seen 2026-12-10 and 12-11: `Try "refactor <filepath>"`),
#: cut with an ellipsis in a narrow pane.
CLAUDE_EMPTY_PROMPT_SUGGESTION_RE = re.compile(r'^Try "[^"\n]*(?:"|\u2026)$')
CLAUDE_BANNER_LINE_RE = re.compile(r"\bClaude Code(?:\s+v\d|\s*$)")


def claude_fresh_suggestion(lines: list[str], composer: str) -> bool:
    """Whether the composer holds only that example, not a draft.

    Read so only on a screen that still shows the start-up banner, one input
    line and no message or tool row: there a reservation used to wait as
    seatBusy forever. A 'Try "..."' typed into a conversation stays a draft.
    """
    if not CLAUDE_EMPTY_PROMPT_SUGGESTION_RE.match(composer.strip()):
        return False
    if not any(CLAUDE_BANNER_LINE_RE.search(line) for line in lines):
        return False
    prompts = sum(1 for line in lines if CLAUDE_PROMPT_LINE_RE.match(line))
    body = any(re.match(r"^\s*(?:\u25cf|\u23bf)", line) for line in lines)
    return prompts == 1 and not body


#: The whole text Claude shows in an empty input line while a message is queued
#: (the four wordings the phone accepted in 202612140815/0950). Only an exact
#: match is a hint; a draft that merely starts like one is still a draft.
CLAUDE_QUEUED_HINT_LINES = frozenset({
    "Press up to edit queued messages",
    "Press up to select a queued message",
    "Press up to edit queued messages, Enter to send them immediately",
    "Press up to select a queued message, then Enter to edit it",
})


def claude_composer_holds_draft(screen: dict[str, Any]) -> bool:
    """Whether the PC input line holds someone's unsent text.

    Claude's queued message hint is an empty line (a seat on a turn shows it after
    the first phone message, and the next one must still queue behind it), and so is
    the start-up example on a fresh screen. An input line that cannot be identified
    is left to the caller (statusUnreadable).
    """
    line = _claude_input_line(screen)
    if line is None:
        return False
    composer = line[CLAUDE_PROMPT_LINE_RE.match(line).end():].strip()
    if not composer or " ".join(composer.split()) in CLAUDE_QUEUED_HINT_LINES:
        return False
    return not claude_fresh_suggestion(screen["lines"], composer)


#: What Claude Code does on these two keys (its interactive-mode page, and tried on 2.1.357 on 2026-12-23, on a
#: turn and between turns). Ctrl+S puts the draft aside, and brings one back into an empty line. Claude Code brings
#: it back by itself along with the next message, except one that opens with "/".
#: Ctrl+L paints the whole screen again and leaves the draft and the conversation as they are.
CLAUDE_STASH_KEY = "\x13"
CLAUDE_REDRAW_KEY = "\x0c"
#: How long the effect of one of them may take to show.
CLAUDE_KEY_SECONDS = 2.0
CLAUDE_KEY_POLL_SECONDS = 0.05
#: A draft is put aside once nobody has typed for this long: what is typed next would be torn from it.
DRAFT_QUIET_SECONDS = 1.5
#: Once nobody has written to a seat for this long, what was written before has done its work. A little less than
#: the time between two passes of the worker.
SEAT_SETTLED_SECONDS = 8.0
#: But a draft leaves when Claude Code reads the key and comes back when it reads the message, and a seat that stands
#: still was seen to do that after 42 s: what is typed until then goes out behind the draft.
DRAFT_RETURN_SECONDS = 120.0
#: How long the server remembers a draft it put aside, and one that Ctrl+S did not move.
DRAFT_MEMORY_SECONDS = 3600.0
#: When a seat was last asked to paint its screen again. Once in this time is enough: what one does not bring back,
#: the next does not either.
CLAUDE_REDRAW_INTERVAL_SECONDS = 60.0
_CLAUDE_REDRAWS: dict[str, float] = {}
#: The guards a seat was last read with, and since when nobody has written to it as far as those can tell.
_SEATS_QUIET: dict[str, tuple[list[str], float]] = {}


class _DraftAside(NamedTuple):
    """A draft put aside for a message of ours: Claude Code has it, the server sees to it that it comes back."""

    tab: dict[str, Any]
    letters: str
    #: What is written to the seat is counted from these: from the last Ctrl+S for it, from right after that once it
    #: was seen to work ("aside"), and then from the last message.
    guards: list[str]
    state: str  #: "aside" once that was seen. "leaving", "returning": what does it is written, and has not shown yet.
    since: float


#: By terminal session.
_DRAFTS_ASIDE: dict[str, _DraftAside] = {}
#: Drafts that stayed in the line after Ctrl+S (the key can be bound to something else), and when that was seen.
_DRAFTS_THAT_STAY: dict[str, tuple[str, float]] = {}


def _writes_since(before: list[str], now: list[str]) -> int | None:
    """How often somebody wrote to a seat between two readings of its guards. None: they cannot be compared."""
    first, last = (dict(zip(guards[::2], guards[1::2])) for guards in (before, now))
    if len(before) != 8 or len(now) != 8 or first["--expect-epoch"] != last["--expect-epoch"]:
        return None
    return int(last["--expect-input-revision"]) - int(first["--expect-input-revision"])


def _quiet_seconds(session_id: str, guards: list[str]) -> float:
    """For how long nobody is known to have written to this seat."""
    now = time.monotonic()
    before, since = _SEATS_QUIET.get(session_id, ([], now))
    if _writes_since(before, guards) != 0:
        since = now
    _SEATS_QUIET[session_id] = guards, since
    return now - since


def _press_claude_key(tab: dict[str, Any], bridge: Callable[..., Any], key: str, guards: list[str]) -> bool:
    """False: mycmux turned it away before it was written."""
    _CLAUDE_KEY_SEATS.add(tab["sessionId"])
    return not _refused_unwritten(_guarded_bridge_reply(bridge, tab["sessionId"], f"--text={key}", *guards))


def _after_claude_key(
    tab: dict[str, Any], bridge: Callable[..., Any], expectations: list[str],
    done: Callable[[], bool],
) -> tuple[dict[str, Any], list[str]] | None:
    """The screen once the seat shows what the key just written does, and the guards of the next write.

    None: it did not show in time, or somebody else wrote to the seat after the key.
    """
    deadline = time.monotonic() + CLAUDE_KEY_SECONDS
    while True:
        # The guards are from before the seat is looked at, so a key pressed after that turns the next write away.
        _, fresh = _selection_expectations(tab, bridge)
        written = _writes_since(expectations, fresh)
        if written == 1 and done():
            return read_claude_input_screen(tab, bridge), fresh
        if written not in {0, 1} or time.monotonic() >= deadline:
            return None
        time.sleep(CLAUDE_KEY_POLL_SECONDS)


def _draft_noticed_aside(screen: dict[str, Any]) -> bool:
    """Whether the row above the input line of a `read` answer says that a draft waits behind Ctrl+S."""
    top, _ = _claude_current_composer_frame(screen) or (0, 0)
    above = "".join(screen["lines"][max(0, top - 1):top])  # the end of an answer, when there is nothing to note
    return "draft stashed" in [note.strip().lower() for note in above.split("\u00b7")]


def _draft_to_put_aside(tab: dict[str, Any], bridge: Callable[..., Any], screen: dict[str, Any]) -> str | None:
    """The letters of the draft in the input line, if Ctrl+S may be pressed on it.

    Claude Code keeps one draft aside. A second Ctrl+S would replace it, and the first would be lost.
    """
    composer = _claude_composer(tab["sessionId"], bridge)
    if composer is None or not composer.typed or composer.stashed is not False or _draft_noticed_aside(screen):
        return None
    stays, since = _DRAFTS_THAT_STAY.get(tab["sessionId"], (None, 0.0))
    if stays == composer.letters and time.monotonic() - since < DRAFT_MEMORY_SECONDS:
        return None
    return composer.letters


def _draft_is_aside(composer: picker_screen.Composer | None) -> bool:
    """Whether the input line is empty and a draft waits behind Ctrl+S."""
    return composer is not None and composer.stashed is True and not composer.typed


def _put_draft_aside(
    tab: dict[str, Any], bridge: Callable[..., Any], expectations: list[str], screen: dict[str, Any],
) -> tuple[dict[str, Any], list[str], str] | None:
    """Empty the input line of a draft typed on the PC, for the time one message from the phone takes.

    Sent into the line as it was, the message would go out joined to the draft; waiting for somebody to clear the
    line held it for as long as nobody was at the PC. Returns the screen, the guards of the next write and the
    letters of the draft. None: the seat has to be read again, and nothing of the message was written.
    """
    session_id = tab["sessionId"]
    try:
        time.sleep(max(0.0, DRAFT_QUIET_SECONDS - _quiet_seconds(session_id, expectations)))
        _, guards = _selection_expectations(tab, bridge)
        draft = _draft_to_put_aside(tab, bridge, screen)
        if draft is None or _writes_since(expectations, guards) != 0:
            return None
        aside = _DRAFTS_ASIDE[session_id] = _DraftAside(tab, draft, guards, "leaving", time.monotonic())
        if not _press_claude_key(tab, bridge, CLAUDE_STASH_KEY, guards):
            del _DRAFTS_ASIDE[session_id]
            return None
        emptied = _after_claude_key(
            tab, bridge, guards, lambda: _draft_is_aside(_claude_composer(session_id, bridge)))
        if emptied is None:
            return None  # _bring_draft_back finds out what became of it
        _DRAFTS_ASIDE[session_id] = aside._replace(state="aside", guards=emptied[1])
        return (*emptied, draft)
    except (BridgeError, SelectionError) as exc:
        _log_server_error(f"bridge_draft_aside {type(exc).__name__}: {getattr(exc, 'detail', exc)}")
        return None


def _draft_is_moving(session_id: str, guards: list[str]) -> bool:
    """Whether the draft may still come back into the line, or leave it. A message written now could go out with it."""
    aside = _DRAFTS_ASIDE.get(session_id)
    return (aside is not None and aside.state != "aside"
            and _quiet_seconds(session_id, guards) < DRAFT_RETURN_SECONDS)


def _bring_draft_back(tab: dict[str, Any], bridge: Callable[..., Any], *, press: bool = True) -> None:
    """Bring the draft put aside for a message back into the input line, if that is sure to do no harm.

    Claude Code does it along with the message, but not for a draft that opens with "/", and not when the message was
    turned away: one more Ctrl+S does it then. That key puts aside whatever stands in the line when it gets there, and
    the draft is gone if that is something else. So it is pressed right away only while the Ctrl+S that put the draft
    aside is the last thing written to the seat, and later on, by the worker, once nobody has written for a while.
    A seat that stood still when the draft was put aside says only later that one waits.
    `press` False: only find out what became of the draft.
    """
    session_id = tab["sessionId"]
    aside = _DRAFTS_ASIDE.get(session_id)
    if aside is None:
        return
    try:
        if time.monotonic() - aside.since > DRAFT_MEMORY_SECONDS:
            del _DRAFTS_ASIDE[session_id]  # the seat says "draft stashed", and Ctrl+S on the PC brings it back
            return
        _, guards = _selection_expectations(tab, bridge)
        composer, quiet = _claude_composer(session_id, bridge), _quiet_seconds(session_id, guards)
        written = _writes_since(aside.guards, guards)
        untouched = written == (0 if aside.state == "aside" else 1)
        if composer is None:
            return  # a question covers the line
        if aside.state == "leaving" and composer.stashed is True and (untouched or quiet >= SEAT_SETTLED_SECONDS):
            aside, untouched = aside._replace(state="aside", guards=guards), True
            _DRAFTS_ASIDE[session_id] = aside
        if composer.stashed is False and (quiet >= DRAFT_RETURN_SECONDS or aside.state != "leaving"):
            del _DRAFTS_ASIDE[session_id]  # it is back, or never left
            if aside.state == "leaving" and untouched and composer.letters == aside.letters:
                _DRAFTS_THAT_STAY[session_id] = aside.letters, time.monotonic()
        elif press and _draft_is_aside(composer) and (
                quiet >= DRAFT_RETURN_SECONDS or aside.state == "aside" and (
                    untouched or written == 2 and quiet >= SEAT_SETTLED_SECONDS)):  # 2: a message, and its Enter
            _DRAFTS_ASIDE[session_id] = aside._replace(guards=guards, state="returning")
            if not _press_claude_key(tab, bridge, CLAUDE_STASH_KEY, guards):
                _DRAFTS_ASIDE[session_id] = aside
            elif _after_claude_key(tab, bridge, guards, lambda: (
                    (now := _claude_composer(session_id, bridge)) is not None and now.stashed is False)) is not None:
                del _DRAFTS_ASIDE[session_id]
        elif aside.state == "aside" and not untouched and not aside.letters.startswith("/"):
            _DRAFTS_ASIDE[session_id] = aside._replace(state="returning")  # once Claude Code reads the message
    except Exception as exc:  # what became of the message is known by now, and is what the phone has to hear
        if isinstance(exc, SelectionError):
            _DRAFTS_ASIDE.pop(session_id, None)  # the seat was closed
        _log_server_error(f"bridge_draft_back {type(exc).__name__}: {getattr(exc, 'detail', exc)}")


def _claude_runs(tab: dict[str, Any], snapshot: Any) -> bool:
    """Whether the process of this seat is Claude Code and still runs. Without its input line the screen of a shell,
    or of whatever was started there since, looks the same. The system knows at once."""
    process = agy_binding.process_for(snapshot, tab["sessionId"])
    if process is not None and sys.platform == "darwin":
        return process_args.name_on_mac(process.pid, process.started // 1000) == "claude"
    found = process_args.running(process.pid, process.started // 1000) if process is not None else None
    return found is not None and found[0] == "claude"


def _redraw_claude_screen(
    tab: dict[str, Any], bridge: Callable[..., Any], reason: str | None, screen: dict[str, Any] | None,
) -> bool:
    """Bring back an input line missing from mycmux's copy of the screen. True: the seat can be read again.

    mycmux makes the screen of a tab in the background from the last 256 KB its terminal printed. Behind a long turn
    the rows painted before that are not in it, the input line among them, until Claude Code paints them again. A
    seat waiting for its next message does not, and messages to it stayed held as statusUnreadable (2026-12-23).
    `screen` has a copy of its own. Where either of the two lacks a part of the box, a guess is held as a draft.
    `reason` and `screen`: why a message is held, and what was read for it.
    """
    session_id = tab["sessionId"]
    if reason == "seatBusy" and screen is not None and claude_composer_holds_draft(screen):
        composer = _claude_composer(session_id, bridge)
        if composer is not None and composer.typed:  # a draft, but a busy screen may have been caught half painted
            return _draft_to_put_aside(tab, bridge, screen) is not None
    elif reason != "statusUnreadable":
        return False

    def line_is_known(screen: dict[str, Any]) -> bool:
        return (claude_input_line_visible(screen) and (composer := _claude_composer(session_id, bridge)) is not None
                and composer.typed == claude_composer_holds_draft(screen))

    try:
        snapshot, expectations = _selection_expectations(tab, bridge)
        entry = snapshot["sessions"][0]
        attention = entry["view"].get("attention")
        screen = read_claude_input_screen(tab, bridge)
        if line_is_known(screen):
            return True  # the reading before this one caught a busy screen half painted
        since = time.monotonic() - _CLAUDE_REDRAWS.get(session_id, float("-inf"))
        if (since < CLAUDE_REDRAW_INTERVAL_SECONDS or len(expectations) != 8 or entry.get("ui_state") == "waiting"
                or isinstance(attention, dict) and attention.get("kind") not in {None, "none", "done"}
                or not _claude_runs(tab, snapshot)):
            return False
        _guard_selection(tab, bridge, screen)
        # A question or a page over the input line hides the cursor. In a line only missing from the copy it stands,
        # shown or drawn by Claude Code itself (see picker_screen.composer_cells).
        cursor = _screen_cursor(session_id, bridge, own_too=True)
        if (cursor is None or cursor[0] < EMPTY_INPUT_COLUMN
                or not _press_claude_key(tab, bridge, CLAUDE_REDRAW_KEY, expectations)):
            return False
        _CLAUDE_REDRAWS[session_id] = time.monotonic()
        return _after_claude_key(tab, bridge, expectations, lambda: line_is_known(
            read_claude_input_screen(tab, bridge))) is not None
    except (BridgeError, SelectionError):
        return False


def _delivery_screen_check(
    payload: Any,
    text: str,
    prompt_re: re.Pattern[str],
    following_line_res: tuple[re.Pattern[str], ...],
    expected_session_id: str | None = None,
) -> tuple[bool, str | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        return False, "read returned invalid screen data"
    if expected_session_id is not None and payload.get("sessionId") != expected_session_id:
        return False, "read returned a different terminal session"
    lines = payload["lines"]
    if not all(isinstance(line, str) for line in lines):
        return False, "read returned invalid screen data"
    non_empty_lines = [line for line in lines if line.strip()]
    screen_tail = non_empty_lines[-TUI_SCREEN_SCAN_LIMIT:]
    current_line = ""
    if prompt_re is CLAUDE_PROMPT_LINE_RE:
        draft = _claude_current_composer_text(payload)
        if draft == "" or draft is not None and _claude_queued_hint(draft, text):
            return True, None
        if _composer_holds_send(draft, text):  # an image or a long text does not read there as it was sent
            return False, "sent text remains in the input prompt"
        current_line = _claude_input_line(payload) or ""
        if not current_line and not shell_prompt_visible(payload):
            for line in reversed(screen_tail):
                prompt = prompt_re.match(line)
                if prompt is not None:
                    if text and (text in line or ("\n" in text and line[prompt.end():].strip())):
                        return False, "sent text remains in the input prompt"
                    break
    else:
        for index in range(len(screen_tail) - 1, -1, -1):
            line = screen_tail[index]
            if not prompt_re.match(line):
                continue
            if index < len(screen_tail) - 1 and not any(
                pattern.match(screen_tail[index + 1]) for pattern in following_line_res
            ):
                break
            current_line = line
            break
    if not current_line or not prompt_re.match(current_line):
        return False, "current input line was not identified"
    # Codex renders this captured placeholder inside its empty prompt.
    # It is not text left over from a multiline delivery (Claude is unchanged).
    prompt = prompt_re.match(current_line)
    if prompt_re is CODEX_PROMPT_LINE_RE and current_line[prompt.end():].strip() == CODEX_EMPTY_PROMPT_TEXT:
        current_line = current_line[:prompt.end()]
    if (prompt_re is CLAUDE_PROMPT_LINE_RE
            and _claude_queued_hint(current_line[prompt.end():], text, prefix=True)):
        current_line = current_line[:prompt.end()]
    # A multiline draft can be wrapped or only partly visible. Require the
    # identified prompt to be empty instead of searching for the full message
    # (which can never fit in one screen line). Continuations below a prompt
    # already fail the footer check above.
    if "\n" in text and current_line[prompt_re.match(current_line).end():].strip():
        return False, "sent text remains in the input prompt"
    if text and text in current_line:
        return False, "sent text remains in the input prompt"
    return True, None


def delivery_screen_check(payload: Any, text: str) -> tuple[bool, str | None]:
    return _delivery_screen_check(
        payload,
        text,
        CLAUDE_PROMPT_LINE_RE,
        CLAUDE_PROMPT_FOLLOWING_LINE_RES,
    )


def codex_delivery_screen_check(
    payload: Any,
    text: str,
    expected_session_id: str | None = None,
) -> tuple[bool, str | None]:
    return _delivery_screen_check(
        payload,
        text,
        CODEX_PROMPT_LINE_RE,
        CODEX_PROMPT_FOLLOWING_LINE_RES,
        expected_session_id,
    )


def codex_ready_model(
    payload: Any,
    expected_session_id: str,
) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("lines"), list):
        return None
    if payload.get("sessionId") != expected_session_id:
        return None
    lines = payload["lines"]
    if not all(isinstance(line, str) for line in lines):
        return None
    non_empty_lines = [line for line in lines if line.strip()]
    for line in reversed(non_empty_lines[-TUI_SCREEN_SCAN_LIMIT:]):
        if not CODEX_STATUS_BAR_LINE_RE.match(line):
            continue
        fields = [field.strip() for field in line.split("\u00b7")]
        if len(fields) < 2 or not fields[1]:
            return None
        states = [field for field in fields if field in CODEX_STATUS_STATES]
        if states == ["Ready"]:
            return fields[1]
        return None
    return None


def _delivered_selection(tab, bridge, screen, *, agent: str | None = None):
    if (not isinstance(screen, dict) or screen.get("sessionId") != tab["sessionId"]
            or not isinstance(screen.get("lines"), list)
            or not all(isinstance(line, str) for line in screen["lines"])):
        return None
    agent = agent or tab_agent(tab)
    _, picker, dialog = _selection_state(tab, bridge, screen, agent=agent)
    if picker is not None:
        return "picker"
    if dialog is None:
        return None
    if agent == "claude":
        # _unknown_dialog has already applied the input-line and frame gates,
        # with the exception for a dialog marker below an echoed prompt.
        return "dialog"
    if claude_input_line_visible(screen) or _claude_current_composer_frame(screen) is not None:
        return None
    return "dialog"


def _press_enter_turned_away(
    tab: dict[str, Any], text: str, bridge: Callable[..., Any], typed: list[str],
) -> dict[str, Any] | str:
    """Press the Enter that mycmux turned away once the message was in the line, the seat having moved on.

    Only while the line holds this message and nothing covers it: it reads so, or nobody else has written since. Claude
    Code asks nothing until the line is empty (2.1.339), so this Enter answers no question, and to wait for the answer
    to one would hold up both.
    Left there the message is in the way of every later one (as ReservationService._agy_enter).
    Returns the answer of mycmux, or as deliver_to_tab does why it was not pressed.
    """
    for _ in range(SEND_STALE_RETRIES + 1):
        try:  # before the line is looked at: whatever is written to the seat after that turns the Enter away
            written = _writes_since(typed, guards := _selection_expectations(tab, bridge)[1])
        except SelectionError:
            return "enter delivery was not confirmed"  # the seat was closed
        except BridgeError:
            written = None
        composer = _claude_composer(tab["sessionId"], bridge)
        if (written is not None and composer is not None and composer.typed
                and (written == 1 or _composer_holds_send(composer.letters, text))):
            reply = _guarded_bridge_reply(bridge, tab["sessionId"], "--key", "enter", *guards)
            if not _refused_unwritten(reply):
                return reply
        time.sleep(SEND_STALE_RETRY_PAUSE_SECONDS)
    return ENTER_TURNED_AWAY


ATTENTION_RECHECK_SECONDS = 1.0
ATTENTION_RECHECK_INTERVAL = 0.1


def _prepare_attention_enter(
    tab: dict[str, Any], text: str, body: str, bridge: Callable[..., Any],
    expectations: list[str],
) -> tuple[list[str] | None, str | None]:
    """Write the body once, then prove that Enter still targets that draft. ENTER_TURNED_AWAY: that is not proven."""
    original = dict(zip(expectations[::2], expectations[1::2]))
    required = {"--expect-epoch", "--expect-attention-id", "--expect-revision",
                "--expect-input-revision"}
    if (not required.issubset(original)
            or any(not re.fullmatch(r"\d+", original[flag]) for flag in
                   ("--expect-epoch", "--expect-revision", "--expect-input-revision"))):
        return None, "enter delivery was not confirmed"
    try:
        exit_code, written = _delivery_command(
            bridge, "send", "--session", tab["sessionId"], f"--text={body}", *expectations)
    except BridgeError:
        return None, ENTER_TURNED_AWAY  # it may be in the line
    if isinstance(written, dict) and _refused_unwritten(written):
        return None, GUARD_STALE_DELIVERY
    if (type(exit_code) is not int or exit_code != 0 or not isinstance(written, dict)
            or written.get("ok") is False or written.get("sent") is False
            or written.get("textWritten") is False
            or not (written.get("textWritten") is True
                    or (type(written.get("queuedBytes")) is int and written["queuedBytes"] > 0))):
        return None, "enter delivery was not confirmed"
    original_revision = int(original["--expect-input-revision"])
    sent = "".join(text.split())
    # ponytail: bound polling; in-flight reads retain the socket 10s / CLI 12s timeout.
    deadline = time.monotonic() + ATTENTION_RECHECK_SECONDS
    while time.monotonic() < deadline:
        try:
            status, fresh = _selection_expectations(tab, bridge)
        except SelectionError:
            return None, "enter delivery was not confirmed"  # the seat was closed
        except BridgeError:
            return None, ENTER_TURNED_AWAY
        revision = status["sessions"][0].get("input_revision")
        current = dict(zip(fresh[::2], fresh[1::2]))
        if (not required.issubset(current) or type(revision) is not int
                or any(current[flag] != original[flag] for flag in
                       ("--expect-epoch", "--expect-attention-id", "--expect-revision"))
                or _seat_blocks_send(status["sessions"][0])
                or revision < original_revision or revision > original_revision + 1):
            return None, ENTER_TURNED_AWAY
        if time.monotonic() >= deadline:
            break
        if revision == original_revision + 1:
            try:
                screen = _read_claude_lines(tab, bridge)
                draft = _claude_current_composer_text(screen) or ""
                seen = "".join(draft.split())
                # Nobody else wrote since: a part of the message will do, or words that Claude Code puts behind it.
                matches = bool(seen) and ("[Pastedtext" in seen or seen in sent or seen.startswith(sent)
                                          or _composer_holds_send(draft, text))
                if matches:  # only a matching draft may be hidden from selection parsing
                    top, bottom = _claude_current_composer_frame(screen)
                    screen = {**screen, "lines": [*screen["lines"][:top + 1], "\u276f", *screen["lines"][bottom:]]}
                _guard_selection(tab, bridge, screen, strict=True)
            except SelectionError:
                return None, ENTER_TURNED_AWAY
            except BridgeError:
                pass  # Unreadable or unparsed screens can recover within the budget.
            else:
                if matches and time.monotonic() < deadline:
                    return fresh, None
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(ATTENTION_RECHECK_INTERVAL, remaining))
    return None, ENTER_TURNED_AWAY


def _log_claude_default_guard(entry: dict[str, Any]) -> None:
    try:
        CLAUDE_DEFAULT_GUARD_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CLAUDE_DEFAULT_GUARD_LOG_PATH.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        return


def _keep_pc_default(text: str, path: Path | None = None) -> claude_default_guard.Token | None:
    """A /model or /effort with a value changes this seat only, not the PC's default for new
    seats (owner, 2026-12-12). `path` is the settings file of a CLI other than Claude Code.
    The answer is for claude_default_guard.end, once it is known what became of the command."""
    try:
        return claude_default_guard.arm(text, log=_log_claude_default_guard, path=path)
    except Exception as exc:  # noqa: BLE001 - the guard must never stop a send
        _log_server_error(f"claude_default_guard {type(exc).__name__}")
        return None


def deliver_to_tab(
    tab: dict[str, Any],
    text: str,
    bridge: Callable[..., Any] = run_bridge,
    expectation_args: list[str] | None = None,
    screen_check: Callable[[Any, str], tuple[bool, str | None]] = delivery_screen_check,
    bracketed_paste: bool = True,
    input_screen: dict[str, Any] | None = None,
    answer_attention: bool = False,
    guard_default: bool = False,
    kept_draft: str | None = None,
) -> tuple[bool, str | None, Any]:
    terminal_session_id, watch = tab["sessionId"], None
    try:
        if expectation_args is None:
            is_idle, expectation_args = delivery_state(tab, bridge)
            if not is_idle:
                return False, "target is not idle", None
        if input_screen is not None:
            _guard_selection(tab, bridge, input_screen)
            known = _DRAFTS_ASIDE.get(terminal_session_id)
            _bring_draft_back(tab, bridge, press=False)
            if (_DRAFTS_ASIDE.get(terminal_session_id) is not known  # and input_screen may be from before that
                    or _draft_is_moving(terminal_session_id, expectation_args)):
                return False, GUARD_STALE_DELIVERY, None  # nothing of the message was written
            if _claude_input_line(input_screen) is None or claude_composer_holds_draft(input_screen):
                aside = _put_draft_aside(tab, bridge, expectation_args, input_screen)
                if aside is None:
                    return False, GUARD_STALE_DELIVERY, None
                emptied, fresh, draft = aside
                try:
                    return deliver_to_tab(tab, text, bridge, fresh, screen_check, bracketed_paste, emptied,
                                          answer_attention, guard_default, draft)
                finally:
                    _bring_draft_back(tab, bridge)
            _DRAFTS_THAT_STAY.pop(terminal_session_id, None)  # the line is empty: it did leave, only late
            try:
                input_screen, expectation_args = _ensure_composer_insert(
                    tab, bridge, input_screen, expectation_args)
            except KeyTurnedAway:
                return False, GUARD_STALE_DELIVERY, None
        body = f"\x1b[200~{text}\x1b[201~" if bracketed_paste else text
        if answer_attention:
            fresh, reason = _prepare_attention_enter(tab, text, body, bridge, expectation_args)
            if fresh is None:
                return False, reason, None
            command = ("send", "--session", terminal_session_id, "--key", "enter", *fresh)
        else:
            # The CLI writes the body, waits for its echo, then sends the key
            # with the guarded input revision advanced in one transaction.
            # --key enter has one attempt; --enter may retry.
            submit_args = ("--key", "enter") if bracketed_paste else ("--enter",)
            command = ("send", "--session", terminal_session_id, f"--text={body}",
                       *submit_args, *expectation_args)
            if guard_default:
                watch = _keep_pc_default(text, _CLAUDE_CODEX_SETTINGS if tab_app_kind(tab) == "claude-codex" else None)
        try:
            exit_code, confirmation = _delivery_command(bridge, *command)
        except BridgeError as exc:
            if exc.detail != "bridgeBusy":
                raise
            # Too many calls at once: the CLI that writes was never started.
            claude_default_guard.end(watch)
            return False, ENTER_TURNED_AWAY if answer_attention else GUARD_STALE_DELIVERY, None
        if answer_attention and isinstance(confirmation, dict) and _refused_unwritten(confirmation):
            return False, ENTER_TURNED_AWAY, None  # the body is in the line: never GUARD_STALE_DELIVERY
        if (input_screen is not None and not answer_attention and isinstance(confirmation, dict)
                and confirmation.get("textWritten") is True and confirmation.get("enterWritten") is False):
            _log_server_error(f"bridge_delivery enter reason={confirmation.get('reason')}")
            confirmation = _press_enter_turned_away(tab, text, bridge, expectation_args)
            if isinstance(confirmation, str):
                return False, confirmation, None
    except BridgeError as exc:
        _log_server_error(f"bridge_delivery {exc.detail}")
        return False, "bridgeUnavailable", None
    if (type(exit_code) is not int or exit_code not in {0, 1}
            or not isinstance(confirmation, dict)):
        return False, "enter delivery was not confirmed", None
    confirmed = (confirmation.get("ok") is True and confirmation.get("confirmed") is True
                 and confirmation.get("sent") is not False)
    # An already written Enter permits only screen rechecks, never another send.
    enter_written = (confirmation.get("enterWritten") is True
                     and confirmation.get("confirmed") is not True)
    if _refused_unwritten(confirmation):
        # mycmux refused before writing anything: the seat moved on between our
        # read and the write. Nothing reached the input line, so a fresh read may
        # send again (2026-12-12: a seat on a turn or just started refused often).
        _log_server_error(f"bridge_delivery stale reason={confirmation.get('reason')}")
        claude_default_guard.end(watch)
        return False, GUARD_STALE_DELIVERY, None
    if not (confirmed or enter_written):
        return False, "enter delivery was not confirmed", None
    known = _DRAFTS_ASIDE.get(terminal_session_id)
    if known is not None:
        _DRAFTS_ASIDE[terminal_session_id] = known._replace(guards=expectation_args)
    last_read = None
    reason = "screen delivery check did not complete"
    for attempt in range(3):
        if attempt:
            time.sleep(0.15)
        try:
            last_read = bridge("read", "--session", terminal_session_id, "--lines", "80")
        except BridgeError as exc:
            _log_server_error(f"bridge_delivery_check {exc.detail}")
            reason = "bridgeUnavailable"
            continue
        if kept_draft is not None:
            composer = _claude_composer(terminal_session_id, bridge)
            if composer is not None and composer.letters == kept_draft and composer.stashed is False:
                return True, None, last_read  # Claude Code has the message, and put the draft back
        delivered, reason = screen_check(last_read, text)
        if answer_attention:
            draft = _claude_current_composer_text(last_read)
            if draft is not None and draft.strip() and not _claude_queued_hint(draft, text):
                delivered, reason = False, "sent text remains in the input prompt"
        if (input_screen is not None and bracketed_paste
                and _delivered_selection(tab, bridge, last_read)):
            return True, None, last_read
        if delivered:
            return True, None, last_read
    return False, reason, last_read


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


#: Claude writes a pasted image path as "[Image #1]" and keeps the path in an
#: "[Image: source: ...]" block; a phone send carries the path on its own line.
CLAUDE_IMAGE_TOKEN_RE = re.compile(r"\[Image(?: ?#\d+|: source: [^\]\n]*)\]")
#: What the transcript puts around a message of several lines (2.1.357), as it does around anything pasted.
CLAUDE_PASTED_CONTENT_RE = re.compile(r"</?pasted_content\b[^>]*>")
SENT_IMAGE_PATH_LINE_RE = re.compile(
    r"^\s*(?:[A-Za-z]:[\\/]|/)\S.*\.(?:png|jpe?g|gif|webp|heic|heif)\s*$", re.IGNORECASE)


def _without_image_paths(text: str) -> str:
    return "\n".join(line for line in text.split("\n") if not SENT_IMAGE_PATH_LINE_RE.match(line))


def sent_text_key(text: str) -> str:
    """The words of a send with image paths, image tokens and spacing taken out."""
    bare = _without_image_paths(CLAUDE_PASTED_CONTENT_RE.sub("", str(text)))
    return unicodedata.normalize("NFC", "".join(CLAUDE_IMAGE_TOKEN_RE.sub(" ", bare).split()))


def claude_transcript_mark(claude_session_id: str | None) -> dict[str, Any]:
    """Where the transcript ends before a send; a later record after it is the send."""
    path = find_transcript(claude_session_id) if claude_session_id else None
    if path is None:
        return {"path": None, "offset": 0}
    try:
        return {"path": str(path), "offset": path.stat().st_size}
    except OSError:
        return {"path": None, "offset": 0}


def _transcript_sent_candidates(record: dict[str, Any]) -> list[tuple[str, bool]]:
    """Text a person sent, from a user turn or a message queued during a turn."""
    kind = record.get("type")
    if kind == "queue-operation" and record.get("operation") == "enqueue":
        content = record.get("content")
        return [(content, False)] if isinstance(content, str) else []
    if kind == "attachment":
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            prompt = attachment.get("prompt")
            return [(prompt, False)] if isinstance(prompt, str) else []
        return []
    if kind != "user" or record.get("isMeta"):
        return []
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [(content, False)]
    if not isinstance(content, list):
        return []
    blocks = [block for block in content if isinstance(block, dict)]
    if any(block.get("type") == "tool_result" for block in blocks):
        return []
    text = "\n".join(str(block.get("text") or "") for block in blocks if block.get("type") == "text")
    image = any(block.get("type") == "image" for block in blocks) or "[Image" in text
    return [(text, image)]


#: Claude collapses a long paste in its input line to this placeholder (as sent_text_key leaves it): one of four rows
#: or more, or of more than 800 letters. It counts the line breaks, once images are taken out (2.1.357).
CLAUDE_PASTED_PLACEHOLDER_RE = re.compile(r"\[Pastedtext#\d+(?:\+(\d+)lines?)?\]")
#: What emoji are made of. A terminal may draw only the first part of one, so these are not compared.
_EMOJI_PARTS = frozenset({"So", "Sk", "Cf", "Mn", "Me"})


def claude_sent_evidence(claude_session_id: str | None, mark: dict[str, Any], text: str,
                         since: float) -> str:
    """"seen" when Claude recorded this send after the mark; "absent" only when the
    same file was read to its end and no message from a person was recorded at all
    (a joined message, a slash command or a new file could hide a send that did
    land); "unknown" otherwise."""
    path = find_transcript(claude_session_id) if claude_session_id else None
    if path is None:
        return "unknown"
    same_file = mark.get("path") == str(path) or mark.get("path") is None
    start = int(mark.get("offset") or 0) if mark.get("path") == str(path) else 0
    try:
        with open(path, "rb") as handle:
            handle.seek(start)
            data = handle.read(SEND_CONFIRM_READ_LIMIT)
            to_end = handle.read(1) == b""
    except OSError:
        return "unknown"
    wanted = sent_text_key(text)
    image_only = not wanted
    person_wrote = False
    for raw in data.split(b"\n"):
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        stamp = _parse_timestamp(record.get("timestamp"))
        if stamp is not None and stamp < since - 5:
            continue
        for candidate, has_image in _transcript_sent_candidates(record):
            person_wrote = True
            key = sent_text_key(candidate)
            if image_only and (has_image or "[Image" in candidate):
                return "seen"
            if wanted and key == wanted:
                return "seen"
    return "absent" if same_file and to_end and not person_wrote else "unknown"


def _composer_holds_send(draft: str | None, text: str) -> bool:
    """The input line shows this send itself, or the end of it, not a suggestion or anything else."""
    if not draft or _claude_queued_hint(draft, text):
        return False
    shown, sent = sent_text_key(draft), sent_text_key(text)
    pasted, breaks = CLAUDE_PASTED_PLACEHOLDER_RE.fullmatch(shown), text.count("\n")
    if shown == sent or "".join(draft.split()) == "".join(text.split()):
        return True
    if pasted is not None and (breaks > 2 or len(text) > 500):
        return int(pasted[1] or 0) in {breaks, _without_image_paths(text).strip().count("\n")}
    words, wanted = ("".join(char for char in key if unicodedata.category(char) not in _EMOJI_PARTS)
                     for key in (shown.removeprefix("\u2026"), sent))
    if not words:
        return not wanted and shown[:1] == sent[:1]  # nothing but emoji
    return words == wanted or shown.startswith("\u2026") and wanted.endswith(words)


def _public_reservation(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key not in {"confirm", "codexLeft"}}


class ReservationService:
    def __init__(
        self,
        state_path: Path = RESERVATION_PATH,
        bridge: Callable[..., Any] = run_bridge,
        interval_seconds: float = RESERVATION_INTERVAL_SECONDS,
        start_worker: bool = True,
        ready_sleeper: Callable[[float], None] = time.sleep,
        receipt_sleeper: Callable[[float], None] = time.sleep,
        wait_clock: Callable[[], float] = time.monotonic,
        confirm_clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_path = state_path
        self.confirm_clock = confirm_clock
        self.bridge = bridge
        self.interval_seconds = interval_seconds
        self.ready_sleeper = ready_sleeper
        self.receipt_sleeper = receipt_sleeper
        self.wait_clock = wait_clock
        self._wait_check_times: dict[str, float] = {}
        self._stale_observations: dict[str, int] = {}
        self._machine_lock = MachineFileLock(
            state_path.parent / f".{state_path.name}.lock"
        )
        self._lock = threading.Lock()
        self._session_locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._terminal_send_times: dict[str, float] = {}
        self._stop = threading.Event()
        #: Cuts the worker's rest short: a message was kept for a seat that is starting, or written and not yet seen
        #: in the conversation, or the server stops.
        self._wake = threading.Event()
        self._inflight: set[str] = set()
        #: Antigravity seat -> (process, the conversation a message from here opened in it).
        self._agy_opened: dict[str, tuple[str, str]] = {}
        #: The kinds of the seats the phone launched, until mycmux names their CLI (PocketHTTPServer).
        self.launch_kinds: Callable[[], dict[str, str]] = dict
        try:
            self._records = self._load()
            self._recover_loaded()
        except BaseException:
            self._machine_lock.close()
            raise
        self._thread: threading.Thread | None = None
        self.cleanup()
        if start_worker:
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="pocket-reservations",
                daemon=True,
            )
            self._thread.start()

    def _load(self) -> list[dict[str, Any]]:
        try:
            payload = json.loads(self.state_path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot load reservations: {exc}") from exc
        if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
            raise RuntimeError("reservations file schema is invalid")
        return payload

    def _recover_loaded(self) -> None:
        changed = False
        for record in self._records:
            # A send already written and being confirmed carries on after a restart.
            if record.get("status") == "delivering" and not isinstance(record.get("confirm"), dict):
                record["status"] = "failed"
                record["reason"] = "delivery interrupted; terminal result uncertain"
                record["updatedAt"] = _utc_now()
                changed = True
        if changed:
            self._write_locked()

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._session_locks_guard:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def _write_locked(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(
            f"{self.state_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        payload = json.dumps(self._records, ensure_ascii=True, indent=2) + "\n"
        try:
            temporary.write_text(payload, encoding="ascii", newline="\n")
            os.replace(temporary, self.state_path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _claim_locked(self, record: dict[str, Any]) -> None:
        """Mark a kept message as being written, on disk first: a restart must not send it again."""
        record.update(status="delivering", claimId=uuid.uuid4().hex, updatedAt=_utc_now())
        self._inflight.add(record["id"])
        try:
            self._write_locked()
        except BaseException:
            self._unclaim_locked(record)
            raise

    def _unclaim_locked(self, record: dict[str, Any]) -> None:
        """Nothing of it was written to the seat: it waits for the next pass."""
        self._inflight.discard(record["id"])
        record.update(status="pending", updatedAt=_utc_now())
        record.pop("claimId", None)

    def cleanup(self) -> None:
        cutoff = time.time() - RESERVATION_TTL_SECONDS
        pending_cutoff = time.time() - RESERVATION_PENDING_TTL_SECONDS
        with self._lock:
            retained = []
            changed = False
            for record in self._records:
                if record.get("status") == "pending":
                    timestamp = _parse_timestamp(record.get("createdAt"))
                    if timestamp is not None and timestamp < pending_cutoff:
                        record["status"] = "expired"
                        record["reason"] = "pending reservation expired"
                        record["updatedAt"] = _utc_now()
                        changed = True
                    else:
                        retained.append(record)
                        continue
                timestamp = _parse_timestamp(record.get("updatedAt"))
                if timestamp is None or timestamp >= cutoff:
                    retained.append(record)
            if changed or retained != self._records:
                self._records = retained
                self._write_locked()

    def list_for_session(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [_public_reservation(row) for row in self._records if row.get("sessionId") == session_id]

    def launch_reservations(self, tab_id: str, session_id: str) -> list[dict[str, Any]]:
        return [row for row in self.list_for_session(session_id)
                if row.get("launchAgent") and row.get("tabId") == tab_id]

    def reserve_launch(self, payload: dict[str, Any], launcher: LaunchService) -> dict[str, Any]:
        if set(payload) != {"id", "tabId", "sessionId", "text"}:
            raise ReservationError(400, "launchReservationInvalid")
        id_, tab_id, session_id = (payload[name] for name in ("id", "tabId", "sessionId"))
        text = normalize_send_text(payload["text"])
        if (not isinstance(id_, str) or not re.fullmatch(r"[0-9a-f]{32}", id_)
                or not _bridge_identifier(tab_id) or not _bridge_identifier(session_id)
                or validate_send_text(text) or not text.strip()):
            raise ReservationError(400, "launchReservationInvalid")
        agent = launcher.reservation_agent(tab_id, session_id)
        if agent is None:
            raise ReservationError(404, "launchReservationTargetGone")
        return self.reserve(session_id, text, terminal_tab={"id": tab_id},
                            reserve_reason="seatStarting", launch_agent=agent, client_id=id_)

    def reserve(self, session_id: str, text: str, *, terminal_tab: dict[str, Any] | None = None,
                reserve_reason: str | None = None, launch_agent: str | None = None,
                client_id: str | None = None, agy: dict[str, Any] | None = None,
                starting: bool = False) -> dict[str, Any]:
        now = _utc_now()
        record = {
            "id": client_id or uuid.uuid4().hex,
            "sessionId": session_id,
            "text": text,
            "status": "pending",
            "createdAt": now,
            "updatedAt": now,
        }
        if reserve_reason is not None:
            record["reserveReason"] = reserve_reason
        if terminal_tab is not None:
            record.update(targetKind="term", tabId=terminal_tab.get("id"),
                          agentSessionId=terminal_tab.get("agentSessionId"))
            if terminal_tab.get("_codexLeft"):
                record["codexLeft"] = terminal_tab["_codexLeft"]  # see _codex_opened_older
        if launch_agent is not None:
            record["launchAgent"] = launch_agent
        if starting:
            record["starting"] = True
        if agy is not None:
            record.update(agent="agy", **agy)
        with self._lock:
            if client_id is not None:
                previous = next((row for row in self._records if row.get("id") == client_id), None)
                if previous is not None:
                    fields = ("sessionId", "text", "tabId", "launchAgent")
                    if any(previous.get(key) != record.get(key) for key in fields):
                        raise ReservationError(409, "launchReservationConflict")
                    return dict(previous)
            pending = [row for row in self._records if row.get("status") == "pending"]
            per_session = [
                row for row in pending if row.get("sessionId") == session_id
            ]
            text_bytes = len(text.encode("utf-8"))
            per_session_bytes = sum(
                len(str(row.get("text") or "").encode("utf-8"))
                for row in per_session
            )
            global_bytes = sum(
                len(str(row.get("text") or "").encode("utf-8")) for row in pending
            )
            if len(per_session) >= RESERVATION_PER_SESSION_COUNT:
                raise ReservationError(429, "per-session reservation quota exceeded")
            if per_session_bytes + text_bytes > RESERVATION_PER_SESSION_BYTES:
                raise ReservationError(429, "per-session reservation bytes exceeded")
            if len(pending) >= RESERVATION_GLOBAL_COUNT:
                raise ReservationError(507, "global reservation quota exceeded")
            if global_bytes + text_bytes > RESERVATION_GLOBAL_BYTES:
                raise ReservationError(507, "global reservation bytes exceeded")
            self._records.append(record)
            try:
                self._write_locked()
            except OSError:
                self._records.pop()
                raise
        if self._seat_starts(record):
            self._wake.set()
        return dict(record)

    def _keep(self, session_id: str, text: str, reason: str) -> dict[str, Any]:
        """Keep a message for a Claude seat. One without a record of its conversation yet is still starting."""
        record = self.reserve(session_id, text, reserve_reason=reason, starting=find_transcript(session_id) is None)
        return {"result": "reserved", "id": record["id"], "seat": "busy", "reason": reason}

    def _starting(self) -> set[Any]:
        """The seats still on their way up that a message waits for."""
        with self._lock:
            return {row.get("sessionId") for row in self._records
                    if row.get("status") == "pending" and self._seat_starts(row)}

    @staticmethod
    def _seat_starts(row: dict[str, Any]) -> bool:
        # An agy message is known by its reason: marked "starting" it would also go to another agy that is started
        # there a minute later (_started_after).
        return (bool(row.get("launchAgent") or row.get("starting")
                     or row.get("agent") == "agy" and row.get("reserveReason") == "seatStarting")
                and (_parse_timestamp(row.get("createdAt")) or 0) > time.time() - LAUNCH_START_SECONDS)

    def resolve_reservation_target(self, session_id, bridge, launch_kinds_by_tab=None):
        records = self.list_for_session(session_id)
        if any(row.get("targetKind") == "term" for row in records):
            return resolve_terminal_tab(session_id, bridge)
        try:
            return resolve_tab(session_id, bridge)
        except BridgeError as exc:
            if exc.code != "sessionNotAllowed":
                raise
            tab = resolve_terminal_tab(session_id, bridge)
            if tab_agent(tab, launch_kinds_by_tab) != "agy":
                raise exc
            return tab

    def cancel_for_request(self, reservation_id: str, bridge: Callable[..., Any]) -> str:
        with self._lock:
            record = next(
                (row for row in self._records if row.get("id") == reservation_id),
                None,
            )
        if record is None:
            return "not_found"

        session_id = record.get("sessionId")
        if record.get("targetKind") == "term" and record.get("launchAgent"):
            # A launch reservation keeps its original tab and PTY after Claude attaches.
            tab_id = record.get("tabId")
            if not any(
                tab["id"] == tab_id and tab["sessionId"] == session_id
                and _status_value(tab.get("lifecycle")) != "declared"
                for tab in _all_tabs(bridge("panes", "--all"))
            ):
                raise BridgeError("sessionNotAllowed")
        elif isinstance(session_id, str):
            self.resolve_reservation_target(session_id, bridge)
        # The bridge lookup ran outside the lock. Cancel only the row we checked.
        return self.cancel(reservation_id, expected_record=record, wait_seconds=CANCEL_WAIT_SECONDS)

    def cancel(self, reservation_id: str, *, expected_record: dict[str, Any] | None = None,
               wait_seconds: float = 0.0) -> str:
        until = time.monotonic() + wait_seconds
        while True:
            with self._lock:
                record = next((row for row in self._records if row.get("id") == reservation_id), None)
                if record is None or expected_record is not None and record is not expected_record:
                    return "not_found"
                trying = (reservation_id in self._inflight
                          or record.get("status") == "delivering" and "confirm" not in record)
                if record.get("status") == "pending" and not trying:
                    record["status"] = "canceled"
                    record["updatedAt"] = _utc_now()
                    self._write_locked()
                    return "canceled"
            if not trying or time.monotonic() >= until:
                return "not_pending"
            time.sleep(0.05)

    def _confirm_fields(self, tab: dict[str, Any], claude_session_id: str | None, mark: dict[str, Any],
                        since: float, reason: str, screen: dict[str, Any] | None,
                        guards: list[str]) -> dict[str, Any]:
        revision = None
        try:
            revision = self.bridge("status", "--session", tab["sessionId"])["sessions"][0].get("input_revision")
        except (BridgeError, LookupError, TypeError, AttributeError):
            pass
        return {"since": since, "path": mark.get("path"), "offset": mark.get("offset") or 0,
                "claudeSessionId": claude_session_id, "terminalSessionId": tab["sessionId"],
                "inputRevision": revision if type(revision) is int else None,
                "sessionEpoch": dict(zip(guards[::2], guards[1::2])).get("--expect-epoch"),
                "draftAside": tab["sessionId"] in _DRAFTS_ASIDE or screen is not None and (
                    claude_composer_holds_draft(screen) or _draft_noticed_aside(screen)),
                "enterRetried": False, "firstReason": reason}

    def _start_confirm(self, session_id: str, text: str, confirm: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now()
        record = {"id": uuid.uuid4().hex, "sessionId": session_id, "text": text,
                  "status": "delivering", "createdAt": now, "updatedAt": now,
                  "reserveReason": "confirming", "confirm": confirm}
        with self._lock:
            self._records.append(record)
            self._write_locked()
        self._wake.set()
        return dict(record)

    def _confirm_outcome(self, snapshot: dict[str, Any]) -> tuple[str | None, str | None]:
        """delivered, failed with a reason, or (None, None) to look again later."""
        confirm = snapshot["confirm"]
        text = str(snapshot.get("text", ""))
        since = float(confirm.get("since") or 0)
        evidence = claude_sent_evidence(confirm.get("claudeSessionId"), confirm, text, since)
        if evidence == "seen":
            return "delivered", None
        elapsed = self.confirm_clock() - since
        owed = confirm.get("firstReason") == ENTER_TURNED_AWAY and elapsed < SEND_CONFIRM_ENTER_AFTER_SECONDS
        if elapsed < SEND_CONFIRM_ENTER_AFTER_SECONDS and (not owed or confirm.get("enterRetried")):
            return None, None
        tab = {"sessionId": confirm.get("terminalSessionId")}
        ready, expectations = owed, []
        try:
            if owed:  # before the screen: whatever is written to the seat after that turns the Enter away
                _, expectations = _selection_expectations(tab, self.bridge)
            screen = read_claude_input_screen(tab, self.bridge)
        except (BridgeError, SelectionError, TypeError):
            screen = None
        draft = _claude_current_composer_text(screen) if screen is not None else None
        holds = _composer_holds_send(draft, text)
        if holds and confirm.get("draftAside"):  # which may read like the message, and is back once that went in
            composer = _claude_composer(tab["sessionId"], self.bridge)
            holds = composer is not None and composer.stashed is not False
        if holds and not confirm.get("enterRetried"):
            # Only Enter, once, and only while the input line shows this very send,
            # nobody has typed since it was written (the input count and the seat's
            # start are unchanged) and the seat is idle: the Codex rule of 2026-09-13
            # for a body that landed while its Enter was lost. An owed one is the first:
            # a seat on a turn takes it as well, it may be turned away once more, and it is
            # enough that nobody has written for a while: Enter on the PC has done its work then.
            try:
                if not owed:
                    self._mark_enter_retried(snapshot["id"])
                    ready, expectations = delivery_state(tab, self.bridge)
                current = dict(zip(expectations[::2], expectations[1::2]))
                if ready and current.get("--expect-epoch") == str(confirm.get("sessionEpoch")) and (
                        current.get("--expect-input-revision") == str(confirm.get("inputRevision"))
                        or owed and _quiet_seconds(tab["sessionId"], expectations) >= SEAT_SETTLED_SECONDS):
                    self._mark_enter_retried(snapshot["id"])  # first: the answer may never come
                    reply = _guarded_bridge_reply(self.bridge, tab["sessionId"], "--key", "enter", *expectations)
                    if owed and _refused_unwritten(reply):
                        self._mark_enter_retried(snapshot["id"], False)
            except (BridgeError, SelectionError):
                pass
            return None, None
        if elapsed < SEND_CONFIRM_LIMIT_SECONDS:
            return None, None
        if holds:
            return "failed", "sent text remains in the input prompt"
        if evidence == "absent" and screen is not None and draft == "":
            # Proven: the same transcript, read to its end, has no message from a
            # person, and the input line is empty. Only this may be sent again.
            return "failed", "notDelivered"
        return "failed", "delivery not confirmed"

    def _mark_enter_retried(self, reservation_id: str, retried: bool = True) -> None:
        with self._lock:
            for record in self._records:
                if record.get("id") == reservation_id and isinstance(record.get("confirm"), dict):
                    record["confirm"]["enterRetried"] = retried
                    self._write_locked()
                    return

    def _confirm_pass(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(row) for row in self._records
                    if row.get("status") == "delivering" and isinstance(row.get("confirm"), dict)
                    and isinstance(row.get("id"), str) and row["id"] not in self._inflight]
        updates = []
        for snapshot in rows:
            with self._session_lock(str(snapshot.get("sessionId", ""))):
                status, reason = self._confirm_outcome(snapshot)
                if status is None:
                    continue
                with self._lock:
                    current = next((row for row in self._records if row.get("id") == snapshot["id"]), None)
                    if current is None or current.get("status") != "delivering":
                        continue
                    current["status"] = status
                    current["updatedAt"] = _utc_now()
                    if reason is None:
                        current.pop("reason", None)
                    else:
                        current["reason"] = reason
                    self._write_locked()
                    updates.append(_public_reservation(current))
        return updates

    def _confirming_for(self, session_id: str) -> bool:
        """A send to this seat is written but not yet confirmed: a later one waits, so
        it cannot join the text still in the input line."""
        with self._lock:
            for row in self._records:
                confirm = row.get("confirm")
                if row.get("status") != "delivering" or not isinstance(confirm, dict):
                    continue
                if session_id in {row.get("sessionId"), confirm.get("claudeSessionId"),
                                  confirm.get("terminalSessionId")}:
                    return True
        return False

    def _kept(self, sessions: set[str], agent: str, conversation: str | None = None, *,
              before: str | None = None) -> dict[str, Any] | None:
        """The oldest message still on its way to this seat: a later one goes in behind it.

        `before`: the id of a record, to look at the older ones only. A message kept for another
        conversation of the tab, or for another CLI, never goes in and holds nothing up.
        """
        with self._lock:
            for row in self._records:
                if before is not None and row.get("id") == before:
                    break
                if (row.get("status") in {"pending", "delivering"} and row.get("sessionId") in sessions
                        and _kept_for(row) == agent and row.get("agentSessionId") in {None, conversation}):
                    return dict(row)
        return None

    def _behind_kept(self, tab: dict[str, Any], session_id: str) -> bool:
        """Whether a message to this Claude seat, ready as it is, goes in behind one kept for it.

        Not behind one the worker cannot deliver either: its gate also refuses a screen that only reads
        like a question, and everything written later would wait for that to scroll away.
        """
        kept = self._kept({session_id, tab["sessionId"]}, "claude")
        if kept is None:
            return False
        try:
            return kept["status"] == "delivering" or reservation_delivery_gate(tab, self.bridge)[0]
        except BridgeError:
            return False

    def has_confirming(self) -> bool:
        with self._lock:
            return any(row.get("status") == "delivering" and isinstance(row.get("confirm"), dict)
                       for row in self._records)

    def submit(self, session_id: str, text: str) -> dict[str, Any]:
        """Send, reading the seat again when nothing could be written to it as it was read."""
        deadline = time.monotonic() + SEND_STALE_SECONDS
        for attempt in range(SEND_STALE_RETRIES + 1):
            result = self._submit_once(session_id, text)
            if result.get("reason") != GUARD_STALE_DELIVERY:
                return result
            if attempt == SEND_STALE_RETRIES or time.monotonic() >= deadline:
                break
            time.sleep(SEND_STALE_RETRY_PAUSE_SECONDS)
        # Nothing was written, so it can wait: the worker reads the seat again in a few seconds.
        with self._session_lock(session_id):
            return self._keep(session_id, text, "statusUnreadable")

    def _submit_once(self, session_id: str, text: str) -> dict[str, Any]:
        """Send now unless the seat is asking a person something.

        A seat on a turn takes the message the way the PC does: it lands in
        the input line and is read when the turn ends, so it is sent and
        confirmed exactly as an idle delivery is (ruling of 2026-09-16, item 0; before
        this, any non-idle seat became a reservation, and one phone send
        with an image was reserved and then cancelled 19 seconds later).
        Only a seat with a question open, a seat still under the attention of
        a prompt it already passed (an approved tool running), a seat that is
        gone, or a bridge that cannot say is kept as a reservation.
        """
        with self._session_lock(session_id):
            if self._confirming_for(session_id):
                return self._keep(session_id, text, "awaitingPrevious")
            answer_attention = False
            status = None

            def observe_status(*args: str) -> Any:
                nonlocal status
                result = self.bridge(*args)
                if args[0] == "status":
                    status = result
                return result

            try:
                tab = resolve_tab(session_id, self.bridge)
                state, expectations, reserve_reason = seat_state(
                    tab, observe_status, with_reason=True,
                )
            except BridgeError as exc:
                _log_server_error(f"bridge_submit {exc.detail}")
                state, expectations, tab = "blocked", [], None
                reserve_reason = ("seatNotRunning" if exc.code == "sessionNotAllowed" else
                                  "statusUnreadable" if exc.code == "sessionStateUnavailable" else
                                  "bridgeUnavailable")
            screen = None
            if tab is not None and reserve_reason != "seatNotRunning":
                try:
                    screen = read_claude_input_screen(tab, self.bridge)
                except BridgeError:
                    if state in {"idle", "working"} or reserve_reason == "statusUnreadable":
                        state, reserve_reason = "blocked", "statusUnreadable"
                else:
                    answer_attention = _idle_attention_answer(tab, self.bridge, status, screen)
                    if answer_attention:
                        state, reserve_reason = "idle", None
                    elif state in {"idle", "working"} and _prompt_attention_open(status):
                        # seat_state already holds a seat whose hook status says waiting; this
                        # holds one the screen reads as idle or working. An approved tool runs
                        # under its prompt's attention until a later hook clears it, and writing
                        # then could let Enter meet the next prompt before its own attention.
                        state, reserve_reason = "blocked", "questionOpen"
                    _guard_selection(tab, self.bridge, screen)
                    if ((state in {"idle", "working"} or reserve_reason == "statusUnreadable")
                            and not claude_input_line_visible(screen)):
                        # Only a shell prompt at the bottom says Claude has exited; any other
                        # screen without the input line (a dialog drawn before the status
                        # caught up, a start-up screen) is a seat that could not be read.
                        state = "blocked"
                        reserve_reason = ("seatNotRunning" if shell_prompt_visible(screen)
                                          else "statusUnreadable")
                    elif (state in {"idle", "working"} and not answer_attention
                            and claude_composer_holds_draft(screen)
                            and _draft_to_put_aside(tab, self.bridge, screen) is None):
                        # A draft typed on the PC would go out with this message under
                        # one Enter. deliver_to_tab has Claude Code put it aside; one that
                        # cannot be holds the message as a queued delivery holds it
                        # (seatBusy) until the line is empty. The phone used to refuse
                        # this itself by reading the PC screen twice, which also refused
                        # nearly every send to a working seat (owner report 2026-12-14).
                        state, reserve_reason = "blocked", "seatBusy"
            if state == "blocked" or tab is None:
                reserve_reason = reserve_reason or "statusUnreadable"
                if tab is not None and _redraw_claude_screen(tab, self.bridge, reserve_reason, screen):
                    return {"result": "failed", "reason": GUARD_STALE_DELIVERY, "seat": state}  # submit reads again
                return self._keep(session_id, text, reserve_reason)
            if self._behind_kept(tab, session_id):
                return self._keep(session_id, text, "awaitingPrevious")
            mark = claude_transcript_mark(session_id)
            since = self.confirm_clock()
            delivered, reason, _screen = deliver_to_tab(
                tab,
                text,
                self.bridge,
                expectation_args=expectations,
                input_screen=screen,
                answer_attention=answer_attention,
                guard_default=True,
            )
            if delivered:
                result = {"result": "delivered", "seat": state}
                opened = _delivered_selection(tab, self.bridge, _screen)
                if opened is not None:
                    result["opened"] = opened
                return result
            reason = reason or "delivery failed"
            if reason in SEND_CONFIRM_REASONS:
                record = self._start_confirm(
                    session_id, text, self._confirm_fields(tab, session_id, mark, since, reason, screen, expectations))
                return {"result": "reserved", "id": record["id"], "seat": state, "reason": "confirming"}
            code = {
                "bridgeUnavailable": "bridgeUnavailable",
                "enter delivery was not confirmed": "enterUnconfirmed",
                "current input line was not identified": "promptUnidentified",
                "sent text remains in the input prompt": "textRemains",
            }.get(reason, "deliveryFailed")
            return {"result": "failed", "reason": reason, "code": code, "seat": state}

    def submit_terminal(
        self,
        terminal_session_id: str,
        text: str,
        launch_kinds_by_tab: dict[str, str],
        *,
        payload=None,
        operation_key=None,
        web_build=None,
    ) -> dict[str, Any]:
        retry_refusal = web_build == AGY_LEGACY_WEB_RETRY_BUILD
        with self._session_lock(terminal_session_id):
            if _has_agy_expectation(payload or {}):
                return self._send_agy(terminal_session_id, text, payload, operation_key,
                                      retry_refusal=retry_refusal, launch_kinds=launch_kinds_by_tab)
            try:
                tab = resolve_terminal_tab(terminal_session_id, self.bridge)
            except BridgeError as exc:
                if exc.code == "sessionNotAllowed":
                    raise ReservationError(403, "sendUnavailableShell") from exc
                return {"result": "failed", "reason": "bridgeUnavailable"}
            agent = tab_agent(tab, launch_kinds_by_tab)
            if agent not in TERMINAL_TALK_AGENTS:
                raise ReservationError(403, "sendUnavailableShell")
            if agent == "agy":
                return self._send_agy(terminal_session_id, text, payload or {}, operation_key, tab=tab,
                                      retry_refusal=retry_refusal)
            for left in reversed(range(SEND_STALE_RETRIES + 1)):
                try:
                    current_tab, ready = self._terminal_ready(tab, launch_kinds_by_tab)
                except BridgeError as exc:
                    if exc.code == "sessionNotAllowed":
                        raise ReservationError(403, "sendUnavailableShell") from exc
                    if exc.code == "codexRolloutUnavailable":
                        raise ReservationError(403, exc.code) from exc
                    return {"result": "failed", "reason": "bridgeUnavailable"}
                screen = current_tab.get("_codexScreen")
                if (isinstance(screen, dict) and screen.get("sessionId") == current_tab["sessionId"]
                        and isinstance(screen.get("lines"), list)
                        and all(isinstance(line, str) for line in screen["lines"])):
                    _guard_selection(current_tab, self.bridge, screen, agent="codex")
                wait = current_tab.get("_codexWait")
                if ready and self._kept({terminal_session_id}, "codex", current_tab.get("agentSessionId")):
                    ready, wait = False, "awaitingPrevious"
                if not ready:
                    break
                self._rate_limit_terminal_send(terminal_session_id)
                delivered, reason, _screen = self._deliver_terminal(current_tab, text)
                if delivered:
                    result = {"result": "delivered"}
                    if _screen is not None and _unknown_dialog(_screen, "codex") is not None:
                        result["opened"] = "dialog"
                    return result
                if reason != GUARD_STALE_DELIVERY:
                    return {"result": "failed", "reason": reason or "delivery failed"}
                # Turned away before its first byte: somebody wrote to the seat since it was read.
                with self._lock:
                    self._terminal_send_times.pop(terminal_session_id, None)
                if left:
                    self.receipt_sleeper(SEND_STALE_RETRY_PAUSE_SECONDS)
            why = {"reason": wait} if wait not in {None, "seatWorking"} else {}
            if current_tab.get("_codexEnded"):
                # Kept for the conversation that ended here: the next Codex in this tab may be about anything.
                conversation = tab.get("agentSessionId") or codex_left_conversation(current_tab.get("_codexScreen"))
                if conversation is None:
                    raise ReservationError(403, "sendUnavailableShell")
                current_tab = {**current_tab, "agentSessionId": conversation}
            record = self.reserve(terminal_session_id, text, terminal_tab=current_tab, reserve_reason=why.get("reason"),
                                  starting=not current_tab.get("agentSessionId") and not _named_codex(current_tab))
            return {"result": "reserved", "id": record["id"], "seat": "busy", **why}

    def _rate_limit_terminal_send(self, session_id):
        now = time.monotonic()
        with self._lock:
            last_send = self._terminal_send_times.get(session_id)
            if last_send is not None and now - last_send < TERMINAL_SEND_INTERVAL_SECONDS:
                raise ReservationError(429, "termRateLimited")
            self._terminal_send_times = {
                key: timestamp for key, timestamp in self._terminal_send_times.items()
                if now - timestamp < TERMINAL_SEND_INTERVAL_SECONDS
            }
            self._terminal_send_times[session_id] = now

    def _send_agy(self, *seat, **options):
        """Send a message from the phone, reading the seat again while nothing could be written to it."""
        for left in reversed(range(AGY_SEND_TRIES)):
            result = self._submit_agy(*seat, **options, last=not left)
            if result is not None:
                return result
            self.receipt_sleeper(AGY_SEND_PAUSE_SECONDS)

    def _submit_agy(self, session_id, text, payload, operation_key, *, tab=None, retry_refusal=False,
                    launch_kinds=None, claim=None, last=True):
        """Send to agy. claim is given for a kept message: it marks the record just before the write.

        None: nothing was written, and a fresh reading may. The last try keeps the message instead.
        """
        with _ask_session_lock(session_id):
            if tab is None:
                tab = _resolve_agy_write_tab(
                    session_id, self.bridge, starting=None if payload.get("expectedAgentProcess") else launch_kinds)
            if operation_key and not re.fullmatch("[A-Za-z0-9._-]{1,128}", operation_key):
                raise ReservationError(400, "agyOperationInvalid")
            guarded = claim is None and "expectedAgentSessionId" in payload and "expectedAgentProcess" in payload
            if claim is None and (operation_key or guarded):
                held = self._held_agy(session_id, text, operation_key)
                if held is not None:
                    return held
            try:
                if tab.get("processStatusReason") == "no_live_pty_session":
                    AgyBinding(None, None).check(payload)
                    raise ReservationError(403, "sendUnavailableShell")
                snapshot, expectations = _selection_expectations(tab, self.bridge)
                observed_at = time.monotonic()
                binding = _agy_binding(tab, self.bridge, snapshot=snapshot)
                if not binding.process or binding.conflict:
                    binding.check(payload)
                    if claim is None and not binding.process and _agy_screen_view(tab, self.bridge).state == "idle":
                        # agy draws its input line about six seconds before mycmux names the process.
                        return self._hold_agy(tab, text, binding, operation_key, "seatStarting")
                    raise SelectionError("termNotReady")
                # Written before the phone could read which process draws the new seat, or the id its own
                # first message gave the conversation.
                opened = self._agy_opened.get(session_id) == (binding.process.token, binding.conversation)
                if payload.get("expectedAgentProcess", "") is None and (opened or not binding.conversation):
                    payload = {**payload, "expectedAgentProcess": binding.process.token}
                if payload.get("expectedAgentSessionId", "") is None and opened:
                    payload = {**payload, "expectedAgentSessionId": binding.conversation}
                if claim is not None and "expectedAgentSessionId" not in payload:
                    resumed = _agy_resumed(binding)
                    if resumed is None:
                        raise SelectionError("termNotReady")  # its record is being written: the next pass looks again
                    if resumed:
                        raise AgyConversationChanged(binding)  # kept for the conversation that was to begin here
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                # New clients key each user action. Older guarded callers
                # coalesce the same target and text during a shorter window.
                operation = ("tap", operation_key) if operation_key else ("text", digest)
                replay = None
                now = time.time()
                if operation_key or guarded:
                    replay = json.dumps([session_id, binding.process.token, binding.conversation, operation])
                    unbound = json.dumps([session_id, binding.process.token, None, operation])
                    prior = self._agy_replay_send(binding, payload, replay, unbound, digest, now,
                                                  keyed=bool(operation_key),
                                                  retry_refusal=retry_refusal and bool(operation_key) and guarded)
                    if prior is not None:
                        return prior
                binding.check(payload)
                if claim is None and self._kept({session_id}, "agy", binding.conversation):
                    return self._hold_agy(tab, text, binding, operation_key, "awaitingPrevious")
                if len(expectations) != 8:
                    raise SelectionError("termNotReady")

                guard = dict(zip(expectations[::2], expectations[1::2]))
                input_revision = int(guard["--expect-input-revision"])
                scope = f"{guard['--expect-epoch']}:{binding.process.token}"
                pastes = self._agy_paste_count(session_id, scope, input_revision)
                logged = binding.log.input_count if binding.log else 0
                quiet = bool(binding.log) and _agy_is_quiet(
                    session_id, binding.process, binding.log, input_revision)
                unsettled = input_revision > logged + pastes and not quiet
                if unsettled:
                    if claim is not None:
                        raise SelectionError("termNotReady")  # the next pass finds the two counts settled
                    # Native revisions count queued keys before either pane
                    # reader reflects them. Allow the observed draw time only
                    # when an input is still unaccounted for.
                    remaining = AGY_INPUT_SETTLE_SECONDS - (time.monotonic() - observed_at)
                    if remaining > 0:
                        self.receipt_sleeper(remaining)
                expires = now + (600 if operation_key else AGY_REPEAT_SECONDS)
                for check in range(2):
                    screen = read_claude_input_screen(tab, self.bridge)
                    observed = _agy_screen_view(tab, self.bridge, screen=screen, check_draft=True)
                    if observed.state == "stopped":
                        raise ReservationError(403, "sendUnavailableShell")
                    if observed.state == "attention":
                        raise SelectionError("selectionOpen", "ask")
                    if observed.draft_present:
                        if replay is not None:
                            self._agy_send_state(replay, now, save=(digest, expires, False), reason="textRemains")
                        return {"result": "failed", "reason": "textRemains"}
                    if observed.state == "working" and claim is None:
                        return self._hold_agy(tab, text, binding, operation_key, "seatWorking")
                    if observed.state != "idle":
                        raise SelectionError("selectionOpen" if observed.state == "blocked" and claim is not None
                                             else "termNotReady")
                    if unsettled and binding.log:
                        # An earlier input is still on its way into agy's log, and the receipt of
                        # this message could not be told from its own.
                        return self._hold_agy(tab, text, binding, operation_key, "seatWorking") if last else None
                    final_snapshot, final_guard = _selection_expectations(tab, self.bridge)
                    before = _agy_binding(tab, self.bridge, snapshot=final_snapshot)
                    if before.fields() != binding.fields():
                        raise AgyConversationChanged(before)
                    if (before.conflict
                            or (binding.log and (not before.log or not before.log.same_stream(binding.log)))):
                        raise SelectionError("termNotReady")
                    if final_guard == expectations:
                        break
                    # A redraw alone can change the session revision. Read
                    # both views once more, without rebasing on any new input.
                    latest = dict(zip(final_guard[::2], final_guard[1::2]))
                    if check or len(final_guard) != 8 or any(
                        latest[flag] != guard[flag] for flag in guard if flag != "--expect-revision"
                    ):
                        raise SelectionError("termNotReady")
                    expectations, guard, binding = final_guard, latest, before
                self._rate_limit_terminal_send(session_id)
            except BridgeError as exc:
                raise ReservationError(503, "bridgeUnavailable") from exc
            result = {"result": "failed", "reason": "agyDeliveryUnconfirmed"}
            paste = f"\x1b[200~{text}\x1b[201~"
            if replay is not None:
                self._agy_send_state(replay, now, save=(digest, expires, False))
            if claim is not None and not claim():
                return {"result": "failed", "reason": "canceled"}
            watch = _keep_pc_default(text, AGY_SETTINGS)
            # The native guard still checks all four expectations after
            # the reservation, at the point of the actual write.
            try:
                reply = _guarded_bridge_reply(self.bridge, session_id, f"--text={paste}",
                                              "--key", "enter", *expectations)
            except BridgeError:
                return result
            if _refused_unwritten(reply):
                claude_default_guard.end(watch)
                with self._lock:
                    self._terminal_send_times.pop(session_id, None)
                if replay is not None:
                    self._agy_send_state(replay, now, forget=True)
                if claim is not None or not last:
                    return None
                return self._hold_agy(tab, text, binding, operation_key, "seatWorking")
            enter_written = _agy_write_receipt(reply, session_id, len(paste.encode("utf-16-le")) // 2 + 1)
            # Refusals can attest to a paste without a byte count or session ID.
            byte_count = reply.get("bytes")
            paste_written = (reply.get("textWritten") is True
                             and (byte_count is None or type(byte_count) is int and byte_count > 0)
                             and reply.get("sessionId", session_id) == session_id)
            if not (enter_written or paste_written):
                return result
            if (not enter_written and reply.get("enterWritten") is False and reply.get("reason") == "session_revision"
                    and reply.get("writeMayHaveOccurred") is not True):
                enter_written = self._agy_enter(tab, before, guard, text)
            advance = None
            retry_until = time.monotonic() + AGY_STATUS_RETRY_WINDOW_SECONDS
            for attempt in range(2):
                if attempt and time.monotonic() >= retry_until:
                    break
                try:
                    written_snapshot = self.bridge("status", "--session", session_id)
                except BridgeError:
                    continue
                advance = _agy_write_advance(tab, before, guard, written_snapshot)
                break
            credited = False
            if advance == 2 or (advance == 1 and paste_written):
                credited = self._agy_paste_count(session_id, scope, input_revision + 1, record=True) > 0
            # Without its Enter the body is the operator's to confirm.
            if not enter_written and advance != 2:
                return result
            if not before.log:
                return result
            earlier_inputs = input_revision - before.log.input_count - pastes
            if quiet and before.log.input_count == logged:
                earlier_inputs = 0
            if earlier_inputs < 0:
                return result
            delivered_conversation = None
            for attempt in range(40):
                if attempt:
                    self.receipt_sleeper(0.25)
                log = AGY_LOGS.observe(AGY_LOG_ROOT, binding.process)
                if not log or log.identity != before.log.identity:
                    break
                if log.delivered_after(before.log, text, earlier_inputs=earlier_inputs):
                    try:
                        current = _agy_after_write(tab, self.bridge, before, expectations, writes=2)
                    except BridgeError:
                        break
                    if current and current.log and current.log.delivered_after(
                            before.log, text, earlier_inputs=earlier_inputs):
                        if not enter_written and not _agy_composer_cleared(tab, self.bridge):
                            continue
                        result = {"result": "delivered"}
                        delivered_conversation = current.conversation
                        if binding.conversation is None and delivered_conversation:
                            self._agy_opened[session_id] = (binding.process.token, delivered_conversation)
                        if not credited:
                            self._agy_paste_count(session_id, scope, input_revision + 1, record=True)
                    break
                if (not log.same_stream(before.log) and
                        (binding.conversation is not None or log.previous_stream_at != before.log.stream_at)):
                    break
            if replay is not None and result["result"] == "delivered":
                try:
                    self._agy_send_state(replay, now, save=(digest, expires, True),
                                         bound_conversation=delivered_conversation if binding.conversation is None else None)
                except ReservationError:
                    # The durable provisional record still prevents replay.
                    _log_server_error("agy_send_result_store_failed")
            return result

    def _agy_enter(self, tab, before, guard, text):
        """Press the Enter mycmux refused because the seat's status changed right after the body went in.

        Only Enter, never the body again, and only while the input count says that nobody has written to
        the seat since, the same agy is in the same conversation and the input line shows this very body:
        the rule of Claude Code seats (_confirm_outcome). mycmux checks the same four values once more.
        A body left behind would turn away every later send from the phone.
        """
        for _ in range(AGY_ENTER_TRIES):
            self.receipt_sleeper(AGY_INPUT_SETTLE_SECONDS)
            try:
                snapshot, fresh = _selection_expectations(tab, self.bridge)
                current = _agy_binding(tab, self.bridge, snapshot=snapshot)
                box = _agy_composer(tab, self.bridge)
            except (BridgeError, SelectionError):
                return False
            if (len(fresh) != 8 or "null" not in fresh or _agy_write_advance(tab, before, guard, snapshot) != 1
                    or current.conflict or not before.log or not current.log
                    or not current.log.same_stream(before.log)
                    or current.log.input_count != before.log.input_count
                    or box is None or not box.holds(text)):
                return False
            try:
                reply = _guarded_bridge_reply(self.bridge, tab["sessionId"], "--key", "enter", *fresh)
            except BridgeError:
                return False
            if _agy_write_receipt(reply, tab["sessionId"], 1):
                return True
            if (reply.get("sent") is not False or reply.get("reason") != "session_revision"
                    or reply.get("writeMayHaveOccurred") is True):
                return False
        return False

    def _hold_agy(self, tab, text, binding, operation_key, reason):
        """Keep a message the seat cannot take yet, for this very process and conversation."""
        record = self.reserve(tab["sessionId"], text, reserve_reason=reason,
                              terminal_tab={"id": tab.get("id"), "agentSessionId": binding.conversation},
                              agy={"agentProcess": binding.fields()["agentProcess"], "operation": operation_key})
        return {"result": "reserved", "id": record["id"], "seat": "busy", "reason": reason}

    def _held_agy(self, session_id, text, operation_key):
        """What became of the message kept for this very tap, when the phone asks again. Without a key
        it is the one with the same text, as for a message sent at once (AGY_REPEAT_SECONDS)."""
        since = time.time() - AGY_REPEAT_SECONDS
        with self._lock:
            row = next((dict(row) for row in reversed(self._records)
                        if row.get("agent") == "agy" and row.get("sessionId") == session_id
                        and row.get("operation") == operation_key
                        and (operation_key or row.get("text") == text
                             and (_parse_timestamp(row.get("createdAt")) or 0) > since)), None)
        if row is None or row["status"] in {"canceled", "expired"}:
            return None
        if row["text"] != text:
            raise ReservationError(409, "agyOperationChanged")
        if row["status"] == "failed":
            return {"result": "failed", "reason": "agyDeliveryUnconfirmed"} if row.get("claimId") else None
        if row["status"] == "delivered":
            return {"result": "delivered"}
        return {"result": "reserved", "id": row["id"], "seat": "busy", "reason": row.get("reserveReason")}

    def _deliver_held_agy(self, snapshot, *, between=False):
        """Deliver a kept message, or leave it waiting (None). `between`: see worker_once."""
        reservation_id, session_id = snapshot["id"], snapshot["sessionId"]
        process = snapshot.get("agentProcess")
        claimed = False

        def claim():
            nonlocal claimed
            with self._lock:
                current = next((row for row in self._records if row.get("id") == reservation_id), None)
                if current is None or current.get("status") != "pending":
                    return False
                self._claim_locked(current)
                claimed = True
                return True

        result = None
        try:
            tab = next((row for row in _all_tabs(self.bridge("panes", "--all"))
                        if row.get("sessionId") == session_id and row.get("id") == snapshot.get("tabId")), None)
            if (tab is not None and process is None and not _runs_agy(tab) and not _other_cli(tab, "agy")
                    and not _never_started(tab, snapshot)):
                self._record_wait(reservation_id, "seatStarting")
                return None
            if tab is None or not _runs_agy(tab) or (process is None and _started_after(tab, snapshot)):
                raise AgyConversationChanged(None)
            expected = {"expectedAgentProcess": process, "expectedAgentSessionId": snapshot.get("agentSessionId")}
            result = self._submit_agy(session_id, str(snapshot.get("text", "")),
                                      {name: value for name, value in expected.items() if value}, None,
                                      tab=tab, claim=claim)
        except (BridgeError, ReservationError) as exc:
            if claimed:  # written, or about to be: never again
                result = {"result": "failed", "reason": "agyDeliveryUnconfirmed"}
            elif isinstance(exc, BridgeError) or exc.reason == "bridgeUnavailable":
                self._record_wait(reservation_id, "bridgeUnavailable")
                return None
            elif exc.reason in {"agyConversationChanged", "sendUnavailableShell"}:
                if between:
                    return None
                # One reading can catch the seat between two states. Three in a row cannot.
                missed = self._stale_observations.get(reservation_id, 0) + 1
                self._stale_observations[reservation_id] = missed
                body = getattr(exc, "body", {})
                switched = process is not None and body.get("agentProcess") == process
                if missed < 3:
                    return None
                return self._fail_pending(reservation_id, "conversation changed" if switched else "target gone")
            else:
                self._record_wait(reservation_id,
                                  "questionOpen" if exc.reason == "selectionOpen" else "seatWorking")
                return None
        finally:
            with self._lock:
                self._inflight.discard(reservation_id)
        self._stale_observations.pop(reservation_id, None)
        with self._lock:
            current = next((row for row in self._records if row.get("id") == reservation_id), None)
            if current is not None and current.get("status") == "delivering":
                if result is None:  # turned away before its first byte
                    self._unclaim_locked(current)
                    self._write_locked()
                    return None
                delivered = result["result"] == "delivered"
                current.update(status="delivered" if delivered else "failed", updatedAt=_utc_now())
                current.pop("reason", None)
                if not delivered:
                    current["reason"] = result.get("reason") or "agyDeliveryUnconfirmed"
                self._write_locked()
                return _public_reservation(current)
        # Nothing was written: a draft stands in the PC's input line, or the message was called off.
        self._record_wait(reservation_id, "seatBusy")
        return None

    def _agy_replay_send(self, binding, payload, key, unbound, digest, now, *, keyed, retry_refusal=False):
        if payload.get("expectedAgentProcess", binding.process.token) != binding.process.token:
            raise AgyConversationChanged(binding)
        rows = self._agy_send_state(key, now, unbound=unbound)
        first = rows.get(unbound) if key != unbound else None
        expected = payload.get("expectedAgentSessionId", binding.conversation)
        if (first and first[1] and first[3] == binding.conversation
                and expected in (None, binding.conversation)):
            prior = first
        else:
            binding.check(payload)
            if first and (keyed or (not first[1] and first[2] is None)):
                # An interrupted first send also fences the keyless tuple
                # until its short expiry, even if the conversation appears.
                raise AgyConversationChanged(binding)
            prior = rows.get(key)
        if prior is None:
            return None
        prior_digest, delivered, reason, _ = prior
        if prior_digest != digest:
            raise ReservationError(409, "agyOperationChanged")
        if retry_refusal and reason == "textRemains" and not delivered:
            # This build never automatically repeats this POST after a
            # refusal. Run the usual preflight for its same-key manual retry.
            return None
        return {"result": "delivered"} if delivered else {
            "result": "failed", "reason": reason or "agyDeliveryUnconfirmed",
        }

    def _agy_paste_count(self, session_id, scope, input_revision, *, record=False):
        # Keep credits across Pocket restarts. An old process, PTY epoch, or
        # rolled-back input generation cannot contribute to the new send.
        path = self.state_path.with_name("agy-sends.db")
        try:
            with closing(sqlite3.connect(path, timeout=1)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS agy_pastes (session TEXT PRIMARY KEY, scope TEXT NOT NULL, "
                           "revision INTEGER NOT NULL, count INTEGER NOT NULL)")
                if record:
                    db.execute("BEGIN IMMEDIATE")
                saved = db.execute("SELECT revision, count FROM agy_pastes "
                                   "WHERE session=? AND scope=? AND revision<=?",
                                   (session_id, scope, input_revision)).fetchone()
                count = saved[1] if saved else 0
                if record and (saved is None or saved[0] < input_revision):
                    count += 1
                    db.execute("INSERT OR REPLACE INTO agy_pastes VALUES (?,?,?,?)",
                               (session_id, scope, input_revision, count))
                return count
        except (OSError, sqlite3.Error):
            _log_server_error("agy_paste_count_unavailable")
            return 0

    def _agy_send_state(self, key, now, *, unbound=None, save=None, reason=None, bound_conversation=None,
                        forget=False):
        # Commit the attempt before writing to the PTY. A lost HTTP response
        # or a process exit between Enter and receipt cannot cause a replay.
        path = self.state_path.with_name("agy-sends.db")
        try:
            with closing(sqlite3.connect(path, timeout=1)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS agy_send (op TEXT PRIMARY KEY, digest TEXT NOT NULL, "
                           "expires REAL NOT NULL, delivered INTEGER NOT NULL)")
                # Keep the existing table readable even by a rolled-back
                # server. Details share the lifetime of their operation.
                db.execute("CREATE TABLE IF NOT EXISTS agy_send_detail (op TEXT PRIMARY KEY, expires REAL NOT NULL, "
                           "reason TEXT, bound_conversation TEXT)")
                if forget:  # mycmux wrote nothing, so this was no attempt to keep a repeat from
                    db.execute("DELETE FROM agy_send WHERE op=?", (key,))
                    db.execute("DELETE FROM agy_send_detail WHERE op=?", (key,))
                    return {}
                if save is None:
                    rows = db.execute(
                        "SELECT s.op, s.digest, s.delivered, d.reason, d.bound_conversation FROM agy_send s "
                        "LEFT JOIN agy_send_detail d ON s.op=d.op AND s.expires=d.expires "
                        "WHERE s.op IN (?,?) AND s.expires>?", (key, unbound, now))
                    return {op: (digest, delivered, reason, bound) for op, digest, delivered, reason, bound in rows}
                db.execute("DELETE FROM agy_send WHERE expires<=?", (now,))
                db.execute("DELETE FROM agy_send_detail WHERE expires<=?", (now,))
                db.execute("INSERT OR REPLACE INTO agy_send VALUES (?,?,?,?)", (key, *save))
                if reason is not None or bound_conversation is not None:
                    db.execute("INSERT OR REPLACE INTO agy_send_detail VALUES (?,?,?,?)",
                               (key, save[1], reason, bound_conversation))
                else:
                    db.execute("DELETE FROM agy_send_detail WHERE op=?", (key,))
        except (OSError, sqlite3.Error) as exc:
            raise ReservationError(503, "stateWriteFailed") from exc

    def _terminal_ready(self, tab, launch_kinds_by_tab, *, for_text=True):
        """The Codex seat as it is now, and whether a message can be written to it at once.

        What was read goes along: _codexBaseline, its record; _codexScreen; _codexGuard, the conditions of the
        write; _codexWait, what a message waits for; _codexEnded, when no Codex runs there any more.
        """
        session_id, wanted = tab["sessionId"], tab.get("agentSessionId")
        current = resolve_terminal_tab(session_id, self.bridge)

        def wait(reason):
            current.update(_codexWait=reason, _codexEnded=reason == "seatNotRunning")
            return current, False

        if current.get("id") != tab.get("id"):
            raise BridgeError("sessionNotAllowed")
        if tab_agent(current, launch_kinds_by_tab) != "codex":
            # A shell somebody typed codex into is a plain shell again some 40 seconds after Codex ended.
            if wanted and _no_cli(current):
                return wait("seatNotRunning")
            raise BridgeError("sessionNotAllowed")
        # Codex writes a conversation's record, and mycmux learns its id, with the first message.
        name = current.get("agentSessionId")
        if wanted and wanted != name and (name or current.get("_codexLeft")):
            raise CodexConversationChanged
        state = codex_rollout_state(name) if name else None
        if name and state is None:
            raise BridgeError("codexRolloutUnavailable")
        current["_codexBaseline"] = state
        try:
            # From before the screen is read: a key pressed after that turns the write away.
            snapshot, current["_codexGuard"] = _selection_expectations(current, self.bridge)
        except SelectionError:  # the terminal has ended
            return wait("seatNotRunning")
        screen = current["_codexScreen"] = self.bridge("read", "--session", session_id, "--lines", "80")
        closed = codex_input_closed(screen, session_id, _screen_cursor(session_id, self.bridge),
                                    runs=_codex_runs(current, snapshot), fresh=not name)
        if closed == "seatNotRunning" or (wanted and not name):
            # Whatever runs there has to name that conversation again before it gets anything.
            return wait("seatNotRunning")
        if _seat_blocks_send(snapshot["sessions"][0]):
            return wait("questionOpen")
        if state is not None and not _codex_free(state, current, snapshot, for_text=for_text):
            return wait("seatWorking")
        if closed or len(current["_codexGuard"]) != 8:
            return wait(closed or "statusUnreadable")
        # Reading the screen is a race window. Recheck both identity and the
        # append-only rollout before the one body/Enter transaction.
        latest = resolve_terminal_tab(session_id, self.bridge)
        if latest.get("id") != current.get("id") or tab_agent(latest, launch_kinds_by_tab) != "codex":
            raise BridgeError("sessionNotAllowed")
        if latest.get("agentSessionId") != name:
            if name and latest.get("agentSessionId"):
                raise CodexConversationChanged
            return wait("seatWorking")  # between two conversations: the next look tells which
        if name:
            state = current["_codexBaseline"] = codex_rollout_state(name)
            if _seat_of(snapshot["sessions"][0]) is not None:  # no extra read of an older mycmux
                try:
                    snapshot, _ = _selection_expectations(latest, self.bridge)  # the seat as it is by now
                except SelectionError:
                    return wait("seatNotRunning")
                if _seat_blocks_send(snapshot["sessions"][0]):
                    return wait("questionOpen")
            if state is None or not _codex_free(state, latest, snapshot, for_text=for_text):
                return wait("seatWorking")
        return current, True

    def _deliver_terminal(self, tab, text):
        """Write once, and wait for the record of it. GUARD_STALE_DELIVERY: nothing was written, and after a fresh
        reading it may be."""
        session_id, before, sent_at = tab["sessionId"], tab["_codexBaseline"], time.time()
        digest = hashlib.sha256(normalize_send_text(text).strip().encode("utf-8")).hexdigest()
        try:
            # The body is never replayed, including target_unmounted and an
            # ambiguous CLI error. A later matching rollout record is the proof.
            _, confirmation = _delivery_command(
                self.bridge, "send", "--session", session_id, f"--text=\x1b[200~{text}\x1b[201~",
                "--key", "enter", *tab["_codexGuard"])
        except BridgeError:
            confirmation = None
        if isinstance(confirmation, dict) and _refused_unwritten(confirmation):
            return False, GUARD_STALE_DELIVERY, None
        ours = self._codex_inputs(tab)
        if text.lstrip().startswith("/") and isinstance(confirmation, dict) and (
                (confirmation.get("ok") is True and confirmation.get("confirmed") is True
                 and confirmation.get("sent") is not False) or confirmation.get("enterWritten") is True):
            taken, screen = self._codex_took_command(tab, text)
            if taken:
                return True, None, screen
        if self._codex_receipt(tab, before, digest, sent_at):
            return True, None, None
        # Under load the body can land while its Enter is lost, leaving the text
        # unsent in the composer (seen 2026-09-13). Press Enter once more - never
        # the body - and only while the screen shows this text still waiting and
        # nobody at the PC has typed since: theirs can begin like ours.
        guard = self._codex_inputs(tab)
        try:
            if len(guard) == 8 and guard[-1:] == ours[-1:] and self._codex_still_holds(tab, text)[0]:
                _delivery_command(self.bridge, "send", "--session", session_id, "--key", "enter", *guard)
                if text.lstrip().startswith("/"):
                    # A command leaves nothing in the record, here as after the first Enter.
                    taken, screen = self._codex_took_command(tab, text)
                    if taken:
                        return True, None, screen
                if self._codex_receipt(tab, before, digest, sent_at):
                    return True, None, None
        except BridgeError:
            pass
        return False, "codexDeliveryUnconfirmed", None

    def _codex_inputs(self, tab):
        """The conditions of a write now. The last one is how many inputs the seat has taken."""
        try:
            return _selection_expectations(tab, self.bridge)[1]
        except (BridgeError, SelectionError):
            return []

    def _codex_still_holds(self, tab, text):
        """Whether the text stands unsent in Codex's input line, and the screen that says so. Above a list or a page
        Codex opened the text can stay in view, but there the cursor is hidden and Enter would choose a row."""
        screen = read_claude_input_screen(tab, self.bridge)
        cursor = _screen_cursor(tab["sessionId"], self.bridge)
        return codex_composer_holds(screen, tab["sessionId"], text) and (cursor is None or cursor[0] >= 0), screen

    def _codex_took_command(self, tab, text):
        """A command (/status, /compact) leaves no message in the record. It was taken when its line is empty again or
        a page stands over it, in two looks running, as the first can be from before anything was drawn."""
        gone = 0
        for _ in range(20):
            self.receipt_sleeper(0.25)
            try:
                holds, screen = self._codex_still_holds(tab, text)
            except BridgeError:
                continue
            if _unknown_dialog(screen, "codex") is not None:
                return True, screen
            gone = 0 if holds else gone + 1
            if gone == 2:
                return True, None
        return False, None

    def _codex_receipt(self, tab, before, digest, sent_at) -> bool:
        agent_id = tab.get("agentSessionId")
        for attempt in range(80):
            if attempt:
                self.receipt_sleeper(0.25)
            if not agent_id:
                try:
                    agent_id = resolve_terminal_tab(tab["sessionId"], self.bridge).get("agentSessionId")
                except BridgeError:
                    continue
            state = codex_rollout_state(agent_id) if agent_id else None
            if state and (before is None or (state["identity"] == before["identity"]
                                             and state["path"] == before["path"])):
                # A seat whose rollout was not known yet can turn out to be a resumed conversation
                # that holds the same words from another day.
                if any(value == digest and (offset >= before["size"] if before else at is None or at > sent_at - 1)
                       for offset, value, at in state["users"]):
                    return True
        return False

    def _record_wait(self, reservation_id: str, reason: str) -> None:
        now = self.wait_clock()
        with self._lock:
            current = next((row for row in self._records if row.get("id") == reservation_id), None)
            if current is None or current.get("status") != "pending":
                return
            last = self._wait_check_times.get(reservation_id)
            if current.get("reserveReason") == reason and last is not None and now - last < 60:
                return
            stamp = _utc_now()
            current.update(reserveReason=reason, checkedAt=stamp, updatedAt=stamp)
            self._write_locked()
            self._wait_check_times[reservation_id] = now

    def _fail_pending(self, reservation_id: str, reason: str) -> dict[str, Any] | None:
        with self._lock:
            current = next((row for row in self._records if row.get("id") == reservation_id), None)
            if current is None or current.get("status") != "pending":
                return None
            current.update(status="failed", reason=reason, updatedAt=_utc_now())
            self._write_locked()
            self._stale_observations.pop(reservation_id, None)
            self._wait_check_times.pop(reservation_id, None)
            return dict(current)

    def _rebind_stale_reservation(self, tab, tabs, *, include_current: bool = False):
        live = {}
        for candidate in tabs:
            if ((not include_current and candidate.get("id") == tab.get("id"))
                    or _claude_session_id(candidate) != _claude_session_id(tab)
                    or not _bridge_identifier(candidate.get("id"))
                    or not _bridge_identifier(candidate.get("sessionId"))
                    or candidate.get("processStatusReason") == "no_live_pty_session"):
                continue
            try:
                status = self.bridge("status", "--session", candidate["sessionId"])
            except BridgeError as exc:
                if exc.code == "sessionStateUnavailable":
                    continue
                raise
            sessions = status.get("sessions") if isinstance(status, dict) else None
            if not isinstance(sessions, list) or len(sessions) != 1:
                continue
            entry = sessions[0]
            view = entry.get("view") if isinstance(entry, dict) else None
            if (isinstance(entry, dict) and entry.get("session_id") == candidate["sessionId"]
                    and isinstance(view, dict) and view.get("lifecycle") == "alive"):
                live[candidate["id"]] = candidate
        if len(live) == 1:
            return next(iter(live.values())), None
        return None, ("seat ambiguous (stale tab)" if live else "seat not running (stale tab)")

    def worker_once(self, *, between: bool = False) -> list[dict[str, Any]]:
        """Give the seats what they can take now.

        `between`: a look in between two full passes, at nothing but the seats that are starting. It only delivers.
        That a seat is gone is for readings that lie a full pass apart to say.
        """
        with self._lock:
            self._recover_loaded()  # only this thread delivers, so one still marked was cut off by an error
        self.cleanup()
        confirmed = [] if between else self._confirm_pass()
        for terminal_session_id, aside in () if between else list(_DRAFTS_ASIDE.items()):
            session_id = _claude_session_id(aside.tab) or terminal_session_id
            with self._session_lock(session_id):  # a message kept for the seat needs the empty line
                _bring_draft_back(aside.tab, self.bridge,
                                  press=self._kept({session_id, terminal_session_id}, "claude") is None)
        with self._lock:
            pending = [
                dict(row)
                for row in self._records
                if row.get("status") == "pending"
                and isinstance(row.get("id"), str)
                and row["id"] not in self._inflight
            ]
        with self._lock:
            pending_ids = {row["id"] for row in pending}
            self._stale_observations = {
                key: value for key, value in self._stale_observations.items() if key in pending_ids
            }
            self._wait_check_times = {
                key: value for key, value in self._wait_check_times.items() if key in pending_ids
            }
        if between:
            # With what was kept for such a seat before: it goes in first, however long ago that was.
            starting = self._starting()
            pending = [row for row in pending if row.get("sessionId") in starting]
        updates = []
        launch_sessions = set()
        for snapshot in pending:
            reservation_id = snapshot["id"]
            session_id = str(snapshot.get("sessionId", ""))
            is_terminal = snapshot.get("targetKind") == "term"
            launch_agent = snapshot.get("launchAgent")
            use_codex_send = is_terminal and launch_agent != "claude"
            answer_attention = False
            try:
                with self._session_lock(session_id):
                    if snapshot.get("agent") == "agy" or launch_agent == "agy":
                        if session_id not in launch_sessions:  # in order, one per pass
                            launch_sessions.add(session_id)
                            update = self._deliver_held_agy(snapshot, between=between)
                            if update is not None:
                                updates.append(update)
                        continue
                    agent = "codex" if use_codex_send else "claude"
                    if self._confirming_for(session_id) or (not launch_agent and self._kept(
                            {session_id}, agent, snapshot.get("agentSessionId"), before=reservation_id)):
                        # One that waited, or was refused stale, this very pass included.
                        self._record_wait(reservation_id, "awaitingPrevious")
                        continue
                    try:
                        if launch_agent:
                            # Keep the launch queue in order, even if the seat changes state
                            # during a pass. These rows belong to this tab and its original PTY.
                            if session_id in launch_sessions:
                                continue
                            launch_sessions.add(session_id)
                            tab = next((row for row in _all_tabs(self.bridge("panes", "--all"))
                                        if row.get("sessionId") == session_id and row.get("id") == snapshot.get("tabId")), None)
                            if (tab is None or _other_cli(tab, launch_agent) or _started_after(tab, snapshot)
                                    or _never_started(tab, snapshot)):
                                raise BridgeError("sessionNotAllowed")
                            agent_id = (_claude_session_id(tab) if launch_agent == "claude"
                                        else tab.get("agentSessionId"))
                            starts = ((launch_agent == "claude" and not _bridge_identifier(agent_id))
                                      or tab_agent(tab) != launch_agent
                                      or tab.get("processStatusReason") == "no_live_pty_session")
                            if starts or self._kept({session_id, agent_id} - {None}, agent, tab.get("agentSessionId"),
                                                    before=reservation_id):
                                # Or behind one kept under the id of its conversation.
                                self._stale_observations.pop(reservation_id, None)
                                self._record_wait(reservation_id, "seatStarting" if starts else "awaitingPrevious")
                                continue
                            if use_codex_send:
                                tab, is_ready = self._terminal_ready(tab, {})
                                if _codex_opened_older(tab, snapshot):
                                    raise CodexConversationChanged
                                # _codexWait is there only when it cannot be written now.
                                wait_reason = tab.get("_codexWait") if tab.get("agentSessionId") else "seatStarting"
                            else:
                                is_ready, expectations, screen, wait_reason, answer_attention = (
                                    reservation_delivery_gate(tab, self.bridge))
                                if len(expectations) != 8:
                                    is_ready = False
                            self._stale_observations.pop(reservation_id, None)
                        elif is_terminal:
                            target = {"sessionId": session_id, "id": snapshot.get("tabId"),
                                      "agentSessionId": snapshot.get("agentSessionId")}
                            tab, is_ready = self._terminal_ready(target, self.launch_kinds())
                            if not snapshot.get("agentSessionId") and _started_after(tab, snapshot):
                                raise BridgeError("sessionNotAllowed")
                            if _codex_opened_older(tab, snapshot):
                                raise CodexConversationChanged
                            self._stale_observations.pop(reservation_id, None)
                            agent_id = None
                            wait_reason = tab.get("_codexWait")
                        else:
                            if not SESSION_ID_RE.fullmatch(session_id):
                                raise BridgeError("sessionNotAllowed")
                            tabs = _reservation_tabs(self.bridge("panes", "--all"))
                            candidates = [row for row in tabs if _claude_session_id(row) == session_id]
                            if not candidates:
                                raise BridgeError("sessionNotAllowed")
                            tab = candidates[0]
                            if self._kept({tab.get("sessionId")}, agent, before=reservation_id):
                                # One kept while the seat started, under the tab's own id.
                                self._record_wait(reservation_id, "awaitingPrevious")
                                continue
                            # Duplicate Claude ids always require a unique live target.
                            stale = (len(candidates) > 1
                                     or tab.get("processStatusReason") == "no_live_pty_session")
                            if not stale:
                                try:
                                    is_ready, expectations, screen, wait_reason, answer_attention = (
                                        reservation_delivery_gate(tab, self.bridge))
                                except BridgeError as exc:
                                    if exc.code != "sessionStateUnavailable":
                                        raise
                                    stale = True
                            if stale:
                                tab, stale_reason = self._rebind_stale_reservation(
                                    tab, tabs, include_current=len(candidates) > 1)
                                if tab is None:
                                    if between:
                                        continue
                                    count = self._stale_observations.get(reservation_id, 0) + 1
                                    self._stale_observations[reservation_id] = count
                                    if count >= 3:
                                        failed = self._fail_pending(reservation_id, stale_reason)
                                        if failed is not None:
                                            updates.append(failed)
                                    else:
                                        self._record_wait(reservation_id, "seatNotRunning")
                                    continue
                                is_ready, expectations, screen, wait_reason, answer_attention = (
                                    reservation_delivery_gate(tab, self.bridge))
                            self._stale_observations.pop(reservation_id, None)
                    except BridgeError as exc:
                        if between and exc.code == "sessionNotAllowed":
                            continue
                        starts = not is_terminal and self._seat_starts(snapshot)
                        if not is_terminal and not starts:
                            self._stale_observations.pop(reservation_id, None)
                        if exc.code != "sessionNotAllowed":
                            if not is_terminal or launch_agent:
                                self._record_wait(reservation_id, "bridgeUnavailable")
                            continue
                        if is_terminal or starts:
                            # One reading can miss the tab, or catch it under another name. Three cannot. The seat
                            # of a talk is without its conversation's id for a moment as it starts (2026-12-24).
                            missed = self._stale_observations.get(reservation_id, 0) + 1
                            self._stale_observations[reservation_id] = missed
                            if missed < 3:
                                if launch_agent or starts:
                                    self._record_wait(reservation_id, "seatStarting")
                                continue
                        failed = self._fail_pending(
                            reservation_id, "conversation changed" if isinstance(exc, CodexConversationChanged) else "target gone")
                        if failed is not None:
                            updates.append(failed)
                        continue
                    if is_ready and not use_codex_send and (
                            _draft_is_moving(tab["sessionId"], expectations) or claude_composer_holds_draft(screen)
                            and _quiet_seconds(tab["sessionId"], expectations) < SEAT_SETTLED_SECONDS):
                        # Somebody may be typing it, as after a question that was answered on the PC: the draft is
                        # put aside once it was left alone from one pass to the next.
                        is_ready, wait_reason = False, "seatBusy"
                    if not is_ready:
                        if (not is_terminal or launch_agent or snapshot.get("reserveReason")
                                or wait_reason != "seatWorking"):
                            self._record_wait(reservation_id, wait_reason or "statusUnreadable")
                        continue
                    if not use_codex_send:
                        try:
                            screen, expectations = _ensure_composer_insert(
                                tab, self.bridge, screen, expectations)
                        except SelectionError as exc:
                            self._record_wait(
                                reservation_id,
                                "questionOpen" if exc.reason == "selectionOpen" else "statusUnreadable",
                            )
                            continue
                        except BridgeError:
                            self._record_wait(reservation_id, "bridgeUnavailable")
                            continue
                    with self._lock:
                        current = next(
                            (row for row in self._records if row.get("id") == reservation_id),
                            None,
                        )
                        if current is None or current.get("status") != "pending":
                            continue
                        self._claim_locked(current)
                    claude_id = None
                    if not use_codex_send:
                        claude_id = agent_id if launch_agent == "claude" else (
                            None if is_terminal else session_id)
                    mark = claude_transcript_mark(claude_id)
                    since = self.confirm_clock()
                    if use_codex_send:
                        delivered, reason, _screen = self._deliver_terminal(tab, str(snapshot.get("text", "")))
                    else:
                        try:
                            delivered, reason, _screen = deliver_to_tab(
                                tab, str(snapshot.get("text", "")), self.bridge,
                                expectation_args=expectations, input_screen=screen,
                                answer_attention=answer_attention,
                                guard_default=claude_id is not None,
                            )
                        except SelectionError:
                            # A question opened after the gate, and nothing was written: past its first byte
                            # deliver_to_tab reports what became of the message and raises nothing.
                            delivered, reason, _screen = False, GUARD_STALE_DELIVERY, None
                    with self._lock:
                        self._inflight.discard(reservation_id)
                        current = next(
                            (row for row in self._records if row.get("id") == reservation_id),
                            None,
                        )
                        if current is None or current.get("status") != "delivering":
                            continue
                        current["updatedAt"] = _utc_now()
                        if not delivered and reason == GUARD_STALE_DELIVERY:
                            # Refused before any byte was written: wait for the next pass,
                            # which reads the seat again, instead of failing the send.
                            self._unclaim_locked(current)
                            if self._seat_starts(current):
                                # mycmux takes no message until it knows whose the terminal is, some seconds after
                                # the input line is drawn. That is no draft in the way ("seatBusy").
                                current["reserveReason"] = "seatStarting"
                            self._write_locked()
                            continue
                        if (not delivered and claude_id is not None
                                and (reason or "delivery failed") in SEND_CONFIRM_REASONS):
                            # Written, maybe taken late: confirm from the transcript, never resend.
                            current["reserveReason"] = "confirming"
                            current["confirm"] = self._confirm_fields(
                                tab, claude_id, mark, since, reason, screen, expectations)
                            self._write_locked()
                            continue
                        current["status"] = "delivered" if delivered else "failed"
                        if delivered:
                            current.pop("reason", None)
                        else:
                            current["reason"] = reason or "delivery failed"
                        self._write_locked()
                        updates.append(_public_reservation(current))
            except Exception as exc:  # one record that cannot be handled must not hold up the ones after it
                _log_local("reservation_worker", f"{type(exc).__name__}: {exc}", reservation_id)
        self.cleanup()
        return confirmed + updates

    def _worker_loop(self) -> None:
        passed = time.monotonic()
        while True:
            self._wake.clear()
            if self._stop.is_set():
                return
            every = min(self.interval_seconds, SEND_CONFIRM_POLL_SECONDS) if self.has_confirming() else self.interval_seconds
            rest = max(0.0, passed + every - time.monotonic())
            between = rest > STARTING_POLL_SECONDS and bool(self._starting())
            if self._wake.wait(STARTING_POLL_SECONDS if between else rest):
                continue
            try:
                self.worker_once(between=between)
            except Exception:
                pass
            if not between:
                passed = time.monotonic()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._machine_lock.close()


def _transcript_last_line(
    session_id: str, path: Path, size: int, mtime: int, agent: str = "claude",
) -> dict[str, Any] | None:
    # A live seat's file changes between two home-screen refreshes, so its
    # cached line is stale for both, and both would read the tail. The second
    # waits for the first instead (2026-09-15: 26 such reads at once).
    key = (session_id, os.fspath(path), size, mtime, agent)
    return SINGLE_FLIGHT.run(
        ("tail", key), lambda: _transcript_last_line_cached(session_id, path, size, mtime, agent),
    )


@lru_cache(maxsize=256)
def _transcript_last_line_cached(
    session_id: str, path: Path, size: int, mtime: int, agent: str = "claude",
) -> dict[str, Any] | None:
    # Preserve the last fifty visible events, decoding only as far back as
    # the latest display line needs. Cache absence until the file changes.
    if agent == "claude":
        return _claude_line_and_turn(path)
    visible = 0
    for record in _last_line_records(path):
        event = _codex_conversation_event(record)
        if event is None:
            continue
        visible += 1
        if visible > 50:
            break
        if event.get("role") != "assistant":
            continue
        text = plain_snippet(_clean_user_text(event.get("text") or ""), limit=200)
        if not text:
            continue
        line = {"text": text}
        timestamp = _parse_timestamp(event.get("ts"))
        if timestamp is not None:
            line["at"] = int(timestamp * 1000)
        return line
    return None


def _last_line_records(path: Path):
    """Decode newest records lazily within the legacy bounded tail window."""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position = handle.tell()
        lower_bound = max(0, position - TRANSCRIPT_SCAN_BYTES)
        carry = b""
        while position > lower_bound:
            start = max(lower_bound, position - TRANSCRIPT_BLOCK_BYTES)
            handle.seek(start)
            payload = handle.read(position - start) + carry
            position = start
            if start > 0:
                newline = payload.find(b"\n")
                if newline < 0:
                    carry = payload
                    continue
                carry, payload = payload[:newline], payload[newline + 1:]
            else:
                carry = b""
            for raw_line in reversed(payload.splitlines()):
                try:
                    record = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict):
                    yield record


def _user_record_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        first = content[0] if content else None
        content = first.get("text") if isinstance(first, dict) and first.get("type") == "text" else None
    return content if isinstance(content, str) else ""


def _opens_no_turn(record: dict[str, Any], newer_is_output: bool) -> bool:
    """/model and the like end inside the CLI: the output record, and the command and caveat
    before it, open no turn. A skill's command has no such output; Claude answers it."""
    if record.get("isCompactSummary") is True:
        return True
    text = _user_record_text(record["message"])
    return text.startswith("<local-command-") or (newer_is_output and COMMAND_PREFIX_RE.match(text) is not None)


def _claude_line_and_turn(path: Path) -> dict[str, Any] | None:
    """Stop once the latest display line and raw turn are known."""
    line: dict[str, Any] = {}
    turn_seen = False
    local_output = False  # the newer record is a local command's output
    turn_closed = False  # its duration was written, whatever its last words were marked
    visible = 0
    for record in _last_line_records(path):
        kind = record.get("type")
        message = record.get("message")
        if not turn_seen and kind == "system" and record.get("subtype") == "turn_duration":
            turn_closed = True
        elif not turn_seen and kind == "user" and isinstance(message, dict) and _opens_no_turn(record, local_output):
            local_output = True
        elif not turn_seen and kind in ("user", "assistant") and isinstance(message, dict):
            turn_seen = True
            reason = message.get("stop_reason")
            if kind == "user":
                turn = ("ended" if _user_record_text(message).startswith("[Request interrupted by user")
                        else "in_turn")
            elif reason in ("end_turn", "stop_sequence", "tool_use"):
                # GPT in a claude-codex seat may call a tool under end_turn.
                blocks = message.get("content")
                tools = {block.get("name") for block in blocks if isinstance(block, dict)
                         and block.get("type") == "tool_use"} if isinstance(blocks, list) else set()
                turn = ("asking" if "AskUserQuestion" in tools else
                        "in_turn" if tools or reason == "tool_use" else "ended")
            else:
                turn = "ended" if turn_closed else None
            if turn is not None:
                line["turn"] = turn
                timestamp = _parse_timestamp(record.get("timestamp"))
                if timestamp is not None:
                    line["turnAt"] = int(timestamp * 1000)
        event = _conversation_event(record)
        if event is None:
            continue
        visible += 1
        if "text" not in line and event.get("role") == "assistant":
            text = plain_snippet(_clean_user_text(event.get("text") or ""), limit=200)
            if text:
                line["text"] = text
                timestamp = _parse_timestamp(event.get("ts"))
                if timestamp is not None:
                    line["at"] = int(timestamp * 1000)
        if "text" in line and turn_seen:
            break
        if visible >= 50:
            break
    return line or None


_transcript_last_line.cache_clear = _transcript_last_line_cached.cache_clear  # type: ignore[attr-defined]


def get_lines(bridge: Callable[..., Any] = cached_bridge,
              prepared_overview: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {"lines": {}, "generatedAt": _health_timestamp()}
    try:
        overview = prepared_overview if prepared_overview is not None else overview_payload(bridge)
    except (BridgeError, ValueError, TypeError, KeyError):
        return result
    targets = {}
    for workspace in overview.get("workspaces", []):
        for pane in workspace.get("panes", []):
            for tab in pane.get("tabs", []):
                claude_id = tab.get("claudeSessionId")
                codex_id = tab.get("agentSessionId")
                terminal_id = tab.get("terminalSessionId")
                if _bridge_identifier(claude_id):
                    targets[claude_id] = (claude_id, "claude")
                elif (tab.get("agent") in TERMINAL_TALK_AGENTS and tab.get("linkable") is not False
                      and _bridge_identifier(codex_id) and _bridge_identifier(terminal_id)):
                    key = f"term:{terminal_id}"
                    if tab["agent"] == "agy":
                        value = _agy_line(codex_id, tab["status"])
                        if value:
                            result["lines"][key] = value
                    else:
                        targets[key] = (codex_id, "codex")
    for key, (session_id, agent) in targets.items():
        path = find_codex_transcript(session_id) if agent == "codex" else find_transcript(session_id)
        if path is None:
            continue
        try:
            info = path.stat()
            line = _transcript_last_line(session_id, path, info.st_size, info.st_mtime_ns, agent)
        except OSError:
            continue
        if line:
            result["lines"][key] = line
    return result


def _agy_line(conversation, state):
    record = _agy_summary(conversation)
    user, reply = record.get("user"), record.get("reply")
    turn = {"idle": "ended", "working": "in_turn", "attention": "asking"}.get(state)
    if not record or not turn:
        return {}
    row = {"turn": turn}
    if user:
        row["turnStartedAt"] = seat_activity.milliseconds(user["ts"])
    if reply:
        row.update(text=plain_snippet(reply["text"], limit=200), at=seat_activity.milliseconds(reply["ts"]))
        if turn == "ended" and (not user or reply["index"] > user["index"]):
            row["turnEndedAt"] = row["at"]
    return row


def get_overview(
    bridge: Callable[..., Any] = cached_bridge,
    launch_times_by_tab: dict[str, str] | None = None,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    source = _socket_source(bridge)
    tab_bridge = bridge
    bridge = _listing_bridge(bridge)
    workspace_payload = bridge("workspaces")
    read_at = _health_timestamp()
    workspaces = []
    for workspace in _workspace_rows(workspace_payload):
        workspace_id = workspace.get("id")
        if not isinstance(workspace_id, str):
            continue
        try:
            pane_payload = bridge("panes", "--workspace", workspace_id)
            panes = _pane_rows(pane_payload)
            layout = _layout_rows(pane_payload)
            tabs = [tab for pane in panes for tab in _tab_rows(pane)]
            working_count = sum(_tab_status(tab) == "working" for tab in tabs)
            counts = _workspace_counts(workspace, panes, pane_payload)
            display_tabs = _workspace_tab_rows(
                panes, launch_kinds_by_tab, launch_times_by_tab, include_list_metadata=True, bridge=tab_bridge,
            )
            pane_rows = _layout_pane_rows(panes, layout, launch_kinds_by_tab)
            for row in pane_rows:
                children = [tab for tab in display_tabs if tab["paneId"] == row["paneId"]]
                row["tabs"] = children
                row["tabCount"] = len(children)
                active = next((tab for tab in children if tab["claudeSessionId"] == row["claudeSessionId"]), None)
                if active is not None and not active["linkable"]:
                    row["claudeSessionId"] = None
                    row["duplicateId"] = active["duplicateId"]
            workspaces.append(
                {
                    "id": workspace_id,
                    "name": workspace.get("name") or workspace_id,
                    "paneCount": len(panes),
                    "tabCount": len(tabs),
                    "status": _worst_status(tabs),
                    "attentionCount": sum(_tab_status(tab) == "attention" for tab in tabs),
                    "bridgeCounts": counts,
                    "workingCount": working_count,
                    "layout": layout,
                    "panes": pane_rows,
                }
            )
        except (BridgeError, ValueError, TypeError, KeyError):
            workspaces.append({
                "id": workspace_id, "name": workspace.get("name") or workspace_id,
                "paneCount": 0, "tabCount": 0, "status": "unobserved",
                "attentionCount": 0, "workingCount": 0, "panes": [],
                "layout": _layout_rows({}), "bridgeCounts": _workspace_counts(workspace, []),
                "error": "workspaceUnavailable",
            })
    if source is not None:
        source.workspace_errors = [{"id": row["id"], "name": row["name"]}
                                   for row in workspaces if row.get("error")]
    workspace_ids = {workspace["id"] for workspace in workspaces}
    active_workspace_id = (
        workspace_payload.get("activeWorkspaceId")
        if isinstance(workspace_payload, dict)
        else None
    )
    if active_workspace_id not in workspace_ids:
        active_workspace_id = None
    return {
        "workspaces": workspaces,
        "bridgeCounts": {
            "w": _source_count(workspace_payload.get("workspaceCount"), len(workspace_payload["workspaces"])),
            "p": _source_count(workspace_payload.get("paneCount"), sum(row["bridgeCounts"]["p"] for row in workspaces)),
            "t": _source_count(workspace_payload.get("tabCount"), sum(row["bridgeCounts"]["t"] for row in workspaces)),
        },
        "activeWorkspaceId": active_workspace_id,
        "mailUnreplied": mail_unreplied_count(),
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mycmuxReadAt": read_at,
    }


def _bridge_owner_id(bridge: Callable[..., Any]) -> int:
    # A bound method (server.cached_bridge) is a fresh object each access, so
    # its own id is useless as a key; the instance it is bound to is stable.
    return id(getattr(bridge, "__self__", bridge))


def overview_payload(
    bridge: Callable[..., Any] = cached_bridge,
    launch_times_by_tab: dict[str, str] | None = None,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Generate every row before sharing it; ledger snapshots are part of the key."""
    if launch_times_by_tab is None and launch_kinds_by_tab is None:
        return SINGLE_FLIGHT.run(("overview", _bridge_owner_id(bridge)), lambda: get_overview(bridge))
    times = dict(launch_times_by_tab or {})
    kinds = dict(launch_kinds_by_tab or {})
    key = ("overview", _bridge_owner_id(bridge), tuple(sorted(times.items())), tuple(sorted(kinds.items())))
    return SINGLE_FLIGHT.run(key, lambda: get_overview(bridge, times, kinds))


def lines_payload(bridge: Callable[..., Any] = cached_bridge) -> dict[str, Any]:
    """get_lines, computed once for every caller that arrives while it runs."""
    return SINGLE_FLIGHT.run(("lines", _bridge_owner_id(bridge)), lambda: get_lines(bridge))


#: Keys that change on every call without the content changing. Left out of
#: the tag so a screen that has what the server has is told so with a 304.
ETAG_VOLATILE_KEYS = frozenset({"generatedAt"})
#: A list mycmux has not confirmed for this long is old news.
LIST_STALE_SECONDS = 30.0


def mark_stale_list(overview: dict[str, Any], now: float) -> None:
    """Read what an old list says of work as unobserved. A row that waits for the user keeps what was
    last confirmed: an app without seats drops an unobserved one from its action list. mycmuxReadAt says
    how old the list is."""
    read_at = _parse_timestamp(overview.get("mycmuxReadAt"))
    if read_at is not None and now - read_at > LIST_STALE_SECONDS:
        for tab in seat_activity.all_tabs(overview):
            if tab.get("uiState") not in {"waiting", "done"}:
                tab.update(agentStatusStale=True, screenObserved=False)


def payload_etag(payload: dict[str, Any]) -> str:
    stable = {key: value for key, value in payload.items() if key not in ETAG_VOLATILE_KEYS}
    if isinstance(stable.get("mycmuxReadAt"), str):
        # To 10 s, so that a 304 never leaves the app with a time much older than the last read.
        stable["mycmuxReadAt"] = stable["mycmuxReadAt"][:18]
    digest = hashlib.sha256(
        json.dumps(stable, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f'"{digest[:32]}"'


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag or candidate == "*":
            return True
    return False


def get_workspace_talks(
    workspace_id: str,
    bridge: Callable[..., Any] = cached_bridge,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    bridge = _listing_bridge(bridge)
    workspace = next(
        (
            row
            for row in _workspace_rows(bridge("workspaces"))
            if row.get("id") == workspace_id
        ),
        None,
    )
    if workspace is None:
        raise BridgeError("workspaceNotFound")
    panes = _pane_rows(bridge("panes", "--workspace", workspace_id))
    rows = _workspace_tab_rows(panes, launch_kinds_by_tab)
    talks = []
    for row in rows:
        session_id = row["claudeSessionId"]
        if session_id is None or row["kind"] == "web":
            continue
        events = transcript_events(session_id, limit=20) or []
        latest_text = next((event["text"] for event in reversed(events) if event.get("text")), "")
        talks.append({
            **row, "subtitle": _talk_subtitle(session_id),
            "snippet": plain_snippet(latest_text, limit=240),
            "tabCount": len(_tab_rows(panes[row["paneIndex"]])),
            "tabs": [tab for tab in rows if tab["paneIndex"] == row["paneIndex"]],
        })
    return talks


def get_workspace_terminals(
    workspace_id: str,
    bridge: Callable[..., Any] = cached_bridge,
    launch_times_by_tab: dict[str, str] | None = None,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    bridge = _listing_bridge(bridge)
    workspace = next(
        (
            row
            for row in _workspace_rows(bridge("workspaces"))
            if row.get("id") == workspace_id
        ),
        None,
    )
    if workspace is None:
        raise BridgeError("workspaceNotFound")
    launch_times = launch_times_by_tab or {}
    terminals = []
    panes = _pane_rows(bridge("panes", "--workspace", workspace_id))
    for tab in _unambiguous_tabs([tab for pane in panes for tab in _tab_rows(pane)]):
        declared = (tab.get("lifecycle") == "declared"
                    and _status_value(tab.get("type") or "terminal") == "terminal"
                    and _claude_session_id(tab) is None)
        if not declared and not _is_readable_terminal_tab(tab):
            continue
        terminal_session_id = tab.get("sessionId")
        tab_id = tab.get("id")
        terminals.append(
            {
                "terminalSessionId": terminal_session_id,
                "label": resolve_talk_title(tab, terminal_session_id),
                **_pane_session_fields(tab), "lifecycle": tab.get("lifecycle"),
                **({"linkable": False, "canSend": False} if declared else {}),
                **_observation_fields(tab),
                **({"duplicateId": True, "linkable": False} if tab["duplicateId"] else {}),
                "status": _tab_status(tab),
                "agent": tab_agent(tab, launch_kinds_by_tab),
                "startedAt": launch_times.get(tab_id)
                if isinstance(tab_id, str)
                else None,
            }
        )
    return terminals


def get_workspace_payload(
    workspace_id: str,
    bridge: Callable[..., Any] = cached_bridge,
    launch_times_by_tab: dict[str, str] | None = None,
    launch_kinds_by_tab: dict[str, str] | None = None,
) -> dict[str, Any]:
    bridge = _listing_bridge(bridge)
    workspaces = _workspace_rows(bridge("workspaces"))
    workspace = next((row for row in workspaces if row.get("id") == workspace_id), None)
    if workspace is None:
        raise BridgeError("workspaceNotFound")
    snapshots = []
    def listing_bridge(*args):
        payload = bridge(*args)
        if args == ("panes", "--workspace", workspace_id):
            snapshots.append(payload)
        return payload
    talks = get_workspace_talks(workspace_id, listing_bridge, launch_kinds_by_tab)
    terminals = get_workspace_terminals(
        workspace_id, listing_bridge, launch_times_by_tab, launch_kinds_by_tab,
    )
    panes = _pane_rows(snapshots[0])
    rows = _workspace_tab_rows(panes, launch_kinds_by_tab)
    talks_by_index = {talk["desktopIndex"]: talk for talk in talks}
    for row in rows:
        talk = talks_by_index.get(row["desktopIndex"], {})
        row.update({key: talk[key] for key in ("subtitle", "snippet") if key in talk})
    return {
        "tabs": rows,
        "paneCount": len(panes),
        "panes": [{"paneIndex": index, "title": _layout_pane_title(pane, _active_tab(pane)),
                   "tabCount": len(_tab_rows(pane))} for index, pane in enumerate(panes)],
        "bridgeCounts": _workspace_counts(workspace, panes, snapshots[0]),
        "workspace": {
            "id": workspace_id,
            "name": str(workspace.get("name") or workspace_id),
        },
        "talks": talks,
        "terminals": terminals,
    }


class _SeatConsole:
    """One seat's screen, and writes that mycmux refuses once anything was typed since it was read."""

    def __init__(self, tab: dict[str, Any], bridge: Callable[..., Any]) -> None:
        self.tab, self.bridge = tab, bridge
        self.expectations: list[str] = []
        self.snapshot: dict[str, Any] = {}

    def read(self, *, settled: bool = False) -> dict[str, Any]:
        """The screen, after the four values the next write is bound to. `settled` gives a key the
        seat has already counted the moment it needs to be drawn."""
        self.snapshot, self.expectations = _selection_expectations(self.tab, self.bridge)
        if len(self.expectations) != 8:
            raise SelectionError("termNotReady")
        if settled:
            time.sleep(AGY_INPUT_SETTLE_SECONDS)
        return read_claude_input_screen(self.tab, self.bridge)

    def lines(self, *, settled: bool = False) -> list[str]:
        return self.read(settled=settled)["lines"]

    def _write(self, *args: str) -> tuple[bool | None, dict[str, Any]]:
        """Whether it went in; None when mycmux turned it away before its first byte."""
        reply = _guarded_bridge_reply(self.bridge, self.tab["sessionId"], *args, *self.expectations)
        if _refused_unwritten(reply):
            return None, reply
        return (reply.get("enterWritten") is True or reply.get("reason") == "submit_unconfirmed"
                or reply.get("unverified") is True
                or (reply.get("ok") is True and reply.get("confirmed") is True and reply.get("sent") is not False)), reply

    def press(self, key: str) -> bool:
        written, _ = self._write(*(("--text", key) if re.fullmatch(r"[a-z]", key) else ("--key", key)))
        if written is False:
            raise SelectionError("keyNotConfirmed")
        return written is True

    def submit(self, text: str) -> bool:
        typed = dict(zip(self.expectations[::2], self.expectations[1::2]))
        written, reply = self._write(f"--text=\x1b[200~{text}\x1b[201~", "--key", "enter")
        if written is False:
            if (reply.get("textWritten") is not True or reply.get("enterWritten") is not False
                    or reply.get("writeMayHaveOccurred") is True):
                raise SelectionError("keyNotConfirmed")
            if not self._enter(text, typed):
                raise SelectionError("textRemains")
        return written is not None

    def _enter(self, text: str, typed: dict[str, str]) -> bool:
        """Press the Enter mycmux refused because the seat's status moved right after the command went in.

        Only Enter, and only while nobody has written to the seat since and its input line shows this
        very command. Left there it would turn away every later send (ReservationService._agy_enter).
        """
        for _ in range(AGY_ENTER_TRIES):
            shown = _boxed_input(self.lines(settled=True))
            now = dict(zip(self.expectations[::2], self.expectations[1::2]))
            attention = self.snapshot["sessions"][0]["view"].get("attention") or {}
            if (attention.get("kind") in BLOCKING_ATTENTION_KINDS or shown != text
                    or now["--expect-epoch"] != typed["--expect-epoch"]
                    or int(now["--expect-input-revision"]) != int(typed["--expect-input-revision"]) + 1):
                return False
            written, _ = self._write("--key", "enter")
            if written is not None:
                return written
        return False


class AgyModelList:
    """What `agy models` prints. It takes over three seconds, so it is kept on disk for a day and
    read again behind the request that found it old (or older than agy itself)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _read(self) -> str:
        with self._lock:
            try:
                completed = subprocess.run(
                    [os.fspath(AGY_EXE), "models"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                    stdin=subprocess.DEVNULL, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                return ""
            if not seat_spec.agy_models(completed.stdout):
                return ""
            temporary = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_text(completed.stdout, encoding="utf-8")
                os.replace(temporary, self.path)
            except OSError:
                temporary.unlink(missing_ok=True)
            return completed.stdout

    def text(self, *, wait: bool = True) -> str:
        """The list; with nothing kept yet, "" at once unless the caller can wait for agy."""
        try:
            installed = AGY_EXE.stat().st_mtime
        except OSError:
            return ""
        try:
            kept, at = self.path.read_text(encoding="utf-8"), self.path.stat().st_mtime
        except OSError:
            if wait:
                return self._read()
            kept, at = "", 0.0
        if (time.time() - at > AGY_MODELS_SECONDS or installed > at) and not self._lock.locked():
            threading.Thread(target=self._read, name="agy-models", daemon=True).start()
        return kept


class SeatSpecService:
    """The models one Codex, claude-codex or Antigravity seat can be switched to, and the switch.

    The phone switches a Claude Code seat itself, with /model and /effort through /send. The
    other three need more than a line of text: Codex has two lists to walk and saves the PC's
    default on Enter, claude-codex asks before it switches, and agy takes both in one name.
    """

    def __init__(self, reservations: "ReservationService", state_dir: Path) -> None:
        self.reservations = reservations
        self.agy_list = AgyModelList(state_dir / "agy-models.txt")

    @property
    def bridge(self) -> Callable[..., Any]:
        return self.reservations.bridge

    def models(self, kind: str, *, wait: bool = True) -> list[dict[str, Any]]:
        if kind == "codex":
            return seat_spec.codex_models(CODEX_MODELS_CACHE)
        if kind == "claude-codex":
            return seat_spec.claude_codex_models(_CLAUDE_CODEX_SETTINGS)
        if kind == "antigravity":
            return seat_spec.agy_models(self.agy_list.text(wait=wait))
        return []

    def pc_default(self, kind: str, models: list[dict[str, Any]]) -> dict[str, str | None] | None:
        path = {"codex": CODEX_CONFIG, "claude-codex": _CLAUDE_CODEX_SETTINGS, "antigravity": AGY_SETTINGS}[kind]
        return seat_spec.pc_default(kind, path, models)

    def launch_payload(self, payload: Any) -> Any:
        """agy takes a model and its effort as one name, so a menu row is spelled out before the launch."""
        if not isinstance(payload, dict) or payload.get("target") != "agy":
            return payload
        row = next((row for row in self.models("antigravity") if row["id"] == payload.get("model")), None)
        if row is None:
            return payload
        effort = payload.get("effort")
        if effort is not None and not isinstance(effort, str):
            # A list or an object names no effort; looking it up would raise TypeError and answer 500.
            raise LaunchError(400, "launchEffortInvalid")
        slugs = row["slugs"]
        slug = slugs.get("") or slugs.get(effort or row["defaultEffort"])
        if slug is None:
            raise LaunchError(400, "launchEffortInvalid")
        return {**{key: value for key, value in payload.items() if key != "effort"}, "model": slug}

    def codex_screen_status(self, lines: Any) -> dict[str, Any] | None:
        """The sessionStatus of a Codex seat that has no rollout yet, from its own footer."""
        footer = seat_spec.codex_footer(lines, self.models("codex")) if isinstance(lines, list) and all(
            isinstance(line, str) for line in lines) else None
        return {**footer, "contextTokens": None, "at": _utc_now()} if footer else None

    def _status(self, tab: dict[str, Any], kind: str, session_id: str) -> dict[str, Any]:
        if kind == "codex":
            codex_id = tab.get("agentSessionId")
            status = codex_session_status(codex_id) if isinstance(codex_id, str) else None
            return status or self.codex_screen_status(read_claude_input_screen(tab, self.bridge)["lines"]) or {}
        if kind == "claude-codex":
            return transcript_session_status(_claude_session_id(tab) or session_id, since=_run_started(tab, kind)) or {}
        return _agy_status(_agy_screen_view(tab, self.bridge)) or {}

    def _held(self, tab: dict[str, Any], kind: str, models: list[dict[str, Any]],
              status: dict[str, Any]) -> dict[str, Any] | None:
        """The row the seat is on now, or None when its own words do not say which one."""
        name = status.get("model")
        row = seat_spec.find_model(models, name)
        if row is None and kind == "antigravity" and str(name).startswith("Orchestrator"):
            # The footer of an Orchestrator names the model it directs with, not which of them it is.
            answer = agy_screen.model_answer(read_claude_input_screen(tab, self.bridge)["lines"]) or ""
            row = seat_spec.find_model(models, answer) if answer.startswith("Orchestrator") else None
        return row

    def _seat(self, session_id: str, launch_kinds: dict[str, str]) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        tab = _resolve_selection_tab(session_id, self.bridge)
        kind = tab_app_kind(tab, launch_kinds)
        models = self.models(kind)
        if not models:
            raise SelectionError("specUnavailable")
        return tab, kind, models

    def view(self, session_id: str, launch_kinds: dict[str, str]) -> dict[str, Any]:
        tab, kind, models = self._seat(session_id, launch_kinds)
        status = self._status(tab, kind, session_id)
        row = self._held(tab, kind, models, status)
        return {"models": seat_spec.offered(models),
                "current": {"model": row["id"] if row else None, "effort": status.get("effort")}}

    def switch(self, session_id: str, payload: Any, launch_kinds: dict[str, str]) -> dict[str, Any]:
        name = payload.get("model") if isinstance(payload, dict) else None
        effort = payload.get("effort") if isinstance(payload, dict) else None
        tab, kind, models = self._seat(session_id, launch_kinds)
        now = self._status(tab, kind, session_id)
        held = self._held(tab, kind, models, now)
        # Without a model only the effort changes, on whatever the seat is on by now.
        target = held if name is None else next((row for row in models if row["id"] == name), None)
        if name is None and effort is not None and target is None:
            if kind != "claude-codex":
                raise SelectionError("specUnavailable")
            # Resumed on the PC it names its model with its first answer, and takes an effort before that.
            target = {"id": None, "efforts": seat_spec.CLAUDE_EFFORTS}
        if target is None or not (effort in target["efforts"] if effort is not None else name):
            raise ReservationError(400, "specInvalid")
        if effort is None and target["efforts"] and (now.get("effort") or kind != "claude-codex"):
            # Only the model was chosen: the seat keeps its effort where the model has it. A claude-codex that was
            # resumed on the PC has not said its effort yet, and one typed for it would change what nobody chose.
            effort = now.get("effort") if now.get("effort") in target["efforts"] else target["defaultEffort"]
        own_id = session_id if kind == "claude-codex" else tab["sessionId"]
        with self.reservations._session_lock(own_id), _ask_session_lock(tab["sessionId"]):
            if self.reservations._confirming_for(own_id):
                raise SelectionError("termNotReady")
            if held is not target or (effort and now.get("effort") != effort):
                drive = {"codex": self._codex, "claude-codex": self._claude_codex, "antigravity": self._agy}[kind]
                try:
                    drive(tab, target, effort, models, launch_kinds)
                except seat_switch.SwitchError as exc:
                    raise SelectionError(exc.reason) from exc
        status = self._status(tab, kind, session_id) or {"model": target["id"], "effort": effort}
        return {"result": "switched", "sessionStatus": status}

    def _codex(self, tab, target, effort, models, launch_kinds) -> None:
        try:
            current, ready = self.reservations._terminal_ready(tab, launch_kinds, for_text=False)
        except BridgeError as exc:
            if exc.code == "codexRolloutUnavailable":
                raise SelectionError("termNotReady") from exc
            raise
        if not current.get("_codexEnded"):
            _guard_selection(current, self.bridge, read_claude_input_screen(current, self.bridge), agent="codex")
        if not ready:
            raise SelectionError({"seatNotRunning": "seatNotRunning", "seatBusy": "textRemains",
                                  "questionOpen": "selectionOpen"}.get(current["_codexWait"], "termNotReady"))
        session_id, console = current["sessionId"], _SeatConsole(current, self.bridge)
        seat_switch.switch_codex(console, target["shown"], effort, lambda lines: codex_input_closed(
            {"sessionId": session_id, "lines": lines}, session_id, _screen_cursor(session_id, self.bridge)) is None)

        def switched() -> bool:
            # The rollout names the setting the next turn uses. A seat that has had no message
            # yet has no rollout, and says it on the screen only.
            status = self._status(current, "codex", session_id)
            if status:
                return (status["model"], status["effort"]) == (target["id"], effort)
            return f"Model changed to {target['id']} {effort} " in " ".join(" ".join(console.lines()).split()) + " "

        if not seat_switch.until(switched, SPEC_CONFIRM_SECONDS):
            raise SelectionError("specNotSwitched")

    def _claude_codex(self, tab, target, effort, models, launch_kinds) -> None:
        def holds(field: str, wanted: str) -> bool:
            status = self._status(tab, "claude-codex", "")
            row = seat_spec.find_model(models, status.get("model"))
            return (row["id"] if row else None) == wanted if field == "model" else status.get("effort") == wanted

        if target["id"] and not holds("model", target["id"]):
            self._claude_command(tab, f"/model {target['id']}", target, lambda: holds("model", target["id"]))
        if effort and not holds("effort", effort):
            self._claude_command(tab, f"/effort {effort}", None, lambda: holds("effort", effort))

    def _claude_command(self, tab, text: str, asked: dict[str, Any] | None, done: Callable[[], bool]) -> None:
        """Type one command into an idle claude-codex seat and wait for the record of its answer."""
        console, answered, picker = _SeatConsole(tab, self.bridge), False, None
        for _ in range(seat_switch.REFUSALS):
            state, _, reason = seat_state(tab, self.bridge, with_reason=True)
            screen = console.read(settled=True)
            _guard_selection(tab, self.bridge, screen)
            if not claude_input_line_visible(screen):
                raise SelectionError("seatNotRunning" if shell_prompt_visible(screen) else "termNotReady")
            if claude_composer_holds_draft(screen):
                raise SelectionError("textRemains")
            # mycmux has no hook in claude-codex and calls it working for good; its transcript knows.
            if (state == "working" and "seat" not in _talk_observation(tab, self.bridge)
                    and _claude_codex_state(tab) == "idle" and not picker_screen.is_working(screen["lines"])):
                state = "idle"
            if state != "idle":
                raise SelectionError("selectionOpen" if reason == "questionOpen" else "termNotReady")
            _, console.expectations = _ensure_composer_insert(tab, self.bridge, screen, console.expectations)
            watch = _keep_pc_default(text, _CLAUDE_CODEX_SETTINGS)
            if console.submit(text):
                break
            claude_default_guard.end(watch)
        else:
            raise SelectionError("termNotReady")

        def finished() -> bool:
            nonlocal answered, picker
            if done():
                return True
            try:
                _, picker, _ = _selection_state(tab, self.bridge, console.read(), agent="claude")
            except BridgeError:
                return False  # one reading that failed: the question may be up, and nobody else answers it
            if asked is not None and picker is not None and not answered:
                chosen = next((row["text"] for row in picker["rows"] if row["cursor"]), "")
                if (picker["title"] == "Switch model?" and "enter" in picker["keys"]
                        and chosen.startswith(f"Yes, switch to {asked['label']}")):
                    # Once: the owner chose this very model on the phone a moment ago.
                    answered = True
                    with contextlib.suppress(SelectionError):  # it may have gone in: the next reading tells
                        answered = console.press("enter")
            return False

        if not seat_switch.until(finished, SPEC_COMMAND_SECONDS):
            raise SelectionError("selectionOpen" if picker is not None else
                                 "textRemains" if _boxed_input(console.lines()) == text else "specNotSwitched")
        claude_default_guard.end(watch, claude_default_guard.SETTLE_SECONDS)

    def _agy(self, tab, target, effort, models, launch_kinds) -> None:
        session_id, slug = tab["sessionId"], target["slugs"][effort or ""]
        wanted = f"{target['label']} ({seat_spec.AGY_EFFORT_LABELS[effort]})" if effort else target["label"]
        console = _SeatConsole(tab, self.bridge)
        for _ in range(seat_switch.REFUSALS):
            screen = console.read(settled=True)
            binding = _agy_binding(tab, self.bridge, snapshot=console.snapshot)
            if not binding.process or binding.conflict:
                raise SelectionError("termNotReady")
            observed = _agy_screen_view(tab, self.bridge, screen=screen, check_draft=True)
            refusal = ("textRemains" if observed.draft_present else
                       {"idle": None, "stopped": "seatNotRunning", "attention": "selectionOpen",
                        "blocked": "selectionOpen"}.get(observed.state, "termNotReady"))
            if refusal:
                raise SelectionError(refusal)
            expectations, watch = console.expectations, _keep_pc_default(f"/model {slug}", AGY_SETTINGS)
            if console.submit(f"/model {slug}"):
                break
            claude_default_guard.end(watch)
        else:
            raise SelectionError("termNotReady")

        def switched() -> bool:
            lines = read_claude_input_screen(tab, self.bridge)["lines"]
            footer = agy_screen.observe(lines)
            # The footer is what the seat runs on now, but an Orchestrator's names the model it
            # directs with, and a narrow pane cuts the effort off. The answer says it there.
            return (footer.model if effort and footer.effort else agy_screen.model_answer(lines)) == wanted

        if not seat_switch.until(switched, SPEC_CONFIRM_SECONDS):
            raise SelectionError("specNotSwitched")
        claude_default_guard.end(watch, claude_default_guard.SETTLE_SECONDS)
        if binding.log:
            # agy's log lists no slash command. Without this a message sent within the quiet
            # time would be measured against the paste and the Enter, and stay unconfirmed.
            written = int(dict(zip(expectations[::2], expectations[1::2]))["--expect-input-revision"]) + 2
            _agy_settled(session_id, binding.process, binding.log, written)


def public_features(features: dict[str, bool] | None = None) -> dict[str, bool]:
    selected = dict(MACHINE["features"])
    if features is not None:
        selected.update(features)
    if any(selected.get(name, False) for name in ("mail", "research")):
        raise ValueError("Mail and research integrations are not included in this source preview")
    return selected


class PocketHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        reservation_service: ReservationService | None = None,
        mail_service: MailJobService | None = None,
        launch_service: LaunchService | None = None,
        hermes_client: "hermes_bridge.HermesClient | None" = None,
        research_service: ResearchJobService | None = None,
        max_concurrent_requests: int = HTTP_MAX_CONCURRENT,
        allowed_origins: set[str] | None = None,
        pad_enabled: bool = False,
        pad_state_dir: Path | None = None,
        pad: Any = None,
        features: dict[str, bool] | None = None,
        socket_client: MycmuxSocket | None = None,
        pair_state_dir: Path | None = None,
        tailscale_status: TailscaleStatusCache | None = None,
        activity_enabled: bool | None = None,
        dispatch_root: Path | None = None,
        push: push_service.PushService | None = None,
        push_config: Path | None = None,
    ) -> None:
        self.features = public_features(features)
        owns_reservations = reservation_service is None
        owns_mail = mail_service is None and self.features.get("mail", False)
        self.reservations = reservation_service or ReservationService()
        self.research = research_service if self.features.get("research", False) else None
        try:
            self.mail = (mail_service or MailJobService()) if self.features.get("mail", False) else None
            super().__init__(server_address, handler_class)
        except BaseException:
            if owns_reservations:
                self.reservations.stop()
            if owns_mail and getattr(self, "mail", None) is not None:
                self.mail.stop()
            raise
        self.bridge = self.reservations.bridge
        self.agent_design = agent_design_catalog.AgentDesignCatalog(
            refresh_client=agent_design_catalog.RefreshClient(socket_client))
        self.socket_bridge = (SocketBridge(socket_client, self.bridge) if socket_client is not None
                              else SOCKET_BRIDGE if self.bridge is run_bridge else None)
        self.pc_status = create_pc_status(self)
        self.launcher = launch_service or LaunchService(bridge=self.bridge)
        self.reservations.launch_kinds = lambda: self.launcher.launch_kinds_by_tab()
        # The harness room. An unconfigured machine gets a client that
        # answers hermesNotConfigured, so the route exists and says why
        # rather than 404ing as if the feature were unknown.
        self.hermes = hermes_client or hermes_bridge.HermesClient(
            hermes_bridge.HermesConfig.from_mapping(MACHINE.get("hermes")),
            images=hermes_images.HermesImageStore(HERMES_IMAGES_DIR))
        self._bridge_cache = TTLCache()
        self.tab_closer = TabCloser()
        self.csrf_token = secrets.token_urlsafe(32)
        local_port = self.server_port
        configured_origins = allowed_origins if allowed_origins is not None else {
            PUBLIC_ORIGIN,
            f"http://127.0.0.1:{local_port}",
            f"http://localhost:{local_port}",
        }
        self.allowed_origins = {origin for origin in configured_origins if origin}
        self.tailscale_status = tailscale_status or TAILSCALE_STATUS
        status = self.tailscale_status.get()
        if not tailscale_login(status):
            self.tailscale_status._log_failure()
        _log_server_error(
            "publicOrigin source=" + MACHINE["_publicOriginSource"]
            + " value=" + PUBLIC_ORIGIN
        )
        if MACHINE.get("_hubOriginError"):
            _log_server_error(MACHINE["_hubOriginError"])
        state_dir = pair_state_dir or getattr(
            self.reservations, "state_path", RESERVATION_PATH
        ).parent
        #: Published by hello and health so that mycmux can compare the folder
        #: it writes allowed_logins.json into with the folder the server it
        #: adopted actually reads, instead of trusting a health probe on 8994.
        self.state_dir = Path(state_dir).resolve()
        self.seat_spec = SeatSpecService(self.reservations, self.state_dir)
        self.skill_shelf = skill_shelf.SkillShelf(
            self.state_dir, resolve_document=resolve_file_path, log=_log_server_error)
        self.skill_suggest = skill_suggest.SkillSuggest(
            self.state_dir, self.skill_shelf.snapshot, refresh=self.skill_shelf.refresh)
        _log_server_error("stateDir=" + os.fspath(self.state_dir))
        self.allowed_logins = AllowedLogins(state_dir / "allowed_logins.json")
        self._request_slots = threading.BoundedSemaphore(max_concurrent_requests)
        self._talk_wait_guard = threading.Lock()
        self._talk_wait_sessions: dict[str, int] = {}
        self._listing_guard = threading.Lock()
        self._listing_cache: tuple[float, Any] | None = None
        self._listing_generation = 0
        #: (phone, talk) -> the seat it was last given, to wake its next wait if it has moved on.
        self.talk_seats: dict[tuple[str, str], dict[str, Any]] = {}
        #: (phone, talk) -> when it last read an unread talk as a terminal screen.
        self.talk_screen_reads: dict[tuple[str, str], float] = {}
        #: When the list was last read from mycmux, for what is pushed from the status feed.
        self._mycmux_read_at = float("-inf")
        self._pad_slots = threading.BoundedSemaphore(PAD_MAX_SOCKETS)
        self.pad = pad
        if self.pad is None and pad_enabled:
            created = None
            try:
                created = pad_service.PadService(
                    state_dir=pad_state_dir or STATE_DIR,
                    state_path=(pad_state_dir or STATE_DIR)
                    / pad_service.PAD_GENERATION_STATE_NAME,
                )
                created.start()
                self.pad = created
            except BaseException:
                if created is not None:
                    try:
                        created.stop()
                    except Exception:
                        pass
                self.server_close()
                raise

        try:
            self.devices = DeviceStore(state_dir / "devices.json")
        except BaseException:
            self.server_close()
            raise

        if self.socket_bridge is not None:
            if self.socket_bridge.feed.ident is not None:
                self.socket_bridge.feed = StatusFeedThread(
                    self.socket_bridge.client, self.socket_bridge.feed.log,
                )
            self.socket_bridge.feed.start()
        self.log_writer = AsyncRotatingLogs()
        self.activity_enabled = (self.bridge is run_bridge if activity_enabled is None
                                 else activity_enabled)
        self.seat_activity = seat_activity.SeatActivity(
            self.state_dir, dispatch_root or Path.home() / ".claude" / "dispatch",
            lambda: overview_payload(self.cached_bridge, self.launcher.launch_times_by_tab(),
                                     self.launcher.launch_kinds_by_tab()),
            lambda overview: get_lines(self.cached_bridge, overview),
            lambda session, agent: (find_codex_transcript(session) if agent == "codex"
                                    else find_transcript(session)),
            transcript_title_parts, first_request=session_first_request,
            log=_log_server_error, scope=transcript_directory_pass,
            # Tests that point dispatch at a temporary folder do not read this PC's notes.
            spawn_notes=MYCMUX_RUNTIME_ROOT / "spawn_parents.jsonl" if dispatch_root is None else None,
        )
        if self.activity_enabled:
            self.seat_activity.start()
        self._push_metadata_guard = threading.Lock()
        self._push_metadata_at = float("-inf")
        self._push_metadata_cache: dict[str, Any] = {}
        self.push = push or push_service.PushService(
            self.state_dir, config_file=push_config,
            snapshot=self.push_snapshot,
            metadata=self.push_metadata,
            selection=self.push_selection,
            readable=self.push_readable,
        )
        try:
            self.push.start()
        except BaseException:
            self.server_close()
            raise

    def push_metadata(self) -> dict[str, Any]:
        """Reuse list naming/identity rules, with at most one extra read per 5s."""
        with self._push_metadata_guard:
            now = time.monotonic()
            if now - self._push_metadata_at < 5:
                return dict(self._push_metadata_cache)
            self._push_metadata_at = now
            self._push_metadata_cache = {}
            try:
                tabs = _all_tabs(self.recent_listing())
            except Exception:
                return {}
            self._push_metadata_cache = {tab["sessionId"]: {
                "talk": _claude_session_id(tab) or "term:" + tab["sessionId"],
                "label": resolve_talk_title(tab, ""),
                **({"agent": "agy"} if tab_agent(tab) == "agy" else {}),
            } for tab in tabs if isinstance(tab.get("sessionId"), str)}
            return dict(self._push_metadata_cache)

    def push_readable(self) -> bool:
        """The feed can stay connected, and silent, long after mycmux stopped answering."""
        return time.monotonic() - self._mycmux_read_at <= LIST_STALE_SECONDS

    def push_snapshot(self):
        if self.socket_bridge is None:
            return False, {}, None
        connected, views, generation = self.socket_bridge.feed.push_snapshot()
        if not connected:
            return connected, views, generation
        try:
            listing = self.recent_listing()
        except BridgeError:
            return connected, views, generation
        self._mycmux_read_at = time.monotonic()
        kinds = self.launcher.launch_kinds_by_tab()
        for tab in _all_tabs(listing):
            agent = tab_agent(tab, kinds)
            if agent not in {"agy", "claude"}:
                continue
            sid = tab["sessionId"]
            view = views.get(sid)
            if not isinstance(view, dict) or view.get("lifecycle") != "alive":
                continue
            if agent == "claude":
                if _seat_of(view) is not None:
                    continue
                # mycmux names a question of Claude Code itself, and none of claude-codex's.
                turn = _claude_codex_turn(tab)
                if turn.get("turn") == "asking":
                    views[sid] = {**view, "attention": {
                        "kind": "input", "completed": False,
                        "attention_id": f"claude-codex:{sid}:{_claude_session_id(tab)}:{turn.get('turnAt')}"}}
                continue
            # The feed keys its projected views by PTY. The direct status
            # endpoint also carries that id inside the view.
            snapshot = {"sessions": [{"session_id": sid, "view": {**view, "session_id": sid}}]}
            binding = _agy_binding(tab, self.bridge, snapshot=snapshot)
            if binding.process is None or binding.conversation is None:
                continue
            record = _agy_summary(binding.conversation)
            observed = _agy_screen_view(tab, self.bridge)
            pending = record.get("pending")
            reply, user = record.get("reply"), record.get("user")
            finished_at = _parse_timestamp(reply.get("ts")) if reply else None
            started = binding.process.started
            candidate = None
            completed = False
            if observed.state == "attention" and pending and pending.get("call"):
                kind = "input" if pending.get("hasQuestion") else "approval"
                candidate = (kind, pending["index"], pending["call"])
            elif (observed.state == "idle" and reply and user and reply["index"] > user["index"]
                  and finished_at is not None and finished_at * 1000 >= started):
                candidate = ("input", reply["index"], reply["ts"])
                completed = True
            if candidate:
                kind, index, stamp = candidate
                attention_id = f"agy:{sid}:{binding.conversation}:{index}:{stamp}:{binding.process.token}"
                views[sid] = {**view, "attention": {
                    "kind": kind, "attention_id": attention_id, "completed": completed}}
        return connected, views, generation

    def push_selection(self, session: str) -> dict[str, Any]:
        """Read one seat using the card's identity, parsers and fingerprints."""
        listing = self.bridge("panes", "--all")

        def observed(*args: str) -> Any:
            return listing if args == ("panes", "--all") else self.bridge(*args)

        tab = next((tab for tab in _all_tabs(listing) if tab.get("sessionId") == session), None)
        if tab is None:
            return {}
        agent = tab_agent(tab, self.launcher.launch_kinds_by_tab())
        if agent not in TALK_AGENTS:
            return {}
        # talk's term: prefix is only a deep link. The card's /talk/<id>/key
        # uses the raw PTY for Codex and the Claude conversation id for Claude.
        target = _claude_session_id(tab) if agent == "claude" else session
        if not target:
            return {}
        resolved = _resolve_selection_tab(target, observed)
        if (resolved.get("sessionId"), resolved.get("id")) != (session, tab.get("id")):
            return {}
        support = ask_support() if agent == "claude" else None
        if agent == "claude" and support is None:
            return {}
        screen = read_claude_input_screen(tab, observed)
        if agent == "agy":
            selected = _agy_selection(tab, observed, screen)
            if not selected:
                return {}
            return {"target": target, "ask": selected["ask"], "fingerprint": selected["fingerprint"],
                    "agyApproval": selected["approval"], "cursor": selected["cursor"], "agent": "agy"}
        ask, picker, dialog = _selection_state(tab, observed, screen, support, strict=True, agent=agent)
        if dialog is not None:
            # Preserve indentation for command continuations. The push gate
            # rejects any source whose full text differs from hashed lines.
            raw_lines = [re.sub(r"[\x00-\x1f\x7f-\x9f]", "", _DIALOG_ESCAPE_RE.sub("", raw.replace("\t", " ")))
                         for raw in screen["lines"][-30:]]
            dialog = {**dialog, "_source": {"lines": [line for line in raw_lines if line.strip()]}}
        approval_picker = None
        if picker is not None:
            if (any(row.get("text", "").startswith("Yes") for row in picker.get("rows", []))
                    and any(row.get("text", "").startswith("No") for row in picker.get("rows", []))):
                # Opt in to the parser's exact fingerprint scope; never guess
                # command boundaries from flattened notes or outside history.
                sourced = picker_screen.scan_picker(screen["lines"], include_source=True)
                if sourced is None or sourced["fingerprint"] != picker["fingerprint"]:
                    return {}
                cursor_pattern = _CLAUDE_CHOICE_CURSOR_RE if agent == "claude" else _CODEX_CHOICE_CURSOR_RE
                raw_rows = [(int(match[1]), bool(cursor_pattern.match(line)))
                            for line in sourced["_source"]["lines"]
                            if (match := _DIALOG_NUMBERED_RE.match(line))]
                rows = picker.get("rows", [])
                same_rows = [number for number, _ in raw_rows] == [row["number"] for row in rows]
                marked = {number for number, cursor in raw_rows if cursor} if same_rows else set()
                approval_picker = {**picker, "_source": sourced["_source"], "rows": [
                    {**row, "cursor": row["cursor"] and row["number"] in marked} for row in rows]}
        display = _ask_display(tab, observed, support, shown=ask) if ask else None
        can_answer = bool(display and not _ask_card_problem(display))
        return {"target": target, "ask": display.card if display else ask, "dialog": dialog, "picker": approval_picker,
                **({"requestId": display.scope, "canAnswer": can_answer} if display else {}),
                "fingerprint": display.fingerprint if can_answer else None}

    def cached_bridge(self, *args: str) -> Any:
        if self.socket_bridge is not None:
            return self.socket_bridge(*args)
        key = tuple(args)
        return self._bridge_cache.get(key, lambda: self.bridge(*args))

    #: How long one pane listing serves every wait that ends around the same
    #: moment. Forty watchers timing out together must not be forty listings.
    LISTING_REUSE_SECONDS = 0.25

    def recent_listing(self) -> Any:
        """The pane listing, shared by waits that finish at the same time."""
        now = time.monotonic()
        with self._listing_guard:
            cached = self._listing_cache
            generation = self._listing_generation
        if cached is not None and cached[0] > now:
            return cached[1]

        def load() -> Any:
            value = self.bridge("panes", "--all")
            with self._listing_guard:
                if generation == self._listing_generation:
                    self._listing_cache = (time.monotonic() + self.LISTING_REUSE_SECONDS, value)
            return value

        return SINGLE_FLIGHT.run(("listing", id(self), generation), load)

    def invalidate_tab_close(self) -> None:
        # Detach the old cache rather than waiting for a legacy loader's lock.
        # A refresh starting after invalidation must use these fresh read paths.
        self._bridge_cache = TTLCache(self._bridge_cache.ttl_seconds)
        with self._listing_guard:
            self._listing_cache = None
            self._listing_generation += 1
        SINGLE_FLIGHT.discard_listings(id(self))
        self.seat_activity.invalidate_snapshots()

    def acquire_talk_wait(self, session_id: str) -> bool:
        # Held only for accounting, never while reading or waiting. The pool
        # is refused before the HTTP limit is, so HTTP_ORDINARY_CONCURRENT
        # slots stay free for the home screen and sends at saturation.
        with self._talk_wait_guard:
            count = self._talk_wait_sessions.get(session_id, 0)
            if count >= TALK_WAIT_PER_SESSION or sum(self._talk_wait_sessions.values()) >= TALK_WAIT_GLOBAL:
                return False
            self._talk_wait_sessions[session_id] = count + 1
            return True

    def release_talk_wait(self, session_id: str) -> None:
        with self._talk_wait_guard:
            count = self._talk_wait_sessions[session_id] - 1
            if count:
                self._talk_wait_sessions[session_id] = count
            else:
                del self._talk_wait_sessions[session_id]

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                received = b""
                while b"\r\n\r\n" not in received and len(received) < 8192:
                    chunk = request.recv(4096)
                    if not chunk:
                        break
                    received += chunk
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\nContent-Length: 0\r\n\r\n"
                )
                request.shutdown(1)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def server_close(self) -> None:
        push = getattr(self, "push", None)
        if push is not None:
            push.stop()
        pc = getattr(self, "pc_status", None)
        if pc is not None:
            pc.stop()
        suggest = getattr(self, "skill_suggest", None)
        if suggest is not None:
            suggest.stop()
        shelf = getattr(self, "skill_shelf", None)
        if shelf is not None:
            shelf.stop()
        activity = getattr(self, "seat_activity", None)
        if activity is not None:
            activity.stop()
        writer = getattr(self, "log_writer", None)
        if writer is not None:
            writer.close(timeout=2.0)
        devices = getattr(self, "devices", None)
        if devices is not None:
            devices.close()
        source = getattr(self, "socket_bridge", None)
        if source is not None:
            source.feed.stop()
            if source.feed.ident is not None:
                source.feed.join(timeout=1)
        self.reservations.stop()
        if self.mail is not None:
            self.mail.stop()
        if self.research is not None:
            self.research.stop()
        pad = getattr(self, "pad", None)
        pad_error: BaseException | None = None
        if pad is not None:
            try:
                pad.stop()
            except Exception as exc:
                pad_error = exc
        try:
            super().server_close()
        finally:
            if pad_error is not None:
                raise pad_error


def _client_gone(exc: BaseException) -> bool:
    """A peer closing a socket is not an API/server failure."""
    return isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)) or (
        isinstance(exc, OSError)
        and (getattr(exc, "winerror", None) in {10053, 10054} or exc.errno in {10053, 10054})
    )


def _access_logged(method: Callable[..., None]) -> Callable[..., None]:
    """Time one request and write its access line, whatever the method did."""

    def wrapper(self: "PocketHandler") -> None:
        started = time.monotonic()
        self._access_status = None
        self._access_bytes = 0
        try:
            method(self)
        except Exception as exc:
            if _client_gone(exc):
                self._access_status = 499
                self.close_connection = True
            else:
                self._access_status = 500
                if self.path.startswith("/pocket/api/"):
                    _log_server_error("api_unhandled %s %s" % (
                        access_route(unquote(urlsplit(self.path).path)),
                        " | ".join(traceback.format_exc().strip().splitlines()[-3:])))
                raise
        finally:
            try:
                path = unquote(urlsplit(self.path).path)
                seat_match = (re.fullmatch(r"/pocket/api/talk/([^/]+)(?:/wait)?", path)
                              if self.command == "GET" else None)
                record_access(
                    self.command, access_route(path),
                    self._access_status, (time.monotonic() - started) * 1000,
                    self._access_bytes, access_client(self.headers.get("User-Agent", "")),
                    seat=seat_match.group(1) if seat_match else None,
                    writer=getattr(self.server, "log_writer", None),
                )
            except Exception:
                pass

    wrapper.__name__ = method.__name__
    return wrapper


class PocketHandler(BaseHTTPRequestHandler):
    server_version = "PocketMycmux"
    sys_version = ""
    _access_status: int | None = None
    _access_bytes: int = 0

    def version_string(self) -> str:
        return self.server_version

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(HTTP_HEADER_TIMEOUT_SECONDS)

    def send_response(self, code: int, message: str | None = None) -> None:
        self._access_status = code
        super().send_response(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        if keyword.lower() == "content-length":
            try:
                self._access_bytes = int(value)
            except (TypeError, ValueError):
                pass
        super().send_header(keyword, value)

    #: API prefixes owned by a machine feature. Hiding the row in the UI is not
    #: enough: a direct call would otherwise run a Windows-only helper and fail
    #: somewhere deep instead of saying the feature is not available here.
    FEATURE_ROUTES = (
        ("mail", "/pocket/api/mail"),
        ("research", "/pocket/api/research"),
    )

    def _reject_disabled_feature(self, path: str) -> bool:
        features = getattr(self.server, "features", None) or {}
        for feature, prefix in self.FEATURE_ROUTES:
            if path != prefix and not path.startswith(prefix + "/"):
                continue
            if features.get(feature, True):
                return False
            self._send_json(
                503, {"error": "featureUnavailable", "feature": feature}
            )
            return True
        return False

    def parse_request(self) -> bool:
        started = time.monotonic()
        if not super().parse_request():
            return False
        keyed = True
        if ACCESS_KEY:
            # Taken off here, so that nothing below routes or logs the value.
            head, _, rest = self.path[1:].partition("/")
            keyed = secrets.compare_digest(head.encode(), ACCESS_KEY.encode())
            if keyed:
                self.path = "/" + rest.lstrip("/")
        try:
            path = unquote(urlsplit(self.path).path)
        except ValueError:
            self.send_error(400)
            return False
        if keyed and path != "/pocket" and not path.startswith("/pocket/"):
            return True
        # health used to skip this. mycmux's two callers pass either way (the
        # local probe is loopback with Host 127.0.0.1:8994, the certificate
        # warm-up goes through Serve with the owner's header), so the exception
        # only let a tailnet stranger read workspace names and bridge errors,
        # and made the Funnel-returns-403 guarantee untrue for one route.
        allowed = self._authorize_identity(keyed)
        if not allowed:
            try:
                record_access(
                    self.command, access_route(path), 403,
                    (time.monotonic() - started) * 1000,
                    self._access_bytes, access_client(self.headers.get("User-Agent", "")),
                    writer=getattr(self.server, "log_writer", None),
                    reject=self._identity_reject,
                )
            except Exception:
                pass
        return allowed

    def _origin_allowed(self, origin: str | None) -> bool:
        """Page origins this server accepts writes from.

        The stored set is fixed when the server starts. The pair page hands out
        the origin derived from this request's own Tailscale name, which can be
        a different (and more correct) host than the one that was readable at
        import, so that one is accepted as well - otherwise a PWA opened from
        the QR could read everything and write nothing.
        """
        if not origin or origin == "null":
            return False
        if origin in self.server.allowed_origins:
            return True
        live = public_origin_for(
            tailscale_machine(getattr(self, "_identity_status", None) or {})
        )
        return live is not None and origin == live

    def _authorize_identity(self, keyed: bool = True) -> bool:
        logins = self.headers.get_all("Tailscale-User-Login", [])
        login = logins[0] if logins else None
        status = self.server.tailscale_status.get()
        own_login = tailscale_login(status)
        allowed_logins = self.server.allowed_logins.get()
        if logins:
            key = login.casefold() if login else login
            allowed = len(logins) == 1 and bool(key) and (
                (own_login is not None and key == own_login.casefold())
                or key in allowed_logins
            )
        else:
            # Do not use forwarding headers as proof of a local TCP peer.
            hosts = self.headers.get_all("Host", [])
            local_host = len(hosts) == 1 and re.fullmatch(
                r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?",
                hosts[0], re.IGNORECASE,
            ) is not None
            # `tailscale serve` keeps the client's own Host header and adds the
            # proxy headers below to every request it relays (and sets no login
            # header for a tagged machine or a Funnel visitor). So a request
            # that carries them came over the network, whatever Host it claims.
            relayed = any(
                self.headers.get(name) is not None
                for name in ("X-Forwarded-Proto", "X-Forwarded-For", "X-Forwarded-Host",
                             "Forwarded", "Tailscale-Funnel-Request")
            )
            allowed = (self.client_address[0] in {"127.0.0.1", "::1"}
                       and local_host and not relayed)
        if ACCESS_KEY and allowed:
            # `tailscale serve` also answers this PC's own Tailscale address. It
            # signs such a request with the owner's login and adds the value by
            # itself, so another account on this PC would get in that way.
            allowed = keyed
            if logins:  # relayed; with no login only a direct local probe is left
                # Refused until this PC's addresses and the sender are both
                # known: the status can be unreadable right after start.
                own = (status.get("Self") or {}).get("TailscaleIPs")
                source = self.headers.get("X-Forwarded-For")
                allowed = bool(keyed and own and source and source not in own)
        if not allowed:
            self._identity_reject = ("accessKey" if not keyed
                                     else "identityUnavailable" if own_login is None else "notAllowed")
            self._send_json(403, {"error": "notAllowed", "you": {"login": login}})
            return False
        self._identity_status = status
        self._identity_login = login
        self._identity_via = "serve" if "Tailscale-Headers-Info" in self.headers else "loopback"
        device = self.headers.get("X-Pocket-Device")
        if device:
            self.server.devices.record(
                device, login, self.headers.get("User-Agent", ""),
                self.headers.get("X-Forwarded-For", ""),
            )
        return True

    def _talk_phone(self) -> str:
        return self.headers.get("X-Pocket-Device") or "|".join(
            (self.client_address[0], self.headers.get("User-Agent", "")))

    def _give_seat(self, session_id: str, seat: dict[str, Any] | None) -> None:
        key = (self._talk_phone(), session_id)
        if seat is None:
            self.server.talk_seats.pop(key, None)  # a mycmux without seats came back
        else:
            self.server.talk_seats[key] = seat

    def _screen_shown(self, session_id: str, terminal: Any, seat: dict[str, Any] | None) -> None:
        """A talk shown as its terminal screen never waits; it reads again and again. A read ahead of time
        is one read, so the second one soon after the first says that the talk is on screen. Only the app
        names itself; the mirror copy's reads do not."""
        if seat is None:
            return
        phone = self.headers.get("X-Pocket-Device")
        if not phone:
            return
        if not _seat_unread(seat):
            self.server.talk_screen_reads.pop((phone, session_id), None)
            return
        now = time.monotonic()
        last = self.server.talk_screen_reads.get((phone, session_id))
        self.server.talk_screen_reads[(phone, session_id)] = now
        if last is not None and now - last <= TALK_SCREEN_REREAD_SECONDS:
            _tell_opened(self.server.bridge, terminal)  # one that fails goes again with the next read

    @_access_logged
    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        if path == "/pocket/pair":
            self._serve_pair(parse_qs(parsed.query, keep_blank_values=True))
            return
        if path == PAD_SOCKET_PATH and ws_frame.is_websocket_upgrade(self.headers):
            self._serve_pad_socket()
            return
        if path.startswith("/pocket/api/"):
            if self._reject_disabled_feature(path):
                return
            self._serve_api(path, parse_qs(parsed.query))
            return
        self._serve_static(path)

    @_access_logged
    def do_POST(self) -> None:
        path = unquote(urlsplit(self.path).path)
        match = re.fullmatch(r"/pocket/api/(talk|term)/.*/send", path)
        route = f"/pocket/api/{match[1]}/*/send" if match else path
        observed = bool(match) or path in {"/pocket/api/upload", "/pocket/api/launch"}
        started = time.monotonic()
        self._send_started = started
        build = self.headers.get("X-Pocket-Build", "")
        self._send_observation = dict(
            time=_utc_now(), route=route, seatKind=match[1] if match else path.rsplit("/", 1)[-1],
            characters=None, lines=None, normalizedCharacters=None,
            hasImage=path == "/pocket/api/upload", imageBytes=None,
            result="requestInterrupted", status=None,
            clientBuild=build if BUILD_ID_RE.fullmatch(build) else "unknown",
            ua=re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", self.headers.get("User-Agent", ""))[:120],
        ) if observed else None
        if re.fullmatch(r"/pocket/api/talk/[^/]+/ask", path):
            # An answer is logged as route, result and time taken; never what
            # was chosen, nor the question it was chosen for.
            self._send_observation = dict(time=_utc_now(), route=ASK_ROUTE,
                                          result="requestInterrupted", status=None)
        try:
            self._post_request()
        finally:
            if self._send_observation is not None:
                self._send_observation["durationMs"] = round((time.monotonic() - started) * 1000, 2)
                record_send_attempt(self._send_observation)
            self._send_observation = None

    def _observe_send_payload(self, payload):
        record = getattr(self, "_send_observation", None)
        if record is None or record.get("route") == ASK_ROUTE:
            return
        text = payload.get("text", "")
        if isinstance(text, str):
            normalized = normalize_send_text(text)
            client_count = payload.get("normalizedCharacters", 0)
            if type(client_count) is not int or not 0 <= client_count <= 65536:
                client_count = 0
            record.update(characters=len(normalized), lines=normalized.count("\n") + bool(normalized),
                          normalizedCharacters=send_normalization_count(text) + client_count)
            record["hasImage"], record["imageBytes"] = send_image_bytes(normalized)
        if record["route"] == "/pocket/api/upload":
            data = payload.get("dataBase64")
            record["hasImage"] = True
            record["imageBytes"] = max(0, len(data) // 4 * 3 - (len(data) - len(data.rstrip("=")))) if isinstance(data, str) and len(data) % 4 == 0 else None
            kind = payload.get("seatKind")
            record["seatKind"] = kind if isinstance(kind, str) and kind in {"talk", "term", "launch"} else "unknown"

    def _close_tab_request(self) -> None:
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        tab_id, terminal_session_id = payload.get("tabId"), payload.get("terminalSessionId")
        if not _bridge_identifier(tab_id):
            self._send_json(400, {"error": "tabIdRequired"})
            return
        if not isinstance(terminal_session_id, str) or not SESSION_ID_RE.fullmatch(terminal_session_id):
            self._send_json(400, {"error": "terminalSessionIdRequired"})
            return
        confirm_busy = payload.get("confirmBusy", False)
        if not isinstance(confirm_busy, bool):
            self._send_json(400, {"error": "confirmBusyInvalid"})
            return
        request_id = uuid.uuid4().hex
        try:
            result, code = self.server.tab_closer.close(
                tab_id, terminal_session_id, confirm_busy,
                self.server.socket_bridge or self.server.bridge)
        except TabCloseError as exc:
            status, result, state, code = exc.status, {"error": exc.code}, exc.state, exc.code
            if code == "tabBusy":
                result["state"] = state
            invalidate = (status == 502 or code == "tabNotFound"
                          or (status == 503 and exc.write_attempted))
        else:
            status, state, invalidate = 200, result["state"], True
        if invalidate:
            self.server.invalidate_tab_close()
        _log_local("tab_close" if status == 200 else "tab_close_refused",
                   f"tabId={tab_id[:12]} terminalSessionId={terminal_session_id[:12]} state={state} code={code}",
                   request_id)
        self._send_json(status, result)

    def _post_request(self) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        if path == "/pocket/api/fault":
            # No token on this one. The request that fetches the token is
            # itself something that can fail, and a phone that cannot get a
            # token is exactly the phone whose trouble needs writing down.
            # Same origin is still required, so only this app can write here.
            self._serve_fault_report()
            return
        video_stream = path == "/pocket/api/upload/stream"
        if not self._authorize_mutation(video_stream=video_stream):
            return
        if self._reject_disabled_feature(path):
            return
        if path in {"/pocket/api/push/device", "/pocket/api/push/test"}:
            try:
                payload = self._read_json_body()
            except (ValueError, OSError):
                self._send_json(400, {"ok": False, "error": "invalidBody"})
                return
            operation = self.server.push.register if path.endswith("/device") else self.server.push.test
            status, result = operation(payload)
            self._send_json(status, result)
            return
        if path in {"/pocket/api/agent-design/close", "/pocket/api/agent-design/refresh"}:
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            status, result = self.server.agent_design.handle("POST", path.rsplit("/", 1)[-1], payload)
            self._send_json(status, result)
            return
        if path == "/pocket/api/skills/suggest":
            try:
                payload = self._read_json_body() if self.headers.get("Content-Length", "0") != "0" else {}
                status, result = self.server.skill_suggest.start(payload.get("ids"), payload.get("redo", False))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except skill_suggest.SuggestError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            self._send_json(status, result)
            return
        if path == "/pocket/api/seat/role":
            try:
                payload = self._read_json_body()
                if "role" not in payload:
                    raise ValueError("seatRoleInvalid")
                self.server.seat_activity.set_role(payload.get("tabId"), payload["role"])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except OSError:
                self._send_json(500, {"error": "seatRoleSaveFailed"})
                return
            self._send_json(200, {"tabId": payload["tabId"], "role": payload["role"]})
            return
        if path.startswith("/pocket/api/pad/"):
            self._serve_pad_post(path)
            return
        if path == "/pocket/api/upload/stream":
            # A rejected body may still be arriving. Never interpret its bytes
            # as a second request on this connection.
            self.close_connection = True
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if not lengths:
                    raise upload_service.UploadError(411, "lengthRequired")
                if len(lengths) != 1 or len(lengths[0]) > 20 or not lengths[0].isascii() or not lengths[0].isdigit():
                    raise upload_service.UploadError(400, "invalidLength")
                length = int(lengths[0])
                if length > upload_service.MAX_VIDEO_BYTES:
                    raise upload_service.UploadError(413, "tooLarge")
                if self.headers.get("Transfer-Encoding") is not None:
                    raise upload_service.UploadError(400, "invalidLength")
                self.connection.settimeout(max(30, HTTP_BODY_TIMEOUT_SECONDS))
                result = upload_service.handle_video_upload(
                    self.rfile, length, content_type=self.headers.get_content_type().lower(),
                    root=UPLOAD_ROOT, now=datetime.now(timezone.utc),
                )
            except upload_service.UploadError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/upload":
            try:
                payload = self._read_upload_json_body()
                result = upload_service.handle_upload(
                    payload,
                    root=UPLOAD_ROOT,
                    now=datetime.now(timezone.utc),
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except upload_service.UploadError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/research":
            try:
                payload = self._read_json_body()
                if self.server.research is None:
                    raise ResearchError(503, "launchFailed")
                job = self.server.research.enqueue(
                    payload.get("query"),
                    payload.get("depth"),
                    payload.get("sourceJobId"),
                    payload.get("archive"),
                    via=payload.get("via"),
                    model=payload.get("model"),
                    effort=payload.get("effort"),
                    images=payload.get("images"),
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except ResearchError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            self._send_json(200, {"job": job})
            return
        research_prefix = "/pocket/api/research/"
        resume_suffix = "/resume"
        if path.startswith(research_prefix) and path.endswith(resume_suffix):
            job_id = path[len(research_prefix) : -len(resume_suffix)]
            try:
                payload = self._read_json_body()
                if self.server.research is None:
                    raise ResearchError(503, "launchFailed")
                job = self.server.research.resume(job_id, payload.get("mode"))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except ResearchError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            self._send_json(200, {"job": job})
            return
        if path == "/pocket/api/quota/switch":
            try:
                payload = self._read_json_body()
                product = payload.get("product")
                identity = payload.get("identity")
                if not isinstance(product, str) or not isinstance(identity, str):
                    raise ValueError("quotaSwitchFailed")
                from mycmux_account_api import AccountAPI, AccountAPIError
                try:
                    result = AccountAPI(_account_request(self.server.bridge)).mutate(payload)
                    quota_service.clear_cache()
                except AccountAPIError as exc:
                    self._send_json(exc.status, {"error": exc.code})
                    return
            except ValueError:
                self._send_json(400, {"error": "quotaSwitchFailed"})
                return
            except Exception:
                self._send_json(500, {"error": "quotaSwitchFailed"})
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/quota/reset-ticket":
            from mycmux_account_api import AccountAPI, AccountAPIError
            try:
                payload = self._read_json_body()
                result = AccountAPI(_account_request(self.server.bridge)).mutate(payload, reset=True)
                quota_service.clear_cache()
            except AccountAPIError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            except ValueError:
                self._send_json(400, {"error": "accountInvalid"})
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/hermes/threads":
            # A new conversation: what typing into the harness list means, the way
            # typing into a Slack DM rather than into a thread starts something.
            # Same body and the same guards as a reply; only the room is new.
            try:
                payload = self._read_upload_json_body()
            except upload_service.UploadError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            try:
                message = hermes_bridge.chat_message(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._serve_hermes(lambda: self.server.hermes.start_room(message))
            return
        if path.startswith("/pocket/api/hermes/thread/") and path.endswith("/send"):
            session_id = path[len("/pocket/api/hermes/thread/"):-len("/send")]
            try:
                payload = self._read_upload_json_body()
            except upload_service.UploadError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            try:
                message = hermes_bridge.chat_message(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._serve_hermes(lambda: self.server.hermes.start_turn(session_id, message))
            return
        if path.startswith("/pocket/api/hermes/turn/") and path.endswith("/approval"):
            # The phone's answer to "this command needs approval", as Slack's buttons
            # give it. The bridge checks the answer and that the turn is one of ours.
            turn_id = path[len("/pocket/api/hermes/turn/"):-len("/approval")]
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if set(payload) - {"requestId", "choice"}:
                self._send_json(400, {"error": "invalid JSON body"})
                return
            self._serve_hermes(lambda: self.server.hermes.approve(
                turn_id, payload.get("requestId"), payload.get("choice")))
            return
        if path == "/pocket/api/metrics":
            # The phone's own timings. Numbers and short labels only; there
            # is no field for a message, and none is read if sent.
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length > METRICS_MAX_BODY_BYTES:
                self._send_json(413, {"error": "metricsTooLarge"})
                return
            try:
                rows = validate_metrics_payload(self._read_json_body())
            except ValueError as exc:
                reason = str(exc)
                self._send_json(400, {"error": reason if reason.startswith("metrics") else "metricsInvalid"})
                return
            accepted = record_metrics(rows, access_client(self.headers.get("User-Agent", "")),
                                      writer=self.server.log_writer)
            self._send_json(200, {"accepted": accepted})
            return
        if path == "/pocket/api/launch":
            try:
                payload = self.server.seat_spec.launch_payload(self._read_json_body())
                result = self.server.launcher.launch(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except LaunchError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            except BridgeError:
                self._send_json(503, {"error": "launchFailed"})
                return
            except Exception:
                self._send_json(500, {"error": "launchFailed"})
                return
            self.server._bridge_cache.clear()
            self._send_json(200, result)
            return
        if path == "/pocket/api/launch/reservations":
            try:
                payload = self._read_json_body()
                result = self.server.reservations.reserve_launch(payload, self.server.launcher)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except ReservationError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            except OSError:
                self._send_json(503, {"error": "stateWriteFailed"})
                return
            self._send_json(200, result)
            return
        ask_prefix = "/pocket/api/talk/"
        if path.startswith(ask_prefix) and path.endswith("/picker/select"):
            self._serve_picker_select(path[len(ask_prefix):-len("/picker/select")])
            return
        if path.startswith(ask_prefix) and path.endswith("/spec"):
            self._serve_talk_spec(path[len(ask_prefix):-len("/spec")], switch=True)
            return
        if path.startswith(ask_prefix) and path.endswith("/ask"):
            self._serve_talk_ask_post(path[len(ask_prefix):-len("/ask")])
            return
        key_prefix = next(
            (prefix for prefix in ("/pocket/api/talk/", "/pocket/api/term/")
             if path.startswith(prefix) and path.endswith("/key")),
            None,
        )
        if key_prefix is not None:
            session_id = path[len(key_prefix) : -len("/key")]
            if not session_id or "/" in session_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            terminal = key_prefix == "/pocket/api/term/"
            key = payload.get("key")
            error = (validate_send_key(key) if terminal else
                     None if isinstance(key, str) and key else "keyNotAllowed")
            if error or "text" in payload:
                self._send_json(400, {"error": error or "keyNotAllowed"})
                return
            if not terminal and _has_agy_expectation(payload):
                self._serve_talk_key(None, payload, guarded_session_id=session_id)
                return
            try:
                resolver = resolve_terminal_tab if terminal else _resolve_selection_tab
                tab = resolver(session_id, self.server.bridge)
            except BridgeError as exc:
                if exc.code == "sessionNotAllowed":
                    self._send_json(
                        403 if terminal else 404,
                        {"error": "sendUnavailableShell" if terminal else "sessionNotAllowed"},
                    )
                else:
                    self._send_json(503, {"error": "bridgeUnavailable"})
                return
            agent = tab_agent(tab, self.server.launcher.launch_kinds_by_tab())
            if not terminal or agent == "agy":
                if agent not in TALK_AGENTS:
                    self._send_json(404, {"error": "sessionNotAllowed"})
                    return
                self._serve_talk_key(tab, payload)
                return
            if agent != "codex":
                self._send_json(403, {"error": "sendUnavailableShell"})
                return
            try:
                snapshot = self.server.bridge("status", "--session", tab["sessionId"])
                # Reuse the expectation parser on this single status snapshot.
                # Disable its legacy idle-only screen fallback on a local copy.
                _, expectations = delivery_state(
                    {**tab, "agentStatus": "working", "agentStatusStale": False},
                    lambda *args: snapshot,
                )
                if snapshot["sessions"][0]["view"].get("lifecycle") != "alive":
                    self._send_json(409, {"error": "sessionNotAlive"})
                    return
                if not expectations:
                    self._send_json(409, {"error": "keyNotConfirmed"})
                    return
                if terminal:
                    # A tab started for Codex stays Codex in the launch record after it ends, and mycmux calls it
                    # Codex for some 40 seconds more: a key there, Enter or an arrow, would be the shell's.
                    runs = _codex_runs(tab, snapshot)
                    if runs is False or (runs is None and codex_has_ended(self.server.bridge(
                            "read", "--session", tab["sessionId"], "--lines", "80"), tab["sessionId"])):
                        self._send_json(409, {"error": "seatNotRunning"})
                        return
                if not terminal:
                    screen = read_claude_input_screen(tab, self.server.bridge)
                    if shell_prompt_visible(screen) and not claude_input_line_visible(screen):
                        self._send_json(409, {"error": "seatNotRunning"})
                        return
                result = self.server.bridge(
                    "send", "--session", tab["sessionId"], "--key", payload["key"],
                    *expectations,
                )
            except BridgeError:
                self._send_json(503, {"error": "bridgeUnavailable"})
                return
            if not isinstance(result, dict) or result.get("ok") is not True or result.get("confirmed") is not True:
                self._send_json(409, {"error": "keyNotConfirmed"})
                return
            self._send_json(200, {"sent": True, "key": payload["key"]})
            return
        term_prefix = "/pocket/api/term/"
        term_suffix = "/send"
        if path.startswith(term_prefix) and path.endswith(term_suffix):
            terminal_session_id = path[len(term_prefix) : -len(term_suffix)]
            if not terminal_session_id or "/" in terminal_session_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            text = normalize_send_text(payload.get("text"))
            error = validate_terminal_send_text(text)
            if error:
                self._send_json(400, {"error": error})
                return
            launch_kinds = self.server.launcher.launch_kinds_by_tab()
            if not _has_agy_expectation(payload):
                try:
                    tab = resolve_terminal_tab(terminal_session_id, self.server.bridge)
                except BridgeError as exc:
                    if exc.code == "sessionNotAllowed":
                        self._send_json(403, {"error": "sendUnavailableShell"})
                    else:
                        self._send_json(503, {"error": "bridgeUnavailable"})
                    return
                if tab_agent(tab, launch_kinds) not in TERMINAL_TALK_AGENTS:
                    self._send_json(403, {"error": "sendUnavailableShell"})
                    return
            try:
                result = self.server.reservations.submit_terminal(
                    terminal_session_id,
                    text,
                    launch_kinds,
                    payload=payload,
                    operation_key=self.headers.get("Idempotency-Key"),
                    web_build=self.headers.get("X-Pocket-Build"),
                )
            except AgyConversationChanged as exc:
                self._send_json(exc.status, exc.body)
                return
            except ReservationError as exc:
                response = {"error": exc.reason}
                if isinstance(exc, SelectionError) and exc.kind is not None:
                    response["kind"] = exc.kind
                self._send_json(exc.status, response)
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/mail/hide":
            try:
                payload = self._read_json_body()
                thread_id = payload.get("threadId")
                if not isinstance(thread_id, str) or not thread_id:
                    raise MailError(400, "threadId is required")
                permanent = payload.get("permanent", False)
                if not isinstance(permanent, bool):
                    raise MailError(400, "permanent must be a boolean")
                self.server.mail.hide(thread_id, permanent=permanent)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except MailError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, {"hidden": True})
            return
        if path == "/pocket/api/mail/revise":
            try:
                payload = self._read_json_body()
                thread_id = payload.get("threadId")
                draft_id = payload.get("draftId")
                instruction = payload.get("instruction")
                if not isinstance(thread_id, str) or not thread_id:
                    raise MailError(400, "threadId is required")
                if not isinstance(draft_id, str) or not draft_id:
                    raise MailError(400, "draftId is required")
                error = validate_mail_instruction(instruction)
                if error:
                    raise MailError(400, error)
                result = self.server.mail.enqueue_revise(
                    thread_id,
                    draft_id,
                    instruction,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except MailError as exc:
                self._send_json(
                    exc.status,
                    {"error": exc.reason, "checkFindings": exc.check_findings},
                )
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/mail/send":
            try:
                payload = self._read_json_body()
                thread_id = payload.get("threadId")
                draft_id = payload.get("draftId")
                if not isinstance(thread_id, str) or not thread_id:
                    raise MailError(400, "threadId is required")
                if not isinstance(draft_id, str) or not draft_id:
                    raise MailError(400, "draftId is required")
                sent_at = self.server.mail.send_draft(thread_id, draft_id)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except MailError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, {"sentAt": sent_at})
            return
        mail_prefix = "/pocket/api/mail/"
        mail_suffix = "/draft"
        if path.startswith(mail_prefix) and path.endswith(mail_suffix):
            thread_id = path[len(mail_prefix) : -len(mail_suffix)]
            if not thread_id or "/" in thread_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                payload = self._read_json_body()
                direction = payload.get("direction")
                error = validate_mail_direction(direction)
                if error:
                    raise MailError(400, error)
                result = self.server.mail.enqueue(thread_id, direction)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except MailError as exc:
                self._send_json(
                    exc.status,
                    {"error": exc.reason, "checkFindings": exc.check_findings},
                )
                return
            except ReservationError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, result)
            return
        if path == "/pocket/api/tab/close":
            self._close_tab_request()
            return
        close_prefix = "/pocket/api/talk/"
        close_suffix = "/close"
        if path.startswith(close_prefix) and path.endswith(close_suffix):
            session_id = path[len(close_prefix) : -len(close_suffix)]
            if not session_id or "/" in session_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            pane_id = payload.get("paneId")
            if not _bridge_identifier(pane_id):
                self._send_json(400, {"error": "paneIdRequired"})
                return
            request_id = uuid.uuid4().hex
            try:
                tab_id = payload.get("tabId")
                if not _bridge_identifier(tab_id):
                    self._send_json(400, {"error": "tabIdRequired"})
                    return
                result = close_talk_pane(session_id, pane_id, self.server.bridge, tab_id=tab_id)
            except BridgeError as exc:
                status = {
                    "sessionNotAllowed": 404,
                    "paneChanged": 409,
                    "tabNeedsConfirmation": 409,
                    "lastTabRefused": 409,
                    "paneCloseUnverified": 502,
                    "paneNotClosed": 502,
                }.get(exc.code, 503)
                if exc.code in {"paneCloseUnverified", "paneNotClosed"}:
                    # Tabs may have gone; nothing cached about them is true now.
                    self.server._bridge_cache.clear()
                _log_local(
                    "pane_close_refused",
                    f"session={session_id} pane={pane_id} code={exc.code}",
                    request_id,
                )
                self._send_json(status, {"error": exc.code})
                return
            self.server._bridge_cache.clear()
            _log_local(
                "pane_close",
                f"session={session_id} pane={pane_id} tabs={len(result['tabIds'])}",
                request_id,
            )
            self._send_json(200, result)
            return
        if path.startswith(close_prefix) and path.endswith("/rename"):
            session_id = path[len(close_prefix) : -len("/rename")]
            if not session_id or "/" in session_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            label = valid_talk_label(payload.get("label"))
            if label is None:
                self._send_json(400, {"error": "labelInvalid"})
                return
            request_id = uuid.uuid4().hex
            try:
                result = rename_talk(session_id, label, self.server.bridge)
            except BridgeError as exc:
                if exc.code != "sessionNotAllowed":
                    # An uncertain write may have applied; nothing cached is true.
                    self.server._bridge_cache.clear()
                _log_local("talk_rename_refused", f"session={session_id} code={exc.code}", request_id)
                status = {"sessionNotAllowed": 404, "renameFailed": 502}.get(exc.code, 503)
                self._send_json(status, {"error": exc.code})
                return
            self.server._bridge_cache.clear()
            self.server.invalidate_tab_close()
            self.server._push_metadata_at = float("-inf")  # notifications name it anew
            _log_local("talk_rename", f"session={session_id}", request_id)
            self._send_json(200, result)
            return
        prefix = "/pocket/api/talk/"
        suffix = "/send"
        if not (path.startswith(prefix) and path.endswith(suffix)):
            self._send_json(404, {"error": "not found"})
            return
        session_id = path[len(prefix) : -len(suffix)]
        if not session_id or "/" in session_id:
            self._send_json(404, {"error": "not found"})
            return
        try:
            resolve_tab(session_id, self.server.bridge)
        except BridgeError as exc:
            if exc.code == "sessionNotAllowed":
                self._send_json(404, {"error": "sessionNotAllowed"})
            else:
                reason = exc.detail if exc.detail in {"bridgeBusy", "bridgeTimeout", "listingUnavailable"} else "bridgeUnavailable"
                self._send_json(503, {"error": "bridgeUnavailable", "reason": reason},
                                {"Retry-After": "5"})
            return
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        text = normalize_send_text(payload.get("text"))
        error = validate_send_text(text)
        if error:
            self._send_json(400, {"error": error})
            return
        try:
            result = self.server.reservations.submit(session_id, text)
        except ReservationError as exc:
            response = {"error": exc.reason}
            if isinstance(exc, SelectionError) and exc.kind is not None:
                response["kind"] = exc.kind
            if exc.status in {429, 507}:
                response.update(code="reservationQuota",
                                scope="session" if exc.status == 429 else "global")
            self._send_json(exc.status, response)
            return
        self._send_json(200, result)

    @_access_logged
    def do_DELETE(self) -> None:
        if not self._authorize_mutation():
            return
        path = unquote(urlsplit(self.path).path)
        if self._reject_disabled_feature(path):
            return
        if path.startswith("/pocket/api/pad/"):
            try:
                self._read_json_body()
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._serve_pad_delete(path)
            return
        research_prefix = "/pocket/api/research/"
        if path.startswith(research_prefix):
            job_id = path[len(research_prefix) :]
            try:
                if self.server.research is None:
                    raise ResearchError(503, "launchFailed")
                job = self.server.research.cancel(job_id)
            except ResearchError as exc:
                self._send_json(exc.status, {"error": exc.code})
                return
            self._send_json(200, {"job": job})
            return
        try:
            self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        mail_hide_prefix = "/pocket/api/mail/hide/"
        if path.startswith(mail_hide_prefix) and len(path) > len(mail_hide_prefix):
            thread_id = path[len(mail_hide_prefix) :]
            if "/" in thread_id:
                self._send_json(404, {"error": "not found"})
                return
            try:
                self.server.mail.unhide(thread_id)
            except MailError as exc:
                self._send_json(exc.status, {"error": exc.reason})
                return
            self._send_json(200, {"hidden": False})
            return
        prefix = "/pocket/api/reservations/"
        if not path.startswith(prefix) or len(path) == len(prefix):
            self._send_json(404, {"error": "not found"})
            return
        reservation_id = path[len(prefix) :]
        if "/" in reservation_id:
            self._send_json(404, {"error": "not found"})
            return
        try:
            result = self.server.reservations.cancel_for_request(reservation_id, self.server.bridge)
        except BridgeError:
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        if result == "not_found":
            self._send_json(404, {"error": "reservation not found"})
        elif result == "not_pending":
            self._send_json(409, {"error": "reservation is not pending"})
        else:
            self._send_json(200, {"result": "canceled"})

    def _serve_talk_key(self, tab, payload, *, guarded_session_id=None):
        session_id = guarded_session_id if tab is None else tab["sessionId"]
        lock = _ask_session_lock(session_id)
        if not lock.acquire(blocking=False):
            self._send_json(409, {"error": "askBusy"})
            return
        try:
            if tab is None:
                tab = _resolve_agy_write_tab(session_id, self.server.bridge)
                agent = "agy"
            else:
                agent = tab_agent(tab, self.server.launcher.launch_kinds_by_tab())
            if agent == "agy":
                key = payload["key"]
                if "fingerprint" in payload:
                    _answer_agy(tab, self.server.bridge, payload, key=key)
                else:
                    if key != "esc":
                        raise SelectionError("keyNotOffered")
                    binding, expectations, screen = _agy_operation(tab, self.server.bridge, payload)
                    if (not binding.process or binding.conflict
                            or _agy_screen_view(tab, self.server.bridge, screen=screen).state != "working"):
                        raise SelectionError("notWorking")
                    if not _send_selection_key(tab, self.server.bridge, "esc", expectations):
                        raise SelectionError("keyNotConfirmed")
                self._send_json(200, {"sent": True, "key": key, "picker": None, "dialog": None})
                return
            _, expectations = _selection_expectations(tab, self.server.bridge)
            screen = read_claude_input_screen(tab, self.server.bridge)
            if shell_prompt_visible(screen) and not claude_input_line_visible(screen):
                raise SelectionError("seatNotRunning")
            ask, picker, dialog = _selection_state(tab, self.server.bridge, screen, agent=agent)
            key = payload["key"]
            if ask is not None:
                raise SelectionError("askOpen")
            if picker is not None:
                if "fingerprint" in payload and payload["fingerprint"] != picker["fingerprint"]:
                    raise SelectionError("pickerChanged")
                if key not in picker["keys"]:
                    raise SelectionError("keyNotOffered")
            elif dialog is not None:
                fingerprint = payload.get("fingerprint")
                if ((key == "enter" and fingerprint != dialog["fingerprint"])
                        or ("fingerprint" in payload and fingerprint != dialog["fingerprint"])):
                    raise SelectionError("dialogChanged")
                if key not in dialog["keys"]:
                    raise SelectionError("keyNotOffered")
            elif "fingerprint" in payload:
                # A key from a card or keypad that has since closed must not reach the
                # seat: Esc there would interrupt the work that followed.
                raise SelectionError("dialogChanged")
            elif agent == "codex":
                raise SelectionError("keyNotOffered")
            elif key != "esc":
                raise SelectionError("keyNotOffered")
            else:
                if not picker_screen.is_working(screen["lines"]):
                    raise SelectionError("notWorking")
            confirmed = _send_selection_key(tab, self.server.bridge, key, expectations)
            after_screen, after_picker = _read_selection_after(
                tab, self.server.bridge, screen, picker, require_change=not confirmed, agent=agent)
            response = {"sent": True, "key": key, "picker": after_picker}
            if dialog is not None:
                _, after_picker, after_dialog = _selection_state(
                    tab, self.server.bridge, after_screen, agent=agent)
                response.update(picker=after_picker, dialog=after_dialog)
            self._send_json(200, response)
        except AgyConversationChanged as exc:
            self._send_json(exc.status, exc.body)
        except SelectionError as exc:
            self._send_json(409, {"error": exc.reason})
        except ReservationError as exc:
            self._send_json(exc.status, {"error": exc.reason})
        except BridgeError:
            self._send_json(503, {"error": "bridgeUnavailable"})
        finally:
            lock.release()

    def _serve_picker_select(self, session_id):
        if not session_id or "/" in session_id or not SESSION_ID_RE.fullmatch(session_id):
            self._send_json(404, {"error": "not found"})
            return
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        number, fingerprint = payload.get("number"), payload.get("fingerprint")
        if (type(number) is not int or not 1 <= number <= 999
                or not isinstance(fingerprint, str)
                or not ASK_FINGERPRINT_RE.fullmatch(fingerprint)):
            self._send_json(400, {"error": "pickerInvalid"})
            return
        try:
            tab = resolve_tab(session_id, self.server.bridge)
        except BridgeError as exc:
            self._send_json(404 if exc.code == "sessionNotAllowed" else 503,
                            {"error": exc.code if exc.code == "sessionNotAllowed" else "bridgeUnavailable"})
            return
        if tab_agent(tab, self.server.launcher.launch_kinds_by_tab()) != "claude":
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        lock = _ask_session_lock(tab["sessionId"])
        if not lock.acquire(blocking=False):
            self._send_json(409, {"error": "askBusy"})
            return
        try:
            screen = read_claude_input_screen(tab, self.server.bridge)
            _, picker, _ = _selection_state(tab, self.server.bridge, screen, agent="claude")
            if picker is None or picker["fingerprint"] != fingerprint:
                raise SelectionError("pickerChanged")
            title = picker["title"]
            for steps in range(41):
                cursors = [row["number"] for row in picker["rows"] if row["cursor"]]
                if len(cursors) != 1:
                    raise SelectionError("rowNotReached")
                current = cursors[0]
                if current == number:
                    self._send_json(200, {"moved": True, "picker": picker})
                    return
                if steps == 40:
                    raise SelectionError("rowNotReached")
                key = "down" if number > current else "up"
                if key not in picker["keys"]:
                    raise SelectionError("rowNotReached")
                _, expectations = _selection_expectations(tab, self.server.bridge)
                fresh_screen = read_claude_input_screen(tab, self.server.bridge)
                _, fresh_picker, _ = _selection_state(tab, self.server.bridge, fresh_screen, agent="claude")
                if fresh_picker is None or fresh_picker["fingerprint"] != picker["fingerprint"]:
                    raise SelectionError("pickerChanged")
                confirmed = _send_selection_key(tab, self.server.bridge, key, expectations)
                after_screen, after = _read_selection_after(
                    tab, self.server.bridge, fresh_screen, fresh_picker, require_change=not confirmed)
                if after is None or after["title"] != title:
                    raise SelectionError("rowNotReached")
                after_cursors = [row["number"] for row in after["rows"] if row["cursor"]]
                if (len(after_cursors) != 1 or after_cursors[0] == current
                        or (after_cursors[0] > current) != (key == "down")):
                    raise SelectionError("rowNotReached")
                screen, picker = after_screen, after
        except SelectionError as exc:
            self._send_json(409, {"error": exc.reason})
        except BridgeError:
            self._send_json(503, {"error": "bridgeUnavailable"})
        finally:
            lock.release()

    def _serve_talk_spec(self, session_id: str, *, switch: bool) -> None:
        """GET: the models this seat can be switched to. POST {"model", "effort"}: switch it, for this seat only."""
        if not SESSION_ID_RE.fullmatch(session_id):
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        kinds = self.server.launcher.launch_kinds_by_tab()
        try:
            if switch:
                self._send_json(200, self.server.seat_spec.switch(session_id, self._read_json_body(), kinds))
            else:
                self._send_json(200, self.server.seat_spec.view(session_id, kinds))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except ReservationError as exc:
            self._send_json(exc.status, {"error": exc.reason})
        except BridgeError as exc:
            gone = exc.code == "sessionNotAllowed"
            self._send_json(404 if gone else 503, {"error": exc.code if gone else "bridgeUnavailable"})

    def _serve_talk_ask(self, session_id: str) -> None:
        """Read a question, selection, unknown dialog, and transcript fallback."""
        if not SESSION_ID_RE.fullmatch(session_id):
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        unavailable = {"available": False, "ask": None, "fingerprint": None, "picker": None,
                       "dialog": None, "pending": None, "freeTextAllowed": False}
        try:
            tab = _resolve_selection_tab(session_id, self.server.bridge)
        except BridgeError as exc:
            if exc.code != "sessionNotAllowed":
                raise
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        agent = tab_agent(tab, self.server.launcher.launch_kinds_by_tab())
        if agent not in TALK_AGENTS:
            self._send_json(200, unavailable)
            return
        if agent == "agy":
            if tab.get("processStatusReason") == "no_live_pty_session":
                self._send_json(200, unavailable)
                return
            screen = read_claude_input_screen(tab, self.server.bridge)
            selected = _agy_selection(tab, self.server.bridge, screen)
            response = {**unavailable, "available": True}
            if selected:
                response.update(ask=selected["ask"], fingerprint=selected["fingerprint"])
            elif _agy_screen_view(tab, self.server.bridge, screen=screen).state == "attention":
                response["pending"] = {"source": "terminal", "questions": []}
            self._send_json(200, response)
            return
        support = ask_support() if agent == "claude" else None
        if agent == "claude" and support is None:
            self._send_json(200, unavailable)
            return
        pending = _pending_ask(tab) if agent == "claude" else None
        try:
            screen = read_claude_input_screen(tab, self.server.bridge)
        except BridgeError:
            if pending is None:
                raise
            _log_unparsed_ask(tab, {"lines": []}, agent)
            self._send_json(200, {**unavailable, "available": True, "pending": pending})
            return
        ask, picker, dialog = _selection_state(tab, self.server.bridge, screen, support, agent=agent)
        if ask is not None or shell_prompt_visible(screen):
            pending = None
        if ask is None and picker is None and (dialog is not None or pending is not None):
            _log_unparsed_ask(tab, screen, agent)
        display = None
        if ask:
            try:
                display = _ask_display(tab, self.server.bridge, support, shown=ask)
            except BridgeError:
                pass
        reason = _ask_card_problem(display) if display else ("stateUnavailable" if ask else None)
        self._send_json(200, {"available": True, "ask": display.card if display else ask,
                              "fingerprint": display.fingerprint if display else None,
                              "picker": picker, "dialog": dialog, "pending": pending,
                              **({"requestId": display.scope, "canAnswer": not reason} if display else {}),
                              **({"answerBlockedReason": reason} if reason else {}),
                              "freeTextAllowed": bool(display and not reason and display.target["attention_id"]
                                                      and ask_free_row(support, ask) is not None)})

    def _serve_agy_ask_post(self, session_id, payload, *, tab=None):
        lock = _ask_session_lock(session_id)
        if not lock.acquire(blocking=False):
            self._send_json(409, {"error": "askBusy"})
            return
        try:
            if tab is None:
                tab = _resolve_agy_write_tab(session_id, self.server.bridge)
            _answer_agy(tab, self.server.bridge, payload)
        except AgyConversationChanged as exc:
            self._send_json(exc.status, exc.body)
        except ReservationError as exc:
            self._send_json(exc.status, {"error": exc.reason})
        except BridgeError:
            self._send_json(503, {"error": "bridgeUnavailable"})
        else:
            self._send_json(200, {"result": "delivered"})
        finally:
            lock.release()

    def _serve_talk_ask_post(self, session_id: str) -> None:
        """Answer the question on screen with the bridge's answer-ask, once.

        Nothing is sent unless the screen still shows exactly the question the
        phone was shown (the fingerprint of the bridge's own parse).
        """
        if not session_id or "/" in session_id or not SESSION_ID_RE.fullmatch(session_id):
            self._send_json(404, {"error": "not found"})
            return
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        fingerprint = payload.get("fingerprint")
        if not isinstance(fingerprint, str) or not ASK_FINGERPRINT_RE.fullmatch(fingerprint):
            self._send_json(400, {"error": "askInvalid"})
            return
        if _has_agy_expectation(payload):
            self._serve_agy_ask_post(session_id, payload)
            return
        if session_id.startswith("pty-"):
            try:
                terminal = resolve_terminal_tab(session_id, self.server.bridge)
            except BridgeError:
                terminal = None
            if terminal is not None and tab_agent(terminal, self.server.launcher.launch_kinds_by_tab()) == "agy":
                self._serve_agy_ask_post(session_id, payload, tab=terminal)
                return
        support = ask_support()
        if support is None:
            self._send_json(503, {"error": "askUnavailable"})
            return
        try:
            tab = resolve_tab(session_id, self.server.bridge)
        except BridgeError as exc:
            if exc.code == "sessionNotAllowed":
                self._send_json(404, {"error": "sessionNotAllowed"})
            else:
                self._send_json(503, {"error": "bridgeUnavailable"})
            return
        if tab_agent(tab, self.server.launcher.launch_kinds_by_tab()) != "claude":
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        terminal_session_id = tab["sessionId"]
        lock = _ask_session_lock(terminal_session_id)
        if not lock.acquire(blocking=False):
            self._send_json(409, {"error": "askBusy"})
            return
        try:
            try:
                display = _ask_display(tab, self.server.bridge, support)
            except BridgeError:
                self._send_json(503, {"error": "bridgeUnavailable"})
                return
            if display is None or display.fingerprint != fingerprint:
                self._send_json(409, {"error": "askChanged"})
                return
            before = display.card
            def free_row(candidate: dict[str, Any]) -> dict[str, Any] | None:
                return ask_free_row(support, candidate)

            answers = ask_bridge_answers(
                before, payload.get("answers"), payload.get("submit"), free_row)
            if answers is None:
                self._send_json(400, {"error": ask_invalid_code(before, payload.get("answers"), free_row)})
                return
            if display.problem:
                self._send_json(409, {"error": "askChanged"})
                return
            try:
                proofs = _ask_claim(display)
            except (OSError, sqlite3.Error, ValueError):
                self._send_json(503, {"error": "askUnavailable"})
                return
            if proofs is None:
                code = "askReviewUnsupported" if before["kind"] == "review" else "askNotDelivered"
                self._send_json(409 if before["kind"] == "review" else 502, {"error": code})
                return
            # Re-open the exact pending tool after the claim, then repeat the
            # check in the bridge immediately before each individual write.
            latest = _pending_ask(tab, binding=True) or {}
            if (latest.get("invalid") or latest.get("state") in {"closed", "unstable"}
                    or latest.get("id") != display.target.get("tool_id")
                    or latest.get("questions") != display.target.get("questions")
                    or latest.get("transcript") != display.target.get("transcript")):
                kind, detail, stage, advanced, revision, successor = "prompt_changed", "", "none", "", None, False
            else:
                kind, detail, stage, advanced, revision, successor = run_answer_ask(
                    terminal_session_id, answers, display.public_hash, display.target)
            after = None
            if (kind == "prompt_changed" and stage == "next" and before.get("kind") == "tabbed"
                    and revision is not None and revision > display.target["input_revision"]
                    and ASK_FINGERPRINT_RE.fullmatch(advanced)):
                try:
                    candidate = _ask_display(tab, self.server.bridge, support)
                    if (candidate and not candidate.problem and candidate.scope == display.scope
                            and candidate.target == {**display.target, "input_revision": revision}):
                        after = candidate
                except BridgeError:
                    pass
            result = ask_verified_result(kind, stage, before, after.screen if after else None, advanced, support[1])
            if result == "delivered" and display.target.get("transcript") and display.target.get("tool_id"):
                # A result may have arrived between the last CLI observation and its exit.
                record = support[4].read_ask_transcript(display.target["transcript"], display.target["tool_id"],
                                                        _ask_receipt(display, answers))
                if record.get("result") != "matched" and not support[4].same_pending_ask(display.target, record):
                    result = None
            try:
                if result == "advanced":
                    proofs.append(_ask_answer_proof(before, answers))
                    if after.screen["kind"] == "review" and not _ask_review_matches(after, proofs):
                        result = None
                    else:
                        _ask_allow(after, proofs)
                elif stage == "none" and kind in {"prompt_changed", "stale_target", "notStarted", "write_failed",
                                                  "verification_unavailable"}:
                    _ask_allow(display, proofs)
            except (OSError, sqlite3.Error):
                result = None
            extra = {"nextQuestion": True} if successor else {}
            if result is not None:
                self._send_json(200, {"result": result, **extra})
                return
            log_kind = (kind if kind in ASK_RESULT_KINDS | {"timeout", "notStarted", "unparsed"}
                        else "other")
            _log_server_error(f"ask_answer kind={log_kind}")
            if stage == "none" and kind == "prompt_changed" and detail == ASK_FREE_TEXT_TOO_LONG:
                # No key was sent: the text is too long for the PC's screen.
                self._send_json(409, {"error": "askFreeTextTooLong"})
                return
            if stage == "none" and kind == "prompt_changed" and detail == ASK_FREE_TEXT_VIM:
                self._send_json(409, {"error": "askFreeTextVim"})
                return
            if (stage == "none" and kind == "prompt_changed" and before.get("kind") == "review"
                    and detail == ASK_REVIEW_MISMATCH):
                self._send_json(409, {"error": "askReviewUnsupported"})
                return
            if stage == "none" and kind in {"prompt_changed", "stale_target", "verification_unavailable"}:
                self._send_json(409, {"error": "askChanged"})
                return
            if kind == "notStarted":
                self._send_json(503, {"error": "askUnavailable"})
                return
            if kind == "residue_remains":
                # The text was typed but never seen in the row, or seen wrong:
                # the bridge stopped before Enter, so a draft is left on the PC.
                self._send_json(502, {"error": "askFreeTextLeft"})
                return
            self._send_json(502, {"error": "askNotDelivered", **extra})
        finally:
            lock.release()

    def _serve_talk_wait(self, session_id: str, query: dict[str, list[str]]) -> None:
        if not SESSION_ID_RE.fullmatch(session_id):
            self._send_json(404, {"error": "sessionNotAllowed"})
            return
        cursor_value = query.get("cursor", [None])[0]
        try:
            if cursor_value is not None and (
                not cursor_value.isascii() or not cursor_value.isdecimal()
            ):
                raise ValueError
            cursor = None if cursor_value is None else int(cursor_value)
        except ValueError:
            self._send_json(400, {"error": "invalid cursor"})
            return
        try:
            timeout = float(query.get("timeout", [str(TALK_WAIT_DEFAULT_TIMEOUT)])[0])
            if not math.isfinite(timeout) or timeout < 0:
                raise ValueError
        except ValueError:
            self._send_json(400, {"error": "invalid timeout"})
            return
        if not self.server.acquire_talk_wait(session_id):
            # The same empty shape the web reads, plus when to come back.
            retry = {
                **empty_transcript_wait(),
                "activity": transcript_activity(session_id, now=datetime.now(timezone.utc)),
                "retryAfterMs": TALK_WAIT_RETRY_AFTER_MS[0] + secrets.randbelow(
                    TALK_WAIT_RETRY_AFTER_MS[1] - TALK_WAIT_RETRY_AFTER_MS[0] + 1),
            }
            try:
                kinds = self.server.launcher.launch_kinds_by_tab()
                tab = resolve_terminal_talk_tab(session_id, self.server.recent_listing(), kinds)
                if tab is not None and tab_agent(tab, kinds) == "agy":
                    retry.update(agent="agy", agentSessionId=None, agentProcess=None,
                                 pane=_agy_tab_fields(agy_screen.Screen("unobserved")))
            except BridgeError:
                pass
            self._send_json(200, retry)
            return
        try:
            launch_kinds = self.server.launcher.launch_kinds_by_tab()
            # Decided once, before the sleep: a Claude transcript needs no
            # bridge; a Codex seat named by its terminal id costs one listing.
            source = resolve_wait_source(session_id, self.server.bridge, launch_kinds)
            if source is not None and source["agent"] == "agy":
                source["workDir"] = self.server.state_dir
            activity_reader = lambda: (
                _unknown_activity() if source is not None and source["agent"] in TERMINAL_TALK_AGENTS
                else transcript_activity(session_id, now=datetime.now(timezone.utc))
            )
            try:
                terminal, read_seat = talk_seat_watch(
                    session_id, self.server.recent_listing, self.server.bridge, launch_kinds)
            except BridgeError:
                terminal, read_seat = None, lambda: None
            shown = read_seat()
            # Against the seat this phone was last given, so a change between two waits is not lost.
            given = self.server.talk_seats.get((self._talk_phone(), session_id), shown)
            untold, tell_until = True, time.monotonic() + TALK_OPENED_SECONDS

            def mark_opened(seat: dict[str, Any] | None) -> None:
                # A wait is only asked by a talk that is on screen; the same GET also fills the cache.
                nonlocal untold
                if untold and _seat_unread(seat) and time.monotonic() <= tell_until:
                    untold = not _tell_opened(self.server.bridge, terminal)

            def moved_on() -> bool:
                seat = read_seat()
                mark_opened(seat)
                return seat != given

            mark_opened(shown)
            response = wait_for_transcript(
                session_id, cursor, timeout, source=source, activity_reader=activity_reader,
                seat_changed=None if terminal is None else moved_on,
            )
            if "activity" not in response:
                response["activity"] = activity_reader()
            latest = read_seat()
            self._give_seat(session_id, latest)
            if latest is not None:
                response["activity"] = _seat_activity(response["activity"], latest)
                if "pane" in response:  # agy builds its own pane from the screen
                    observed = _seated({}, latest)
                    response["pane"].update(status=_tab_status(observed),
                                            **_observation_fields(observed))
            # The seat's state rides on the answer so the phone need not ask
            # for the whole snapshot again. One listing, after the wait.
            if response.get("agent") != "agy":
                try:
                    listing = self.server.recent_listing()
                    response["pane"] = wait_pane_view(session_id, listing, launch_kinds, self.server.bridge)
                    seat = _matching_tab(listing, session_id)
                    since = _run_started(seat, tab_app_kind(seat, launch_kinds)) if seat is not None else None
                    if since is not None:
                        response["sessionStatus"] = transcript_session_status(session_id, since=since)
                except BridgeError:
                    response["pane"] = None
        finally:
            self.server.release_talk_wait(session_id)
        self._send_json(200, response)

    def _serve_api(self, path: str, query: dict[str, list[str]]) -> None:
        try:
            if path == "/pocket/api/push/status":
                self._send_json(200, self.server.push.status())
                return
            if path in {"/pocket/api/agent-design/catalog", "/pocket/api/agent-design/document"}:
                status, result = self.server.agent_design.handle("GET", path.rsplit("/", 1)[-1], query)
                self._send_json(status, result)
                return
            if path == "/pocket/api/health":
                self._send_json(200, get_health(self.server))
                return
            if path == "/pocket/api/pc":
                self._send_json_tagged(self.server.pc_status.snapshot())
                return
            if path == "/pocket/api/desk/image":
                from desk_view import desk_image
                # Preserve empty image parameters without changing legacy query parsing.
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                status, body, headers = desk_image(
                    self.server, query, self.headers.get("If-None-Match"), api=sys.modules[__name__])
                if isinstance(body, bytes):
                    self._send_desk_image(status, body, headers)
                else:
                    self._send_json(status, body, headers)
                return
            if path == "/pocket/api/desk":
                from desk_view import desk_payload
                self._send_json_tagged(desk_payload(self.server, query, api=sys.modules[__name__]))
                return
            if path == "/pocket/api/mac/status":
                self._send_json(200, get_mac_status(self.server))
                return
            if path == "/pocket/api/hello":
                machine = tailscale_machine(self._identity_status)
                # Same derivation as the pair page, so that one answer can
                # never name two machines (publicOrigin vs dnsName).
                machine["publicOrigin"] = public_origin_for(machine)
                features = dict(getattr(self.server, "features", None) or {})
                features.update(hub=True, files=True, pad=getattr(self.server, "pad", None) is not None, desk=True)
                self._send_json(200, {
                    "app": "pocket-mycmux", "apiVersion": 1, "build": build_id(),
                    "machine": machine,
                    "you": {"login": self._identity_login, "allowed": True,
                            "via": self._identity_via},
                    "features": features, "hubOrigin": HUB_PUBLIC_ORIGIN,
                    "stateDir": state_dir_path(self.server),
                })
                return
            if path == "/pocket/api/devices":
                self._send_json(200, self.server.devices.list_devices())
                return
            if path == "/pocket/api/quota":
                from mycmux_account_api import AccountAPI, AccountAPIError
                try:
                    value = AccountAPI(_account_request(self.server.bridge)).usage()
                except AccountAPIError:
                    value = quota_service.quota_payload()
                self._send_json(200, value)
                return
            if path == "/pocket/api/file/meta":
                raw_path = query.get("path", [""])[0]
                if not raw_path:
                    self._send_json(400, {"error": "fileNotFound"})
                    return
                metadata = run_file_operation(lambda: get_file_metadata(raw_path))
                self._send_json(200, metadata)
                return
            if path == "/pocket/api/file/roots":
                roots = run_file_operation(list_file_roots)
                self._send_json(200, roots)
                return
            if path == "/pocket/api/file/list":
                raw_path = query.get("path", [""])[0]
                if not raw_path:
                    self._send_json(400, {"error": "fileNotFound"})
                    return
                listing = run_file_operation(lambda: list_directory(raw_path))
                self._send_json(200, listing)
                return
            if path == "/pocket/api/file":
                raw_path = query.get("path", [""])[0]
                if not raw_path:
                    self._send_json(400, {"error": "fileNotFound"})
                    return
                target, payload = run_file_operation(lambda: read_file_payload(raw_path))
                self._send_file(target, payload)
                return
            if path in {"/pocket/api/overview", "/pocket/api/lines", "/pocket/api/activity"}:
                # The Mac relay mirror polls every 60 s with urllib's default
                # agent; counting it kept the 1 s full-seat scan running all
                # night. Only people (the app, a browser) mark the seats active.
                if (getattr(self.server, "activity_enabled", False)
                        and not is_relay_poll(self.headers.get("User-Agent", ""))):
                    self.server.seat_activity.note_request()
            if path == "/pocket/api/skills/suggest":
                self._send_json(200, self.server.skill_suggest.status())
                return
            if path in {"/pocket/api/skills/files", "/pocket/api/skills/zip"}:
                snapshot = self.server.skill_shelf.snapshot()
                if snapshot is None:
                    self._send_json(503, {"error": "skillsPreparing"}, {"Retry-After": "1"})
                    return
                policy = skill_files.FilePolicy(resolve_file_path, _path_is_denied,
                    file_kind, _opened_handle_path, DENIED_FILE_SEGMENT_PATTERNS)
                build = lambda: skill_files.build_plan(snapshot, query.get("id", [""])[0], policy)
                if path.endswith("/files"):
                    plan = run_file_operation(build, timeout=20)
                    self._send_json(200, plan.body)
                else:
                    result = run_file_operation(lambda: skill_files.make_zip(build(), query), timeout=90)
                    with result.stream:
                        self.send_response(200)
                        for name, value in result.headers.items():
                            self.send_header(name, value)
                        self.end_headers()
                        while chunk := result.stream.read(64 * 1024):
                            self.wfile.write(chunk)
                return
            if path == "/pocket/api/skills":
                payload = self.server.skill_shelf.snapshot()
                if payload is None:
                    self._send_json(503, {"error": "skillsPreparing"}, {"Retry-After": "1"})
                else:
                    skill_shelf.send_prepared(self, payload)
                return
            if path == "/pocket/api/activity":
                try:
                    limit = int(query.get("limit", ["60"])[0])
                    before = int(query["before"][0]) if "before" in query else None
                    if not 1 <= limit <= 200 or (before is not None and before < 0):
                        raise ValueError()
                except (ValueError, TypeError):
                    self._send_json(400, {"error": "activityQueryInvalid"})
                    return
                self._send_json_tagged(self.server.seat_activity.activity(limit, before))
                return
            if path == "/pocket/api/lines":
                payload = (self.server.seat_activity.snapshot("lines") if getattr(self.server, "activity_enabled", False) and self.server.seat_activity.ready
                           else lines_payload(self.server.cached_bridge))
                self._send_json_tagged(payload)
                return
            if path == "/pocket/api/overview":
                launcher = getattr(self.server, "launcher", None)
                overview = (self.server.seat_activity.snapshot("overview") if getattr(self.server, "activity_enabled", False) and self.server.seat_activity.ready
                            else dict(overview_payload(
                    self.server.cached_bridge,
                    launcher.launch_times_by_tab() if launcher is not None else None,
                    launcher.launch_kinds_by_tab() if launcher is not None else None,
                )))
                features = dict(getattr(self.server, "features", None) or {})
                # The home screen must not depend on a feature this machine does
                # not have. Asking for the unreplied count where there is no mail
                # snapshot would fail the whole screen, not just the mail row.
                overview["mailUnreplied"] = (
                    self.server.mail.unreplied_count()
                    if features.get("mail", True)
                    else 0
                )
                overview["padEnabled"] = getattr(self.server, "pad", None) is not None
                mark_stale_list(overview, time.time())
                # Mail and research depend on Windows-only helpers. The client
                # hides them rather than offering a row that always fails.
                overview["features"] = features
                self._send_json_tagged(overview)
                return
            if path == "/pocket/api/launch/status":
                self._send_json(
                    200,
                    get_launch_status(
                        query.get("workspaceId", [""])[0],
                        query.get("tabId", [""])[0],
                        self.server.cached_bridge,
                        self.server.launcher.launch_kinds_by_tab(),
                    ),
                )
                return
            if path == "/pocket/api/launch/reservations":
                tab_id = query.get("tabId", [""])[0]
                session_id = query.get("sessionId", [""])[0]
                if not _bridge_identifier(tab_id) or not _bridge_identifier(session_id):
                    self._send_json(400, {"error": "launchReservationInvalid"})
                    return
                self._send_json(200, {"reservations": self.server.reservations.launch_reservations(tab_id, session_id)})
                return
            if path == "/pocket/api/launch/presets":
                self._send_json(200, {"presets": list(LAUNCH_PRESETS)})
                return
            if path == "/pocket/api/hermes/threads":
                self._serve_hermes(lambda: self.server.hermes.threads(
                    hermes_bridge.bounded_int(query.get("limit", [""])[0], default=60, maximum=200)))
                return
            if path.startswith("/pocket/api/hermes/thread/") and path.endswith("/messages"):
                session_id = path[len("/pocket/api/hermes/thread/"):-len("/messages")]
                self._serve_hermes(lambda: self.server.hermes.messages(
                    session_id,
                    hermes_bridge.bounded_int(query.get("limit", [""])[0], default=60, maximum=200)))
                return
            if path.startswith("/pocket/api/hermes/turn/"):
                turn_id = path[len("/pocket/api/hermes/turn/"):]
                self._serve_hermes(lambda: self.server.hermes.turn(
                    turn_id, hermes_bridge.bounded_int(query.get("after", [""])[0], default=0, maximum=10**7)))
                return
            if path.startswith("/pocket/api/hermes/image/"):
                # A picture the phone sent earlier, named on a transcript row. The
                # bytes go out as a file; a name this server never gave out is a
                # refusal in the harness's own code rather than a file lookup.
                session_id, _, name = path[len("/pocket/api/hermes/image/"):].partition("/")
                try:
                    target, payload = self.server.hermes.image(session_id, name)
                except hermes_bridge.HermesError as exc:
                    self._send_json(exc.status, {"error": exc.code})
                    return
                self._send_file(target, payload)
                return
            if path == "/pocket/api/launch/agents":
                self._send_json(
                    200,
                    {
                        "agents": launch_agent_rows(self.server.seat_spec),
                        "placements": list(LAUNCH_PLACEMENTS),
                        "defaultPlacement": DEFAULT_LAUNCH_PLACEMENT,
                    },
                )
                return
            if path == "/pocket/api/build":
                self._send_json(200, {"build": build_id()})
                return
            if path == "/pocket/api/session":
                current = build_id()
                # The app asks for its token once at startup and carries the
                # build it was served, so this is the moment a phone can say
                # what it is running without a separate round trip.
                seen = record_client_build(
                    query.get("build", [""])[0], current,
                    self.headers.get("User-Agent", ""))
                self._send_json(200, {
                    "csrfToken": self.server.csrf_token,
                    "build": current,
                    "stale": seen not in {current, "unknown"},
                })
                return
            if path == "/pocket/api/research":
                if self.server.research is None:
                    raise ResearchError(503, "launchFailed")
                self._send_json(200, {"jobs": self.server.research.list_jobs()})
                return
            research_prefix = "/pocket/api/research/"
            if path.startswith(research_prefix):
                job_id = path[len(research_prefix) :]
                if self.server.research is None:
                    raise ResearchError(503, "launchFailed")
                self._send_json(200, {"job": self.server.research.get(job_id)})
                return
            if path == "/pocket/api/mail":
                self._send_json(200, self.server.mail.list_threads())
                return
            if path == "/pocket/api/mail/hidden":
                self._send_json(200, self.server.mail.list_hidden_threads())
                return
            if path == "/pocket/api/mail/draft":
                thread_id = query.get("threadId", [""])[0]
                if not thread_id:
                    self._send_json(400, {"error": "threadId is required"})
                    return
                self._send_json(200, self.server.mail.draft_payload(thread_id))
                return
            if path == "/pocket/api/mail/jobs":
                thread_id = query.get("thread", [""])[0]
                if not thread_id:
                    self._send_json(400, {"error": "thread is required"})
                    return
                self._send_json(
                    200,
                    {"jobs": self.server.mail.list_for_thread(thread_id)},
                )
                return
            mail_prefix = "/pocket/api/mail/"
            if path.startswith(mail_prefix) and len(path) > len(mail_prefix):
                thread_id = path[len(mail_prefix) :]
                if "/" in thread_id:
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(
                    200,
                    self.server.mail.snapshot.thread_payload(thread_id),
                )
                return
            if path == "/pocket/api/reservations":
                session_id = query.get("session", [""])[0]
                if not session_id:
                    self._send_json(400, {"error": "session is required"})
                    return
                launch_kinds = self.server.launcher.launch_kinds_by_tab()
                try:
                    self.server.reservations.resolve_reservation_target(
                        session_id, self.server.bridge, launch_kinds)
                except BridgeError as exc:
                    # A seat the talk screen can open (a starting Claude seat,
                    # any Codex seat) has a list, even if it is empty. A 404
                    # here showed "reservations: HTTP 404" under every new seat.
                    try:
                        if exc.code != "sessionNotAllowed":
                            raise
                        resolve_terminal_tab(session_id, self.server.bridge)
                    except BridgeError:
                        self._send_json(404, {"error": "sessionNotAllowed"})
                        return
                reservations = self.server.reservations.list_for_session(session_id)
                self._send_json(200, {"reservations": reservations})
                return
            term_prefix = "/pocket/api/term/"
            if path.startswith(term_prefix) and len(path) > len(term_prefix):
                terminal_session_id = path[len(term_prefix) :]
                if "/" in terminal_session_id:
                    self._send_json(404, {"error": "sessionNotAllowed"})
                    return
                try:
                    payload = read_terminal_payload(
                        terminal_session_id,
                        self.server.bridge,
                        self.server.launcher.launch_kinds_by_tab(),
                    )
                except BridgeError as exc:
                    if exc.code != "sessionNotAllowed":
                        raise
                    self._send_json(404, {"error": "sessionNotAllowed"})
                    return
                records = self.server.reservations.list_for_session(terminal_session_id)
                if records:
                    payload["reservations"] = records
                self._send_json(200, payload)
                return
            ws_prefix = "/pocket/api/ws/"
            if path.startswith(ws_prefix) and len(path) > len(ws_prefix):
                workspace_id = path[len(ws_prefix) :]
                if "/" in workspace_id:
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(
                    200,
                    get_workspace_payload(
                        workspace_id,
                        self.server.cached_bridge,
                        self.server.launcher.launch_times_by_tab(),
                        self.server.launcher.launch_kinds_by_tab(),
                    ),
                )
                return
            talk_prefix = "/pocket/api/talk/"
            if path.startswith(talk_prefix) and path.endswith("/spec"):
                self._serve_talk_spec(path[len(talk_prefix):-len("/spec")], switch=False)
                return
            if path.startswith(talk_prefix) and path.endswith("/ask"):
                self._serve_talk_ask(path[len(talk_prefix):-len("/ask")])
                return
            if path.startswith(talk_prefix) and path.endswith("/wait"):
                self._serve_talk_wait(path[len(talk_prefix):-len("/wait")], query)
                return
            if path.startswith(talk_prefix) and len(path) > len(talk_prefix):
                session_id = path[len(talk_prefix) :]
                tab: dict[str, Any] | None = None
                talk_stage = "match"

                def talk_error(status: int, body: dict[str, Any], stage: str,
                               detail: str = "", retry: bool = False) -> None:
                    tab_id = tab.get("id") if tab is not None else None
                    terminal_id = tab.get("sessionId") if tab is not None else None
                    agent = tab_agent(tab) if tab is not None else None
                    pty_reason = tab.get("processStatusReason") if tab is not None else None
                    diagnostic = _redact_diagnostic(detail.splitlines()[0][:160]) if detail else "-"
                    _log_server_error(
                        f"talk_get status={status} seat={session_id} "
                        f"tab={tab_id or '-'} terminal={terminal_id or '-'} "
                        f"agent={agent if agent in TALK_AGENTS else '-'} "
                        f"stage={stage} reason={body.get('reason', body['error'])} "
                        f"pty={pty_reason or '-'} detail={diagnostic}"
                    )
                    self._send_json(status, body, {"Retry-After": "5"} if retry else None)

                try:
                    limit = max(
                        1,
                        min(
                            TRANSCRIPT_PAGE_LIMIT,
                            int(query.get("limit", [str(TRANSCRIPT_PAGE_LIMIT)])[0]),
                        ),
                    )
                except ValueError:
                    self._send_json(400, {"error": "invalid limit"})
                    return
                before_value = query.get("before", [None])[0]
                before = None
                if before_value is not None:
                    if not before_value.isascii() or not before_value.isdecimal():
                        self._send_json(400, {"error": "invalid before cursor"})
                        return
                    before = int(before_value)
                # ?after=<cursor>: only what came after the line the phone
                # already holds, oldest first, with hasMore. Without it the
                # answer is the newest page exactly as before.
                after_value = query.get("after", [None])[0]
                after = None
                if after_value is not None:
                    if not after_value.isascii() or not after_value.isdecimal():
                        self._send_json(400, {"error": "invalid after cursor"})
                        return
                    after = int(after_value)
                launch_kinds = self.server.launcher.launch_kinds_by_tab()
                if not SESSION_ID_RE.fullmatch(session_id):
                    talk_error(404, {"error": "sessionNotAllowed"}, "match")
                    return
                talk_stage = "listing"
                try:
                    listing = self.server.bridge("panes", "--all")
                except BridgeError as exc:
                    talk_error(503, {"error": "bridgeUnavailable", "reason": "listingUnavailable"},
                               "listing", exc.diagnostic or exc.detail, retry=True)
                    return
                talk_stage = "match"
                tab = _matching_tab(listing, session_id)
                codex_id = None
                if tab is None:
                    # A Codex seat has no Claude session id; the talk id for
                    # it is its terminal session id, as /term/{id} names it.
                    tab = resolve_terminal_talk_tab(session_id, listing, launch_kinds)
                    if tab is None:
                        talk_error(404, {"error": "sessionNotAllowed"}, "match")
                        return
                    if tab_agent(tab, launch_kinds) == "codex":
                        codex_id = _codex_named(tab, self.server.bridge).get("agentSessionId")
                pane = _owning_pane(listing, tab)
                talk_stage = "transcript"
                agent = tab_agent(tab, launch_kinds)
                agy_fields = {}
                try:
                    if agent == "agy":
                        observed = _agy_screen_view(tab, self.server.bridge, check_draft=True)
                        binding = _agy_binding(tab, self.server.bridge)
                        record = _agy_summary(binding.conversation)
                        agy_fields = {**_agy_tab_fields(observed), **binding.fields(),
                                      "sessionStatus": _agy_status(observed, record),
                                      "activity": _agy_activity(record, observed)}
                        try:
                            agy_path = _agy_record(binding.conversation)
                            page = agy_transcript.page(agy_path, limit=limit,
                                                       before=before if after is None else None, after=after,
                                                       work_dir=self.server.state_dir)
                        except agy_transcript.RecordError as exc:
                            agy_fields["reason"] = exc.reason
                            page = None
                            if exc.reason == "agyConversationChanged":
                                try:
                                    page = agy_transcript.page(agy_path, limit=limit, work_dir=self.server.state_dir)
                                except agy_transcript.RecordError as retry:
                                    agy_fields["reason"] = retry.reason
                    elif agent == "codex":
                        page = (codex_transcript_page_after(codex_id, after, limit) if after is not None
                                else codex_transcript_page(codex_id, limit=limit, before=before))
                    else:
                        page = (transcript_page_after(session_id, after, limit) if after is not None
                                else transcript_page(session_id, limit=limit, before=before))
                except ValueError:
                    self._send_json(400, {"error": "invalid before cursor" if after is None else "invalid after cursor"})
                    return
                observed_tab = _talk_observation(tab, self.server.bridge)
                response = {
                    "title": resolve_talk_title(tab, session_id),
                    "activity": (_unknown_activity() if agent in TERMINAL_TALK_AGENTS
                                 else transcript_activity(session_id, now=datetime.now(timezone.utc))),
                    "agent": agent,
                    "appKind": tab_app_kind(tab, launch_kinds),
                    "status": _tab_status(observed_tab),
                    **_observation_fields(observed_tab),
                    "terminalSessionId": tab.get("sessionId"),
                    "canSend": True,
                    **agy_fields,
                }
                seat = _seat_of(observed_tab)
                if seat is not None:
                    response.update(status=_tab_status(observed_tab), **_observation_fields(observed_tab))
                    response["activity"] = _seat_activity(response["activity"], seat)
                if seat is not None and limit > 1:  # one line is a look at the input box, which repaints nothing
                    self._give_seat(session_id, _seat_news(seat))
                if response["appKind"] in SPEC_SWITCH_KINDS:
                    # GET and POST /talk/{id}/spec answer for this seat. The phone switches a
                    # Claude Code seat with /model and /effort, as it did before this existed.
                    response["specSwitch"] = True
                # Use the recorded seat launch, never the time a phone opened it.
                tab_id = tab.get("id")
                launched_at = (self.server.launcher.launch_times_by_tab().get(tab_id)
                               if isinstance(tab_id, str) else None)
                if _parse_timestamp(launched_at) is not None:
                    response["startedAt"] = launched_at
                if codex_id is not None:
                    response["agentSessionId"] = codex_id
                if pane is not None:
                    # The close control on the talk screen lives on this. A
                    # server without it hands the phone no pane, and the
                    # phone then offers nothing it could not carry out.
                    response["pane"] = talk_pane_view(pane, launch_kinds)
                    if agent == "agy":
                        response["pane"].update(_agy_tab_fields(observed))
                if page is None:
                    talk_stage = "terminal_read"
                    not_yet = _not_started_yet(tab, launched_at)
                    ended_body = {
                        "error": "seatEnded", "reason": "noTranscriptNoScreen",
                        "message": "\u3053\u306e\u5e2d\u306f\u7d42\u4e86\u3057\u3066\u3044\u3066\u3001\u4f1a\u8a71\u306e\u8a18\u9332\u3082\u753b\u9762\u3082\u6b8b\u3063\u3066\u3044\u307e\u305b\u3093\u3002",
                        "title": response["title"], "agent": response["agent"],
                    }
                    blank = {"terminalSessionId": tab.get("sessionId"), "lines": []}
                    if tab.get("processStatusReason") == "no_live_pty_session" and not not_yet:
                        talk_error(410, ended_body, "terminal_read")
                        return
                    try:
                        terminal = (blank if tab.get("processStatusReason") == "no_live_pty_session"
                                    else read_tab_terminal_payload(tab, self.server.bridge))
                    except BridgeError as exc:
                        if exc.detail == "terminalBufferMissing" and not_yet:
                            terminal = blank
                        else:
                            _log_server_error(f"bridge_api {exc.detail}")
                            if exc.detail == "terminalBufferMissing":
                                talk_error(410, ended_body, "terminal_read", exc.diagnostic or exc.detail)
                            else:
                                reason = exc.detail if exc.detail in {
                                    "bridgeBusy", "bridgeTimeout", "terminalReadUnavailable",
                                } else "terminalReadFailed"
                                talk_error(503, {"error": "bridgeUnavailable", "reason": reason},
                                           "terminal_read", exc.diagnostic or exc.detail, retry=True)
                            return
                    response.update(
                        {
                            "events": [],
                            "source": "terminal",
                            "nextBefore": None,
                            "atStart": True,
                            **terminal,
                        }
                    )
                    if limit > 1:
                        self._screen_shown(session_id, tab.get("sessionId"), seat)
                    footer = self.server.seat_spec.codex_screen_status(terminal["lines"]) if agent == "codex" else None
                    if footer:
                        response["sessionStatus"] = footer
                else:
                    response.update(
                        {
                            "events": page["events"],
                            "source": "transcript",
                            "nextBefore": page["nextBefore"],
                            "atStart": page["atStart"],
                        }
                    )
                    if agent == "agy":
                        response["unknownStepTypes"] = page["unknownStepTypes"]
                    else:
                        response["sessionStatus"] = (
                            codex_session_status(codex_id) if agent == "codex" else
                            transcript_session_status(session_id, since=_run_started(tab, response["appKind"])))
                    if after is not None:
                        response["hasMore"] = bool(page.get("hasMore"))
                if seat is None and agent == "codex" and response.get("status") in {"working", "unobserved"}:
                    # mycmux calls a Codex seat working whenever codex is the
                    # foreground process, so an idle seat read "Codex is thinking".
                    # The rollout's turn records, or the empty prompt on a
                    # seat that has none yet, say whether a turn is running.
                    state = codex_rollout_state(codex_id) if codex_id is not None else None
                    ready = (_codex_turn_over(state, tab) if state is not None
                             else response.get("source") == "terminal"
                             and codex_screen_is_ready(response.get("lines")))
                    if ready:
                        response.update(status="idle", uiState="idle")
                if (seat is None and agent == "claude" and response.get("source") == "terminal"
                        and response.get("status") in {"working", "unobserved"}):
                    # Before its first turn a Claude seat has no transcript and no
                    # Stop hook has told mycmux it is idle, so mycmux calls the
                    # live process working (seen 2026-12-11 on a new seat). An
                    # empty prompt with no busy marker or question says it waits.
                    screen = {"sessionId": "screen", "lines": response.get("lines")}
                    if claude_screen_seat_state(screen, "screen") == "idle":
                        response.update(status="idle", uiState="idle")
                self._send_json(200, response)
                return
            if path.startswith("/pocket/api/pad/"):
                self._serve_pad_get(path, query)
                return
            self._send_json(404, {"error": "not found"})
        except (FileAccessError, skill_files.SkillFilesError) as exc:
            self._send_json(exc.status, {"error": exc.code, **exc.details})
        except LaunchError as exc:
            self._send_json(exc.status, {"error": exc.code})
        except BridgeError as exc:
            _log_server_error(f"bridge_api {exc.detail}")
            if "talk_error" in locals():
                reason = exc.detail if exc.detail in {
                    "bridgeBusy", "bridgeTimeout", "terminalReadUnavailable",
                } else "terminalReadFailed"
                talk_error(503, {"error": "bridgeUnavailable", "reason": reason},
                           talk_stage, exc.diagnostic or exc.detail, retry=True)
            else:
                self._send_json(503, {"error": "bridgeUnavailable"})
        except MailError as exc:
            self._send_json(
                exc.status,
                {"error": exc.reason, "checkFindings": exc.check_findings},
            )
        except ResearchError as exc:
            self._send_json(exc.status, {"error": exc.code})
        except Exception as exc:
            if _client_gone(exc):
                self._access_status = 499
                self.close_connection = True
                return
            # A 500 used to leave nothing behind: the phone saw "internal error"
            # and the log said no more than the access line. The route and the
            # last frames go to the error log so the next one can be read
            # (2026-09-19: talk waits were answering 500 with no trace at all).
            _log_server_error("api_unhandled %s %s" % (
                access_route(path), " | ".join(traceback.format_exc().strip().splitlines()[-3:])))
            if "talk_error" in locals():
                talk_error(500, {"error": "internal error"}, talk_stage, type(exc).__name__)
            else:
                self._send_json(500, {"error": "internal error"})

    def _send_raw_http(self, status: int, reason: str) -> None:
        self.wfile.write(
            (
                f"HTTP/1.1 {status} {reason}\r\n"
                "Connection: close\r\n"
                "Content-Length: 0\r\n"
                "\r\n"
            ).encode("ascii")
        )
        self.wfile.flush()
        self.close_connection = True

    def _send_pad_exception(self, exc: BaseException) -> None:
        if isinstance(exc, pad_service.PadProtocolUpgradeRequired):
            self._send_json(400, {"error": "padProtocolUpgradeRequired"})
            return
        if isinstance(exc, pad_service.PadSequenceExceeded):
            self._send_json(400, {"error": "padSequenceExceeded"})
            return
        if isinstance(exc, pad_service.PairingLocked):
            self._send_json(429, {"error": "padPairLocked"})
            return
        if isinstance(exc, pad_service.PairingBusy):
            self._send_json(429, {"error": "padPairBusy"})
            return
        if isinstance(exc, pad_service.PadDisarmed):
            self._send_json(409, {"error": "padDisarmed"})
            return
        if isinstance(exc, pad_service.PadRateLimited):
            self._send_json(429, {"error": "padRateLimited"})
            return
        if isinstance(exc, InjectorUnavailable):
            self._send_json(503, {"error": "padUnavailable"})
            return
        if isinstance(exc, pad_service.PadGenerationExhausted):
            self._send_json(503, {"error": "padGenerationExhausted"})
            return
        if isinstance(exc, ValueError):
            self._send_json(400, {"error": "padCommandInvalid"})
            return
        raise exc

    FAULT_MAX_BODY = 4096

    def _serve_fault_report(self) -> None:
        """What went wrong on the phone, in one line someone can read later."""
        if not self._origin_allowed(self.headers.get("Origin")):
            self._send_json(403, {"error": "originDenied"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > self.FAULT_MAX_BODY:
            self._send_json(400, {"error": "faultTooLarge"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "faultInvalid"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "faultInvalid"})
            return
        record_fault(payload, build_id(), self.headers.get("User-Agent", ""))
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _authorize_pad_csrf(self) -> bool:
        if not self._origin_allowed(self.headers.get("Origin")):
            self._send_json(403, {"error": "originDenied"})
            return False
        token = self.headers.get(CSRF_HEADER)
        if not isinstance(token, str) or not secrets.compare_digest(
            token,
            self.server.csrf_token,
        ):
            self._send_json(403, {"error": "csrfDenied"})
            return False
        return True

    def _pad_ws_send(self, opcode: int, payload: bytes) -> None:
        self.wfile.write(ws_frame.encode_frame(opcode, payload))
        self.wfile.flush()

    def _pad_ws_send_json(self, value: dict[str, Any]) -> None:
        self._pad_ws_send(
            0x1,
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )

    def _pad_ws_close(self, code: int) -> None:
        try:
            self._pad_ws_send(0x8, code.to_bytes(2, "big"))
        except OSError:
            return

    @staticmethod
    def _is_socket_timeout(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        if isinstance(exc, OSError):
            winerror = getattr(exc, "winerror", None)
            return exc.errno in (
                errno.ETIMEDOUT,
                errno.EWOULDBLOCK,
                errno.EAGAIN,
            ) or winerror in (10035, 10060)
        return False

    def _serve_pad_get(self, path: str, query: dict[str, list[str]]) -> None:
        pad = getattr(self.server, "pad", None)
        if pad is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            if path == "/pocket/api/pad/state":
                device_id = pad.verify_token(self.headers.get(PAD_TOKEN_HEADER) or "")
                if device_id is None:
                    self._send_json(403, {"error": "padTokenDenied"})
                    return
                payload = pad.state(device_id)
                snapshot = pad.foreground_snapshot(device_id)
                payload["fg"] = snapshot.get("fg")
                payload["mon"] = snapshot.get("mon")
                self._send_json(200, payload)
                return
            if path == "/pocket/api/pad/monitors":
                self._send_json(200, {"monitors": pad.state().get("monitors", [])})
                return
            if path == "/pocket/api/pad/pair/status":
                nonce = query.get("nonce", [""])[0]
                self._send_json(200, pad.pairing_status(nonce))
                return
            if path == "/pocket/api/pad/devices":
                if not self._authorize_pad_csrf():
                    return
                self._send_json(200, {"devices": pad.list_devices()})
                return
            self._send_json(404, {"error": "not found"})
        except (
            pad_service.PadSequenceExceeded,
            pad_service.PairingLocked,
            pad_service.PairingBusy,
            pad_service.PadDisarmed,
            pad_service.PadRateLimited,
            pad_service.PadGenerationExhausted,
            InjectorUnavailable,
            ValueError,
        ) as exc:
            self._send_pad_exception(exc)

    def _serve_pad_post(self, path: str) -> None:
        pad = getattr(self.server, "pad", None)
        if pad is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        try:
            if path == "/pocket/api/pad/pair/start":
                result = pad.request_pairing(payload.get("label", ""))
                self._send_json(202, result)
                return
            device_id = pad.verify_token(self.headers.get(PAD_TOKEN_HEADER) or "")
            if device_id is None:
                self._send_json(403, {"error": "padTokenDenied"})
                return
            if path == "/pocket/api/pad/arm":
                if set(payload) - {"takeover"} or (
                    "takeover" in payload and not isinstance(payload["takeover"], bool)
                ):
                    raise ValueError("pad arm fields are invalid")
                self._send_json(
                    200, pad.arm(device_id, takeover=payload.get("takeover", False))
                )
                return
            if path == "/pocket/api/pad/disarm":
                self._send_json(200, pad.disarm(device_id))
                return
            if path == "/pocket/api/pad/input":
                self._send_json(200, pad.dispatch(device_id, payload))
                return
            self._send_json(404, {"error": "not found"})
        except (
            pad_service.PadSequenceExceeded,
            pad_service.PairingLocked,
            pad_service.PairingBusy,
            pad_service.PadDisarmed,
            pad_service.PadRateLimited,
            pad_service.PadGenerationExhausted,
            InjectorUnavailable,
            ValueError,
        ) as exc:
            self._send_pad_exception(exc)

    def _serve_pad_delete(self, path: str) -> None:
        pad = getattr(self.server, "pad", None)
        if pad is None:
            self._send_json(404, {"error": "not found"})
            return
        prefix = "/pocket/api/pad/devices/"
        if not path.startswith(prefix) or path == prefix or "/" in path[len(prefix) :]:
            self._send_json(404, {"error": "not found"})
            return
        device_id = path[len(prefix) :]
        try:
            revoked = pad.revoke_device(device_id)
        except (
            pad_service.PadSequenceExceeded,
            pad_service.PairingLocked,
            pad_service.PairingBusy,
            pad_service.PadDisarmed,
            pad_service.PadRateLimited,
            InjectorUnavailable,
            ValueError,
        ) as exc:
            self._send_pad_exception(exc)
            return
        if not revoked:
            self._send_json(404, {"error": "not found"})
            return
        self._send_json(200, {"revoked": True})

    def _serve_pad_socket(self) -> None:
        pad = getattr(self.server, "pad", None)
        if pad is None:
            self._send_json(404, {"error": "not found"})
            return
        if not self._origin_allowed(self.headers.get("Origin")):
            self._send_raw_http(403, "Forbidden")
            return
        protocols = ws_frame.parse_subprotocols(
            self.headers.get("Sec-WebSocket-Protocol") or ""
        )
        if len(protocols) < 2 or protocols[0] != "pocket-pad":
            self._send_raw_http(403, "Forbidden")
            return
        device_id = pad.verify_token(protocols[1])
        if device_id is None:
            self._send_raw_http(403, "Forbidden")
            return
        if not self.server._pad_slots.acquire(blocking=False):
            self._send_raw_http(503, "Service Unavailable")
            return
        acquired = True
        key = self.headers.get("Sec-WebSocket-Key")
        try:
            accept = ws_frame.accept_key(key or "")
        except (TypeError, ValueError):
            acquired = False
            self.server._pad_slots.release()
            self._send_raw_http(403, "Forbidden")
            return
        try:
            self.wfile.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "Sec-WebSocket-Protocol: pocket-pad\r\n"
                    "\r\n"
                ).encode("ascii")
            )
            self.wfile.flush()
        except OSError:
            acquired = False
            self.server._pad_slots.release()
            self.close_connection = True
            return
        self.close_connection = True
        wait = min(PAD_STATUS_INTERVAL_SECONDS, PAD_SOCKET_READ_TIMEOUT)
        opened = False
        try:
            self.connection.settimeout(wait)
            leftover = b""
            peek = getattr(self.rfile, "peek", None)
            if callable(peek):
                try:
                    pending = peek()
                    if pending:
                        leftover = self.rfile.read(len(pending))
                except Exception:
                    leftover = b""
            pad.connection_opened(device_id)
            opened = True
            hello = pad.state(device_id)
            hello["t"] = "hello"
            self._pad_ws_send_json(hello)
            reader = ws_frame.FrameReader(_RecvReader(self.connection, leftover))
            started = time.monotonic()
            last_rx = started
            ping_since: float | None = None
            last_status = 0.0
            while True:
                now = time.monotonic()
                if now - started > PAD_SOCKET_MAX_SECONDS:
                    break
                if ping_since is not None and now - ping_since > PAD_PONG_DEADLINE:
                    break
                if now - last_status >= PAD_STATUS_INTERVAL_SECONDS:
                    snapshot = pad.foreground_snapshot(device_id)
                    self._pad_ws_send_json(
                        {
                            "t": "s",
                            "mon": snapshot.get("mon"),
                            "fg": snapshot.get("fg"),
                            "armed": snapshot.get("armed"),
                            "generation": snapshot.get("generation"),
                        }
                    )
                    last_status = now
                try:
                    opcode, payload = reader.read_message()
                except Exception as exc:
                    if self._is_socket_timeout(exc):
                        now = time.monotonic()
                        if now - last_rx >= PAD_SOCKET_READ_TIMEOUT:
                            self._pad_ws_send(0x9, b"")
                            if ping_since is None:
                                ping_since = now
                        continue
                    if isinstance(exc, ws_frame.WsProtocolError):
                        self._pad_ws_close(exc.close_code)
                        break
                    if isinstance(exc, (ConnectionError, OSError, ValueError)):
                        break
                    raise
                last_rx = time.monotonic()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    self._pad_ws_send(0xA, payload)
                    continue
                if opcode == 0xA:
                    ping_since = None
                    continue
                if opcode != 0x1:
                    continue
                try:
                    command = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    self._pad_ws_close(1007)
                    break
                if not isinstance(command, dict):
                    self._pad_ws_close(1007)
                    break
                try:
                    result = pad.dispatch(device_id, command)
                except pad_service.PadProtocolUpgradeRequired:
                    self._pad_ws_send_json(
                        {"t": "err", "code": "padProtocolUpgradeRequired"}
                    )
                    continue
                except pad_service.PadSequenceExceeded:
                    self._pad_ws_send_json({"t": "err", "code": "padSequenceExceeded"})
                    continue
                except pad_service.PadRateLimited:
                    self._pad_ws_close(1008)
                    break
                except pad_service.PadDisarmed:
                    self._pad_ws_close(1008)
                    break
                except ValueError:
                    self._pad_ws_send_json({"t": "err", "code": "padCommandInvalid"})
                    continue
                except InjectorUnavailable:
                    self._pad_ws_close(1011)
                    break
                if isinstance(result, dict) and result.get("blocked"):
                    self._pad_ws_send_json({"t": "blocked"})
                elif isinstance(result, dict) and result.get("t"):
                    self._pad_ws_send_json(result)
                elif isinstance(result, dict) and result.get("dropped"):
                    self._pad_ws_send_json(
                        {"t": "stale", "reason": result.get("reason")}
                    )
        except (OSError, Exception):
            pass
        finally:
            try:
                if opened:
                    try:
                        pad.connection_closed(device_id)
                    except Exception:
                        pass
                if acquired:
                    acquired = False
                    self.server._pad_slots.release()
            finally:
                try:
                    self.connection.close()
                except OSError:
                    pass

    def _read_json_body(self) -> dict[str, Any]:
        self.connection.settimeout(HTTP_BODY_TIMEOUT_SECONDS)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid content length") from exc
        if not 1 <= length <= 65536:
            raise ValueError("invalid request body length")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        self._observe_send_payload(payload)
        return payload

    def _read_upload_json_body(self) -> dict[str, Any]:
        self.connection.settimeout(HTTP_BODY_TIMEOUT_SECONDS)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid content length") from exc
        if length > MAX_UPLOAD_BODY_BYTES:
            raise upload_service.UploadError(413, "tooLarge")
        if length < 1:
            raise ValueError("invalid request body length")
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        self._observe_send_payload(payload)
        return payload

    def _authorize_mutation(self, *, video_stream: bool = False) -> bool:
        if not self._origin_allowed(self.headers.get("Origin")):
            self._send_json(403, {"error": "originDenied"})
            return False
        content_type = self.headers.get_content_type().lower()
        accepted = content_type in upload_service.VIDEO_CONTENT_TYPES if video_stream else content_type == "application/json"
        if not accepted:
            self._send_json(415, {"error": "videoRequired" if video_stream else "jsonRequired"})
            return False
        token = self.headers.get(CSRF_HEADER)
        if not isinstance(token, str) or not secrets.compare_digest(
            token,
            self.server.csrf_token,
        ):
            self._send_json(403, {"error": "csrfDenied"})
            return False
        return True

    def _serve_pair(self, query: dict[str, list[str]]) -> None:
        # ``m`` is read and ignored: mycmux always fills it with this machine's
        # own host name, the phone never displays it, and honouring it let one
        # page show one PC's name above another PC's links.
        del query
        machine = tailscale_machine(self._identity_status)
        origin = public_origin_for(machine)
        if origin is None:
            # No Tailscale name yet, and the fallback would name a different
            # machine. The QR path still works; this one waits.
            self._send_json(503, {"error": "publicOriginUnknown"})
            return
        name = machine["name"]
        base = origin.rstrip("/") + "/pocket/"
        app_link = "pocketios://pair?u=" + quote(base, safe="") + "&m=" + quote(name, safe="")
        values = {"MACHINE": name, "BASE": base, "APP_LINK": app_link}
        try:
            template = (WEB_ROOT / "pair.html").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            self.send_error(404)
            return
        # One pass: a name containing a template marker stays literal data.
        page = re.sub(
            r"\{\{(MACHINE|BASE|APP_LINK)\}\}",
            lambda match: html.escape(values[match[1]], quote=True), template,
        )
        self._send_static_payload(
            page.encode("utf-8"), "text/html; charset=utf-8", "no-store"
        )

    def _serve_static(self, path: str) -> None:
        if path == "/pocket":
            self.send_response(308)
            self.send_header("Location", "/pocket/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not path.startswith("/pocket/"):
            self.send_error(404)
            return
        relative = path[len("/pocket/") :] or "index.html"
        if "\\" in relative or "\x00" in relative:
            self.send_error(404)
            return
        try:
            target = (WEB_ROOT / relative).resolve()
            target.relative_to(WEB_ROOT)
        except (OSError, ValueError):
            self.send_error(404)
            return
        if not target.is_file():
            self.send_error(404)
            return
        try:
            payload = target.read_bytes()
        except OSError:
            self.send_error(404)
            return
        content_type = STATIC_MIME_TYPES.get(target.suffix.lower()) or (
            mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        )
        if target.suffix in {".html", ".js", ".css", ".json"}:
            content_type += "; charset=utf-8"
        current = build_id()
        if relative in {"", "index.html"}:
            payload = stamp_build(payload, current)
        elif relative == "sw.js":
            payload = stamp_worker(payload, current)
        cache_control = (
            "no-cache"
            if relative == "sw.js"
            else "max-age=300, stale-while-revalidate=86400"
        )
        self._send_static_payload(payload, content_type, cache_control)

    def _send_static_payload(self, payload: bytes, content_type: str, cache_control: str) -> None:
        self.send_response(200)
        self.send_header("X-Pocket-Build", build_id())
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        body, encoding = self._encode_body(payload, content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


    def _send_desk_image(self, status: int, payload: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        self.send_header("X-Pocket-Build", build_id())
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)


    # Nothing was compressed. A first load was 828 KB over the wire - 268 KB of
    # app.js, 101 KB of style.css, and JSON printed with an indent - which is
    # 4.4 seconds of download on poor mobile data before the app can do
    # anything. Over Tailscale from a phone that is the whole first impression.
    GZIP_MIN_BYTES = 900
    GZIP_TYPES = ("text/", "application/json", "application/javascript",
                  "image/svg+xml")

    def _encode_body(self, payload: bytes, content_type: str) -> tuple[bytes, str | None]:
        if len(payload) < self.GZIP_MIN_BYTES:
            return payload, None
        if not content_type.startswith(self.GZIP_TYPES):
            return payload, None
        accepted = self.headers.get("Accept-Encoding", "")
        if not any(part.strip().split(";")[0] == "gzip" for part in accepted.split(",")):
            return payload, None
        squeezed = gzip.compress(payload, 6)
        # A body that does not shrink is sent as it is, so nothing pays for the
        # header and the decompression to save nothing.
        if len(squeezed) >= len(payload):
            return payload, None
        return squeezed, "gzip"

    def _serve_hermes(self, operation: Callable[[], Any]) -> None:
        """Answer a harness-room call, with the upstream's own failure code.

        The phone renders the code, so a refusal has to stay a refusal: a
        session outside the home chat must not read as an empty room, and an
        unconfigured machine must not read as a missing feature.
        """
        try:
            self._send_json(200, operation())
        except hermes_bridge.HermesError as exc:
            self._send_json(exc.status, {"error": exc.code})
        except Exception as exc:
            _log_server_error(f"hermes {type(exc).__name__}")
            self._send_json(500, {"error": "hermesFailed"})

    def _send_json_tagged(self, payload: dict[str, Any]) -> None:
        """A list with an ETag; a caller that already holds it gets a 304."""
        etag = payload_etag(payload)
        headers = getattr(self, "headers", None)
        conditional = headers.get("If-None-Match") if headers is not None else None
        if etag_matches(conditional, etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(200, payload, {"ETag": etag})

    def _send_json(self, status: int, value: Any, extra_headers: dict[str, str] | None = None) -> None:
        record = getattr(self, "_send_observation", None)
        if record is not None:
            record["status"] = status
            if record.get("route") == "/pocket/api/talk/*/send" and isinstance(value, dict):
                seat = value.get("seat")
                if seat in {"idle", "working", "busy"}:
                    record["seat"] = seat
                reserve_reason = value.get("reason") if value.get("result") == "reserved" else None
                if reserve_reason in {"seatNotRunning", "questionOpen", "seatBusy",
                                      "statusUnreadable", "bridgeUnavailable"}:
                    record["reserveReason"] = reserve_reason
            outcome = value.get("result") if isinstance(value, dict) else None
            reason = value.get("error", value.get("reason", "")) if isinstance(value, dict) else ""
            outcome = outcome if isinstance(outcome, str) else None
            reason = reason if isinstance(reason, str) else ""
            if record.get("route") == ASK_ROUTE:
                # Controlled codes only: the answer and the question stay out.
                if status < 400:
                    record["result"] = outcome if outcome in {"delivered", "advanced"} else "rejected"
                else:
                    record["result"] = reason if reason in ASK_LOG_CODES else (
                        "notFound" if reason == "not found" else "rejected")
            elif status < 400 and outcome != "failed":
                record["result"] = outcome if outcome in {"delivered", "reserved"} else "delivered"
            else:
                # Human error details may contain data. Write only known static shapes.
                reason_codes = {
                    "text must be a string": "invalidText", "invalid JSON body": "invalidJson",
                    "invalid request body length": "invalidLength", "invalid content length": "invalidLength",
                    "JSON body must be an object": "invalidJson", "not found": "notFound",
                    "enter delivery was not confirmed": "enterUnconfirmed",
                    "current input line was not identified": "promptUnidentified",
                    "sent text remains in the input prompt": "textRemains",
                    "delivery failed": "deliveryFailed", "target is not idle": "targetBusy",
                }
                allowed = {"notAllowed", "originDenied", "csrfDenied", "jsonRequired", "sessionNotAllowed", "sendUnavailableShell",
                           "bridgeUnavailable", "termRateLimited", "termNotReady", "codexRolloutUnavailable",
                           "codexDeliveryUnconfirmed", "tooLarge", "unsupportedType",
                           "invalidBase64", "launchFailed", "featureUnavailable"}
                record["result"] = reason if reason in allowed else reason_codes.get(reason, "rejected")
                if isinstance(reason, str) and reason.startswith("text length must be between"):
                    record["result"] = "textLength"
                if isinstance(reason, str) and "reservation" in reason and "exceeded" in reason:
                    record["result"] = "reservationQuota"
            record["durationMs"] = round((time.monotonic() - self._send_started) * 1000, 2)
            record_send_attempt(record)
            self._send_observation = None
        payload = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, header_value in (extra_headers or {}).items():
            self.send_header(name, header_value)
        body, encoding = self._encode_body(payload, "application/json")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError as exc:
            if _client_gone(exc):
                self._access_status = 499
                self.close_connection = True
            raise

    def _send_file(self, target: Path, payload: bytes) -> None:
        content_type = file_content_type(target)
        base_content_type = content_type
        if content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        disposition = (
            "attachment" if base_content_type in ACTIVE_CONTENT_MIME_TYPES else "inline"
        )
        self.send_header("Content-Disposition", disposition)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if base_content_type in ACTIVE_CONTENT_MIME_TYPES:
            self.send_header(
                "Content-Security-Policy",
                "sandbox; default-src 'none'; connect-src 'none'; "
                "form-action 'none'; frame-ancestors 'none'",
            )
        body, encoding = self._encode_body(payload, content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def make_server(
    port: int = 8994,
    bridge_runner: Callable[..., Any] = run_bridge,
    state_path: Path = RESERVATION_PATH,
    mail_snapshot_path: Path = MAIL_SNAPSHOT,
    mail_jobs_path: Path = MAIL_JOBS_PATH,
    mail_hidden_path: Path | None = None,
    mail_sends_path: Path | None = None,
    launches_path: Path = LAUNCHES_PATH,
    research_jobs_path: Path | None = None,
    research_runner: Callable[..., subprocess.CompletedProcess[str]] = _run_hidden,
    mail_processor: Callable[
        [dict[str, Any], str, Callable[[str], None]], Any
    ] = process_mail_draft,
    mail_revise_processor: Callable[
        [dict[str, Any], str, str, Callable[[str], None]], Any
    ] | None = None,
    pad_enabled: bool = False,
    pad_state_dir: Path | None = None,
    pad: Any = None,
    features: dict[str, bool] | None = None,
    pair_state_dir: Path | None = None,
    tailscale_status: TailscaleStatusCache | None = None,
) -> PocketHTTPServer:
    effective_features = public_features(features)
    reservations = ReservationService(state_path=state_path, bridge=bridge_runner)
    if mail_jobs_path != MAIL_JOBS_PATH:
        if mail_hidden_path is None:
            mail_hidden_path = mail_jobs_path.with_name(
                mail_jobs_path.stem + "-hidden.json"
            )
        if mail_sends_path is None:
            mail_sends_path = mail_jobs_path.with_name(
                mail_jobs_path.stem + "-sends.json"
            )
    try:
        mail = MailJobService(
            snapshot=MailSnapshotStore(mail_snapshot_path),
            state_path=mail_jobs_path,
            hidden_path=mail_hidden_path,
            sends_path=mail_sends_path,
            processor=mail_processor,
            revise_processor=mail_revise_processor,
        ) if effective_features.get("mail", False) else None
    except BaseException:
        reservations.stop()
        raise
    if research_jobs_path is None:
        research_stem = state_path.stem
        research_stem = (
            research_stem.replace("reservations", "research-jobs")
            if "reservations" in research_stem
            else research_stem + "-research-jobs"
        )
        research_jobs_path = (
            RESEARCH_JOBS_PATH
            if state_path == RESERVATION_PATH
            else state_path.with_name(research_stem + ".json")
        )
    try:
        research = ResearchJobService(
            state_path=research_jobs_path,
            runner=research_runner,
            bridge=_run_bridge_cli if bridge_runner is run_bridge else bridge_runner,
        ) if effective_features.get("research", False) else None
    except BaseException:
        reservations.stop()
        if mail is not None:
            mail.stop()
        raise
    try:
        return PocketHTTPServer(
            ("127.0.0.1", port),
            PocketHandler,
            reservation_service=reservations,
            mail_service=mail,
            research_service=research,
            launch_service=LaunchService(
                bridge=bridge_runner,
                state_path=launches_path,
            ),
            pad_enabled=pad_enabled,
            pad_state_dir=pad_state_dir,
            pad=pad,
            features=effective_features,
            pair_state_dir=pair_state_dir,
            tailscale_status=tailscale_status,
        )
    except BaseException:
        reservations.stop()
        if mail is not None:
            mail.stop()
        if research is not None:
            research.stop()
        raise


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Serve the Pocket mycmux PWA")
    parser.add_argument("--port", type=int, default=8994)
    parser.add_argument("--pad", action="store_true")
    # Declared so that --help and argument validation know it; the value itself
    # was read by resolve_state_dir() before this module finished importing.
    parser.add_argument("--state-dir", default=None,
                        help="folder for _state (default: beside this file)")
    return parser


def main() -> None:
    args = argument_parser().parse_args()
    prime_codex_transcript_index()
    TAILSCALE_STATUS.start()
    # The running server is the one that must respect what this machine can
    # actually do; a feature whose helpers are missing is closed here.
    httpd = make_server(
        args.port, pad_enabled=args.pad, features=MACHINE["features"]
    )
    shelf = getattr(httpd, "skill_shelf", None)
    if shelf is not None:
        shelf.start()
    seats = getattr(httpd, "seat_spec", None)
    if seats is not None:
        seats.agy_list.text(wait=False)  # read behind the start, so that the first launch menu has it
    try:
        if os.name != "nt":
            # Leave delegated seats alive and shut down the local waiters.
            signal.signal(signal.SIGTERM, signal.default_int_handler)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
