"""The credential gateway (F-133): a host-side process that holds one
session's real provider credential, so the session's sandbox never does.

The session's env keeps today's names with a per-session random
placeholder. srt routes the session's own endpoint host to this
process's unix socket (``network.mitmProxy``); the pinned CLI trusts the
session's own certificate through ``NODE_EXTRA_CA_CERTS``; and the
gateway forwards a request upstream with the real credential only when
ALL of these hold — its placeholder is live, the CONNECT authority, the
SNI and the ``Host`` header are the session's own endpoint host, and the
method, path and query are on :data:`API_PATHS`. Everything else is a
403 that names the reason, recorded host-side, with nothing forwarded.

What the session cannot reach, and why:

* the real credential — it is passed to the gateway on a pipe, never in
  its argv or its env, and lives only in the gateway's memory;
* the gateway itself — the socket is 0600 and inside the denied factory
  root, the sandbox creates no AF_UNIX socket, and a connection whose
  peer uid is not the orchestrator's is closed unread;
* the provider without the gateway — srt's proxy is the only way out of
  the sandbox, and it routes the endpoint host here. (Residual: srt's
  SOCKS5 server does not honour ``mitmProxy``; it reaches the endpoint
  host's port carrying whatever the session has — the placeholder, so
  nothing is authenticated. Recorded in BOOTSTRAP §F-133.)
* the provider through the gateway with anything but its own live
  placeholder — refused above.

The gateway process is the first UNSANDBOXED process to hold the
credential, and the orchestrator's cwd is the target repo's clone, so it
is launched isolated (``python -I``), by a bootstrap that puts the
imported package's own directory first on ``sys.path``: a ``factory``
package planted in a hostile clone can never be what runs here.

Lifetime: the gateway lives exactly as long as its session. It revokes
at the parent's ``REVOKE``, at the parent pipe's end (the orchestrator
died — ``kill -9`` included), and at its own wall-clock deadline. The
next start sweeps orphans whose orchestrator is gone and never reuses a
socket a previous gateway left behind.

Two half-classes live here too, each pinned by a test: the orchestrator
side (:class:`CredentialGateway`, :func:`sweep_orphans`) and the process
side (:func:`main`). F-131's action monitor reuses the first: one unix
socket per session, one owner process, a ``PING``/``PONG`` handshake on
the socket itself, a pipe for control, a host-side JSONL record.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Sequence
from urllib.parse import urlsplit

import factory
from factory.state import _atomic_write_json

__all__ = [
    "ANOTHER_HOST",
    "ANOTHER_HOST_SNI",
    "ANOTHER_PATH",
    "API_PATHS",
    "API_QUERIES",
    "GATEWAY_DIED",
    "MISSING_PLACEHOLDER",
    "OTHER_PLACEHOLDER",
    "UNSUPPORTED_REQUEST",
    "CredentialGateway",
    "GatewayError",
    "GatewaySetupError",
    "mint_placeholder",
    "socket_path_for",
    "sweep_orphans",
]

# ------------------------------------------------------------- policy ----

#: The reason a request was refused. Fixed strings, on the session record
#: and in the 403 the session reads. None contains a quota word: F-122's
#: text fallback reads reasons, and a gateway refusal is never quota.
MISSING_PLACEHOLDER = "missing placeholder"
OTHER_PLACEHOLDER = "other placeholder"
ANOTHER_HOST = "another host"
ANOTHER_HOST_SNI = "another host (SNI)"
ANOTHER_PATH = "another path"
UNSUPPORTED_REQUEST = "unsupported request"
NOT_A_CONNECT = "not a CONNECT"
BEFORE_TLS = "before TLS"
PEER_REFUSED = "peer refused"
TOO_MANY_TUNNELS = "too many tunnels"

#: What ends a gateway, on the summary: ``revoked`` (the session ended),
#: ``deadline`` (its own wall clock), ``died`` (anything else).
EXIT_REVOKED = "revoked"
EXIT_DEADLINE = "deadline"
EXIT_DIED = "died"
EXIT_KILLED = "killed"
EXIT_NOT_STARTED = "not started"

#: The session's end as a record reason (never quota, never a finding).
GATEWAY_DIED = "credential_gateway_died"

#: ``(method, path)`` the pinned CLI sends, relative to the base URL's
#: path. MEASURED on the pinned CLI (claude-agent-sdk 2.1.301's bundled
#: binary, ``_bundled/claude``) on 2026-12-10: an SDK print-mode session
#: posted to ``<base>/v1/messages?beta=true`` and nothing else. The
#: binary also carries ``/v1/messages/count_tokens``, ``cache_touch``,
#: ``/v1/models`` and ``/v1/messages/batches``; only ``count_tokens`` is
#: let in. After a CLI pin bump, a path this list does not know shows up
#: as a recorded 403 naming the path — never a silent pass. Add one here
#: only with the measurement that says the pinned CLI sends it.
API_PATHS: tuple[tuple[str, str], ...] = (
    ("POST", "v1/messages"),
    ("POST", "v1/messages/count_tokens"),
)
#: The query strings allowed on those paths (measured: ``beta=true``).
API_QUERIES: tuple[str, ...] = ("", "beta=true")

_HEAD_LIMIT = 65536           # one HTTP head, bytes (the CLI's is ~400)
_BODY_LIMIT = 256 * 1024 * 1024
_DETAIL_LIMIT = 120           # recorded free text, characters
_RECORD_LINE_LIMIT = 600     # one record event, characters
_RECORD_EVENTS = 5000         # events one gateway's record may hold, then a marker
#: Tunnels one gateway holds open at once. MEASURED (2026-12-10): an idle
#: tunnel — CONNECT, TLS, nothing sent — costs this process about 300 KB
#: for as long as it stays open, and a sandbox could open any number (400
#: took it from 38 MB to 160 MB). The bound is far above what the pinned
#: CLI opens; past it a new tunnel is refused before any TLS.
_MAX_TUNNELS = 64
#: Over-limit connections that may WAIT to be refused at once. A refusal
#: the peer cannot read is none: closed over a CONNECT still on its way,
#: it is lost to a broken pipe (CI on #242, Ubuntu). So an over-limit
#: connection is read to the end of its CONNECT first, as any other, and
#: then refused. That lets a peer which connects and sends nothing hold
#: its connection for the CONNECT timeout, so only this many do at a
#: time; the rest are closed unread, as every over-limit connection once
#: was. A descriptor and a few kilobytes each, and a number this process
#: chooses — never the sender's.
_MAX_REFUSING = 16
#: What a refused request may still send before the gateway closes, so the
#: session reads the refusal instead of a write error (see
#: :func:`_drain_request`): read and thrown away, never parsed — until it
#: goes quiet for this long, or this much time has passed in all, or this
#: many bytes have come.
_REFUSE_DRAIN_QUIET = 0.1
_REFUSE_DRAIN_SECONDS = 2.0
_REFUSE_DRAIN_LIMIT = 4 * 1024 * 1024
_CONNECT_TIMEOUT = 30.0       # srt writes the CONNECT at once
_HANDSHAKE_TIMEOUT = 10.0
_SHUTDOWN_TIMEOUT = 5.0      # the TLS close-notify wait (ssl's default is 300 s)
_UPSTREAM_TIMEOUT = 30.0     # the dial; a response waits as long as the CLI does
_READY_TIMEOUT = 30.0
_PING_TIMEOUT = 3.0
_ORPHAN_GRACE = 2.0
_SUN_PATH_LIMIT = 100        # bytes; macOS allows 104 including the NUL

_HOP_BY_HOP = ("connection", "keep-alive", "proxy-authenticate",
               "proxy-authorization", "proxy-connection", "te", "trailer",
               "transfer-encoding", "upgrade")
_NEVER_SENT = ("expect", "x-api-key") + _HOP_BY_HOP[3:]

#: Test seam. Production is None: the gateway resolves the endpoint host
#: under the resolved-address policy below. The tests set a dict
#: ``{"host", "port", "cafile"}``: dial that address and trust that CA
#: file — the server name it verifies is still the endpoint host. It is
#: read on the orchestrator side and travels to the process by pipe.
UPSTREAM_OVERRIDE: "dict[str, Any] | None" = None

#: Address classes an allow-listed NAME may not resolve to — srt's own
#: set for its direct dials (resolved-address-guard.js), which applies
#: none of it on the ``mitmProxy`` hop, so the gateway owns it here.
#: Private-use ranges are absent on purpose, as in srt: an intranet
#: endpoint is a legitimate profile choice. An IP-literal endpoint host
#: is an explicit choice and is never re-judged.
_DENIED_NETWORKS: tuple[str, ...] = (
    "127.0.0.0/8", "::1/128", "0.0.0.0/8", "::/128", "169.254.0.0/16",
    "fe80::/10", "224.0.0.0/4", "ff00::/8", "255.255.255.255/32",
    "100.100.100.200/32", "168.63.129.16/32", "192.0.0.192/32",
    "fd00:ec2::/32", "fd20:ce::254/128", "fd00:c1::a9fe:a9fe/128",
    "fd00:42::42/128", "fd00:a9fe:a9fe::1/128", "fd00:100::100:200/128",
)


class GatewayError(Exception):
    """A gateway fact the session runner turns into a named refusal."""


class GatewaySetupError(GatewayError):
    """Set-up failed: the session refuses before anything is launched."""


def mint_placeholder() -> str:
    """One session's placeholder: 256 bits, URL-safe, never a prefix of
    a real key format. The session's env carries it under today's name."""
    return secrets.token_urlsafe(32)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _text(value: object, hide: "Sequence[str]" = (), limit: int = _DETAIL_LIMIT) -> str:
    """Free text for a record: the secrets replaced, non-printables gone,
    bounded. Recorded text comes from the sandbox; none of it is trusted."""
    text = str(value)
    for secret in hide:
        if secret:
            text = text.replace(secret, "[hidden]")
    text = "".join(char if char.isprintable() else "?" for char in text)
    return text[:limit]


def socket_path_for(settings_path: Path, factory_root: Path) -> Path:
    """The session's socket path: derived from the settings path, so the
    next start of the same session finds what the last one left.

    Unix socket names are capped at 104 bytes on macOS and the sibling
    convention (``<settings>.json-gateway/gw.sock``) runs to 92–143 with
    real names, so the name is a digest under the factory root, with the
    system temp dir as the fallback for a root too long to fit. Both
    locations are unwritable from a sandbox (the write rules), and no
    sandbox can open an AF_UNIX socket at all.
    """
    resolved = Path(settings_path).expanduser().resolve()
    digest = _digest(str(resolved))[:16]
    under_root = Path(factory_root) / "gw" / f"{digest}.sock"
    if len(os.fsencode(under_root)) <= _SUN_PATH_LIMIT:
        return under_root
    return Path(tempfile.gettempdir()) / f"factory-gw-{digest}.sock"


def ping(path: Path, nonce: str | None = None, *,
         timeout: float = _PING_TIMEOUT) -> "str | None":
    """The nonce answered on ``path`` by a live gateway, or None when
    nothing answers there (or answers with another gateway's nonce when
    ``nonce`` is given). The handshake and the orphan sweep both ask
    this; a stale socket is one that no longer answers."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(path))
            client.sendall(b"PING\n")
            data = bytearray()
            while b"\n" not in data and len(data) < 256:
                chunk = client.recv(256)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return None
    line = data.decode("latin1").strip()
    if not line.startswith("PONG "):
        return None
    answered = line[len("PONG "):].strip()
    return answered if nonce in (None, answered) else None


