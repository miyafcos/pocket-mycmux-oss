"""Read-only desktop snapshots. Terminal bodies live only in bounded memory."""
from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import math
import re
import socket
import struct
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from layout_compat import container_layout, placement_columns
from mycmux_socket import MycmuxSocket

SNAPSHOT_SECONDS = 1.0
CAPABILITY_SECONDS = 45.0
REFRESH_SECONDS = 5.0
REQUEST_SECONDS = 1.2
RESPONSE_RESERVE_SECONDS = 0.05
SOCKET_SECONDS = 0.15
READ_WAIT_SECONDS = 0.22
CAPTURE_SOCKET_SECONDS = 1.0
CAPTURE_WAIT_SECONDS = 1.2
CAPTURE_RATE = 6
CAPTURE_RESPONSE_BYTES = 8 * 1024 * 1024
CAPTURE_UNAVAILABLE_SECONDS = 60.0
IMAGE_LIMIT = 32
IMAGE_BYTES = 32 * 1024 * 1024
IMAGE_TARGET_SECONDS = 30.0
IMAGE_TARGET_LIMIT = 64
IMAGE_SIDE_LIMIT = 16384
IMAGE_PIXEL_LIMIT = 4096 * 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
READ_LIMIT = 8
TAB_LIMIT = 512
WORKSPACE_LIMIT = 32
SETTLE_MS = 2500
REV_RE = re.compile(r"[0-9a-fA-F]{16}\Z")
COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}\Z")
_VIEW_LOCK = threading.Lock()


class _Unavailable(Exception):
    """A fixed local failure; peer text must never reach HTTP error logging."""


class _CaptureUnsupported(_Unavailable):
    """Only the exact unavailable capture error uses this type."""