def _file_identity(path: Path) -> "tuple[int, int, int]":
    """What tells a file from another one that reuses its inode number:
    its device, its inode number, and the inode's change time in
    nanoseconds. ext4 hands a freed number to the very next file; the
    new inode's change time is its own. Sound while the filesystem's
    clock separates the two files (ext4, tmpfs, overlayfs and APFS all
    do); where it would not, a live listener is what protects the path.

    The change time moves whenever the inode's metadata does (its mode,
    its links, a rename onto it). Nothing may touch the socket file
    after a gateway's start records this: the one chmod is the gateway
    process's, right after its bind and before that record. A later
    touch would only make the gateway leave its own stale file behind,
    which the next start clears.
    """
    status = path.stat()
    return (status.st_dev, status.st_ino, status.st_ctime_ns)


def _accepts_connections(path: Path) -> bool:
    """Something is LISTENING on ``path``: a connect succeeds. Asked
    before a gateway may bind — whatever the listener would answer. (A
    ping is the wrong question there: a live gateway busy in a handshake
    may not answer within the timeout, and must still never be taken
    for a stale file.)"""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(_PING_TIMEOUT)
            client.connect(str(path))
    except OSError:
        return False
    return True


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop(pid: int, grace: float = _ORPHAN_GRACE) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def sweep_orphans(sandbox_dir: Path, *, own_state: Path,
                  orchestrator_pid: int) -> "list[dict[str, Any]]":
    """Run before a gateway starts. For every gateway state file under
    ``sandbox_dir``: a gateway still answering is stopped when its
    orchestrator is gone (an orphan — a hard kill leaves one that is
    wedged past its pipe's end) and left alone when its orchestrator
    lives; this session's own stale socket is cleared. Returns what was
    stopped, for the record.

    Raises:
        GatewaySetupError: Another live gateway already owns this
            session's socket. Never kill it: its session is running.
    """
    stopped: "list[dict[str, Any]]" = []
    own = own_state.resolve()
    for state_file in sorted(Path(sandbox_dir).glob("*-gateway/state.json")):
        try:
            state = json.loads(state_file.read_text())
        except (OSError, ValueError):
            continue  # nothing legible there: not a gateway anyone can vouch for
        state_dir = state_file.parent.resolve()
        path = Path(str(state.get("socket") or ""))
        nonce = str(state.get("nonce") or "")
        if not path.is_absolute() or not nonce:
            continue
        answers = ping(path, nonce) is not None
        if not answers:
            if state_dir == own:
                # Nothing answered: a stale file — unless something still
                # ACCEPTS there (this session's gateway wedged past the
                # ping's timeout, or anything else on the path). A live
                # listener is never taken for a stale file, here any more
                # than at the bind: the session refuses by name instead.
                if _accepts_connections(path):
                    raise GatewaySetupError(
                        "something is listening on this session's credential "
                        f"gateway socket ({path}) and does not answer for the "
                        "gateway that owns it")
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        if _alive(state.get("orchestrator_pid")):
            if state_dir == own:
                raise GatewaySetupError(
                    "another live credential gateway owns this session's "
                    f"socket ({path}); its session is still running")
            continue  # a sibling session's, with its orchestrator alive
        pid = state.get("gateway_pid")
        if not _alive(pid):
            continue
        _stop(int(pid))
        with contextlib.suppress(OSError):
            path.unlink()
        stopped.append({"socket": str(path), "pid": int(pid),
                        "seat": state.get("seat")})
    return stopped


# ------------------------------------------------------ orchestrator side --

_LAUNCH_ENV_KEEP = ("PATH", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")

# The import root of the package THIS module was imported from, so the
# child imports that same package and no other (see _BOOTSTRAP). Taken
# from the package's own path, one step up: in a wheel install that is
# site-packages, in an editable one the checkout. (F-51's escape guard
# reads a ``__file__ … parent.parent`` chain as a checkout-bound resource
# path; this is neither a resource nor one.)
_PACKAGE_PARENT = str(Path(next(iter(factory.__path__))).resolve().parent)
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, {parent!r}); "
    "from factory.gateway import main; raise SystemExit(main())"
).format(parent=_PACKAGE_PARENT)


def _launch_env() -> "dict[str, str]":
    env = {name: os.environ[name] for name in _LAUNCH_ENV_KEEP
           if os.environ.get(name)}
    env.setdefault("PATH", os.defpath)
    return env


def _stderr_sink(state_dir: Path) -> "IO[bytes]":
    """Where the process's stderr goes: a file in its own state dir, so a
    start-up failure can be read back and a chatty child cannot block on
    a full pipe. Only the LAST line of it is ever reported."""
    return open(state_dir / "stderr.log", "wb")  # noqa: SIM115 — closed with the process


def _read_summary(state_dir: Path) -> "dict[str, Any] | None":
    try:
        summary = json.loads((state_dir / "summary.json").read_text())
    except (OSError, ValueError):
        return None
    return summary if isinstance(summary, dict) else None


def _summary_from_record(record: Path, exit_: str) -> "dict[str, Any]":
    """What a gateway that wrote no summary (it died) still recorded."""
    counts: "dict[str, Any]" = {
        "requests": 0, "statuses": {}, "hosts": [], "paths": {},
        "refusals": {}, "connects": 0, "bytes_in": 0, "bytes_out": 0,
        "scrubbed": 0}
    try:
        lines = record.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("kind")
        if kind == "request":
            counts["requests"] += 1
            path = str(event.get("path") or "?")
            counts["paths"][path] = counts["paths"].get(path, 0) + 1
            counts["bytes_in"] += int(event.get("bytes_in") or 0)
        elif kind == "refusal":
            reason = str(event.get("reason") or "?")
            counts["refusals"][reason] = counts["refusals"].get(reason, 0) + 1
        elif kind == "response":
            status = str(event.get("status") or "?")
            counts["statuses"][status] = counts["statuses"].get(status, 0) + 1
            counts["bytes_out"] += int(event.get("bytes_out") or 0)
            counts["scrubbed"] += int(event.get("scrubbed") or 0)
        elif kind == "connect":
            counts["connects"] += 1
        elif kind == "record_full":
            # the record stopped early: these counts are a LOWER bound
            counts["record_full"] = True
    counts["exit"] = exit_
    return counts


class CredentialGateway:
    """One session's credential gateway, from the orchestrator's side.

    Nothing starts at construction: the placeholder is minted and the
    paths derived, so the seat env and the srt settings can be built
    before any process exists. :meth:`start` is the pre-launch hook the
    real :func:`factory.sandbox.run_sandboxed` calls just before it
    launches srt — a run that is stubbed or skipped never starts a
    gateway, and a session that skips the hook has no socket and so no
    way to its provider. :meth:`dead` is its abort hook.

    Attributes:
        placeholder: The session's placeholder, for the seat env.
        socket: The unix socket srt is routed to.
        ca_cert: The public certificate the session trusts (appears at
            :meth:`start`).
        state_dir: Host-side state and record, beside the settings file
            and swept with the run (``cleanup_run``'s prefix glob).
        record_path: The JSONL record, one event per line.
    """

    def __init__(self, *, kind: str, base_url: str, credential: str,
                 settings_path: Path, factory_root: Path | None, seat: str,
                 run_id: str | None = None, task_id: str | None = None,
                 timeout_sec: float,
                 upstream: "dict[str, Any] | None" = None) -> None:
        parts = urlsplit(base_url)
        host = parts.hostname or ""
        # What a refusal may say about the URL: never its userinfo, which
        # is not the gateway's to echo.
        shown = f"//{parts.netloc.rpartition('@')[2]}{parts.path}"
        if not host:
            raise GatewaySetupError(
                f"the {kind} provider base URL names no host: {shown!r}")
        try:
            port = parts.port
        except ValueError as exc:
            raise GatewaySetupError(
                f"the {kind} provider base URL names an invalid port: "
                f"{shown!r}") from exc
        # The provider leg is TLS to a NAMED host: verified against that
        # name, and routed by srt on exactly that name. A plain-http
        # endpoint would put the credential on the wire unencrypted; an
        # address literal has no name to verify and none to route. Neither
        # can be carried, and each is refused HERE — by name, before the
        # session is launched — not per request from inside the relay.
        if parts.scheme.lower() != "https":
            raise GatewaySetupError(
                f"the {kind} provider base URL is not https "
                f"(scheme {parts.scheme or 'none'!r}): {shown!r}. The "
                "credential gateway speaks TLS to the provider and carries "
                "no plain-HTTP endpoint")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass                                   # a name
        else:
            raise GatewaySetupError(
                f"the {kind} provider base URL names an address literal, "
                f"not a host: {shown!r}. The credential gateway verifies "
                "the provider by its name and carries named hosts only")
        # A secret can ride a URL — in its userinfo, its query or its
        # fragment — and the base URL is the session's environment
        # (``ANTHROPIC_BASE_URL``): AC-1 forbids exactly that. Refused by
        # name, like the rest, and ``shown`` never carries these parts.
        where = ("The provider base URL is a named https host and a path; "
                 "one that carries a secret would put it in the session's "
                 "environment")
        if parts.username is not None or parts.password is not None:
            raise GatewaySetupError(
                f"the {kind} provider base URL carries a userinfo: {shown!r}. "
                + where)
        if parts.query:
            raise GatewaySetupError(
                f"the {kind} provider base URL carries a query string: "
                f"{shown!r}. " + where)
        if parts.fragment:
            raise GatewaySetupError(
                f"the {kind} provider base URL carries a fragment: {shown!r}. "
                + where)
        self.kind, self.host = kind, host.lower()
        self.port = port or 443
        self.base_path = parts.path.rstrip("/")
        self._credential = credential
        self.settings_path = Path(settings_path)
        root = (Path(factory_root) if factory_root is not None
                else self.settings_path.parent.parent)
        self.socket = socket_path_for(self.settings_path, root)
        self.state_dir = self.settings_path.with_name(
            self.settings_path.name + "-gateway")
        self.record_path = self.state_dir / "gateway.jsonl"
        self.seat, self.run_id, self.task_id = seat, run_id, task_id
        self.timeout_sec = float(timeout_sec)
        self._upstream = upstream if upstream is not None else UPSTREAM_OVERRIDE
        self.placeholder = mint_placeholder()
        self.nonce = secrets.token_hex(16)
        self._proc: "subprocess.Popen[bytes] | None" = None
        self._summary: "dict[str, Any] | None" = None
        self._orphaned: "list[dict[str, Any]]" = []
        self._why_exit = ""
        # the socket file this one bound: device, inode number, change time
        self._identity: "tuple[int, int, int] | None" = None

    @property
    def ca_cert(self) -> Path:
        return self.state_dir / "ca.pem"

    @property
    def pid(self) -> int:
        if self._proc is None:
            raise GatewayError("the credential gateway has not been started")
        return self._proc.pid

    def route(self) -> "dict[str, Any]":
        """The srt ``network.mitmProxy`` block: this socket, this host."""
        return {"socketPath": str(self.socket), "domains": [self.host]}

    def dead(self) -> bool:
        """True once the process has exited — the abort hook."""
        return self._proc is not None and self._proc.poll() is not None

    def refusals(self) -> "dict[str, int]":
        """Refusal counts by reason: from the record while the gateway
        runs, from the summary once its state is swept."""
        if self._summary is not None:
            return dict(self._summary["refusals"])
        return _summary_from_record(self.record_path, EXIT_DIED)["refusals"]

    def start(self) -> CredentialGateway:
        """Sweep, spawn, and prove the socket is this gateway's.

        Raises:
            GatewaySetupError: Named, for every failure: the process did
                not start or did not report ready, its TLS set-up failed,
                or the socket is missing or stale.
        """
        if self._proc is not None:
            return self
        self._summary = None
        self._why_exit = ""
        self.state_dir.parent.mkdir(parents=True, exist_ok=True)
        self._orphaned = sweep_orphans(
            self.state_dir.parent, own_state=self.state_dir,
            orchestrator_pid=os.getpid())
        self.state_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        for stale in ("summary.json", "stderr.log"):
            with contextlib.suppress(OSError):
                (self.state_dir / stale).unlink()
        self.socket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        config = {
            "socket": str(self.socket), "state_dir": str(self.state_dir),
            "nonce": self.nonce, "kind": self.kind, "host": self.host,
            "port": self.port, "base_path": self.base_path,
            "placeholder": self.placeholder, "credential": self._credential,
            "api_paths": [list(pair) for pair in API_PATHS],
            "api_queries": list(API_QUERIES),
            "deadline": time.time() + self.timeout_sec,
            "seat": self.seat, "run_id": self.run_id, "task_id": self.task_id,
            "orchestrator_pid": os.getpid(), "upstream": self._upstream,
        }
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _BOOTSTRAP],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=_stderr_sink(self.state_dir),
                cwd=str(self.state_dir), env=_launch_env())
        except OSError as exc:
            self._abandon()
            raise GatewaySetupError(
                f"the credential gateway could not be started: {exc}") from exc
        assert self._proc.stdin is not None and self._proc.stdout is not None
        try:
            self._proc.stdin.write((json.dumps(config) + "\n").encode())
            self._proc.stdin.flush()
            line = self._first_line()
        except OSError as exc:
            self._abandon()
            raise GatewaySetupError(
                f"the credential gateway did not start: {exc}") from exc
        if not line.startswith("READY "):
            self._abandon()
            raise GatewaySetupError(
                "the credential gateway did not start: " + self._why(line))
        answered = ping(self.socket, self.nonce)
        if answered is not None:
            with contextlib.suppress(OSError):
                self._identity = _file_identity(self.socket)
        if answered is None:
            reason = (f"exit {self._proc.poll()}" if self._proc is not None
                      else "?")
            self._abandon()
            raise GatewaySetupError(
                "the credential gateway's socket is missing or stale: it "
                f"did not answer on {self.socket} ({reason})")
        return self

    def _first_line(self) -> str:
        assert self._proc is not None and self._proc.stdout is not None
        # select.select, not a Selector: F-126's guard reads ANY ``.register()``
        # call under factory/ as a gate-rule registration (test_f126).
        import select

        readable, _, _ = select.select(
            [self._proc.stdout], [], [], _READY_TIMEOUT)
        if not readable:
            return ""
        return self._proc.stdout.readline().decode("utf-8", "replace").strip()

    def _why(self, line: str) -> str:
        hide = (self._credential, self.placeholder)
        if line.startswith("ERROR "):
            try:
                reason = json.loads(line[len("ERROR "):]).get("error", "")
            except ValueError:
                reason = ""
            if reason:
                return _text(reason, hide, 400)
        tail = ""
        with contextlib.suppress(OSError):
            raw = (self.state_dir / "stderr.log").read_bytes()[-2000:]
            tail = raw.decode("utf-8", "replace").strip().splitlines()[-1]
        return _text(tail or f"exit {self._why_exit or '?'}", hide, 400)

    def _abandon(self) -> None:
        """A start that failed: nothing is left running, and a later
        :meth:`start` begins again rather than trusting a dead process."""
        reason = ""
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
            reason = str(proc.returncode)
        if not _accepts_connections(self.socket):   # nothing listens: stale
            with contextlib.suppress(OSError):
                self.socket.unlink()
        self._why_exit = reason

    def close(self, grace: float = _SHUTDOWN_TIMEOUT) -> "dict[str, Any]":
        """Revoke: end the gateway if it is still running, and return its
        summary (how it ended, and what it saw). Idempotent."""
        if self._summary is not None:
            return self._summary
        proc = self._proc
        if proc is None:
            self._summary = _summary_from_record(self.record_path,
                                                 EXIT_NOT_STARTED)
        else:
            killed = False
            if proc.poll() is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(b"REVOKE\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    killed = True
                    proc.kill()
                    proc.wait()
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()
            summary = _read_summary(self.state_dir)
            if summary is None:
                summary = _summary_from_record(
                    self.record_path, EXIT_KILLED if killed else EXIT_DIED)
            elif killed:
                summary["exit"] = EXIT_KILLED
            self._summary = summary
        self._summary.setdefault("kind", self.kind)
        self._summary.setdefault("host", self.host)
        self._summary["orphaned"] = self._orphaned
        self._drop_own_socket()
        return self._summary

    def _drop_own_socket(self) -> None:
        """A gateway that died left its socket file on disk (only a clean
        exit removes it); its close removes that file and nothing else.
        A successor on the same session key binds a new file on the same
        path and must keep it. Two rules, each covering what the other
        cannot. (Found on CI, Ubuntu's ext4: a freed inode number goes to
        the very next file, so closing a hard-killed gateway unlinked the
        successor's live socket — its number was the dead one's.)

        - A path something accepts connections on belongs to whoever is
          listening there. This gateway's process is dead, so that is not
          us, whatever the numbers say: the rule the sweep and the bind
          already follow.
        - With nothing listening, the file is ours exactly when its whole
          identity equals the one recorded at our start: device, inode
          number and the inode's change time. A reused number brings a
          new change time with it. Numbers can still agree on a
          filesystem whose clock is too coarse to tell two files made in
          the same tick apart, which is what the first rule is for.
        """
        if self._identity is None or self._proc is None or not self.dead():
            return
        with contextlib.suppress(OSError):
            if _accepts_connections(self.socket):
                return
            if _file_identity(self.socket) == self._identity:
                self.socket.unlink()


# ----------------------------------------------------------- process side --

@dataclasses.dataclass
class _Decision:
    """What the policy decided about one request."""

    reason: str = ""            # set: the request is refused, by this reason
    detail: str = ""
    method: str = ""
    path: str = ""
    query: str = ""
    headers: "list[tuple[str, str]]" = dataclasses.field(default_factory=list)
    body_length: int = 0
    close: bool = False

    @property
    def refused(self) -> bool:
        return bool(self.reason)


class _BadHead(Exception):
    """A head could not be read: EOF, a timeout, or over the limit."""


class _Conn:
    """One stream's read side with a leftover buffer, so a read that
    ran past a head never loses the bytes after it."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader, self.buf = reader, bytearray()

    async def _fill(self, limit: int, timeout: "float | None") -> None:
        try:
            chunk = await asyncio.wait_for(self._reader.read(65536), timeout)
        except asyncio.TimeoutError as exc:
            raise _BadHead("timeout") from exc
        if not chunk:
            raise _BadHead("eof")
        self.buf += chunk
        if len(self.buf) > limit:
            raise _BadHead("too large")

    async def head(self, timeout: "float | None" = None) -> bytes:
        """Everything before the blank line (not only a request's)."""
        while b"\r\n\r\n" not in self.buf:
            await self._fill(_HEAD_LIMIT, timeout)
        head, _, tail = bytes(self.buf).partition(b"\r\n\r\n")
        self.buf = bytearray(tail)
        return head

    async def take(self, count: int) -> bytes:
        """Up to ``count`` buffered-or-read bytes (a body on its way through)."""
        while not self.buf:
            await self._fill(_HEAD_LIMIT, None)
        out = bytes(self.buf[:count])
        del self.buf[:count]
        return out

    async def take_exact(self, count: int) -> bytes:
        """Exactly ``count`` bytes, across as many reads as it takes."""
        while len(self.buf) < count:
            await self._fill(_BODY_LIMIT, None)
        out = bytes(self.buf[:count])
        del self.buf[:count]
        return out

    async def take_line(self, timeout: "float | None" = None) -> bytes:
        """One line, its newline included (chunked framing; and the first
        line on the socket, which may not be HTTP-framed at all)."""
        while b"\n" not in self.buf:
            await self._fill(_HEAD_LIMIT, timeout)
        line, _, tail = bytes(self.buf).partition(b"\n")
        self.buf = bytearray(tail)
        return line + b"\n"


_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

#: Any byte below 0x20 but tab, and DEL. Searched in a head whose CRLF
#: pairs were removed first, so what is left below 0x20 is a line break
#: that is not CRLF, or another control character.
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")


def _parse_head(head: bytes) -> "tuple[str, list[tuple[str, str]]]":
    """The first line and ``(name, value)`` headers, names lowercased.
    A header line that is not ``token: value``, whole on one line, is
    refused: never interpreted. A folded (continuation) line is among them
    — its name would start with whitespace, which no token does — so
    forwarded as read it could never unfold into the header before it.

    So is a control character anywhere in the head. Header lines are
    forwarded as they were read, one ``name: value`` each, so a bare LF or
    CR inside a value would reach the provider as a second line the
    policy never saw: another ``host``, a ``transfer-encoding``, an
    ``x-api-key`` (found on the hostile pass, to an LF-tolerant origin).
    A tab and bytes above ASCII are a value's own, and pass.
    """
    if _CONTROL.search(head.replace(b"\r\n", b"")):
        raise _BadHead("control character in the head")
    lines = head.split(b"\r\n")
    headers: "list[tuple[str, str]]" = []
    for raw in lines[1:]:
        line = raw.decode("latin1")
        name, colon, value = line.partition(":")
        name = name.lower()
        if not colon or not _TOKEN.match(name):
            raise _BadHead("malformed header")
        headers.append((name, value.strip(" \t")))
    return lines[0].decode("latin1"), headers


class _Scrubbed:
    """Everything that flows back to the session, with the real
    credential replaced by an equal-length run of ``*`` — so the framing
    (a ``content-length``) is untouched.

    Holds back only the longest suffix that is a PROPER PREFIX of the
    credential, so an occurrence split across two reads is caught and one
    that ends a body is too. (A fixed-length tail, flushed unchecked at
    the end, leaked both — F-133 Stage 1.) At the end of each response
    body the hold is a strict prefix and passes through unchanged.
    """

    def __init__(self, writer: asyncio.StreamWriter, secret: bytes) -> None:
        self._writer, self._secret, self._hold = writer, secret, b""
        self.hits = 0

    def write(self, data: bytes) -> None:
        buffer = self._hold + data
        emit, self._hold = buffer, b""
        for keep in range(min(len(self._secret) - 1, len(buffer)), 0, -1):
            if buffer.endswith(self._secret[:keep]):
                emit, self._hold = buffer[:-keep], buffer[-keep:]
                break
        if self._secret in emit:
            self.hits += emit.count(self._secret)
            emit = emit.replace(self._secret, b"*" * len(self._secret))
        if emit:
            self._writer.write(emit)

    async def drain(self) -> None:
        await self._writer.drain()

    def finish(self) -> None:
        if self._hold:
            self._writer.write(self._hold)
            self._hold = b""


def _empty_counts() -> "dict[str, Any]":
    return {"requests": 0, "statuses": {}, "hosts": [], "paths": {},
            "refusals": {}, "connects": 0, "bytes_in": 0, "bytes_out": 0,
            "scrubbed": 0}


class _Recorder:
    """The host-side record: one JSON event per line, plus the counts the
    summary carries onto the session record. Strings from the sandbox are
    scrubbed, made printable and bounded before they are written.

    Bounded in line length AND in line count: every connection the sandbox
    can make costs one event, so a session reconnecting in a loop would
    write the disk full. Past :data:`_RECORD_EVENTS` the record stops with
    one line saying so; the counts go on exactly (the summary carries
    them), so a full record narrows what can be read back and never
    changes it.
    """

    def __init__(self, path: Path, hide: "Sequence[str]") -> None:
        # Touches no file: a gateway that has not claimed its socket yet
        # (or lost the claim to a live one on the same session key) must
        # leave the record on disk exactly as it is.
        self._path, self._hide = Path(path), tuple(hide)
        self.counts: "dict[str, Any]" = _empty_counts()
        self.events, self.full = 0, False

    def reset(self) -> None:
        """A fresh record for THIS gateway — never the last attempt's.
        Called once its socket is claimed."""
        self.counts = _empty_counts()
        self.events, self.full = 0, False
        with contextlib.suppress(OSError):
            self._path.write_bytes(b"")

    def _write(self, event: "dict[str, Any]") -> None:
        # No \uXXXX escaping: a non-ASCII character is one character here,
        # not six, so a bounded detail stays a bounded line.
        line = json.dumps(event, ensure_ascii=False)
        if len(line) > _RECORD_LINE_LIMIT:      # then its text goes first
            line = json.dumps({key: (_text(value, self._hide, 40)
                                     if isinstance(value, str) else value)
                               for key, value in event.items()},
                              ensure_ascii=False)
        with contextlib.suppress(OSError):
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def _emit(self, name: str, **fields: Any) -> None:
        if self.events >= _RECORD_EVENTS:
            if not self.full:
                self.full = True
                self._write({"t": round(time.time(), 3), "kind": "record_full",
                             "events": self.events,
                             "note": "the record's bound: no further event "
                                     "is written; the summary's counts are whole"})
            return
        self.events += 1
        event: "dict[str, Any]" = {"t": round(time.time(), 3)}
        for key, value in fields.items():
            event[key] = (_text(value, self._hide) if isinstance(value, str)
                          else value)
        event["kind"] = name          # last: no field can rename an event
        self._write(event)

    def connect(self, host: str) -> None:
        self.counts["connects"] += 1
        if host not in self.counts["hosts"]:
            self.counts["hosts"].append(host)
        self._emit("connect", host=host)

    def refusal(self, reason: str, detail: str = "") -> None:
        self.counts["refusals"][reason] = self.counts["refusals"].get(
            reason, 0) + 1
        self._emit("refusal", reason=reason, detail=detail)

    def request(self, decision: _Decision, head_bytes: int) -> None:
        self.counts["requests"] += 1
        self.counts["paths"][decision.path] = self.counts["paths"].get(
            decision.path, 0) + 1
        self.counts["bytes_in"] += head_bytes + decision.body_length
        self._emit("request", method=decision.method, path=decision.path,
                   query=decision.query, bytes_in=head_bytes + decision.body_length)

    def response(self, status: int, path: str, bytes_out: int,
                 scrubbed: int, ms: int) -> None:
        self.counts["statuses"][str(status)] = self.counts["statuses"].get(
            str(status), 0) + 1
        self.counts["bytes_out"] += bytes_out
        self.counts["scrubbed"] += scrubbed
        self._emit("response", status=status, path=path, bytes_out=bytes_out,
                   scrubbed=scrubbed, ms=ms)

    def event(self, name: str, **fields: Any) -> None:
        self._emit(name, **fields)

    def summary(self, **extra: Any) -> "dict[str, Any]":
        return {**self.counts, "hosts": sorted(self.counts["hosts"]),
                "record_events": self.events, "record_full": self.full,
                **extra}


class _Gateway:
    """One gateway process's policy and state."""

    def __init__(self, config: "dict[str, Any]") -> None:
        self.kind = str(config["kind"])
        self.host = str(config["host"]).lower()
        self.port = int(config["port"])
        self.base_path = str(config["base_path"])
        self.placeholder = str(config["placeholder"])
        self.credential = str(config["credential"])
        self.api_paths = {(str(method), str(path))
                          for method, path in config["api_paths"]}
        self.api_queries = {str(query) for query in config["api_queries"]}
        self.deadline = float(config["deadline"])
        self.upstream = config.get("upstream") or None
        self.recorder = _Recorder(Path(config["state_dir"]) / "gateway.jsonl",
                                  self.hide)
        self.tasks: "set[asyncio.Task[None]]" = set()
        self.stop = asyncio.Event()
        self.nonce = str(config["nonce"])
        self.seat = str(config.get("seat") or "")
        self.exit_reason = EXIT_DEADLINE     # unless the pipe ends first
        self.server_context: "ssl.SSLContext | None" = None
        self.client_context: "ssl.SSLContext | None" = None

    @property
    def authority(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def hide(self) -> "tuple[str, str]":
        return self.credential, self.placeholder

    def host_header(self) -> str:
        """The ``Host`` the upstream is sent: the endpoint's own form (a
        default port is not spelled, as the CLI does not spell it)."""
        return self.host if self.port == 443 else self.authority

    def policy(self, line: str, headers: "list[tuple[str, str]]") -> _Decision:
        """Whether a request may be forwarded, and why not if not.

        ALL must hold: the exact HTTP shape the pinned CLI sends, a
        method/path/query on the list, the session's own host, and this
        session's own placeholder. The first failed check names itself.
        """
        decision = _Decision(headers=headers)
        parts = line.split(" ")
        if len(parts) != 3 or parts[2] != "HTTP/1.1":
            return dataclasses.replace(
                decision, reason=UNSUPPORTED_REQUEST, detail=line)
        method, target = parts[0], parts[1]
        if (not target.startswith("/") or target.startswith("//")
                or "#" in target):
            return dataclasses.replace(decision, reason=ANOTHER_PATH,
                                       detail=target)
        path, _, query = target.partition("?")
        prefix = self.base_path + "/"
        relative = path[len(prefix):] if path.startswith(prefix) else ""
        if (method, relative) not in self.api_paths:
            return dataclasses.replace(decision, reason=ANOTHER_PATH,
                                       detail=target)
        if query not in self.api_queries:
            return dataclasses.replace(decision, reason=ANOTHER_PATH,
                                       detail=target)
        decision.method, decision.path, decision.query = method, path, query

        def tokens(name: str) -> "set[str]":
            return {token.strip().lower()
                    for called, value in headers if called == name
                    for token in value.split(",")}

        if any(name in _NEVER_SENT for name, _ in headers):
            return dataclasses.replace(
                decision, reason=UNSUPPORTED_REQUEST,
                detail="a header or framing the pinned CLI never sends")
        if tokens("connection") - {"keep-alive", "close"}:
            return dataclasses.replace(
                decision, reason=UNSUPPORTED_REQUEST, detail="connection")
        decision.close = "close" in tokens("connection")
        hosts = [value.strip().lower() for name, value in headers
                 if name == "host"]
        allowed = ({self.host} if self.port != 443
                   else {self.host, self.authority})
        if len(hosts) != 1 or hosts[0] not in allowed:
            return dataclasses.replace(
                decision, reason=ANOTHER_HOST,
                detail=hosts[0] if hosts else "no Host header")
        expected = ("Bearer " + self.placeholder).encode()
        auths = [value.encode("latin1") for name, value in headers
                 if name == "authorization"]
        if not auths:
            return dataclasses.replace(decision, reason=MISSING_PLACEHOLDER)
        if len(auths) != 1 or not hmac.compare_digest(auths[0], expected):
            return dataclasses.replace(decision, reason=OTHER_PLACEHOLDER)
        lengths = [value for name, value in headers if name == "content-length"]
        # ASCII digits only: Latin-1 "²" is a digit to str.isdigit() and
        # not one to int(), which would drop the connection unrecorded.
        if (len(lengths) != 1 or not lengths[0].isascii()
                or not lengths[0].isdigit()
                or int(lengths[0]) > _BODY_LIMIT):
            return dataclasses.replace(
                decision, reason=UNSUPPORTED_REQUEST,
                detail="no single content-length")
        decision.body_length = int(lengths[0])
        return decision

    def refuse(self, reason: str, detail: str = "") -> None:
        self.recorder.refusal(reason, detail)

    def vetted(self, answers: "list[tuple[int, str]]",
               own: "set[str]") -> "str | None":
        """The first resolved address the gateway may dial.

        Args:
            answers: ``(family, address)`` the endpoint host resolved to.
            own: Addresses assigned to this host's interfaces.

        srt applies its resolved-address check to its own direct dials
        and to none of the ``mitmProxy`` hop, so a name that resolves to
        loopback, link-local, a metadata endpoint, multicast, the
        unspecified address or this host itself must be refused here.
        """
        denied = [ipaddress.ip_network(net) for net in _DENIED_NETWORKS]
        local = {ipaddress.ip_address(address) for address in own}
        for _, answer in answers:
            address = ipaddress.ip_address(answer.split("%")[0])
            address = getattr(address, "ipv4_mapped", None) or address
            if any(address in net for net in denied) or address in local:
                continue
            return str(address)
        return None

    async def connect_upstream(self) -> "tuple[asyncio.StreamReader, asyncio.StreamWriter]":
        """Open the provider leg: real TLS, verified against the endpoint
        host, dialed by a vetted address."""
        assert self.client_context is not None
        if self.upstream is not None:
            address = str(self.upstream["host"])
            port = int(self.upstream["port"])
        else:
            port = self.port
            try:
                ipaddress.ip_address(self.host)
            except ValueError:                      # a name: resolve and vet
                loop = asyncio.get_running_loop()
                infos = await loop.getaddrinfo(
                    self.host, port, family=socket.AF_UNSPEC,
                    type=socket.SOCK_STREAM)
                local = await _own_addresses(loop)
                address = self.vetted(
                    [(int(info[0]), str(info[4][0])) for info in infos],
                    {str(info[4][0]) for info in local}) or ""
                if not address:
                    raise ConnectionRefusedError(
                        f"{self.host} resolves only to addresses the "
                        "credential gateway refuses to dial")
        options: "dict[str, Any]" = {"ssl_shutdown_timeout": _SHUTDOWN_TIMEOUT}
        reader, writer = await asyncio.open_connection(
            address, port, ssl=self.client_context, server_hostname=self.host,
            ssl_handshake_timeout=_UPSTREAM_TIMEOUT, **options)
        return reader, writer


async def _own_addresses(loop: asyncio.AbstractEventLoop) -> "list[Any]":
    """This host's own interface addresses — srt's "one of this host's
    addresses" class. Best effort: a host whose name does not resolve
    loses that one class, never its provider leg."""
    try:
        return await loop.getaddrinfo(socket.gethostname(), None,
                                      family=socket.AF_UNSPEC)
    except OSError:
        return []


def _refusal(reason: str, detail: str = "") -> bytes:
    """The 403 the session reads: Anthropic's error shape, the reason in
    words, ``connection: close`` so nothing after it is read."""
    message = f"credential gateway refused the request: {reason}"
    if detail:
        message += f" ({_text(detail)})"     # its own request, bounded
    body = json.dumps({"type": "error", "error": {
        "type": "permission_error", "message": message}}).encode()
    return (b"HTTP/1.1 403 Refused\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)


def _bad_gateway(detail: str) -> bytes:
    body = json.dumps({"type": "error", "error": {
        "type": "api_error",
        "message": f"the credential gateway could not reach the provider "
                   f"({detail})"}}).encode()
    return (b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)


async def _relay_chunked(response: _Conn, out: _Scrubbed) -> int:
    """Pass a chunked body through as it arrives, framing and all, and
    return the number of BODY bytes (the data inside the chunks). The
    framing is relayed verbatim, so the session sees exactly what the
    provider sent; it is still parsed here, because only the parser knows
    when the last chunk has gone by (a body's data may hold newlines).
    """
    body = 0
    while True:
        line = await response.take_line()            # a chunk-size line
        size = line.split(b";", 1)[0].strip()
        if not size or size.lstrip(b"0123456789abcdefABCDEF"):
            raise ValueError("chunk size")           # a line that is not one
        length = int(size, 16)
        out.write(line)
        if length == 0:
            while True:                              # trailers, then the end
                trailer = await response.take_line()
                out.write(trailer)
                if trailer in (b"\r\n", b"\n", b""):
                    break
            return body
        data = await response.take_exact(length)
        body += length
        out.write(data)
        out.write(await response.take_exact(2))      # the CRLF after the data
        await out.drain()


_DROP_HEADERS = ("connection", "keep-alive", "proxy-authenticate",
                 "proxy-authorization", "proxy-connection", "te", "trailer",
                 "upgrade")


async def _forward(gateway: _Gateway, conn: _Conn,
                   client: asyncio.StreamWriter, decision: _Decision,
                   leg: "dict[str, Any]") -> bool:
    """Relay one allowed request upstream and its response back.

    Returns:
        Whether the client connection stays open for another request.

    The real credential is written in exactly one place — the upstream
    ``authorization`` — and the upstream leg is one keep-alive connection
    per client connection, so an established session pays no extra
    handshake per request. The body is streamed, never buffered whole. A
    leg that fails answers 502 (the CLI retries) and is dropped; nothing
    is retried here, where a body is already gone.
    """
    started = time.monotonic()
    secret = gateway.credential.encode()
    answered = False          # any byte of this response already relayed
    try:
        if leg.get("writer") is None:
            leg["reader"], leg["writer"] = await gateway.connect_upstream()
        upstream_reader, upstream_writer = leg["reader"], leg["writer"]
        target = decision.path + ("?" + decision.query if decision.query else "")
        head = [f"{decision.method} {target} HTTP/1.1".encode("latin1"),
                b"host: " + gateway.host_header().encode("latin1")]
        for name, value in decision.headers:
            if name in _HOP_BY_HOP or name == "host":
                continue
            if name == "authorization":
                # THE swap: the session's placeholder out, the real one in
                head.append(b"authorization: Bearer " + secret)
            else:
                head.append(f"{name}: {value}".encode("latin1"))
        head.append(b"connection: keep-alive")
        head_bytes = b"\r\n".join(head) + b"\r\n\r\n"
        gateway.recorder.request(decision, len(head_bytes))
        upstream_writer.write(head_bytes)
        await upstream_writer.drain()
        remaining = decision.body_length
        while remaining > 0:
            chunk = await conn.take(min(remaining, 65536))
            remaining -= len(chunk)
            upstream_writer.write(chunk)
            await upstream_writer.drain()
        response = _Conn(upstream_reader)
        status_line, response_headers = _parse_head(await response.head())
        status = int(status_line.split(" ")[1])
        lower = dict(response_headers)
        connection = {token.strip().lower()
                      for name, value in response_headers if name == "connection"
                      for token in value.split(",")}
        keep = "close" not in connection
        chunked = "chunked" in lower.get("transfer-encoding", "").lower()
        until_close = "content-length" not in lower and not chunked
        out = _Scrubbed(client, secret)
        answered = True
        out.write(status_line.encode("latin1") + b"\r\n")
        for name, value in response_headers:
            if name not in _DROP_HEADERS:
                out.write(f"{name}: {value}\r\n".encode("latin1"))
        out.write(b"connection: " + (b"keep-alive" if keep else b"close")
                  + b"\r\n\r\n")
        # The body is read from ONE reader by the framing the provider used,
        # and nothing is relayed ahead of its parser. (An earlier shape
        # relayed the bytes that arrived with the head raw and then parsed
        # chunk lines from what was left — on a stream that had already
        # delivered its last chunk that wait never ends.)
        sent = 0
        if until_close:
            while True:
                try:
                    chunk = await response.take(65536)
                except _BadHead as exc:
                    if exc.args[0] != "eof":
                        raise        # anything else is an error, as ever
                    break             # the provider's end of stream IS the body's end:
                    #                  a normal end, so the held tail is
                    #                  written and the response recorded
                out.write(chunk)
                sent += len(chunk)
                await out.drain()
        elif chunked:
            sent += await _relay_chunked(response, out)
        else:
            left = int(lower["content-length"])
            while left > 0:
                chunk = await response.take_exact(min(left, 65536))
                left -= len(chunk)
                sent += len(chunk)
                out.write(chunk)
                await out.drain()
        out.finish()
        await out.drain()
        gateway.recorder.response(status, decision.path, sent, out.hits,
                                  int((time.monotonic() - started) * 1000))
        if until_close:
            leg.clear()            # the provider ended that leg itself
            return False
        return keep and not decision.close
    except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError,
            OSError, _BadHead, ValueError, IndexError) as exc:
        leg.clear()
        gateway.recorder.event("upstream_error", error=type(exc).__name__,
                               path=decision.path,
                               stage="response" if answered else "request")
        if not answered:
            # nothing of this response went out: the CLI retries a 502
            client.write(_bad_gateway(_text(type(exc).__name__)))
            with contextlib.suppress(ConnectionError, OSError):
                await client.drain()
        return False


# --------------------------------------------------------- TLS materials --

def _client_context(upstream: "dict[str, Any] | None") -> ssl.SSLContext:
    """The provider leg's TLS: the host's roots, the endpoint host's name
    verified. A host with no trust store, or a test CA that cannot be
    loaded, is a named set-up failure — before any session starts."""
    try:
        context = ssl.create_default_context()
        if upstream is not None:
            context.load_verify_locations(cafile=str(upstream["cafile"]))
        loaded = context.cert_store_stats()
    except (OSError, ssl.SSLError, ValueError) as exc:
        raise GatewaySetupError(
            "TLS set-up failed: no CA trust to verify the provider with "
            f"({type(exc).__name__}: {exc})") from exc
    if not any(loaded.values()):
        raise GatewaySetupError(
            "TLS set-up failed: this host holds no CA certificate to "
            "verify the provider with")
    context.set_alpn_protocols(["http/1.1"])
    return context


def _server_context(state_dir: Path, host: str) -> "tuple[ssl.SSLContext, bytes]":
    """TLS for the session's own leg: an ephemeral CA and ONE leaf, for the
    session's endpoint host only.

    Where the keys live: the CA key exists only in this process's memory
    and dies with it; it is never written anywhere. The leaf key is
    written once — a 0600 file in the gateway's 0700 state dir, inside
    the denied factory root — because Python's ``ssl`` loads a chain from
    a file and from nothing else, and it is unlinked the moment
    ``load_cert_chain`` returns. Only the CA's public certificate stays
    on disk, for the session's ``NODE_EXTRA_CA_CERTS``.

    The leaf carries SKI and AKI: Python 3.13's verifier is strict and
    rejects a leaf without them (Node's is not, so the omission would
    hide until another client came along).
    """
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    # Named imports from the module itself: which submodule names are
    # attributes of their package differs between cryptography versions
    # (pyright refuses ``x509.oid`` on 46.x and takes it on 50.x and 51.x).
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.timezone.utc)

    def name(common: str) -> Any:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])

    def usage(**flags: bool) -> Any:
        base: "dict[str, bool]" = dict(
            digital_signature=False, content_commitment=False,
            key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False)
        base.update(flags)
        return x509.KeyUsage(**base)

    try:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca = (x509.CertificateBuilder()
              .subject_name(name("software-factory credential gateway"))
              .issuer_name(name("software-factory credential gateway"))
              .public_key(ca_key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(now - datetime.timedelta(minutes=5))
              .not_valid_after(now + datetime.timedelta(days=1))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                             critical=True)
              .add_extension(usage(key_cert_sign=True, crl_sign=True),
                             critical=True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                  ca_key.public_key()), critical=False)
              .sign(ca_key, hashes.SHA256()))
        try:
            names: Any = [x509.IPAddress(ipaddress.ip_address(host))]
        except ValueError:
            names = [x509.DNSName(host)]
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        leaf = (x509.CertificateBuilder()
                .subject_name(name(host)).issuer_name(ca.subject)
                .public_key(leaf_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName(names), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                               critical=True)
                .add_extension(x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(usage(digital_signature=True, key_agreement=True),
                               critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                    leaf_key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    ca_key.public_key()), critical=False)
                .sign(ca_key, hashes.SHA256()))
        del ca_key   # it signed its one leaf: the CA's key leaves memory now
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        handle, temporary = tempfile.mkstemp(prefix=".leaf-", dir=state_dir)
        try:
            with os.fdopen(handle, "wb") as sink:
                sink.write(leaf.public_bytes(serialization.Encoding.PEM))
                sink.write(leaf_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption()))
            context.load_cert_chain(temporary)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
    except (OSError, ssl.SSLError, ValueError) as exc:
        raise GatewaySetupError(
            "TLS set-up failed: the session's certificate could not be "
            f"made ({type(exc).__name__}: {exc})") from exc
    return context, ca.public_bytes(serialization.Encoding.PEM)