class _SingleFlight:
    """Share bounded daemon builds, including a deadline on followers' waits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[tuple, Future] = {}

    def run(self, key: tuple, operation: Callable[[], Any], deadline: float) -> Any:
        with self._lock:
            future = self._pending.get(key)
            if future is None:
                if time.monotonic() >= deadline or (
                    key[0] == "workspace" and sum(k[0] == "workspace" for k in self._pending) >= WORKSPACE_LIMIT
                ):
                    raise _Unavailable()
                future = Future()
                self._pending[key] = future
                leader = True
            else:
                leader = False
        if leader:
            def build() -> None:
                try:
                    value = operation()
                except Exception:
                    future.set_exception(_Unavailable())
                else:
                    future.set_result(value)
                finally:
                    with self._lock:
                        if self._pending.get(key) is future:
                            del self._pending[key]

            threading.Thread(target=build, name="pocket-desk-build", daemon=True).start()
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout:
            raise _Unavailable() from None


class _Reader:
    """At most one daemon IO job, even if a peer ignores socket timeouts."""

    def __init__(self, client: Any) -> None:
        # Never shorten the shared socket's timeout or change existing routes.
        self.client = (MycmuxSocket(runtime=client.runtime, timeout=SOCKET_SECONDS)
                       if type(client) is MycmuxSocket else client)
        self._lock = threading.Lock()
        self._pending: Future | None = None

    def request(self, command: str, args: dict[str, Any], deadline: float) -> Any:
        wait_until = min(deadline, time.monotonic() + READ_WAIT_SECONDS)
        while True:
            remaining = wait_until - time.monotonic()
            if remaining <= 0 or self.client is None:
                raise _Unavailable()
            with self._lock:
                pending = self._pending
                if pending is None or pending.done():
                    future: Future = Future()
                    self._pending = future
                    break
            # Other workspaces share the IO slot, never the result. A hung
            # peer still consumes just this slot and a bounded wait.
            try:
                pending.result(timeout=remaining)
            except FutureTimeout:
                raise _Unavailable() from None
            except _Unavailable:
                pass

        def read() -> None:
            try:
                result = self.client.request(command, args)
            except Exception:
                future.set_exception(_Unavailable())
            else:
                future.set_result(result)

        threading.Thread(target=read, name="pocket-desk-read", daemon=True).start()
        try:
            return future.result(timeout=max(0.0, wait_until - time.monotonic()))
        except FutureTimeout:
            raise _Unavailable() from None


class _CaptureSocket(MycmuxSocket):
    """Bound the entire capture response, including peers that drip bytes."""

    def request(self, cmd: str, args: dict[str, Any] | None = None) -> Any:
        payload: dict[str, Any] = {"cmd": cmd, "args": args or {}}
        token = self.token()
        if token is not None:
            payload["token"] = token
        line = (json.dumps(payload) + "\n").encode("utf-8")
        port = self.port()
        deadline = time.monotonic() + self.timeout
        response = bytearray()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=self.timeout) as conn:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _Unavailable()
                conn.settimeout(remaining)
                conn.sendall(line)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _Unavailable()
                    conn.settimeout(remaining)
                    chunk = conn.recv(min(65536, CAPTURE_RESPONSE_BYTES + 1 - len(response)))
                    fragment, newline, _ = chunk.partition(b"\n")
                    response.extend(fragment)
                    if len(response) + len(newline) > CAPTURE_RESPONSE_BYTES:
                        raise _Unavailable()
                    if newline or not chunk:
                        break
            # The shared decoder discards peer errors; retain only this fixed case.
            decoded = json.loads(bytes(response).decode("utf-8"))
            if not isinstance(decoded, dict):
                raise _Unavailable()
            if decoded.get("error") == "pane.capture unavailable":
                raise _CaptureUnsupported()
            if decoded.get("error") is not None:
                raise _Unavailable()
            return decoded.get("result")
        except _CaptureUnsupported:
            raise
        except Exception:
            raise _Unavailable() from None


class _Capturer:
    """One capture IO job and six starts per rolling second, apart from reads."""

    def __init__(self, client: Any) -> None:
        self.client = (_CaptureSocket(runtime=client.runtime, timeout=CAPTURE_SOCKET_SECONDS)
                       if type(client) is MycmuxSocket else client)
        self._lock = threading.Lock()
        self._pending: Future | None = None
        self._starts: deque[float] = deque()
        self._unsupported_until = 0.0

    def supported(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._unsupported_until

    def needs_probe(self) -> bool:
        """Do not let old cached bytes bypass the first recovery capture."""
        with self._lock:
            return self._unsupported_until > 0.0

    def request(self, args: dict[str, Any], ready: Callable[[], Any], accept: Callable[[Any, float], Any]) -> Any:
        wait_until = time.monotonic() + CAPTURE_WAIT_SECONDS
        while True:
            remaining = wait_until - time.monotonic()
            if remaining <= 0 or self.client is None:
                raise _Unavailable()
            with self._lock:
                pending = self._pending
                if pending is None or pending.done():
                    future: Future = Future()
                    self._pending = future
                    break
            try:
                pending.result(timeout=remaining)
            except FutureTimeout:
                raise _Unavailable() from None
            except _Unavailable:
                pass

        deadline = time.monotonic() + CAPTURE_SOCKET_SECONDS

        def capture() -> None:
            try:
                result = ready()
                if result is None:
                    with self._lock:
                        now = time.monotonic()
                        while self._starts and self._starts[0] <= now - 1.0:
                            self._starts.popleft()
                        if now >= deadline or len(self._starts) >= CAPTURE_RATE:
                            raise _Unavailable()
                        # Count only IO starts, after readiness and worker startup succeed.
                        self._starts.append(now)
                    result = self.client.request("pane.capture", args)
                    result = accept(result, deadline)
                    with self._lock:
                        self._unsupported_until = 0.0
            except _CaptureUnsupported:
                # Publish the cooldown before waking the caller and queued requests.
                with self._lock:
                    self._unsupported_until = time.monotonic() + CAPTURE_UNAVAILABLE_SECONDS
                future.set_exception(_CaptureUnsupported())
            except Exception:
                future.set_exception(_Unavailable())
            else:
                future.set_result(result)
            finally:
                with self._lock:
                    if self._pending is future:
                        self._pending = None

        try:
            threading.Thread(target=capture, name="pocket-desk-capture", daemon=True).start()
        except Exception:
            future.set_exception(_Unavailable())
            with self._lock:
                if self._pending is future:
                    self._pending = None
            raise _Unavailable() from None
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout:
            raise _Unavailable() from None


class _ListingSource:
    """Feed one direct socket result through the existing listing grouping."""

    def __init__(self, tree: dict[str, Any], feed: tuple) -> None:
        self.tree, self._feed = tree, feed
        self.socket_bridge = self
        self.feed = self

    def bridge(self, *args: str) -> Any:
        raise _Unavailable()

    def list_all(self) -> dict[str, Any]:
        return self.tree

    def snapshot(self) -> tuple:
        return self._feed


@dataclass
class _TabState:
    identity: tuple
    body: dict[str, Any] | None = None
    reason: str | None = None
    stale: bool = False
    attempted_at: float = -math.inf
    read_started_ms: float = -math.inf
    refreshed_at: float = -math.inf
    failures: int = 0
    retry_at: float = 0.0


@dataclass
class _Full:
    payload: dict[str, Any]
    tabs: dict[str, dict[str, Any]] = field(default_factory=dict)
    screens: dict[str, dict[str, Any]] = field(default_factory=dict)
    targets: set[str] = field(default_factory=set)
    expires: float = 0.0


@dataclass
class _Listing:
    tree: dict[str, Any]
    feed: tuple
    connected: bool
    kind: str
    expires: float


@dataclass
class _ImageTarget:
    identity: tuple
    seen_at: float


@dataclass(frozen=True)
class _Image:
    identity: tuple
    data: bytes
    rev: str
    scale: float | int
    cols: int
    rows: int

    def response(self, *, stale: bool = False, unchanged: bool = False) -> tuple[int, bytes, dict[str, str]]:
        headers = {"ETag": f'"{self.rev}"', "X-Desk-Rev": self.rev,
                   "X-Desk-Scale": str(self.scale), "X-Desk-Cols": str(self.cols), "X-Desk-Rows": str(self.rows)}
        if stale:
            headers["X-Desk-Stale"] = "1"
        return (304 if unchanged else 200), (b"" if unchanged else self.data), headers


def _image_etag_matches(conditional: str | None, revision: str) -> bool:
    # Image v1.2 compares concrete revisions; the wildcard does not suppress IO.
    for candidate in (conditional or "").split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == f'"{revision}"':
            return True
    return False


def _capture_image(result: Any, tab_id: str, identity: tuple, scale: str) -> _Image:
    try:
        if not isinstance(result, dict) or result.get("sessionId") != identity[1]:
            raise _Unavailable()
        body = _body(result.get("screen"), "cells")
        image = result.get("image")
        if not isinstance(image, dict) or image.get("type") != "image/png" or body["scrollbackLines"] != 0:
            raise _Unavailable()
        width, height, actual = image.get("width"), image.get("height"), image.get("scale")
        if (type(width) is not int or not 0 < width <= IMAGE_SIDE_LIMIT
                or type(height) is not int or not 0 < height <= IMAGE_SIDE_LIMIT
                or width * height > IMAGE_PIXEL_LIMIT
                or type(actual) not in (int, float) or not math.isfinite(actual) or actual <= 0
                or type(image.get("native")) is not bool
                or (scale == "native" and not image["native"])
                or (scale != "native" and actual != int(scale))):
            raise _Unavailable()
        data = image.get("data")
        if not isinstance(data, str) or len(data) > CAPTURE_RESPONSE_BYTES:
            raise _Unavailable()
        png = base64.b64decode(data, validate=True)
        if (len(png) < 33 or png[:8] != PNG_SIGNATURE or png[8:16] != b"\x00\x00\x00\x0dIHDR"
                or struct.unpack(">II", png[16:24]) != (width, height)):
            raise _Unavailable()
        revision = _screen(tab_id, _TabState(identity, body=body))["rev"]
        return _Image(identity, png, revision, actual, body["cols"], body["rows"])
    except (ValueError, TypeError, OverflowError, binascii.Error):
        raise _Unavailable() from None


def _milliseconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) and value >= 0 else None
    if isinstance(value, str):
        from datetime import datetime
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _ratios(values: list[float], count: int) -> list[float]:
    if not count:
        return []
    if (len(values) == count and all(math.isfinite(v) and v >= 0 for v in values)
            and math.isfinite(sum(values)) and sum(values) > 0):
        return [value / sum(values) for value in values]
    return [1.0 / count] * count


def _valid_weights(value: Any, count: int) -> bool:
    return (isinstance(value, list) and len(value) == count
            and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v) and v >= 0 for v in value)
            and math.isfinite(sum(value)) and (count == 0 or sum(value) > 0))


def _layout(api: ModuleType, payload: dict, panes: list[dict], kinds: dict) -> tuple[bool, list[dict]]:
    layout = api._layout_rows(payload)
    columns = placement_columns(layout)
    placements = api._layout_pane_rows(panes, layout, kinds)
    count = max([len(columns), *(row["column"] for row in placements)])
    grouped: list[list[dict]] = [[] for _ in range(count)]
    for row in placements:
        grouped[row["column"] - 1].append(row)
    heights = payload.get("rowHeightsPerCol")
    placed_exactly = bool(
        not container_layout(layout) and columns and count == len(columns)
        and [[row["paneId"] for row in rows] for rows in grouped] == columns
    )
    known_widths = placed_exactly and _valid_weights(payload.get("columnWidths"), count)
    known_heights = bool(placed_exactly and isinstance(heights, list) and len(heights) == count
                        and all(_valid_weights(values, len(column)) for values, column in zip(heights, columns)))
    exact = bool(known_widths and known_heights)
    # Extra panes make the whole layout inexact, but cannot make known
    # hidden columns/rows visible. Equal fallback applies to nonzero weights.
    legacy = not container_layout(layout) and bool(columns)
    raw_widths = payload.get("columnWidths")
    zero_columns = ({i for i, value in enumerate(raw_widths) if value == 0}
                    if legacy and _valid_weights(raw_widths, len(columns)) else set())
    widths = _ratios(layout["columnWidths"] if known_widths else [
        0.0 if i in zero_columns else 1.0 for i in range(count)
    ], count)
    result = []
    for index, rows in enumerate(grouped):
        if known_heights:
            weights = _ratios(layout["rowHeightsPerCol"][index], len(columns[index]))
            row_weights = [weights[row["row"] - 1] for row in rows]
        else:
            values = (heights[index] if legacy and isinstance(heights, list)
                      and index < len(heights) and index < len(columns)
                      and _valid_weights(heights[index], len(columns[index])) else [])
            row_weights = [
                0.0 if values and values[row["row"] - 1] == 0 else 1.0 for row in rows
            ]
            if any(row_weights):
                row_weights = _ratios(row_weights, len(rows))
        result.append({"width": widths[index], "rows": [
            {"paneId": row["paneId"], "height": weight} for row, weight in zip(rows, row_weights)
        ]})
    return exact, result


def _no_screen(api: ModuleType, tab: dict[str, Any]) -> str | None:
    if str(tab.get("type") or "terminal").lower() != "terminal":
        return "notTerminal"
    if tab.get("lifecycle") == "declared":
        return "notStarted"
    if (tab.get("processStatusReason") == "no_live_pty_session"
            or tab.get("lifecycle") in {"closed", "exited", "dead"}
            or not api._bridge_identifier(tab.get("terminalSessionId")) or tab.get("duplicateId")):
        return "noProcess"
    return None


def _color(value: Any) -> bool:
    return (value is None or isinstance(value, str) and COLOR_RE.fullmatch(value) is not None
            or type(value) is int and 0 <= value <= 255)


def _body(result: Any, kind: str) -> dict[str, Any]:
    if not isinstance(result, dict) or not isinstance(result.get("lines"), list):
        raise _Unavailable()
    lines = result["lines"]
    if kind == "lines":
        if not all(isinstance(line, str) for line in lines):
            raise _Unavailable()
        return {"kind": "lines", "lines": lines}
    cols, rows, scrollback = result.get("cols"), result.get("rows"), result.get("scrollbackLines")
    if (type(cols) is not int or cols <= 0 or type(rows) is not int or rows <= 0
            or type(scrollback) is not int or not 0 <= scrollback <= 500
            or len(lines) != rows + scrollback
            or type(result.get("atBottom")) is not bool or type(result.get("alternateScreen")) is not bool):
        raise _Unavailable()
    cursor = result.get("cursor")
    if cursor is not None:
        if (not isinstance(cursor, dict) or type(cursor.get("col")) is not int
                or not 0 <= cursor["col"] < cols or type(cursor.get("row")) is not int
                or not 0 <= cursor["row"] < rows or type(cursor.get("visible")) is not bool):
            raise _Unavailable()
        cursor = {key: cursor[key] for key in ("col", "row", "visible")}
    theme = result.get("theme")
    if (not isinstance(theme, dict) or not all(isinstance(theme.get(key), str)
            and COLOR_RE.fullmatch(theme[key]) for key in ("foreground", "background", "cursor"))
            or not isinstance(theme.get("palette"), list) or len(theme["palette"]) != 16
            or not all(isinstance(color, str) and COLOR_RE.fullmatch(color) for color in theme["palette"])):
        raise _Unavailable()
    for line in lines:
        if not isinstance(line, list):
            raise _Unavailable()
        for run in line:
            if (not isinstance(run, list) or len(run) != 6 or type(run[0]) is not int
                    or not 0 <= run[0] < cols or type(run[1]) is not int or run[1] not in {1, 2}
                    or not isinstance(run[2], str) or not _color(run[3]) or not _color(run[4])
                    or type(run[5]) is not int or not 0 <= run[5] <= 63):
                raise _Unavailable()
    return {"kind": "cells", "cols": cols, "rows": rows, "cursor": cursor,
            "atBottom": result["atBottom"], "alternateScreen": result["alternateScreen"],
            "scrollbackLines": scrollback,
            "theme": {key: theme[key] for key in ("foreground", "background", "cursor", "palette")},
            "lines": lines}


def _screen(tab_id: str, state: _TabState) -> dict[str, Any]:
    body = state.body if state.body is not None else {"kind": "none"}
    revision = hashlib.sha256(json.dumps(
        body, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:16]
    return {"tabId": tab_id, "rev": revision, "changed": True, "stale": state.stale,
            "reason": state.reason, **body}


class DeskView:
    def __init__(self, source: Any, api: ModuleType, launcher: Any = None, activity: Any = None) -> None:
        self.source, self.api, self.launcher, self.activity = source, api, launcher, activity
        self.reader = _Reader(getattr(source, "client", None))
        self.capturer = _Capturer(getattr(source, "client", None))
        self._image_targets: OrderedDict[str, _ImageTarget] = OrderedDict()
        self._images: OrderedDict[tuple[str, str, int], _Image] = OrderedDict()
        self._image_bytes = 0
        self._image_sequence = 0
        self._flight = _SingleFlight()
        self._lock = threading.Lock()
        self._full: OrderedDict[str | None, _Full] = OrderedDict()
        self._refreshing: OrderedDict[str | None, _Full] = OrderedDict()
        self._users: dict[str | None, int] = {}
        self._tabs: OrderedDict[str, _TabState] = OrderedDict()
        self._agy_metadata: OrderedDict[tuple, tuple] = OrderedDict()
        self._version: dict[str, Any] = {}
        self._version_until = 0.0
        self._last_tree: dict[str, Any] | None = None
        self._listing: _Listing | None = None

    def snapshot(self, workspace: str | None, zoom: str | None) -> dict[str, Any]:
        wait_deadline = time.monotonic() + REQUEST_SECONDS
        with self._lock:
            self._users[workspace] = self._users.get(workspace, 0) + 1
            previous = {**self._refreshing, **self._full}
        try:
            deadline = wait_deadline - RESPONSE_RESERVE_SECONDS
            try:
                listing = self._flight.run(("listing",), lambda: self._get_listing(deadline), wait_deadline)
            except _Unavailable:
                with self._lock:
                    old = self._listing
                    tree = self._last_tree or {"workspaces": [], "panes": []}
                listing = _Listing(tree, old.feed if old else (False, {}, {}), False,
                                   old.kind if old else "lines", 0)
            selected_id = listing.tree.get("activeWorkspaceId") if workspace is None else workspace
            with self._lock:
                if selected_id != workspace:
                    # Once selected, this request only retains its own frame.
                    self._users[selected_id] = self._users.get(selected_id, 0) + 1
                    self._release_previous(workspace)
                    workspace = selected_id
            return self._snapshot(selected_id, zoom, wait_deadline, previous, listing)
        finally:
            with self._lock:
                self._release_previous(workspace)

    def _retain_previous(self, workspace: str | None, full: _Full) -> None:
        # Caller holds _lock, including during listing sweeps.
        self._refreshing[workspace] = full
        self._refreshing.move_to_end(workspace)
        while len(self._refreshing) > WORKSPACE_LIMIT:
            self._refreshing.popitem(last=False)

    def _release_previous(self, workspace: str | None) -> None:
        # Caller holds _lock. Requests and builds each own one reference;
        # an unresolved default selection may still need any expired frame.
        self._users[workspace] -= 1
        if not self._users[workspace]:
            del self._users[workspace]
        if None not in self._users:
            for ws_id in list(self._refreshing):
                if ws_id not in self._users:
                    del self._refreshing[ws_id]

    def _snapshot(self, selected_id: str | None, zoom: str | None, wait_deadline: float,
                  previous: dict[str | None, _Full], listing: _Listing) -> dict[str, Any]:
        deadline = wait_deadline - RESPONSE_RESERVE_SECONDS
        with self._lock:
            cached = self._full.get(selected_id) or self._refreshing.get(selected_id) or previous.get(selected_id)
        if cached is not None and listing.connected and not self._compatible(cached, listing.tree):
            cached = None
        try:
            while True:
                full = self._flight.run(("workspace", selected_id),
                    lambda: self._load(selected_id, zoom, deadline, listing, cached), wait_deadline)
                if zoom is None or zoom not in full.tabs or zoom in full.targets or time.monotonic() >= deadline:
                    break
        except _Unavailable:
            with self._lock:
                latest = self._listing
            if latest is not None and listing.expires > 0:
                listing = latest
            if cached is not None and not self._compatible(cached, listing.tree):
                cached = None
            full = self._stale_full(selected_id, listing, cached)
            full.expires = time.monotonic() + SNAPSHOT_SECONDS
            if not self._remember(selected_id, full):
                with self._lock:
                    latest = self._listing
                full = self._stale_full(selected_id, latest or listing, None)
        result = copy.deepcopy(full.payload)
        result["generatedAt"] = int(time.time() * 1000)
        result["zoom"] = copy.deepcopy(full.screens.get(zoom)) if zoom is not None else None
        screens = [pane["screen"] for pane in (result.get("workspace") or {}).get("panes", [])]
        screens.append(result["zoom"])
        with self._lock:
            supported = self._capture_supported()
            self._expire_image_targets()
            seen_at = time.monotonic()
            for screen in screens:
                if screen is None:
                    continue
                screen["image"] = supported and screen["kind"] == "cells" and screen["reason"] is None
                tab = full.tabs.get(screen["tabId"])
                if tab is not None and _no_screen(self.api, tab) is None:
                    tab_id = screen["tabId"]
                    identity = (selected_id, tab["terminalSessionId"])
                    target = self._image_targets.get(tab_id)
                    if target is None or target.identity != identity:
                        target = _ImageTarget(identity, seen_at)
                        self._image_targets[tab_id] = target
                    target.seen_at = seen_at
                    self._image_targets.move_to_end(tab_id)
                else:
                    self._image_targets.pop(screen["tabId"], None)
            while len(self._image_targets) > IMAGE_TARGET_LIMIT:
                self._image_targets.popitem(last=False)
            if self._last_tree is not None:
                self._prune_images(self._last_tree)
        return result

    def _expire_image_targets(self) -> None:
        # Caller holds _lock. Only a desk observation renews eligibility.
        cutoff = time.monotonic() - IMAGE_TARGET_SECONDS
        for tab_id, target in list(self._image_targets.items()):
            if target.seen_at <= cutoff:
                del self._image_targets[tab_id]

    def _image_target(self, tab_id: str) -> _ImageTarget | None:
        self._expire_image_targets()
        return self._image_targets.get(tab_id)

    def _capture_supported(self) -> bool:
        # Caller holds _lock; the existing listing refresh owns the 45s TTL.
        capabilities = self._version.get("capabilities")
        return (isinstance(capabilities, list) and "pane.capture.v1" in capabilities
                and self.capturer.supported())

    def _latest_image(self, tab_id: str, scale: str, identity: tuple) -> _Image | None:
        # Caller holds _lock. Reads do not reorder oldest-first eviction.
        return next((image for key, image in reversed(self._images.items())
                     if key[:2] == (tab_id, scale) and image.identity == identity), None)

    def _drop_image(self, key: tuple[str, str, int]) -> None:
        self._image_bytes -= len(self._images.pop(key).data)

    def _cache_image(self, tab_id: str, scale: str, image: _Image) -> None:
        # Caller holds _lock. Keep the newest two arrivals per requested scale.
        self._image_sequence += 1
        self._images[(tab_id, scale, self._image_sequence)] = image
        self._image_bytes += len(image.data)
        matching = [key for key in self._images if key[:2] == (tab_id, scale)]
        for key in matching[:-2]:
            self._drop_image(key)
        while len(self._images) > IMAGE_LIMIT or self._image_bytes > IMAGE_BYTES:
            self._drop_image(next(iter(self._images)))

    def _prune_images(self, tree: dict) -> None:
        # A workspace read failure does not prove deletion or a new PTY.
        self._expire_image_targets()
        live = {(tab.get("id"), (pane.get("workspaceId"), tab.get("sessionId")))
                for pane in self.api._pane_rows(tree) for tab in self.api._tab_rows(pane)
                if _no_screen(self.api, {**tab, "terminalSessionId": tab.get("sessionId")}) is None}
        failed = {ws.get("workspaceId", ws.get("id")) for ws in self.api._workspace_rows(tree) if ws.get("error")}
        for tab_id, target in list(self._image_targets.items()):
            if (tab_id, target.identity) not in live and target.identity[0] not in failed:
                del self._image_targets[tab_id]
        for key, image in list(self._images.items()):
            if (key[0], image.identity) not in live and image.identity[0] not in failed:
                self._drop_image(key)

    def image(self, tab_id: str, scale: str, conditional: str | None,
              revision: str | None) -> tuple[int, bytes | dict, dict[str, str]]:
        with self._lock:
            target = self._image_target(tab_id)
            if target is None:
                return 404, {"error": "tabNotInView"}, {}
            if not self._capture_supported():
                return 409, {"error": "captureUnsupported"}, {}
            identity = target.identity
            cached = self._latest_image(tab_id, scale, identity)
            if cached is not None and revision == cached.rev and not self.capturer.needs_probe():
                return cached.response(unchanged=_image_etag_matches(conditional, cached.rev))

        def ready() -> tuple[int, bytes, dict[str, str]] | None:
            with self._lock:
                if self._image_target(tab_id) is not target or not self._capture_supported():
                    raise _Unavailable()
                # A preceding capture may have supplied this revision while we waited.
                cached = self._latest_image(tab_id, scale, identity)
                if cached is not None and revision == cached.rev and not self.capturer.needs_probe():
                    return cached.response(unchanged=_image_etag_matches(conditional, cached.rev))
            return None

        def accept(result: Any, deadline: float) -> tuple[int, bytes | dict, dict[str, str]]:
            image = _capture_image(result, tab_id, identity, scale)
            with self._lock:
                if self._image_target(tab_id) is not target:
                    return 404, {"error": "tabNotInView"}, {}
                if time.monotonic() >= deadline:
                    raise _Unavailable()
                self._cache_image(tab_id, scale, image)
            return image.response(unchanged=_image_etag_matches(conditional, image.rev))

        try:
            return self.capturer.request(
                {"sessionId": identity[1], "scale": scale if scale == "native" else int(scale)}, ready, accept)
        except _Unavailable:
            with self._lock:
                if self._image_target(tab_id) is not target:
                    return 404, {"error": "tabNotInView"}, {}
                if not self._capture_supported():
                    return 409, {"error": "captureUnsupported"}, {}
                cached = self._latest_image(tab_id, scale, identity)
            return cached.response(stale=True) if cached is not None else (503, {"error": "captureFailed"}, {"Retry-After": "1"})

    def _compatible(self, full: _Full, tree: dict) -> bool:
        selected = full.payload.get("workspace")
        if selected is None:
            return True
        ws_id = selected["id"]
        workspace = next((ws for ws in self.api._workspace_rows(tree)
                          if ws.get("workspaceId", ws.get("id")) == ws_id), None)
        if workspace is None and not any(pane.get("workspaceId") == ws_id for pane in self.api._pane_rows(tree)):
            return False
        if workspace is not None and workspace.get("error"):
            return True  # A failed workspace did not report deletions.
        panes = [pane for pane in self.api._pane_rows(tree) if pane.get("workspaceId") == ws_id]
        identities = {(pane.get("id"), tab.get("id")): tab.get("sessionId")
                      for pane in panes for tab in self.api._tab_rows(pane)
                      if isinstance(pane.get("id"), str) and self.api._bridge_identifier(tab.get("id"))}
        return (all(pane["id"] in {raw.get("id") for raw in panes} for pane in selected["panes"])
                and all((tab.get("paneId"), tab_id) in identities
                        and identities[(tab.get("paneId"), tab_id)] == tab.get("terminalSessionId")
                        for tab_id, tab in full.tabs.items()))

    def _prune_tabs(self, tree: dict) -> None:
        self._prune_images(tree)
        live = {tab.get("id") for pane in self.api._pane_rows(tree)
                for tab in self.api._tab_rows(pane) if self.api._bridge_identifier(tab.get("id"))}
        failed = {ws.get("workspaceId", ws.get("id")) for ws in self.api._workspace_rows(tree) if ws.get("error")}
        for tab_id, state in list(self._tabs.items()):
            if tab_id not in live and state.identity[0] not in failed:
                del self._tabs[tab_id]

    def _remember(self, workspace: str | None, full: _Full) -> bool:
        with self._lock:
            if self._last_tree is not None:
                self._prune_tabs(self._last_tree)
                if not self._compatible(full, self._last_tree):
                    return False
            # Fallbacks can be assembled concurrently from different feeds.
            # Compare with the latest saved rows while publication is locked.
            for saved in (self._refreshing.get(workspace), self._full.get(workspace)):
                if saved is None:
                    continue
                for tab_id, tab in full.tabs.items():
                    prior = saved.tabs.get(tab_id)
                    if (prior is None or not tab.get("terminalSessionId")
                            or prior.get("terminalSessionId") != tab["terminalSessionId"]):
                        continue
                    current_ms = _milliseconds(tab.get("lastOutputAt"))
                    saved_ms = _milliseconds(prior.get("lastOutputAt"))
                    if saved_ms is not None and (current_ms is None or saved_ms > current_ms):
                        tab["lastOutputAt"] = prior["lastOutputAt"]
            self._full[workspace] = full
            self._full.move_to_end(workspace)
            while len(self._full) > WORKSPACE_LIMIT:
                self._full.popitem(last=False)
            return True

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise _Unavailable()

    def _feed(self) -> tuple:
        try:
            connected, sessions, meta = self.source.feed.snapshot()
            return bool(connected), sessions, meta
        except Exception:
            return False, {}, {}

    def _load(self, workspace: str | None, zoom: str | None, deadline: float,
              listing: _Listing, previous: _Full | None) -> _Full:
        with self._lock:
            self._users[workspace] = self._users.get(workspace, 0) + 1
            previous = self._full.get(workspace) or self._refreshing.get(workspace) or previous
            if previous is not None and self._last_tree is not None and not self._compatible(previous, self._last_tree):
                previous = None
            if previous is not None:
                self._retain_previous(workspace, previous)
        try:
            return self._build(workspace, zoom, deadline, listing, previous)
        finally:
            with self._lock:
                self._release_previous(workspace)

    def _build(self, workspace: str | None, zoom: str | None, deadline: float,
               listing: _Listing, previous: _Full | None) -> _Full:
        self._check_deadline(deadline)
        with self._lock:
            cached = self._full.get(workspace)
        if (cached is not None and cached.expires > time.monotonic()
                and not (zoom in cached.tabs and zoom not in cached.targets and cached.tabs[zoom]["agent"] == "agy")):
            if zoom is None or zoom not in cached.tabs or zoom in cached.targets:
                return cached
            full = _Full(cached.payload, cached.tabs, dict(cached.screens), cached.targets | {zoom}, cached.expires)
            full.screens.update(self._read_tabs([full.tabs[zoom]], full.payload["screenKind"],
                                              full.payload["mycmuxConnected"] and not (full.payload.get("workspace") or {}).get("stale"),
                                              deadline, workspace))
        else:
            full = self._collect(workspace, zoom, deadline, listing, previous)
            full.expires = time.monotonic() + SNAPSHOT_SECONDS
        if not self._remember(workspace, full):
            raise _Unavailable()
        return full

    def _get_listing(self, deadline: float) -> _Listing:
        with self._lock:
            cached = self._listing
        if cached is not None and cached.expires > time.monotonic():
            return cached
        feed = self._feed()
        self._check_deadline(deadline)
        connected = True
        try:
            tree = self.reader.request("pane.list_all", {}, deadline)
            if not isinstance(tree, dict) or not isinstance(tree.get("panes"), list):
                raise _Unavailable()
            self.api._workspace_rows(tree)
        except Exception:
            connected = False
            with self._lock:
                tree = self._last_tree or {"workspaces": [], "panes": []}
        if connected:
            with self._lock:
                needs_version = time.monotonic() >= self._version_until
            if needs_version:
                try:
                    version = self.reader.request("system.version", {}, deadline)
                except _Unavailable:
                    version = self._version
                with self._lock:
                    self._version = version if isinstance(version, dict) else {}
                    self._version_until = time.monotonic() + CAPABILITY_SECONDS
            api_version = tree.get("api") or self._version.get("api") or {"major": 1, "minor": 0}
            tree = {**tree, "api": api_version, "workspaces": [
                {**ws, "api": ws.get("api") or api_version} for ws in self.api._workspace_rows(tree)
            ]}
        kind = "cells" if "pane.screen" in (self._version.get("commands") or []) else "lines"
        with self._lock:
            if connected:
                self._last_tree = tree
                self._prune_tabs(tree)
                for ws_id, full in list(self._full.items()):
                    compatible = self._compatible(full, tree)
                    if full.expires <= time.monotonic() or not compatible:
                        if compatible and (None in self._users or ws_id in self._users):
                            self._retain_previous(ws_id, full)
                        del self._full[ws_id]
                for ws_id, full in list(self._refreshing.items()):
                    if not self._compatible(full, tree):
                        del self._refreshing[ws_id]
            result = _Listing(tree, feed, connected, kind, time.monotonic() + SNAPSHOT_SECONDS)
            self._listing = result
        return result

    def _base(self, listing: _Listing, previous: _Full | None) -> tuple[dict, Callable]:
        tree, feed = listing.tree, listing.feed
        bridge = self.api._listing_bridge(_ListingSource(tree, feed).bridge)
        workspace_payload = bridge("workspaces")
        workspaces = self.api._workspace_rows(workspace_payload)
        active = workspace_payload.get("activeWorkspaceId")
        if active not in {ws.get("id") for ws in workspaces}:
            active = None
        payload: dict[str, Any] = {"mycmuxConnected": listing.connected, "feedConnected": feed[0],
            "screenKind": listing.kind, "pcActiveWorkspaceId": active, "workspaces": [], "workspace": None, "zoom": None}
        old_summaries = {ws["id"]: ws for ws in previous.payload["workspaces"]} if previous else {}
        for workspace in workspaces:
            ws_id = workspace.get("id")
            if not self.api._bridge_identifier(ws_id):
                continue
            try:
                panes = self.api._pane_rows(bridge("panes", "--workspace", ws_id))
            except self.api.BridgeError:
                panes = []
            # Summaries need only raw tab identity and canonical feed state;
            # never resolve topics, transcript metadata or session mappings here.
            tabs = self.api._unambiguous_tabs([tab for pane in panes for tab in self.api._tab_rows(pane)])
            counts = {key: 0 for key in ("working", "waiting", "done")}
            for tab in tabs:
                status = feed[1].get(tab.get("sessionId"), {}) if feed[0] else {}
                seat = self.api._seat_of(status)
                # A seat is counted as its row shows it, screen or not: an unopened tab can wait too.
                if seat and str(tab.get("type") or "terminal").lower() == "terminal":
                    state = self.api._seat_ui_state(seat)
                elif _no_screen(self.api, {**tab, "terminalSessionId": tab.get("sessionId")}) is None:
                    state = status.get("ui_state")
                else:
                    state = None
                if isinstance(state, str) and state in counts:
                    counts[state] += 1
            summary = {"id": ws_id, "name": workspace.get("name") or ws_id,
                       "windowLabel": _text(workspace.get("windowLabel")), "pcActive": ws_id == active,
                       **counts, "tabs": len(tabs)}
            if workspace.get("error") and ws_id in old_summaries:
                old = old_summaries[ws_id]
                summary.update(tabs=old["tabs"], **{key: old[key] if feed[0] else 0 for key in counts})
            payload["workspaces"].append(summary)
        return payload, bridge

    def _apply_feed(self, tab: dict, feed: tuple, *, advance_output: bool = False) -> None:
        status = feed[1].get(tab.get("terminalSessionId"), {})
        seat = self.api._seat_of(status) if feed[0] else None
        state = self.api._seat_ui_state(seat) if seat else status.get("ui_state") if feed[0] else None
        if seat:
            tab["seat"] = seat
        else:
            tab.pop("seat", None)
        observed = (isinstance(state, str) and state in {"working", "waiting", "done", "idle"}
                    and str(tab.get("type") or "terminal").lower() == "terminal"
                    # mycmux decides unopened tabs too; this server's own reading does not.
                    and (seat is not None or tab.get("lifecycle") != "declared"))
        tab.update(uiState=state if observed else None, agentStatusStale=not observed)
        if seat:
            tab.update(self.api._seat_observation(state))
        for key in ("activity", "attention", "health"):
            value = status.get(key)
            if key == "attention" and isinstance(value, dict):
                value = value.get("kind")
            tab[key] = _text(value)
        output = status.get("last_output_at")
        if advance_output:
            current_ms, output_ms = _milliseconds(tab.get("lastOutputAt")), _milliseconds(output)
            if output_ms is not None and (current_ms is None or output_ms > current_ms):
                tab["lastOutputAt"] = output
        elif tab.get("lastOutputAt") is None:
            tab["lastOutputAt"] = output

    def _stale_full(self, workspace: str | None, listing: _Listing, previous: _Full | None) -> _Full:
        payload, _ = self._base(listing, previous)
        if previous is None or previous.payload.get("workspace") is None:
            return _Full(payload)
        full = copy.deepcopy(previous)
        payload["workspace"] = full.payload["workspace"]
        full.payload = payload
        payload["workspace"]["stale"] = True
        for pane in payload["workspace"]["panes"]:
            for tab in pane["tabs"]:
                self._apply_feed(tab, listing.feed, advance_output=True)
        for screen in full.screens.values():
            screen["stale"] = True
            if screen["kind"] != "none":
                screen["reason"] = "readFailed"
        return full

    def _rows(self, workspace: str | None, panes: list[dict], kinds: dict, times: dict, deadline: float) -> list[dict]:
        prepared = {}
        if self.activity is not None and self.activity.ready:
            overview = self.activity.snapshot("overview")
            prepared = {(tab.get("paneId"), tab.get("tabId")): tab
                        for ws in overview.get("workspaces", []) if ws.get("id") == workspace
                        for pane in ws.get("panes", []) for tab in pane.get("tabs", [])}
        self._check_deadline(deadline)
        rows = self.api._workspace_tab_rows(panes, kinds, times, observe_agy=False)
        raw_tabs = [tab for pane in panes for tab in self.api._tab_rows(pane)]
        for row, raw in zip(rows, raw_tabs):
            self._check_deadline(deadline)
            row["startedAt"] = times.get(row["tabId"])
            if row["agent"] == "agy":
                row.update(topic="", sessionStatus=None)
                continue
            cached = prepared.get((row["paneId"], row["tabId"]))
            if cached is not None and any(cached.get(key) != row.get(key) for key in (
                    "terminalSessionId", "claudeSessionId", "agentSessionId", "agent", "appKind")):
                cached = None
            raw = {**raw, "claudeSessionId": row["claudeSessionId"]}
            row["topic"] = (cached["topic"] if cached is not None and "topic" in cached
                            else self.api.session_topic(raw, row["agent"], cache_absence=True))
            self._check_deadline(deadline)
            if row["linkable"]:
                row["sessionStatus"] = (copy.deepcopy(cached["sessionStatus"])
                    if cached is not None and "sessionStatus" in cached
                    else self.api._display_session_status(raw, row["agent"]))
        self._check_deadline(deadline)
        return rows

    def _observe_agy_rows(self, workspace, panes, tabs, targets, priority, listing, deadline):
        raw_by_id = {tab.get("id"): tab for pane in panes for tab in self.api._tab_rows(pane)
                     if self.api._bridge_identifier(tab.get("id"))}

        def bridge(command, _, sid, *args):
            try:
                if command == "status":
                    return self.reader.request("session.state_view", {"session_id": sid}, deadline)
                return self.reader.request("pane.read", {"sessionId": sid, "lines": int(args[-1])}, deadline)
            except _Unavailable as exc:
                raise self.api.BridgeError("terminalReadUnavailable") from exc

        eligible = [row for row in tabs if row["agent"] == "agy" and row["linkable"]
                    and _no_screen(self.api, row) is None]
        visible = sorted((row for row in eligible if row["tabId"] in targets),
                         key=lambda row: row["tabId"] not in priority)[:READ_LIMIT]
        sampled = set()
        for row in visible:
            if not listing.connected or time.monotonic() >= deadline:
                break
            raw = raw_by_id[row["tabId"]]
            observed = self.api._agy_screen_view(raw, bridge)
            binding = self.api._agy_binding(raw, bridge)
            metadata = self.api._agy_metadata_fields(binding, observed)
            row.update(self.api._agy_tab_fields(observed), **metadata)
            self._apply_feed(row, listing.feed)
            sampled.add(row["tabId"])
            key = (workspace, row["tabId"], row["terminalSessionId"])
            with self._lock:
                if binding.conversation and observed.model is not None:
                    self._agy_metadata[key] = (binding, metadata)
                    self._agy_metadata.move_to_end(key)
                    while len(self._agy_metadata) > READ_LIMIT:
                        self._agy_metadata.popitem(last=False)
                else:
                    self._agy_metadata.pop(key, None)
        # Hidden rows never read a PTY. Reuse previously observed metadata
        # only while the process and its log still identify the same stream.
        for row in eligible:
            if time.monotonic() >= deadline:
                break
            if row["tabId"] in sampled:
                continue
            key = (workspace, row["tabId"], row["terminalSessionId"])
            with self._lock:
                cached = self._agy_metadata.get(key)
            if cached and self.api._agy_cached_binding_matches(raw_by_id[row["tabId"]], cached[0]):
                row.update(cached[1])

    def _collect(self, workspace_id: str | None, zoom: str | None, deadline: float,
                 listing: _Listing, previous: _Full | None) -> _Full:
        payload, bridge = self._base(listing, previous)
        full = _Full(payload)
        summary = next((ws for ws in payload["workspaces"] if ws["id"] == workspace_id), None)
        if summary is None:
            return full
        try:
            pane_payload = bridge("panes", "--workspace", workspace_id)
            panes = self.api._pane_rows(pane_payload)
        except self.api.BridgeError:
            if previous is not None:
                return self._stale_full(workspace_id, listing, previous)
            pane_payload, panes = {}, []
        times = self.launcher.launch_times_by_tab() if self.launcher is not None else {}
        kinds = self.launcher.launch_kinds_by_tab() if self.launcher is not None else {}
        tabs = self._rows(workspace_id, panes, kinds, times, deadline)
        for tab in tabs:
            self._apply_feed(tab, listing.feed)
        exact, columns = _layout(self.api, pane_payload, panes, kinds)
        self._check_deadline(deadline)
        focused = pane_payload.get("activePaneId") or pane_payload.get("focusedPaneId")
        active = payload["pcActiveWorkspaceId"]
        if not focused and workspace_id == active:
            focused = listing.tree.get("activePaneId") or listing.tree.get("focusedPaneId")
        selected = {"id": workspace_id, "name": summary["name"], "windowLabel": summary["windowLabel"],
                    "layoutExact": exact, "zoomedPaneId": (
                        pane_payload.get("zoomedPaneId") if self.api._bridge_identifier(pane_payload.get("zoomedPaneId")) else None),
                    "columns": columns, "panes": []}
        payload["workspace"] = selected
        full.tabs = {tab["tabId"]: tab for tab in tabs if self.api._bridge_identifier(tab.get("tabId"))}
        for pane in panes:
            pane_id = pane.get("id")
            if not isinstance(pane_id, str):
                continue
            children = [tab for tab in tabs if tab["paneId"] == pane_id]
            active_tab = self.api._active_tab(pane)
            tab_id = active_tab.get("id") if active_tab is not None else None
            if tab_id not in full.tabs:
                tab_id = None
            if tab_id is not None:
                full.targets.add(tab_id)
            selected["panes"].append({"id": pane_id, "activeTabId": tab_id,
                "pcFocused": workspace_id == active and (pane_id == focused if focused else pane.get("isFocused") is True),
                "tabs": children, "screen": None})
        if zoom in full.tabs:
            full.targets.add(zoom)
        candidates = [tab for tab_id, tab in full.tabs.items() if tab_id in full.targets]
        with self._lock:
            if self._last_tree is not None and not self._compatible(full, self._last_tree):
                raise _Unavailable()
        full.screens = self._read_tabs(candidates, listing.kind, listing.connected, deadline, workspace_id)
        for pane in selected["panes"]:
            pane["screen"] = full.screens.get(pane["activeTabId"])
        foreground = next((pane["activeTabId"] for pane in selected["panes"] if pane["pcFocused"]), None)
        self._observe_agy_rows(workspace_id, panes, tabs, full.targets, (foreground, zoom), listing, deadline)
        return full

    def _read_tabs(self, tabs: list[dict], kind: str, connected: bool, deadline: float,
                   workspace: str | None) -> dict[str, dict]:
        states: dict[str, _TabState] = {}
        due = []
        with self._lock:
            for tab in tabs:
                tab_id = tab["tabId"]
                reason = _no_screen(self.api, tab)
                identity = (workspace, tab.get("terminalSessionId"), kind, reason)
                state = self._tabs.get(tab_id)
                if state is None or state.identity != identity:
                    state = _TabState(identity)
                    self._tabs[tab_id] = state
                self._tabs.move_to_end(tab_id)
                states[tab_id] = state
                if reason is not None:
                    state.body, state.reason, state.stale = {"kind": "none"}, reason, False
                    continue
                output = _milliseconds(tab.get("lastOutputAt"))
                needs_read = (state.body is None or state.stale
                              or time.monotonic() - state.refreshed_at >= REFRESH_SECONDS
                              or output is not None and state.read_started_ms <= output + SETTLE_MS)
                if not connected:
                    state.stale, state.reason = True, "readFailed"
                elif needs_read and time.monotonic() >= state.retry_at:
                    due.append((tab_id, tab, state))
            while len(self._tabs) > TAB_LIMIT:
                self._tabs.popitem(last=False)
        due.sort(key=lambda item: item[2].attempted_at)
        for index, (tab_id, tab, state) in enumerate(due):
            if index >= READ_LIMIT:
                continue
            if time.monotonic() >= deadline:
                state.stale, state.reason = True, "readFailed"
                continue
            started_ms = time.time() * 1000
            state.attempted_at = time.monotonic()
            try:
                command = "pane.screen" if kind == "cells" else "pane.read"
                args = {"sessionId": tab["terminalSessionId"], **({"scrollback": 0} if kind == "cells" else {"lines": 60})}
                body = _body(self.reader.request(command, args, deadline), kind)
            except _Unavailable:
                state.failures += 1
                state.retry_at = time.monotonic() + min(30.0, 2.0 ** min(state.failures - 1, 5))
                state.stale, state.reason = True, "readFailed"
            else:
                state.body, state.reason, state.stale = body, None, False
                state.read_started_ms = started_ms
                state.refreshed_at = time.monotonic()
                state.failures, state.retry_at = 0, 0.0
        return {tab_id: _screen(tab_id, state) for tab_id, state in states.items()}


def _have(raw: str, api: ModuleType) -> dict[str, str]:
    result = {}
    for pair in raw.split(",", 40)[:40]:
        tab_id, separator, revision = pair.partition(":")
        if separator and api._bridge_identifier(tab_id) and REV_RE.fullmatch(revision):
            result[tab_id] = revision.lower()
    return result


def desk_payload(httpd: Any, query: dict[str, list[str]], *, api: ModuleType) -> dict[str, Any]:
    """Lazy per-server state keeps the server integration to a routing hunk.

    Pass the host module explicitly: server.py also runs as __main__, and an
    import of 'server' here would create a second set of server singletons.
    """
    workspace = query.get("workspace", [None])[0]
    if workspace is not None and not api._bridge_identifier(workspace):
        workspace = ""  # Invalid selection means workspace:null, not the PC default.
    zoom = query.get("zoom", [None])[0]
    if not api._bridge_identifier(zoom):
        zoom = None
    have = _have(query.get("have", [""])[0], api)
    with _VIEW_LOCK:
        view = getattr(httpd, "_desk_view", None)
        if view is None:
            view = DeskView(getattr(httpd, "socket_bridge", None), api, getattr(httpd, "launcher", None),
                            getattr(httpd, "seat_activity", None))
            httpd._desk_view = view
    payload = view.snapshot(workspace, zoom)
    screens = [pane["screen"] for pane in (payload.get("workspace") or {}).get("panes", [])]
    screens.append(payload.get("zoom"))
    for screen in screens:
        if screen is not None and have.get(screen["tabId"]) == screen["rev"]:
            kept = {key: screen[key] for key in ("tabId", "rev", "stale", "kind", "reason", "image")}
            screen.clear()
            screen.update(kept, changed=False)
    return payload


def desk_image(httpd: Any, query: dict[str, list[str]], conditional: str | None,
               *, api: ModuleType) -> tuple[int, bytes | dict, dict[str, str]]:
    """Validate image queries without building a desk or discovering new tabs."""
    if any(key in query and (len(query[key]) != 1 or not isinstance(query[key][0], str))
           for key in ("tab", "scale", "rev")):
        return 400, {"error": "badRequest"}, {}
    tab_id = query.get("tab", [None])[0]
    scale = query.get("scale", ["native"])[0]
    revision = query.get("rev", [None])[0]
    if (not api._bridge_identifier(tab_id) or scale not in ("native", "1", "2")
            or revision is not None and REV_RE.fullmatch(revision) is None):
        return 400, {"error": "badRequest"}, {}
    with _VIEW_LOCK:
        view = getattr(httpd, "_desk_view", None)
    if view is None:
        return 404, {"error": "tabNotInView"}, {}
    return view.image(tab_id, scale, conditional, revision.lower() if revision is not None else None)