def _peer_uid(transport: Any) -> "int | None":
    """The uid at the other end of the socket, or None when the platform
    will not say (which the caller treats as a refusal)."""
    sock = transport.get_extra_info("socket")
    try:
        if sys.platform == "darwin":
            cred = sock.getsockopt(0, 0x001, 12)             # SOL_LOCAL, LOCAL_PEERCRED
            return struct.unpack("=III", cred)[1]                # xucred.cr_uid
        cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        return struct.unpack("=3i", cred)[1]
    except (AttributeError, OSError, struct.error):
        return None


def _sni(gateway: _Gateway) -> "Callable[..., None]":
    """SNI must be the session's own host: the handshake itself fails for
    any other name, so the leaf is never served under another name."""
    def check(sslobject: Any, server_name: "str | None",
              context: ssl.SSLContext) -> None:
        if server_name is None or server_name.lower() != gateway.host:
            gateway.refuse(ANOTHER_HOST_SNI, server_name or "no SNI")
            raise ssl.CertificateError(
                "this gateway serves only its session's endpoint host")
    return check


# ------------------------------------------------------------- the relay --

async def _drain_request(conn: _Conn, headers: "list[tuple[str, str]]") -> None:
    """Let a refused request finish sending.

    The policy refuses on the head, before the body. A gateway that then
    closes at once closes over bytes nobody read — and a socket closed
    that way resets its peer (Linux and macOS alike): a client still
    writing a 200–300 KB body gets a write error, or loses the 403 it
    was sent, and never learns why (measured on both). The pinned CLI
    retries a connection error, so one refused request would cost it a
    retry budget instead of one clear answer.

    So the body is read here, thrown away and never parsed — a bounded
    courtesy, not a relay: only what the head says is coming, only while
    it keeps coming, and never past the bounds in :data:`_REFUSE_DRAIN_QUIET`,
    :data:`_REFUSE_DRAIN_SECONDS` and :data:`_REFUSE_DRAIN_LIMIT`. A
    request whose body has already arrived costs nothing.
    """
    lengths = [value for name, value in headers if name == "content-length"]
    if (len(lengths) != 1 or not lengths[0].isascii()
            or not lengths[0].isdigit()):
        return                      # nothing that can be counted: close now
    remaining = int(lengths[0])
    if remaining > _REFUSE_DRAIN_LIMIT:
        return                      # too much to hold the tunnel for: close now
    deadline = time.monotonic() + _REFUSE_DRAIN_SECONDS
    while remaining > 0:
        left = min(_REFUSE_DRAIN_QUIET, deadline - time.monotonic())
        if left <= 0:
            return
        try:
            chunk = await asyncio.wait_for(conn.take(min(remaining, 65536)),
                                           left)
        except (asyncio.TimeoutError, _BadHead, ConnectionError, OSError,
                ssl.SSLError, ValueError):
            return                  # quiet, gone, or too long: nothing waits
        remaining -= len(chunk)


def _read_what_came(writer: asyncio.StreamWriter) -> None:
    """Throw away whatever the peer had already sent, straight from the
    socket. A unix socket closed over bytes still in its receive queue
    resets its peer — after whatever was written to it, so the answer is
    not lost, but a reader expecting an end of stream gets an error
    instead (Linux, measured; macOS never resets). The connection is
    ending; nothing read here is looked at.

    Read through a duplicate: asyncio hands out its own ``TransportSocket``
    wrapper here, on every interpreter this was tried on, and it has no
    ``recv`` — only ``dup``. The duplicate shares the open file
    description (so the same receive queue, still non-blocking) and is
    closed here; the transport's own descriptor is untouched. Nothing in
    this function may raise: it runs beside the close.
    """
    transport = writer.transport
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None:
        return
    try:
        twin = sock.dup()                 # a real socket.socket
        try:
            budget = _REFUSE_DRAIN_LIMIT
            while budget > 0:
                data = twin.recv(65536)   # non-blocking: nothing pending raises
                if not data:
                    return
                budget -= len(data)
        finally:
            twin.close()
    except OSError:
        return                            # nothing pending, or gone


async def _connect_headers(conn: _Conn) -> "list[bytes]":
    """The header lines of a CONNECT whose request line the line reader
    has already taken, up to the blank line that ends them.

    A CRLF at once is an EMPTY header block — legal, and it must not
    wait: the line reader consumed the request line's CRLF with the
    line, so after ``CONNECT h:443 HTTP/1.1\r\n\r\n`` the blank line is
    all there is. A reader waiting for a CRLFCRLF here could only wait
    out the CONNECT timeout, and then refuse the request as unreadable
    (review round 1, N2).

    Three bounds, each with a test that reaches it:
    - the whole head: the lines' SUM is capped at one head's worth. The
      reader bounds each line on its own; without the sum, short lines
      could come for ever, each resetting the timeout, and the list
      with them.
    - the line ending: a line that does not end in CRLF (the reader
      always returns one that ends in LF, so: a bare LF) is refused AT
      ONCE, the rule the request reader applies inside TLS. Appended and
      waited on it would hang: a bare-LF blank line is how the peer ends
      its head.
    - time and EOF: the reader's.

    Raises:
        _BadHead: EOF, a timeout, a bare LF, or more than one head's
            worth of lines.
    """
    lines: "list[bytes]" = []
    size = 0
    while True:
        line = await conn.take_line(_CONNECT_TIMEOUT)
        size += len(line)
        if size > _HEAD_LIMIT:
            raise _BadHead("too large")
        if line == b"\r\n":
            return lines
        if not line.endswith(b"\r\n"):
            raise _BadHead("control character in the head")
        lines.append(line)


def _connect_head(lines: "list[bytes]") -> bytes:
    """A CONNECT's header block (:func:`_connect_headers`) in the shape
    :func:`_parse_head` reads: the same rules for header lines as inside
    TLS, applied to the block alone. A placeholder stands in for the
    request line — the real one is the authority check's to judge, and
    is judged by nothing here (a stray byte in it must reach that check,
    which names the reason). Every line ends in CRLF (the reader saw to
    it), so the last pair goes."""
    return (b"CONNECT\r\n" + b"".join(lines))[:-2]


async def _requests(gateway: _Gateway, reader: asyncio.StreamReader,
                    writer: asyncio.StreamWriter) -> None:
    """The HTTP/1.1 requests inside one TLS connection, one at a time.
    Nothing precedes them: the first byte of this stream is TLS, so
    nothing is handed in (:func:`_handle`). Nothing after a refusal is
    parsed; its body is read and thrown away (:func:`_drain_request`) so
    the session reads the refusal."""
    conn = _Conn(reader)
    leg: "dict[str, Any]" = {}
    while True:
        try:
            line, headers = _parse_head(await conn.head())
        except _BadHead as exc:
            if exc.args[0] == "eof" and not conn.buf:
                return      # a client that asked for nothing: not a request
            gateway.refuse(UNSUPPORTED_REQUEST, f"unreadable request ({exc})")
            return
        decision = gateway.policy(line, headers)
        if decision.refused:
            gateway.refuse(decision.reason, decision.detail)
            writer.write(_refusal(decision.reason, decision.detail))
            await writer.drain()
            await _drain_request(conn, headers)
            return            # nothing after a refusal is parsed
        if not await _forward(gateway, conn, writer, decision, leg):
            return


async def _handle(gateway: _Gateway, reader: asyncio.StreamReader,
                  writer: asyncio.StreamWriter) -> None:
    """One connection on the socket: srt's CONNECT (or a PING), TLS, then
    the relay. Ends at the first refusal; nothing after one is parsed."""
    task = asyncio.current_task()
    if task is not None:
        gateway.tasks.add(task)
    # ``writer`` stays referenced for the connection's whole life: a
    # StreamWriter's __del__ closes its transport, which is the very
    # socket the TLS session then runs on.
    tls_writer: asyncio.StreamWriter | None = None
    try:
        if _peer_uid(writer.transport) != os.getuid():
            gateway.refuse(PEER_REFUSED, "not the orchestrator's user")
            return
        if len(gateway.tasks) > _MAX_TUNNELS + _MAX_REFUSING:
            # Already this many over-limit connections waiting to be read
            # and refused (see _MAX_REFUSING): closed unread, as every
            # over-limit connection once was, so a peer that connects and
            # sends nothing cannot hold this process's descriptors.
            gateway.refuse(TOO_MANY_TUNNELS,
                          f"{_MAX_TUNNELS} open, closed unread")
            return
        conn = _Conn(reader)
        # a line, not a head: a PING is one line with no blank line after
        line = (await conn.take_line(_CONNECT_TIMEOUT)).decode("latin1").strip()
        if line.startswith("PING"):
            writer.write(f"PONG {gateway.nonce}\n".encode())
            await writer.drain()
            return
        if not line.startswith("CONNECT "):
            gateway.refuse(NOT_A_CONNECT, line)
            writer.write(_refusal(NOT_A_CONNECT, line))
            await writer.drain()
            return
        try:
            # its header lines, to the blank line: refused unread when they
            # are not lines (recorded: a closed connection alone would
            # leave no trace of why). The request line itself is not
            # theirs to judge: the authority check below is.
            _, _ = _parse_head(_connect_head(await _connect_headers(conn)))
        except _BadHead as exc:
            gateway.refuse(UNSUPPORTED_REQUEST, f"unreadable CONNECT ({exc})")
            return
        if len(gateway.tasks) > _MAX_TUNNELS:
            # A tunnel is cheap for the sandbox to open and costs this
            # process about 300 KB for as long as it stays open (measured;
            # see _MAX_TUNNELS). Past the bound a new one is refused before
            # any TLS; the ones already open keep working. Refused only
            # once its CONNECT has been read: answered unread, the close
            # could overtake a peer that had not sent yet, and the peer
            # got a broken pipe where the reason should be (see
            # _MAX_REFUSING).
            gateway.refuse(TOO_MANY_TUNNELS, f"{_MAX_TUNNELS} open")
            writer.write(_refusal(TOO_MANY_TUNNELS,
                                  f"{_MAX_TUNNELS} tunnels are already open"))
            await writer.drain()
            return
        authority = line.split(" ")[1].lower()
        if authority != gateway.authority:
            gateway.refuse(ANOTHER_HOST, authority)
            writer.write(_refusal(ANOTHER_HOST, authority))
            await writer.drain()
            return          # before any TLS: no certificate is served for it
        gateway.recorder.connect(gateway.host)
        if conn.buf:
            # Nothing may precede the TLS handshake: a client waits for the
            # 200 before it speaks TLS. Bytes that came with the CONNECT are
            # the peer's, BEFORE TLS — not a request (a request is what
            # arrives inside TLS) and not the handshake's. Handed on, a
            # plaintext request pipelined behind the CONNECT was relayed as
            # though it had come inside TLS, and a ClientHello sent with it
            # was lost, so the handshake hung to its timeout (review round
            # 1, N1). Refused here, on record, with nothing tunnelled.
            came = f"{len(conn.buf)} byte(s) came with the CONNECT head"
            gateway.refuse(BEFORE_TLS, came)
            writer.write(_refusal(BEFORE_TLS, came))
            await writer.drain()
            return
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        loop = asyncio.get_running_loop()
        tls_reader = asyncio.StreamReader()
        tls_protocol = asyncio.StreamReaderProtocol(tls_reader)
        assert gateway.server_context is not None
        transport = await loop.start_tls(
            writer.transport, tls_protocol, gateway.server_context,
            server_side=True, ssl_handshake_timeout=_HANDSHAKE_TIMEOUT,
            ssl_shutdown_timeout=_SHUTDOWN_TIMEOUT)
        if transport is None:
            return
        tls_writer = asyncio.StreamWriter(transport, tls_protocol,
                                          tls_reader, loop)
        await _requests(gateway, tls_reader, tls_writer)
    except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError,
            OSError, _BadHead, ValueError, IndexError):
        pass            # the peer went away, or the handshake it failed
    except Exception as exc:  # noqa: BLE001 — a defect fails closed, by name
        # Never a traceback: stderr could echo a value. The class name is
        # recorded host-side, the connection closes, nothing is forwarded.
        gateway.recorder.event("internal_error", error=type(exc).__name__)
    finally:
        if task is not None:
            gateway.tasks.discard(task)
        # Two blocks, on purpose: the first is a courtesy that may fail,
        # and must never be able to skip the second. (They shared one
        # `suppress` once: the courtesy raised on every interpreter —
        # asyncio's socket wrapper has no ``recv`` — and every close was
        # left to garbage collection.)
        with contextlib.suppress(Exception):
            # Nothing of the peer's left unread in the socket: a socket
            # closed over unread bytes resets its peer (Linux).
            _read_what_came(writer)
        with contextlib.suppress(Exception):
            # Inside TLS, close THROUGH it: the TLS close sends
            # close_notify and only then drops the socket, so the session
            # reads its answer and a clean end of stream. Closing the raw
            # transport under a live TLS session is a reset: under load a
            # Python 3.11 client intermittently saw a broken pipe after an
            # otherwise complete 403 (3.13 did not in those runs; CI runs
            # both).
            if tls_writer is not None:
                tls_writer.close()
            else:
                writer.close()


async def _serve(gateway: _Gateway, sock: Path, state_dir: Path,
                 orchestrator_pid: int) -> int:
    """Bind, report READY, relay until told to stop, then leave nothing a
    later start could mistake for a live gateway."""
    started = time.time()
    # THE SOCKET comes first. Until this process holds it, it writes
    # NOTHING into the state dir: a second gateway on the same session
    # key leaves the live one's certificate, record and state exactly as
    # they were. (An earlier shape set the certificate up before this:
    # a rival overwrote the live session's CA file and truncated its
    # record.)
    #
    # The bind is NOT the claim: asyncio removes an existing socket file
    # at the path before binding — a stale one, and a LIVE listener's
    # too, on macOS and on Linux alike (measured on both). What protects
    # a running gateway is the question asked here — is anything
    # accepting connections on this path? — and what fails the loser of
    # a race is the parent's handshake: it trusts a socket only when it
    # answers with ITS gateway's nonce.
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _accepts_connections(sock):
        raise GatewaySetupError(
            f"the credential gateway socket {sock} is in use by "
            "another gateway")
    previous = os.umask(0o077)
    try:
        server = await asyncio.start_unix_server(
            lambda reader, writer: _handle(gateway, reader, writer),
            path=str(sock))
    except OSError as exc:
        raise GatewaySetupError(
            f"the credential gateway could not bind its socket {sock} "
            f"({exc})") from exc
    finally:
        os.umask(previous)
    os.chmod(sock, 0o600)
    try:
        gateway.client_context = _client_context(gateway.upstream)
        gateway.server_context, ca_pem = _server_context(state_dir,
                                                           gateway.host)
        gateway.server_context.sni_callback = _sni(gateway)
        (state_dir / "ca.pem").write_bytes(ca_pem)
        os.chmod(state_dir / "ca.pem", 0o644)
        gateway.recorder.reset()
    except BaseException:
        # set-up failed after the claim: leave no socket a later start
        # could mistake for a live gateway
        server.close()
        with contextlib.suppress(OSError):
            sock.unlink()
        raise

    state: "dict[str, Any]" = {
        "gateway_pid": os.getpid(), "orchestrator_pid": orchestrator_pid,
        "nonce": gateway.nonce, "socket": str(sock), "seat": gateway.seat,
        "kind": gateway.kind, "host": gateway.host, "status": "live"}
    _atomic_write_json(state_dir / "state.json", state)
    gateway.recorder.event("ready", pid=os.getpid(), socket=str(sock),
                           provider=gateway.kind, host=gateway.host)
    print("READY " + json.dumps({"pid": os.getpid(), "nonce": gateway.nonce}),
          flush=True)

    loop = asyncio.get_running_loop()
    deadline = loop.call_later(max(0.0, gateway.deadline - time.time()),
                               gateway.stop.set)

    pipe_tail = b""

    def watch_pipe() -> None:
        # Blocks on the orchestrator's pipe until REVOKE or its end — and
        # the end IS the orchestrator gone, kill -9 included. A raw
        # ``os.read`` on the descriptor, never the buffered stdin reader:
        # a daemon thread holding that reader's lock at interpreter
        # shutdown is a fatal error ("_enter_buffered_busy"), and the
        # exit after a revoke must be clean. A daemon thread: a blocked
        # read must never hold the exit up.
        nonlocal pipe_tail
        while True:
            chunk = os.read(0, 4096)
            if not chunk:
                break
            pipe_tail = (pipe_tail + chunk)[-16:]
            if b"REVOKE" in pipe_tail:
                break
        gateway.exit_reason = EXIT_REVOKED
        loop.call_soon_threadsafe(gateway.stop.set)

    def from_signal() -> None:
        gateway.exit_reason = EXIT_REVOKED
        gateway.stop.set()

    try:
        loop.add_signal_handler(signal.SIGTERM, from_signal)
    except (NotImplementedError, RuntimeError):    # pragma: no cover
        pass
    threading.Thread(target=watch_pipe, daemon=True).start()
    await gateway.stop.wait()
    # read before anything else runs: whichever source ended it has
    # already named itself (the deadline by default, the pipe by setting)
    reason = gateway.exit_reason
    gateway.recorder.event("revoked", why=reason)
    deadline.cancel()
    server.close()
    for live in list(gateway.tasks):
        live.cancel()
    if gateway.tasks:
        await asyncio.gather(*gateway.tasks, return_exceptions=True)
    with contextlib.suppress(OSError):
        sock.unlink()
    summary = gateway.recorder.summary(
        exit=reason, kind=gateway.kind, host=gateway.host, started=started,
        ended=round(time.time(), 3))
    # the state dir can have been swept under a live gateway (a run's
    # siblings go while a straggler of its own is still up): the record
    # of how it ended is still written
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write_json(state_dir / "summary.json", summary)
    state["status"] = "stopped"
    _atomic_write_json(state_dir / "state.json", state)
    return 0


# ------------------------------------------------------------------ main --

_REQUIRED: "dict[str, tuple[type, ...]]" = {
    "socket": (str,), "state_dir": (str,), "nonce": (str,), "kind": (str,),
    "host": (str,), "port": (int,), "base_path": (str,),
    "placeholder": (str,), "credential": (str,),
    "deadline": (int, float), "orchestrator_pid": (int,),
}


def _config(line: bytes) -> "dict[str, Any]":
    """The one JSON line the orchestrator wrote on the pipe, checked: a
    malformed configuration stops here, before any socket exists."""
    try:
        config = json.loads(line)
    except ValueError as exc:
        raise GatewaySetupError(
            "no configuration arrived on the gateway's pipe") from exc
    if not isinstance(config, dict):
        raise GatewaySetupError("the gateway configuration is not an object")
    for key, types in _REQUIRED.items():
        value = config.get(key)
        if isinstance(value, bool) or not isinstance(value, types):
            raise GatewaySetupError(
                f"the gateway configuration's {key} is missing or malformed")
    if not config["placeholder"] or not config["credential"]:
        raise GatewaySetupError(
            "the gateway configuration carries no placeholder or no credential")
    paths = config.get("api_paths")
    if not isinstance(paths, list) or not paths or not all(
            isinstance(pair, list) and len(pair) == 2
            and all(isinstance(item, str) and item for item in pair)
            for pair in paths):
        raise GatewaySetupError(
            "the gateway configuration's api_paths is missing or malformed")
    queries = config.get("api_queries")
    if not isinstance(queries, list) or not all(
            isinstance(query, str) for query in queries):
        raise GatewaySetupError(
            "the gateway configuration's api_queries is missing or malformed")
    upstream = config.get("upstream")
    if upstream is not None and not (
            isinstance(upstream, dict)
            and isinstance(upstream.get("host"), str)
            and isinstance(upstream.get("port"), int)
            and not isinstance(upstream.get("port"), bool)
            and isinstance(upstream.get("cafile"), str)):
        raise GatewaySetupError(
            "the gateway configuration's upstream override is malformed")
    return config


def main() -> int:
    """The gateway process: ``python -I -c <bootstrap>``. One JSON line in
    on stdin, one line out on stdout — ``READY`` or ``ERROR`` with the
    reason — and nothing else on either stream, so a start-up failure is
    read where it happens and never as a half-line of protocol."""
    line = sys.stdin.buffer.readline()
    hide: "tuple[str, ...]" = ()
    try:
        config = _config(line)
        hide = (str(config["credential"]), str(config["placeholder"]))
        gateway = _Gateway(config)
        return asyncio.run(_serve(
            gateway, Path(config["socket"]), Path(config["state_dir"]),
            int(config["orchestrator_pid"])))
    except GatewaySetupError as exc:
        print("ERROR " + json.dumps({"error": _text(exc, hide, 400)}),
              flush=True)
        return 3
    except Exception as exc:  # noqa: BLE001 — named, never a traceback with state
        print("ERROR " + json.dumps(
            {"error": _text(f"{type(exc).__name__}: {exc}", hide, 400)}),
            flush=True)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
