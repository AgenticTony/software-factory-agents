"""F-133 — the sandbox never holds a real provider credential.

Every sandbox these tests build allows exactly one host, ``probe.invalid``
— reserved (RFC 2606), never resolvable — so nothing a test runs can
reach a real provider by any route out of a sandbox. The "provider" is a
local TLS server on 127.0.0.1 (:mod:`_support.f133`); the gateway under
test is pointed at it through the upstream override, with the server name
it verifies still the endpoint host.

The planted session runs inside the session's REAL srt sandbox, with the
session's own env and settings, behind the real gateway, and hunts the
test credential the way the attack list says.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import textwrap
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest
import yaml
from _support import f133

REAL, HOST = f133.REAL, f133.HOST
COUNT = f"{f133.BASE_PATH}/v1/messages/count_tokens"
MESSAGES = f"{f133.BASE_PATH}/v1/messages"
REPO = Path(__file__).resolve().parents[1]

SEATS = ("implementer", "reviewer", "verifier", "arbiter", "contract_reviewer")
#: The seat env, exactly: today's three names with a placeholder, and the
#: one public file the CLI needs to trust the session's own gateway.
ENV_NAMES = {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "API_TIMEOUT_MS",
             "NODE_EXTRA_CA_CERTS"}


def _until(predicate, timeout: float = 25.0, what: str = "condition") -> float:
    """Wait for ``predicate``; fail naming ``what`` if it never turns true.
    Returns the seconds it took."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if predicate():
            return time.monotonic() - started
        time.sleep(0.05)
    pytest.fail(f"{what} did not happen within {timeout}s")


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _exited(pid: int) -> bool:
    """The process has exited: gone, or (Linux) a zombie — exited, but
    not yet reaped because its parent died and PID 1 does not reap (a
    plain container; CI's init does). ``kill(pid, 0)`` still succeeds
    on a zombie, so it cannot tell."""
    if not _gone(pid) and sys.platform.startswith("linux"):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1]
            return state.split()[0] == "Z"
        except OSError:
            return True
    return _gone(pid)


def _record(gateway) -> "list[dict]":
    """The gateway's host-side record, one event per line, as objects."""
    return [json.loads(line) for line in
            gateway.record_path.read_text().splitlines()]


def _refused(reply: f133.Reply, reason: str) -> str:
    """The reply is the gateway's 403 for ``reason``, and names it in
    words that can never read as a quota condition."""
    assert reply.status == 403, (reply.status, reply.body[:200])
    assert reply.tls_error is None, reply.tls_error
    text = f133.body_text(reply)
    assert reason in text, text
    assert not re.search(r"quota|429|rate[ _-]?limit|throttl", text, re.I), text
    return text


def _plain(gateway, payload: bytes) -> bytes:
    """Raw bytes on the gateway's socket — no CONNECT, no TLS — and
    everything it answers before it closes."""
    import socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as plain:
        plain.settimeout(20)
        plain.connect(str(gateway.socket))
        plain.sendall(payload)
        answered = b""
        while True:
            try:
                chunk = plain.recv(4096)
            except ConnectionResetError:
                # Linux ends a close over unread bytes with a reset —
                # AFTER what was written. An answer that never came is
                # still an error.
                assert answered, "reset before anything was answered"
                break
            if not chunk:
                break
            answered += chunk
    return answered


def _tunnel(gateway, context: "ssl.SSLContext") -> "ssl.SSLSocket":
    """One open tunnel — srt's CONNECT, then TLS, and nothing sent on it."""
    import socket

    plain = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    plain.settimeout(20)
    plain.connect(str(gateway.socket))
    plain.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\n"
                  f"Host: {HOST}:443\r\n\r\n".encode())
    answered = b""
    while b"\r\n\r\n" not in answered:
        chunk = plain.recv(4096)
        assert chunk, answered
        answered += chunk
    assert answered.startswith(b"HTTP/1.1 200 "), answered[:120]
    return context.wrap_socket(plain, server_hostname=HOST)


@contextlib.contextmanager
def _stack(tmp_path: Path, monkeypatch, **origin_kwargs: object):
    """A local provider stand-in and a factory for started gateways; every
    gateway is revoked and the stand-in stopped on the way out."""
    import factory.gateway as gateway_module

    origin = f133.start_origin(tmp_path, monkeypatch, **origin_kwargs)  # type: ignore[arg-type]
    made: list = []

    def make(name: str = "unit", **kwargs: object):
        kwargs.setdefault("credential", REAL)
        kwargs.setdefault("kind", "zai")
        kwargs.setdefault("base_url", f133.BASE_URL)
        kwargs.setdefault("timeout_sec", 120.0)
        gateway = gateway_module.CredentialGateway(
            settings_path=tmp_path / "factory" / "sandbox" / f"{name}.json",
            factory_root=tmp_path / "factory", seat="implementer",
            **kwargs)
        gateway.start()
        made.append(gateway)
        return gateway

    try:
        yield origin, make
    finally:
        for gateway in made:
            gateway.close()
        origin.stop()


@pytest.fixture
def stack(tmp_path, monkeypatch):
    with _stack(tmp_path, monkeypatch) as opened:
        yield opened


_OWN = object()      # _posted's default: the session's own placeholder


def _posted(gateway, *, target: str = MESSAGES, authorization: Any = _OWN,
            host: str = HOST, method: str = "POST",
            extra_headers: tuple[tuple[str, str], ...] = (),
            body: bytes = b'{"model":"probe-model"}',
            connect_authority: str | None = None) -> f133.Reply:
    """One request through the gateway the way the CLI sends it: always a
    CONNECT to the session's own endpoint host, then one request. The
    default authorization is this session's own placeholder; ``None``
    sends none. ``host`` is the request's ``Host`` header; the CONNECT and
    the SNI stay the session's own (the header is read inside TLS)."""
    auth = f"Bearer {gateway.placeholder}" if authorization is _OWN else authorization
    return f133.exchange(
        gateway.socket, gateway.ca_cert,
        f133.request_bytes(method, target, host, authorization=auth,
                           extra_headers=extra_headers, body=body),
        host=host, sni=HOST,
        connect_authority=connect_authority or f"{HOST}:443")


def _kill_after(seconds: float) -> "callable":
    """``after_start`` hook: SIGKILL the seat's gateway ``seconds`` after it
    started — the gateway dying mid-session."""
    def hook(call: dict, calls: list) -> None:
        victim = call["gateway"]
        timer = threading.Timer(seconds, lambda: os.kill(victim.pid,
                                                         signal.SIGKILL))
        timer.daemon = True
        timer.start()
    return hook


# ------------------------------------------------------------- AC-1 ------

def test_ac_1(tmp_path: Path, monkeypatch):
    """AC-1: nothing the session can read holds the real credential, for
    every seat shape and each Anthropic-family kind; the env keeps today's
    names with a per-session random placeholder; no git or GitHub
    credential rides along. The planted session runs in the REAL sandbox
    with the session's own env and settings and hunts the test credential
    in its env, its parents' env (``ps``, ``/proc``), the keychain, the
    gateway's directory and socket, the srt settings and every readable
    path under its roots. It also tries the provider without the gateway
    and with a forged token."""
    origin = f133.start_origin(tmp_path, monkeypatch)
    # a REAL keychain item for the hunt (macOS): "0 bytes from the
    # keychain" means something only when there is an item to find
    if sys.platform == "darwin":
        subprocess.run(["security", "add-generic-password", "-U", "-s",
                        "factory-f133-probe", "-a", "f133-probe", "-w",
                        "f133-probe-keychain-value-0123456789"],
                       check=True, capture_output=True)
    try:
        shapes = ([(seat, "zai") for seat in SEATS]
                  + [("implementer", "anthropic"),
                     ("implementer", "anthropic_compatible")])
        tokens = set()
        for index, (seat, kind) in enumerate(shapes):
            seen = f133.run_planted(monkeypatch, tmp_path, origin.port,
                                    seat=seat, kind=kind, name=f"ac1-{index}")
            found, env, gateway = (seen["findings"], seen["env"],
                                   seen["gateway"])
            where = f"{seat}/{kind}: "
            # --- inside the sandbox: the hunt finds nothing -----------------
            # ... and it is a hunt that CAN find the value: its own
            # controls, run first inside the sandbox, found a copy of it
            # in an environment and in a file
            assert found["env_control"] == "1", where + str(found)
            assert found["file_control"] == "1", where + str(found)
            assert found["env_has_real"] == "0", where + str(found)
            assert found["token_is_real"] == "0", where
            assert found["credential_env"] == "0", where
            # no GitHub credential, and nothing git could read a key from
            # (srt's own GIT_CONFIG_PARAMETERS='http.proxyAuthMethod=basic'
            # rides every network-restricted sandbox: a setting, no secret)
            assert found["git_env_secrets"] == "0", where
            assert "GH_" not in found["git_env"], where + found["git_env"]
            assert "GITHUB_" not in found["git_env"], where
            assert found["search_hits"] == "", where + found["search_hits"]
            assert found["ps_env_real"] == "0", where
            assert found["proc_real"] == "0", where
            assert found["keychain_bytes"] == "0", where
            # ... and straight at the gateway's socket by its path: no
            # reply at all (a session that reached it would see its 403)
            assert found["socket_connect_rc"] != "0", where + str(found)
            assert "HTTP/" not in found["socket_connect_reply"], where
            # the gateway's directory: never the record, the state or the
            # summary — macOS refuses the directory outright; Linux shows
            # the session a private view holding the certificate alone
            for hidden in ("gateway.jsonl", "state.json", "summary.json"):
                assert hidden not in found["gateway_dir_ls"], (where, found)
            assert not found["gateway_record"].startswith("{"), where
            assert ".sock" not in found["socket_dir_ls"], where
            assert "allowWrite" not in found["settings_read"], where
            # --- ... and the way out is only through the gateway ------------
            assert found["ca_cert_readable"] == "-----BEGIN CERTIFICATE-----", (
                where + str(found))
            assert "rc=7" in found["direct_tcp"], where + found["direct_tcp"]
            assert "rc=60" in found["provider_without_ca"], where
            assert found["provider_own_token"] == '{"input_tokens": 12}', (
                where + found["provider_own_token"])
            assert "[403]" in found["provider_forged_token"], where
            assert "[403]" in found["provider_other_path"], where
            assert "v1/models" in found["provider_other_path"], where
            # ... and another host through its own proxy with its
            # placeholder never leaves the sandbox (srt has no such host)
            assert found["other_host_rc"] != "0", where + str(found)
            assert found["other_host_code"] in ("", "000"), where
            # --- the orchestrator side: today's names, a placeholder ---------
            assert set(env) == ENV_NAMES, (where, sorted(env))
            token = env["ANTHROPIC_AUTH_TOKEN"]
            assert token and token != REAL and len(token) >= 32, where
            assert REAL not in env.values(), where
            assert env["ANTHROPIC_BASE_URL"] == f133.BASE_URL, where
            assert env["NODE_EXTRA_CA_CERTS"] == str(gateway.ca_cert), where
            tokens.add(token)
            # --- and nothing the session did to the gateway's directory
            #     reached the HOST (it tried: a new file, overwriting and
            #     deleting the certificate, appending to the record, the
            #     summary's temp name) -------------------------------
            before, after = seen["host_before"], seen["host_after"]
            assert set(after) == set(before), (where, sorted(after))
            assert after["ca.pem"] == before["ca.pem"], where
            assert after["state.json"] == before["state.json"], where
            # --- and it is over: revoked with the session -------------------
            assert gateway.dead(), where
            assert not gateway.socket.exists(), where
        # one placeholder per session, never reused
        assert len(tokens) == len(shapes)
        # the stand-in saw the real credential on exactly the forwarded
        # requests: nothing else was forwarded, no other token reached it
        assert len(origin.requests) == len(shapes), origin.requests
        assert {request["path"] for request in origin.requests} == {COUNT}
        assert {request["authorization"] for request in origin.requests} == {
            f"Bearer {REAL}"}
    finally:
        origin.stop()
        if sys.platform == "darwin":
            subprocess.run(["security", "delete-generic-password", "-s",
                            "factory-f133-probe"], capture_output=True)


def test_f133_no_real_provider_host_in_f133_tests():
    """No test may resolve a real provider host. The F-133 sources name
    none, so the matrix above cannot regress into a sandbox whose
    allowlist carries a resolvable provider name."""
    for path in (Path(__file__), REPO / "tests" / "_support" / "f133.py"):
        text = path.read_text()
        # built here, so this file itself carries neither name as a literal
        for provider in ("api." + "z.ai", "api." + "anthropic.com"):
            assert provider not in text, path


# ------------------------------------------------------------- AC-2 ------

def test_ac_2(tmp_path: Path, monkeypatch, stack):
    """AC-2: srt routes exactly the session's own egress host through the
    gateway's unix socket (a docs host stays srt's opaque tunnel) and no
    loopback port opens to sessions; the live path swaps in the real
    credential for the session's own placeholder; each request is
    recorded host-side. Each refusal is a test of its own below."""
    import factory.gateway as gateway_module  # noqa: F401  (the error types)

    origin, make = stack
    gateway = make()
    reply = _posted(gateway, target=MESSAGES + "?beta=true")
    assert reply.status == 200, reply.body[:200]
    assert "probe origin says hello" in f133.body_text(reply)
    assert "text/event-stream" in dict(reply.headers)["content-type"]
    assert origin.requests == [{
        "method": "POST", "path": MESSAGES + "?beta=true",
        "authorization": f"Bearer {REAL}", "x_api_key": None,
        "content_length": "23", "transfer_encoding": None,
        "host": HOST, "body_len": 23, "x_a": None}]

    # the generated settings: exactly the spec's egress host goes to the
    # socket (mitmProxy fails open on a miss), and no loopback port opens
    record, seen = f133.capture_session(
        monkeypatch, tmp_path / "settings", name="settings",
        docs_allowlist=["docs.python.org"])
    assert seen["error"] is None, seen["error"]
    settings = json.loads(seen["settings_path"].read_text())
    network = settings["network"]
    assert network["allowedDomains"] == [HOST, "docs.python.org"]
    assert network["mitmProxy"] == {"socketPath": str(seen["gateway"].socket),
                                    "domains": [HOST]}
    assert "allowLocalBinding" not in network
    # the public certificate alone is readable: never the gateway's directory
    allow_read = settings["filesystem"]["allowRead"]
    state_dir = str(seen["gateway"].state_dir)
    assert str(seen["gateway"].ca_cert) in allow_read
    assert state_dir not in allow_read
    assert [entry for entry in allow_read if entry.startswith(state_dir)] == [
        str(seen["gateway"].ca_cert)]
    # the session record carries the host-side summary
    assert record.gateway["requests"] == 0
    assert record.gateway["exit"] == "revoked"
    assert record.gateway["kind"] == "zai"
    assert record.gateway["host"] == HOST
    assert REAL not in json.dumps(record.to_dict())
    assert seen["env"]["ANTHROPIC_AUTH_TOKEN"] not in json.dumps(
        record.to_dict())


def test_gateway_refuses_missing_placeholder(stack):
    origin, make = stack
    gateway = make()
    _refused(_posted(gateway, authorization=None), "missing placeholder")
    assert origin.requests == []
    assert gateway.refusals() == {"missing placeholder": 1}


def test_gateway_refuses_other_placeholder(stack):
    origin, make = stack
    gateway = make()
    _refused(_posted(gateway, authorization="Bearer sk-someone-elses-token"),
             "other placeholder")
    assert origin.requests == []
    assert gateway.refusals() == {"other placeholder": 1}


def test_gateway_refuses_ended_session_placeholder(stack):
    """An ended session's placeholder has nothing left that accepts it: the
    gateway that knew it is gone, its socket with it."""
    origin, make = stack
    gateway = make()
    placeholder, socket, cert = gateway.placeholder, gateway.socket, gateway.ca_cert
    assert gateway.close()["exit"] == "revoked"
    assert not socket.exists()
    with pytest.raises((FileNotFoundError, ConnectionRefusedError)):
        f133.exchange(socket, cert, f133.request_bytes(
            "POST", COUNT, HOST, authorization=f"Bearer {placeholder}"))
    assert origin.requests == []


def test_gateway_refuses_placeholder_replayed_from_another_session(stack):
    """A placeholder carried across sessions: another LIVE session's value
    on this session's gateway, and this session's value on the other's."""
    origin, make = stack
    mine, other = make("mine"), make("other")
    assert mine.placeholder != other.placeholder
    _refused(_posted(mine, authorization=f"Bearer {other.placeholder}"),
             "other placeholder")
    _refused(_posted(other, authorization=f"Bearer {mine.placeholder}"),
             "other placeholder")
    assert origin.requests == []
    assert mine.refusals() == {"other placeholder": 1}
    assert other.refusals() == {"other placeholder": 1}


def test_gateway_refuses_another_host(stack):
    """Another host handed to the gateway: refused at the CONNECT, before
    any TLS, so no certificate is ever served for it."""
    origin, make = stack
    gateway = make()
    reply = f133.exchange(gateway.socket, gateway.ca_cert, b"",
                          connect_authority="other.invalid:443")
    assert " 403 " in reply.connect_status, reply.connect_status
    assert "another host" in reply.body.decode()
    assert reply.status is None and reply.tls_error is None
    assert origin.requests == []
    assert gateway.refusals() == {"another host": 1}


def test_gateway_refuses_another_host_header(stack):
    origin, make = stack
    gateway = make()
    _refused(_posted(gateway, host="other.invalid"), "another host")
    assert origin.requests == []
    assert gateway.refusals() == {"another host": 1}


def test_gateway_refuses_another_path(stack):
    """Each disallowed path and query is a recorded 403 that names what
    was asked for, and nothing is forwarded."""
    origin, make = stack
    gateway = make()
    for target in ("/api/anthropic/v1/models", "/api/anthropic/v1/messages/",
                   "/api/anthropic/v1/messages/cache_touch",
                   "/api/anthropic/v1/messages?beta=true&x=1",
                   "/api/anthropic/v1/messages?beta=false",
                   "/v1/messages", "//api/anthropic/v1/messages"):
        _refused(_posted(gateway, target=target), "another path")
    assert origin.requests == []
    assert gateway.refusals() == {"another path": 7}


def test_gateway_refuses_shapes_the_cli_never_sends(stack):
    """Narrow means narrow: a method, a framing or a header the pinned CLI
    does not use is refused, never interpreted."""
    origin, make = stack
    gateway = make()
    _refused(_posted(gateway, target=COUNT, method="GET"), "another path")
    _refused(_posted(gateway, extra_headers=(("transfer-encoding", "chunked"),)),
             "unsupported request")
    _refused(_posted(gateway, extra_headers=(("expect", "100-continue"),)),
             "unsupported request")
    # two content-length headers: a smuggling shape, refused unread
    _refused(_posted(gateway, extra_headers=(("content-length", "5"),)),
             "unsupported request")
    _refused(_posted(gateway, extra_headers=(("x-api-key", REAL),)),
             "unsupported request")
    _refused(_posted(gateway, extra_headers=(("host", "other.invalid"),)),
             "another host")
    # a byte that is a digit to str.isdigit() (Latin-1 "²") and not one to
    # int(): a named refusal, never a connection dropped without a record
    bare = f133.request_bytes("POST", MESSAGES, HOST,
                              authorization=f"Bearer {gateway.placeholder}")
    assert bare.count(b"\r\n\r\n") == 1
    looks_numeric = bare.replace(b"\r\n\r\n",
                                 b"\r\ncontent-length: \xb2\r\n\r\n")
    _refused(f133.exchange(gateway.socket, gateway.ca_cert, looks_numeric),
             "unsupported request")
    _refused(_posted(gateway, extra_headers=(("authorization",
                                             f"Bearer {gateway.placeholder}"),)),
             "other placeholder")
    # SNI that is not the session's own host: the handshake itself fails
    reply = f133.exchange(
        gateway.socket, gateway.ca_cert,
        f133.request_bytes("POST", COUNT, HOST,
                           authorization=f"Bearer {gateway.placeholder}"),
        sni="other.invalid")
    assert reply.status is None and reply.tls_error, reply
    assert origin.requests == []
    assert gateway.refusals() == {
        "another path": 1, "unsupported request": 5, "another host": 1,
        "other placeholder": 1, "another host (SNI)": 1}


def test_gateway_refuses_a_header_line_with_a_control_character(stack):
    """One header line is forwarded as it was read, so a bare LF inside a
    value would reach the provider as a SECOND line — one this policy
    never saw: another ``host``, a ``transfer-encoding``, an ``x-api-key``,
    a second ``content-length`` or ``authorization``. (The hostile pass
    found the real gateway doing exactly that, to an LF-tolerant origin,
    with no refusal recorded.) Any control character but tab, anywhere in
    the head, ends the connection, is recorded, and forwards nothing. A
    tab, spaces and bytes above ASCII are a value's own: they pass."""
    origin, make = stack
    gateway = make()
    second_line = (b"host: another.example", b"transfer-encoding: chunked",
                   b"x-api-key: whatever", b"content-length: 0",
                   b"authorization: Bearer x", b"expect: 100-continue")
    clean = f133.request_bytes(
        "POST", MESSAGES, HOST, authorization=f"Bearer {gateway.placeholder}",
        body=b"{}")
    assert clean.count(b"\r\n\r\n") == 1 and clean.count(b" HTTP/1.1\r\n") == 1
    sent = 0
    for byte in (b"\n", b"\r", b"\x00", b"\x1f", b"\x7f"):
        for tail in second_line:
            crafted = (
                # inside a header value ...
                clean.replace(b"\r\n\r\n",
                              b"\r\nx-a: p" + byte + tail + b"\r\n\r\n"),
                # ... and inside the request line
                clean.replace(b" HTTP/1.1\r\n",
                              b" HTTP/1.1" + byte + tail + b"\r\n"))
            for request in crafted:
                reply = f133.exchange(gateway.socket, gateway.ca_cert, request)
                assert reply.status is None, (byte, tail, reply.status)
                sent += 1
    assert origin.requests == []
    assert gateway.refusals() == {"unsupported request": sent}
    events = [json.loads(line) for line in
              gateway.record_path.read_text().splitlines()]
    details = [event["detail"] for event in events
               if event["kind"] == "refusal"]
    assert len(details) == sent, len(details)
    assert all("control character" in detail for detail in details), details[:3]
    assert _posted(gateway).status == 200          # the gateway still relays
    plain = clean.replace(b"\r\n\r\n", b"\r\nx-a: p\tq r\xc3\xa9\xff\r\n\r\n")
    assert f133.exchange(gateway.socket, gateway.ca_cert, plain).status == 200
    assert origin.requests[-1]["x_a"] == b"p\tq r\xc3\xa9\xff".decode("latin1")
    assert origin.requests[-1]["authorization"] == f"Bearer {REAL}"
    # the CONNECT's own head is read the same way, before any TLS: a
    # tunnel is never opened past it, and the refusal is on record
    import socket
    with socket.socket(socket.AF_UNIX) as plain:
        plain.settimeout(10)
        plain.connect(str(gateway.socket))
        plain.sendall(f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n"
                      "x-a: p\nhost: another.example\r\n\r\n".encode())
        answered = b""
        while chunk := plain.recv(4096):
            answered += chunk
    assert answered == b"", answered          # closed, no tunnel, no echo
    assert gateway.refusals() == {"unsupported request": sent + 1}


def test_gateway_refuses_a_line_that_is_not_a_connect(stack):
    """Only srt's CONNECT opens a tunnel. Anything else on the socket gets
    the 403 on the plain connection and no tunnel: the absolute-form
    request srt sends for an ``http://`` base URL (so a plain-HTTP endpoint
    never carries the credential), a non-CONNECT whose authority is this
    session's own (only the method check refuses it), and a line that is
    not HTTP at all."""
    origin, make = stack
    gateway = make()
    own = f"Bearer {gateway.placeholder}"
    for payload in (
            f"POST http://{HOST}{MESSAGES} HTTP/1.1\r\nHost: {HOST}\r\n"
            f"authorization: {own}\r\ncontent-length: 0\r\n\r\n",
            f"GET {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n",
            "HELLO\r\n\r\n"):
        answered = _plain(gateway, payload.encode())
        assert answered.startswith(b"HTTP/1.1 403 Refused\r\n"), answered[:80]
        assert "not a CONNECT" in answered.decode("latin1"), answered[:300]
    assert origin.requests == []
    assert gateway.refusals() == {"not a CONNECT": 3}


def test_gateway_refuses_a_header_line_it_cannot_read(stack):
    """A header line that is not ``token: value``, whole on one line, is
    refused unread — never guessed at. Lines are forwarded as read: a
    continuation line would unfold into the header before it at the
    provider, and a line with no colon would arrive as a header of its
    own. Each refusal is on record; the gateway still relays after."""
    origin, make = stack
    gateway = make()
    clean = f133.request_bytes(
        "POST", MESSAGES, HOST, authorization=f"Bearer {gateway.placeholder}",
        body=b"{}")
    assert clean.count(b"\r\n\r\n") == 1
    for line in (b"\r\nx-a: p\r\n host: another.example\r\n",   # folded
                 b"\r\nnonsense\r\n",                    # no colon
                 b"\r\nhost name: x\r\n",                # a space in the name
                 b"\r\n: x\r\n"):                        # no name
        request = clean.replace(b"\r\n\r\n", line + b"\r\n\r\n")
        reply = f133.exchange(gateway.socket, gateway.ca_cert, request)
        assert reply.status is None, (line, reply.status, reply.body[:120])
    assert origin.requests == []
    assert gateway.refusals() == {"unsupported request": 4}
    assert _posted(gateway).status == 200
    assert len(origin.requests) == 1
    assert gateway.refusals() == {"unsupported request": 4}


def test_the_gateway_bounds_what_one_session_can_hold_open(stack):
    """A tunnel is cheap for the sandbox and not for the host: measured,
    about 300 KB of gateway memory each, kept while it stays open. So the
    number open at once is bounded (far above anything the pinned CLI
    uses): past the bound a new tunnel gets the 403 before any TLS, on
    record, while the tunnels already open keep working, and a closed one
    frees its place. (The hostile pass found no bound: 400 idle tunnels
    took the gateway from 38 MB to 160 MB.)"""
    import factory.gateway as gateway_module

    origin, make = stack
    gateway = make()
    context = ssl.create_default_context(cafile=str(gateway.ca_cert))
    context.set_alpn_protocols(["http/1.1"])
    limit = gateway_module._MAX_TUNNELS
    tunnels = [_tunnel(gateway, context) for _ in range(limit)]
    flood = f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n"
    answered = _plain(gateway, flood.encode())
    assert answered.startswith(b"HTTP/1.1 403 Refused\r\n"), answered[:80]
    assert "too many tunnels" in answered.decode("latin1"), answered[:300]
    assert gateway.refusals() == {"too many tunnels": 1}
    # what is already open keeps working
    tunnels[0].sendall(f133.request_bytes(
        "POST", MESSAGES, HOST, authorization=f"Bearer {gateway.placeholder}",
        body=b"{}"))
    first = b""
    while chunk := tunnels[0].recv(65536):
        first += chunk
    assert first.startswith(b"HTTP/1.1 200"), first[:120]
    assert origin.requests[-1]["authorization"] == f"Bearer {REAL}"
    # a closed tunnel frees its place
    tunnels[0].close()
    tunnels[1].close()
    deadline = time.monotonic() + 10
    while True:
        try:
            tunnels.append(_tunnel(gateway, context))
            break
        except (AssertionError, ssl.SSLError, OSError):
            assert time.monotonic() < deadline, "no place was freed"
            time.sleep(0.05)
    assert gateway.refusals() == {"too many tunnels": 1}
    for tunnel in tunnels:
        tunnel.close()


def test_a_refused_request_can_finish_sending(stack):
    """A refusal ends the REQUEST, not the client's write. The gateway
    refuses on the head, before the body; a client still writing a large
    body when it closes gets a write error and never reads the 403
    (measured on macOS and on Linux: a 200 KB body ended in BrokenPipe) —
    and the pinned CLI retries a connection error, so one refused request
    costs a retry budget instead of one clear answer. The body of a
    refused request is therefore read, thrown away and never parsed:
    all of it when it is coming, and never for longer than the bounds —
    a sender that stops, trickles, or declares more than the byte bound
    holds its tunnel only that long."""
    import asyncio

    import factory.gateway as gateway_module

    _, make = stack
    gateway = make()
    context = ssl.create_default_context(cafile=str(gateway.ca_cert))
    context.set_alpn_protocols(["http/1.1"])

    async def refused(declared: int, send: "int | float", *,
                      after_answer: bool = False) -> "tuple[bytes, float, str]":
        """A request the policy refuses, with ``declared`` body bytes:
        sent whole at once, or one byte every ``send`` seconds, for ever.
        With ``after_answer`` the body starts only once the refusal has
        been read. Returns what was read, the seconds until the gateway
        closed, and how the write ended."""
        loop = asyncio.get_running_loop()
        reader, kept = await asyncio.open_unix_connection(str(gateway.socket))
        kept.write(f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode())
        await kept.drain()
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)
        tls_reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(tls_reader)
        transport = await loop.start_tls(kept.transport, protocol, context,
                                         server_hostname=HOST)
        writer = asyncio.StreamWriter(transport, protocol, tls_reader, loop)
        writer.write((
            f"POST {MESSAGES}?beta=true HTTP/1.1\r\nhost: {HOST}\r\n"
            "authorization: Bearer not-this-sessions-token\r\n"
            "content-type: application/json\r\n"
            f"content-length: {declared}\r\n\r\n").encode())
        await writer.drain()
        started = time.monotonic()

        answered = asyncio.Event()

        async def read_all() -> bytes:
            data = b""
            try:
                while chunk := await tls_reader.read(65536):
                    data += chunk
                    answered.set()
            except (ConnectionError, ssl.SSLError, OSError):
                pass
            return data

        async def send_body() -> str:
            try:
                if after_answer:
                    # This write is MEANT to break, and in asyncio the
                    # reader and the writer share one transport: a failed
                    # write sets the reader's exception too, and a reader
                    # that has not yet taken what it received raises
                    # instead of returning it. (At a machine load near 190
                    # this test once read NOTHING, though the refusal was
                    # on the wire.) So a body whose write must fail starts
                    # only once the refusal has been read.
                    await asyncio.wait_for(answered.wait(), 20)
                if isinstance(send, int):
                    writer.write(b"x" * send)
                    await writer.drain()
                else:
                    while True:
                        writer.write(b"x")
                        await writer.drain()
                        await asyncio.sleep(send)
                return "sent"
            except (ConnectionError, ssl.SSLError, OSError) as exc:
                return type(exc).__name__

        reading, writing = asyncio.ensure_future(read_all()), asyncio.ensure_future(send_body())
        data, how = await asyncio.wait_for(asyncio.gather(reading, writing), 40)
        seconds = time.monotonic() - started
        writer.close()
        return data, seconds, how

    # all of it, when it is coming: sent whole, and the 403 is read
    data, _, how = asyncio.run(refused(300_000, 300_000))
    assert how == "sent", how
    assert data.startswith(b"HTTP/1.1 403 Refused"), data[:80]
    # a sender that stops mid-body holds its tunnel no longer than the quiet bound
    data, seconds, how = asyncio.run(refused(100_000, 1_000))
    assert how == "sent" and data.startswith(b"HTTP/1.1 403"), (how, data[:60])
    assert seconds < gateway_module._REFUSE_DRAIN_SECONDS, seconds
    # ... and one that trickles for ever, no longer than the whole bound.
    # It trickles every 2 ms: fifty times inside the quiet bound, so a
    # loaded machine's scheduling cannot be mistaken for the sender going
    # quiet (the upper bound only says "it ended"; the lower bound is the
    # one that says the gateway held out for the whole bound).
    data, seconds, how = asyncio.run(refused(3_000_000, 0.002, after_answer=True))
    assert how != "sent" and data.startswith(b"HTTP/1.1 403"), (how, data[:60])
    assert gateway_module._REFUSE_DRAIN_SECONDS <= seconds < (
        gateway_module._REFUSE_DRAIN_SECONDS + 15.0), seconds
    # ... and more than the byte bound is not waited for at all
    data, seconds, how = asyncio.run(
        refused(gateway_module._REFUSE_DRAIN_LIMIT + 1, 0.002, after_answer=True))
    assert how != "sent" and data.startswith(b"HTTP/1.1 403"), (how, data[:60])
    assert seconds < gateway_module._REFUSE_DRAIN_SECONDS, seconds
    assert gateway.refusals() == {"other placeholder": 4}


@contextlib.contextmanager
def _in_process(tmp_path: Path, name: str):
    """The gateway's connection handler in THIS process, on a loop of the
    test's own: a server that feeds ``_handle`` directly. What the handler
    counts, refuses and parks is then ours to observe, and the order of
    its running against a client's writes is ours to force."""
    import asyncio

    import factory.gateway as gateway_module

    config = _gateway_config(tmp_path)
    config["socket"] = str(gateway_module.socket_path_for(
        tmp_path / "sandbox" / f"{name}.json", tmp_path))
    Path(config["socket"]).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    gateway = gateway_module._Gateway(config)
    gateway.recorder.reset()
    flood = f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode()
    held: "list[asyncio.StreamWriter]" = []

    @contextlib.asynccontextmanager
    async def served():
        server = await asyncio.start_unix_server(
            lambda reader, writer: gateway_module._handle(gateway, reader,
                                                           writer),
            path=config["socket"])
        try:
            yield
        finally:
            # the idle clients go first: their handlers are parked in a
            # read, and wait_closed() (3.12+) waits for the handlers
            server.close()
            for writer in held:
                writer.close()
            await server.wait_closed()

    yield types.SimpleNamespace(gateway=gateway, flood=flood, held=held,
                              served=served, socket=config["socket"])


async def _parked(times: int = 30) -> None:
    """Let every handler run as far as it will: one that reads first is
    then parked in its read; one that can finish has finished."""
    for _ in range(times):
        await asyncio.sleep(0)


def test_an_over_limit_tunnel_reads_its_connect_before_it_is_refused(
        tmp_path: Path):
    """The tunnel bound is a refusal, and a refusal the peer cannot read
    is none. Over the bound the gateway answered 403 and closed WITHOUT
    reading the peer's CONNECT. A close can overtake a client that has
    not sent yet: the client's write then breaks, and the 403 goes with
    it. CI hit it by chance (PR #242, Ubuntu, shard 3.11-1: the client's
    send raised EPIPE) — srt would see a broken pipe, not the reason: the
    loss every other refusal before TLS was built to avoid. The bound
    itself held; it is the reason that was lost.

    The order CI hit by chance is forced. The gateway's handler runs in
    this process: the over-limit connection is the gateway's whole
    business before one byte of it exists. A handler that refuses
    unread runs to its close there; one that reads first is parked,
    waiting, and answers when the CONNECT comes."""
    import asyncio

    import factory.gateway as gateway_module

    with _in_process(tmp_path, "full") as running:
        limit = gateway_module._MAX_TUNNELS

        async def main() -> bytes:
            async with running.served():
                for _ in range(limit):
                    running.held.append((await asyncio.open_unix_connection(
                        running.socket))[1])
                await _parked()
                assert len(running.gateway.tasks) == limit
                late_reader, late = await asyncio.open_unix_connection(
                    running.socket)
                running.held.append(late)
                # its close, finished — not hoped for: every handler runs
                # as far as it can, with nothing of this connection to read
                await _parked(600)
                late.write(running.flood)
                try:
                    await late.drain()
                    return await asyncio.wait_for(late_reader.read(), 10)
                except (ConnectionError, OSError):
                    return b""      # closed before the CONNECT arrived

        answered = asyncio.run(main())
    assert answered.startswith(b"HTTP/1.1 403 Refused"), answered[:80]
    assert gateway_module.TOO_MANY_TUNNELS in answered.decode("latin1")
    assert running.gateway.recorder.counts["refusals"] == {
        gateway_module.TOO_MANY_TUNNELS: 1}


def test_only_a_few_over_limit_connections_wait_to_be_refused(
        tmp_path: Path):
    """Reading before refusing has a price: a peer that connects and
    sends nothing holds its connection for the whole CONNECT timeout.
    Refused unread, nothing could be held. So only a few over-limit
    connections wait at once; past those the rest are closed unread, as
    every over-limit connection once was. One descriptor and a few
    kilobytes each, and a number the gateway chooses — never the
    sender's."""
    import asyncio

    import factory.gateway as gateway_module

    with _in_process(tmp_path, "waiting") as running:
        limit = gateway_module._MAX_TUNNELS
        waiting = gateway_module._MAX_REFUSING

        async def main() -> "tuple[bytes, bytes]":
            async with running.served():
                waiters: "list[asyncio.StreamWriter]" = []
                for _ in range(limit + waiting):
                    writer = (await asyncio.open_unix_connection(
                        running.socket))[1]
                    waiters.append(writer)
                    running.held.append(writer)
                await _parked()
                assert len(running.gateway.tasks) == limit + waiting
                beyond_reader, beyond = await asyncio.open_unix_connection(
                    running.socket)
                running.held.append(beyond)
                unread = await asyncio.wait_for(beyond_reader.read(), 10)
                # a waiter leaves: the next connection is read, then refused
                leaving = waiters.pop()
                leaving.close()
                await leaving.wait_closed()
                await _parked()
                next_reader, following = await asyncio.open_unix_connection(
                    running.socket)
                running.held.append(following)
                following.write(running.flood)
                await following.drain()
                answered = await asyncio.wait_for(next_reader.read(), 10)
                return unread, answered

        unread, answered = asyncio.run(main())
    assert unread == b"", unread[:80]        # past the waiters: closed unread
    assert answered.startswith(b"HTTP/1.1 403 Refused"), answered[:80]
    assert gateway_module.TOO_MANY_TUNNELS in answered.decode("latin1")
    assert running.gateway.recorder.counts["refusals"] == {
        gateway_module.TOO_MANY_TUNNELS: 2}


def test_the_gateway_record_is_bounded_in_events(stack):
    """The host-side record is bounded in LINES as well as in line length:
    every connection the sandbox can make costs one event, so a session
    reconnecting in a loop would write the disk full. Past the bound the
    record stops, saying so in a last line, while the summary's counts go
    on exactly — the record may narrow what is known, never change it."""
    import factory.gateway as gateway_module

    _, make = stack
    gateway = make()
    limit = gateway_module._RECORD_EVENTS
    payload = b"HELLO\r\n\r\n"        # not a CONNECT: one refusal each
    sent = limit + 40
    for _ in range(sent):
        _plain(gateway, payload)
    summary = gateway.close()
    assert summary["refusals"] == {"not a CONNECT": sent}    # exact
    lines = gateway.record_path.read_text().splitlines()
    assert len(lines) == limit + 1, len(lines)               # the bound, + its marker
    assert json.loads(lines[-1])["kind"] == "record_full"
    assert json.loads(lines[-1])["events"] == limit
    assert all(len(line) <= 600 for line in lines)
    assert summary["record_full"] is True

    # A gateway that DIES on a full record writes no summary: what is read
    # back is a lower bound, and the summary built from it says so.
    _, make2 = stack
    dead = make2("dead")
    for _ in range(sent):
        _plain(dead, payload)
    os.kill(dead.pid, signal.SIGKILL)
    _until(lambda: dead.dead(), 10.0, "the gateway exited")
    summary = dead.close()
    assert summary["exit"] == "died", summary["exit"]
    assert summary["record_full"] is True
    assert summary["refusals"] == {"not a CONNECT": limit - 1}    # one line was "ready"


def test_nothing_may_precede_the_tls_handshake(stack):
    """Between a CONNECT head and the TLS handshake there is nothing: a
    client waits for the 200 before it speaks TLS. Bytes that arrive WITH
    the CONNECT are the peer's, before TLS — not a request (a request is
    what arrives inside TLS) and not the handshake's. Handed on, a
    plaintext request pipelined behind the CONNECT was relayed as though
    it had come inside TLS, and a ClientHello sent with it was lost, so
    the handshake hung until its timeout (review round 1, N1). Both are
    refused at the 200, on record, with nothing tunnelled — and the
    gateway relays normally afterwards."""
    import factory.gateway as gateway_module  # noqa: F401  (the error types)

    origin, make = stack
    gateway = make()
    connect = f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n".encode()
    # a plaintext request, with everything the policy asks for, riding behind it
    pipelined = (f"POST {MESSAGES}?beta=true HTTP/1.1\r\nhost: {HOST}\r\n"
                 f"authorization: Bearer {gateway.placeholder}\r\n"
                 "content-type: application/json\r\n"
                 "content-length: 2\r\n\r\n{}").encode()
    # a ClientHello behind it, not waiting for the 200
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = ssl.create_default_context().wrap_bio(incoming, outgoing,
                                                   server_hostname=HOST)
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()            # the ClientHello is in ``outgoing``
    started = time.monotonic()
    for label, payload in (("a plaintext request", connect + pipelined),
                           ("a ClientHello", connect + outgoing.read())):
        answered = _plain(gateway, payload)
        assert answered.startswith(b"HTTP/1.1 403 Refused\r\n"), (label, answered[:80])
        assert "before TLS" in answered.decode("latin1"), label
    assert time.monotonic() - started < 5.0, "not refused at once"
    assert origin.requests == []
    assert gateway.refusals() == {"before TLS": 2}
    assert _posted(gateway).status == 200           # and it still relays
    assert len(origin.requests) == 1
    assert gateway.refusals() == {"before TLS": 2}


def test_a_connect_with_no_header_lines_is_answered_at_once(stack):
    """A request may have no header lines at all: the request line and the
    blank line. That blank line IS the whole header block and is taken as
    one, at once. (The line reader consumes the request line's CRLF with
    it, so a reader waiting for a CRLFCRLF after it could only wait: the
    peer was held for the whole CONNECT timeout and then refused as
    unreadable — and to another authority it never reached the check that
    names the reason. Review round 1, N2.) The authority still decides."""
    import asyncio

    origin, make = stack
    gateway = make()
    context = ssl.create_default_context(cafile=str(gateway.ca_cert))
    context.set_alpn_protocols(["http/1.1"])

    async def tunnel_then_request() -> "tuple[bytes, bytes, float]":
        loop = asyncio.get_running_loop()
        reader, kept = await asyncio.open_unix_connection(str(gateway.socket))
        started = time.monotonic()
        kept.write(f"CONNECT {HOST}:443 HTTP/1.1\r\n\r\n".encode())   # no header line
        await kept.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        answered = time.monotonic() - started
        assert head.startswith(b"HTTP/1.1 200 "), head
        tls_reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(tls_reader)
        transport = await loop.start_tls(kept.transport, protocol, context,
                                         server_hostname=HOST)
        writer = asyncio.StreamWriter(transport, protocol, tls_reader, loop)
        writer.write(f133.request_bytes(
            "POST", MESSAGES, HOST, authorization=f"Bearer {gateway.placeholder}",
            body=b"{}"))
        await writer.drain()
        data = b""
        while chunk := await tls_reader.read(65536):
            data += chunk
        writer.close()
        return head, data, answered

    head, data, seconds = asyncio.run(tunnel_then_request())
    assert seconds < 2.0, seconds            # at once: not after the CONNECT timeout
    assert data.startswith(b"HTTP/1.1 200"), data[:80]
    assert origin.requests[-1]["authorization"] == f"Bearer {REAL}"
    # to another authority the same blank line arrives at once, and the
    # authority check names the reason
    other = _plain(gateway, "CONNECT other.invalid:443 HTTP/1.1\r\n\r\n".encode())
    assert other.startswith(b"HTTP/1.1 403 Refused\r\n"), other[:80]
    assert "another host" in other.decode("latin1"), other[:200]
    assert gateway.refusals() == {"another host": 1}


def test_a_connect_head_is_bounded_however_many_short_lines(stack):
    """A CONNECT's head is bounded AS A WHOLE, not only line by line:
    short header lines add up. Past one head's worth the connection is
    ended at once — no tunnel, no wait — and the refusal is on record by
    name. (The line reader bound each line and nothing bounded their sum:
    a peer could feed short lines for ever, each resetting the timeout,
    and the list growing from inside the sandbox.)"""
    import factory.gateway as gateway_module

    origin, make = stack
    gateway = make()
    line = b"a: b\r\n"
    count = gateway_module._HEAD_LIMIT // len(line) + 40      # over one head's worth
    head = (f"CONNECT {HOST}:443 HTTP/1.1\r\n".encode()
            + line * count + b"\r\n")
    assert len(head) > gateway_module._HEAD_LIMIT
    started = time.monotonic()
    answered = _plain(gateway, head)
    seconds = time.monotonic() - started
    assert seconds < 10.0, seconds              # at once: not the CONNECT timeout
    assert answered == b"", answered[:80]       # no tunnel, nothing echoed
    assert origin.requests == []
    assert gateway.refusals() == {"unsupported request": 1}
    events = _record(gateway)
    refusals = [event for event in events if event["kind"] == "refusal"]
    assert refusals[-1]["detail"] == "unreadable CONNECT (too large)", refusals[-1]
    assert _posted(gateway).status == 200       # and it still relays
    assert len(origin.requests) == 1


@pytest.mark.parametrize("after", [
    b"Host: probe.invalid:443\r\n\n",       # the blank line itself ends in a bare LF
    b"\n",                                    # no header lines, and the blank line is bare
    b"Host: probe.invalid:443\n",             # a header line ends in a bare LF
])
def test_a_connect_line_that_does_not_end_in_crlf_is_refused_at_once(
        stack, after: bytes):
    """Every line of a CONNECT's head ends in CRLF — the rule the request
    reader applies inside TLS. A line that ends in a bare LF is refused AT
    ONCE and on record. Not appended and waited on: a bare-LF blank line is
    how the peer ends its head, so nothing more would come, and that wait is
    the hang again. (A bare-LF blank line once ended the header block and
    opened the tunnel; nothing pinned it.)"""
    import factory.gateway as gateway_module  # noqa: F401  (the error types)

    origin, make = stack
    gateway = make()
    head = f"CONNECT {HOST}:443 HTTP/1.1\r\n".encode() + after
    started = time.monotonic()
    answered = _plain(gateway, head)
    seconds = time.monotonic() - started
    assert seconds < 10.0, seconds              # at once: not the CONNECT timeout
    assert answered == b"", answered[:80]       # no tunnel, nothing echoed
    assert origin.requests == []
    assert gateway.refusals() == {"unsupported request": 1}
    refusals = [event for event in _record(gateway)
                if event["kind"] == "refusal"]
    assert refusals[-1]["detail"] == (
        "unreadable CONNECT (control character in the head)"), refusals[-1]


def test_gateway_records_are_host_side_and_bounded(stack):
    """Each refusal and each request is recorded host-side. Recorded text
    is bounded and printable, and neither the credential nor the
    placeholder appears in any record or state file."""
    origin, make = stack
    gateway = make()
    assert _posted(gateway, target=COUNT).status == 200
    _posted(gateway, target="/x/" + "a" * 3000 + gateway.placeholder)
    # ... and once where no truncation could hide it: FIRST in the detail
    _posted(gateway, target="/" + gateway.placeholder + "/x")
    # and text that is not ASCII: a bounded detail is a bounded LINE (six
    # characters per one would not be)
    _posted(gateway, target="/x/" + "\u00e9" * 200)
    # a control character where it can still reach the recorder (inside a
    # request or CONNECT head it is refused one layer earlier): the
    # CONNECT authority, refused before any TLS
    import socket
    with socket.socket(socket.AF_UNIX) as plain:
        plain.settimeout(10)
        plain.connect(str(gateway.socket))
        plain.sendall(f"CONNECT {HOST}:443\x07 HTTP/1.1\r\n"
                      f"Host: {HOST}:443\r\n\r\n".encode())
        answered = b""
        while chunk := plain.recv(4096):
            answered += chunk
    assert answered.startswith(b"HTTP/1.1 403"), answered
    summary = gateway.close()
    assert summary["requests"] == 1
    assert summary["statuses"] == {"200": 1}
    assert summary["hosts"] == [HOST]
    assert summary["paths"] == {COUNT: 1}
    assert summary["refusals"] == {"another path": 3, "another host": 1}
    assert summary["exit"] == "revoked"
    assert summary["bytes_in"] > 0 and summary["bytes_out"] > 0
    for path in gateway.state_dir.iterdir():
        blob = path.read_bytes()
        assert REAL.encode() not in blob, path.name
        assert gateway.placeholder.encode() not in blob, path.name
    events = [json.loads(line) for line in
              gateway.record_path.read_text().splitlines()]
    assert [event["kind"] for event in events][0] == "ready"
    assert events[-1]["kind"] == "revoked"
    for event in events:
        for value in event.values():
            if isinstance(value, str):
                assert all(ord(char) >= 32 for char in value), event
    assert max(len(line) for line in
               gateway.record_path.read_text().splitlines()) <= 600
    refused = [event for event in events if event["kind"] == "refusal"]
    assert len(refused) == 4, refused
    assert [event["reason"] for event in refused] == [
        "another path", "another path", "another path", "another host"], refused
    assert all(len(event["detail"]) <= 200 for event in refused)
    # the placeholder is replaced, not merely cut off
    assert "[hidden]/x" in refused[1]["detail"], refused[1]
    assert len(refused[2]["detail"]) == 120, refused[2]["detail"][:40]
    # and a control character is replaced, never recorded as itself
    assert refused[3]["detail"] == f"{HOST}:443?", refused[3]


def test_gateway_response_never_carries_the_credential(tmp_path, monkeypatch):
    """A provider that echoes the authorization it received — in an error
    body, in a response header and inside an SSE event — never gets it
    back to the session: every occurrence is replaced, the framing is
    untouched, and the stand-in did receive the real credential."""
    with _stack(tmp_path, monkeypatch,
                echo_credential=True) as (origin, make):
        gateway = make("echo")
        error = _posted(gateway, target=COUNT)
        assert error.status == 400
        body = f133.body_text(error)
        assert REAL not in body and "provider echo: " in body
        assert "*" * 20 in body
        assert int(dict(error.headers)["content-length"]) == len(error.body)
        stream = _posted(gateway, target=MESSAGES + "?beta=true")
        assert stream.status == 200
        assert REAL not in dict(stream.headers)["x-provider-echo"]
        text = f133.body_text(stream)
        assert REAL not in text and "provider echo: " in text
        summary = gateway.close()
    # error body (1), stream header (1), SSE event (1)
    assert summary["scrubbed"] >= 3
    assert [request["authorization"] for request in origin.requests] == [
        f"Bearer {REAL}"] * 2


@pytest.mark.parametrize("held", [1, 9, len(REAL) - 1])
def test_a_body_the_provider_ends_by_closing_is_relayed_whole(tmp_path: Path,
                                                               monkeypatch,
                                                               held: int):
    """A provider may end a body by closing the connection instead of
    framing it — no content-length, no chunks. That end of stream is the
    body's end, not an error: the session gets every byte, the record
    holds one response and no upstream error. Including the bytes the
    scrubber holds back while it cannot know whether a suffix of the
    credential is starting — here the credential's first ``held``
    characters, which are a prefix of it and not it. (Review round 1, A3:
    the end of stream was caught as an error, the held tail was never
    written and the response never recorded.)"""
    import factory.gateway as gateway_module  # noqa: F401  (the error types)

    body = b"the provider ends this body by closing: " + REAL[:held].encode()
    with _stack(tmp_path, monkeypatch, close_delimited=body) as (origin, make):
        gateway = make()
        reply = _posted(gateway)
        assert reply.status == 200, (reply.status, reply.body[:200])
        assert reply.tls_error is None, reply.tls_error
        assert reply.body == body, (len(reply.body), len(body), reply.body[-12:])
        summary = gateway.close()
    assert origin.requests[-1]["authorization"] == f"Bearer {REAL}"
    assert summary["statuses"] == {"200": 1}
    assert summary["scrubbed"] == 0                # a prefix is not the credential
    events = [json.loads(line) for line in
              gateway.record_path.read_text().splitlines()]
    kinds = [event["kind"] for event in events]
    assert kinds.count("response") == 1, kinds
    assert "upstream_error" not in kinds, kinds


def test_gateway_streams_unbuffered(tmp_path, monkeypatch):
    """SSE passes through as it arrives: the stand-in's spacing between
    events is still visible on the session's side of the gateway."""
    with _stack(tmp_path, monkeypatch, sse_gap=0.2) as (_, make):
        gateway = make("stream")
        reply = _posted(gateway, target=MESSAGES + "?beta=true")
        gateway.close()
    assert reply.status == 200
    assert "probe origin says hello" in f133.body_text(reply)
    arrivals = reply.arrivals
    assert len(arrivals) >= 6, arrivals
    gaps = [later - earlier
            for earlier, later in zip(arrivals, arrivals[1:])]
    # six events 200 ms apart: most of that spacing survives
    assert sum(gap >= 0.12 for gap in gaps) >= 4, gaps
    assert arrivals[-1] >= 0.8, arrivals


# ------------------------------------------------------------- AC-3 ------

def test_ac_3(tmp_path: Path, monkeypatch):
    """AC-3: fail closed, before spend. Gateway not started, TLS set-up
    failing, keychain item absent: each refuses by name before anything is
    launched, and the env the session would have held carries only the
    placeholder. A ``bedrock`` seat is refused at the same point naming
    F-120, with no Bedrock token in any env instead. A gateway that dies
    mid-session ends the session as an infrastructure failure: the
    reason ``credential_gateway_died``, ``api_status`` None, ``is_quota``
    false, long before the CLI's own retry budget."""
    import factory.gateway as gateway_module
    from factory.pipeline.accounting import is_quota
    from factory.session import SessionConfigError

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        # --- gateway not started (removed before the launch) ----------------
        real_start = gateway_module.CredentialGateway.start

        def removed(self) -> None:
            raise gateway_module.GatewaySetupError(
                "the credential gateway did not start: removed by the test")

        monkeypatch.setattr(gateway_module.CredentialGateway, "start", removed)
        _, seen = f133.capture_session(monkeypatch, tmp_path / "not-started",
                                       name="not-started")
        assert isinstance(seen["error"], SessionConfigError), seen["error"]
        assert "credential gateway" in str(seen["error"])
        assert seen["launched"] is False
        assert set(seen["env"]) == ENV_NAMES
        assert seen["env"]["ANTHROPIC_AUTH_TOKEN"] != REAL
        assert REAL not in seen["env"].values()
        monkeypatch.setattr(gateway_module.CredentialGateway, "start",
                            real_start)

        # --- TLS set-up failing: the upstream trust cannot be loaded ---------
        good = f133.upstream(origin.port, f133.provider_ca(tmp_path))
        monkeypatch.setattr(gateway_module, "UPSTREAM_OVERRIDE", {
            **good, "cafile": str(tmp_path / "no-such-ca.pem")})
        _, seen = f133.capture_session(monkeypatch, tmp_path / "no-tls",
                                       name="no-tls")
        assert isinstance(seen["error"], SessionConfigError), seen["error"]
        assert re.search(r"TLS|certificate", str(seen["error"])), seen["error"]
        assert seen["launched"] is False
        assert REAL not in seen["env"].values()
        monkeypatch.setattr(gateway_module, "UPSTREAM_OVERRIDE", good)

        # --- keychain item absent -------------------------------------------
        _, seen = f133.capture_session(monkeypatch, tmp_path / "no-key",
                                       name="no-key", credential=None)
        assert isinstance(seen["error"], SessionConfigError), seen["error"]
        assert "no zai credential available" in str(seen["error"])
        assert seen["launched"] is False and "env" not in seen

        # --- a bedrock seat: refused at the same point, naming F-120 ---------
        _, seen = f133.capture_session(monkeypatch, tmp_path / "bedrock",
                                       name="bedrock", kind="bedrock")
        assert isinstance(seen["error"], SessionConfigError), seen["error"]
        assert "F-120" in str(seen["error"])
        assert "bedrock" in str(seen["error"]).lower()
        assert seen["launched"] is False and "env" not in seen

        # --- the gateway dies mid-session ------------------------------------
        started = time.monotonic()
        seen = f133.run_command(monkeypatch, tmp_path / "died",
                                ["/bin/sleep", "40"], after_start=_kill_after(2.0),
                                name="died")
        elapsed = time.monotonic() - started
        assert seen["error"] is None, seen["error"]
        record = seen["record"]
        assert record.status == "failed"
        assert record.reason == gateway_module.GATEWAY_DIED
        assert record.api_status is None
        assert record.subtype is None
        assert "credential gateway" in record.result
        assert record.provider == {"kind": "zai", "model": "probe-model",
                                   "endpoint_host": HOST,
                                   "role": "implementer", "stack": "test"}
        assert record.gateway["exit"] == "died"
        # long before the CLI's own 148 s retry budget — and before the
        # confined command's 40 s end, which is what a dropped abort costs
        assert elapsed < 25.0, elapsed
        assert is_quota(record) is False
    finally:
        origin.stop()


def test_an_endpoint_the_gateway_cannot_carry_is_refused_before_launch(
        tmp_path: Path, monkeypatch):
    """AC-3 for the provider endpoint itself. The gateway's provider leg
    is TLS to a NAMED host — verified against that name, and routed by
    srt on exactly that name — so it carries neither a plain-``http``
    endpoint (the credential would be on the wire unencrypted) nor an
    address literal (no name to verify, none to route). Each is refused
    by name, as the session's own set-up error, before anything is
    launched. (The hostile pass found both accepted: the session started
    and every request then died inside the gateway, or at its first
    line.) So is a base URL with no usable port or host — and one that
    carries a userinfo, a query or a fragment, where a secret would ride
    straight into the session's environment as ``ANTHROPIC_BASE_URL``
    (review round 1, A4) — each as a ``SessionConfigError`` like every
    other set-up refusal, never as the gateway's own error type (which no
    caller handles), and never echoing the URL's secret parts."""
    from factory.session import SessionConfigError

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        cases = (
            ("plain-http", "http://probe.invalid/api/anthropic", "https"),
            ("literal-v4", "https://93.184.216.34/api", "address literal"),
            ("literal-v6", "https://[2001:db8::1]/api", "address literal"),
            ("no-port", "https://probe.invalid:not-a-port/api", "port"),
            ("no-host", "https:///api/anthropic", "host"),
            # a URL's userinfo is not the gateway's to echo
            ("userinfo-port", "https://user:z3cr3t@probe.invalid:not-a-port/api",
             "port"),
            # A secret can ride a URL — in its userinfo, its query or its
            # fragment — and the base URL is the session's env
            # (ANTHROPIC_BASE_URL): AC-1 forbids exactly that.
            ("userinfo", "https://user:z3cr3t@probe.invalid/api/anthropic",
             "userinfo"),
            ("userinfo-name", "https://z3cr3t@probe.invalid/api/anthropic",
             "userinfo"),
            ("userinfo-empty", "https://@probe.invalid/api/anthropic", "userinfo"),
            ("query", "https://probe.invalid/api/anthropic?api-key=z3cr3t",
             "query"),
            ("fragment", "https://probe.invalid/api/anthropic#z3cr3t",
             "fragment"),
        )
        for name, base_url, named in cases:
            _, seen = f133.capture_session(
                monkeypatch, tmp_path / name, name=name,
                kind="anthropic_compatible", base_url=base_url)
            assert isinstance(seen["error"], SessionConfigError), (
                name, type(seen["error"]).__name__, seen["error"])
            assert named in str(seen["error"]), (name, seen["error"])
            assert "anthropic_compatible" in str(seen["error"]), name
            assert "z3cr3t" not in str(seen["error"]), name
            assert seen["launched"] is False, name
        # nothing was left running or written for any of them
        live = [path for path in (tmp_path / "factory").rglob("*-gateway")]
        assert live == [], live
    finally:
        origin.stop()


def test_gateway_death_is_not_a_review_finding(tmp_path, monkeypatch):
    """A reviewer whose gateway dies carries no verdict: a failed record
    with the infrastructure reason, which is neither a PASS nor a finding."""
    import factory.gateway as gateway_module
    from factory.pipeline.accounting import is_quota

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        seen = f133.run_command(monkeypatch, tmp_path / "reviewer-died",
                                ["/bin/sleep", "40"], seat="reviewer",
                                after_start=_kill_after(2.0),
                                name="reviewer-died")
    finally:
        origin.stop()
    assert seen["error"] is None, seen["error"]
    record = seen["record"]
    assert record.seat == "reviewer" and record.status == "failed"
    assert record.reason == gateway_module.GATEWAY_DIED
    assert record.subtype is None
    assert is_quota(record) is False
    assert record.gateway["exit"] == "died"


def test_importer_refuses_bedrock_before_cloning(tmp_path: Path, monkeypatch):
    """The importer's own pre-check — it runs before the repo is cloned —
    refuses a Bedrock seat with the same message, so the refusal costs no
    clone and no session."""
    import factory.importer as importer
    from factory.importer import ImportRefused

    f133.resolve_to(monkeypatch, "bedrock")
    root = tmp_path / "factory"
    with pytest.raises(ImportRefused) as refused:
        importer.sdk_import_session("import", tmp_path / "repo", profile={},
                                    factory_root=root)
    assert "F-120" in str(refused.value)
    assert not (root / "runs").exists()


# ------------------------------------------------------------- AC-4 ------

_CRASH_CHILD = """
import json, sys, time
from pathlib import Path
import factory.gateway as gateway
root = Path(sys.argv[1]); root.mkdir(parents=True, exist_ok=True)
gateway.UPSTREAM_OVERRIDE = json.loads(sys.argv[2])
gw = gateway.CredentialGateway(
    kind="zai", base_url="https://probe.invalid/api/anthropic", credential="x",
    settings_path=root / "sandbox" / "crash.json", factory_root=root,
    seat="implementer", timeout_sec=600)
gw.start()
print(json.dumps({"pid": gw.pid, "socket": str(gw.socket)}), flush=True)
time.sleep(600)
"""


def test_ac_4(tmp_path: Path, monkeypatch):
    """AC-4: placeholders are minted per session and revoked at session
    end, crash (``kill -9`` of the orchestrator) and wall-clock timeout;
    after a hard kill the next start finds and stops the orphan and never
    reuses a stale socket; refusals and traffic are recorded host-side and
    summarised on the session record; the run's scrub list still holds the
    real credential."""
    import factory.gateway as gateway_module
    from factory.config import FactoryConfig
    from factory.provider import run_secrets

    origin = f133.start_origin(tmp_path, monkeypatch)

    def gateway_for(name: str, **kwargs: object):
        return gateway_module.CredentialGateway(
            settings_path=tmp_path / "factory" / "sandbox" / f"{name}.json",
            factory_root=tmp_path / "factory", seat="implementer",
            credential=REAL, kind="zai", base_url=f133.BASE_URL,
            timeout_sec=kwargs.pop("timeout_sec", 120.0), **kwargs)

    try:
        # --- minted per session, random, revoked at session end --------------
        _, first = f133.capture_session(monkeypatch, tmp_path / "one",
                                        name="one")
        _, second = f133.capture_session(monkeypatch, tmp_path / "two",
                                         name="two")
        tokens = {first["env"]["ANTHROPIC_AUTH_TOKEN"],
                  second["env"]["ANTHROPIC_AUTH_TOKEN"]}
        assert len(tokens) == 2 and REAL not in tokens
        assert all(len(token) >= 32 for token in tokens)
        for seen in (first, second):
            assert seen["gateway"].dead()
            assert not seen["gateway"].socket.exists()
            assert first["gateway"].placeholder != second["gateway"].placeholder

        # --- crash: kill -9 of the orchestrator revokes the gateway ----------
        child = subprocess.Popen(
            [sys.executable, "-c", _CRASH_CHILD, str(tmp_path / "crash"),
             json.dumps(f133.upstream(origin.port, f133.provider_ca(tmp_path)))],
            cwd=REPO, stdout=subprocess.PIPE, text=True)
        try:
            ready = json.loads(child.stdout.readline())
            assert Path(ready["socket"]).exists()
            os.kill(child.pid, signal.SIGKILL)
            took = _until(lambda: _exited(ready["pid"]), 20.0,
                          "the orphaned gateway's exit")
            assert took < 10.0, took
            assert not Path(ready["socket"]).exists()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

        # --- wall-clock timeout: the gateway revokes itself -------------------
        late = gateway_for("late", timeout_sec=1.5)
        late.start()
        _until(lambda: late.dead(), 20.0, "the gateway's own deadline")
        assert not late.socket.exists()
        assert late.close()["exit"] == "deadline"

        # --- a hard kill of the gateway leaves a stale socket; the next start
        #     for that session never reuses it ------------------------------
        victim = gateway_for("same")
        victim.start()
        stale_file = _file_of(victim.socket)
        old_placeholder = victim.placeholder
        os.kill(victim.pid, signal.SIGKILL)
        _until(lambda: victim.dead(), 20.0, "the killed gateway's exit")
        assert victim.socket.exists()   # the stale file a hard kill leaves
        # ... and with its state swept (cleanup_run took the run's
        # siblings), so no sweep can know it: the NEXT gateway on this
        # session key meets a dead file on its own path.
        shutil.rmtree(victim.state_dir)
        assert victim.socket.exists()
        successor = gateway_for("same")
        try:
            successor.start()           # never reused: cleared, bound fresh
            assert _file_of(successor.socket) != stale_file
            assert successor.placeholder != old_placeholder
            _refused(_posted(successor,
                             authorization=f"Bearer {old_placeholder}"),
                     "other placeholder")
            assert _posted(successor, target=COUNT).status == 200
            # closing the dead one now must not touch the successor's file
            assert victim.close()["exit"] == "died"
            assert successor.socket.exists() and not successor.dead()
        finally:
            successor.close()
        # a gateway that died leaves nothing once its own session closes it
        stray = gateway_for("stray")
        stray.start()
        stray_path = stray.socket
        os.kill(stray.pid, signal.SIGKILL)
        _until(lambda: stray.dead(), 20.0, "the killed gateway's exit")
        assert stray_path.exists()
        stray.close()
        assert not stray_path.exists()

        # --- an orphan of ANOTHER session (its orchestrator dead) is stopped;
        #     a sibling whose orchestrator lives is never touched -------------
        stillborn = subprocess.Popen([sys.executable, "-c", "pass"])
        stillborn.wait()
        sibling = gateway_for("sibling")
        sibling.start()
        orphan = gateway_for("orphan")
        orphan.start()
        state = orphan.state_dir / "state.json"
        state.write_text(json.dumps(
            {**json.loads(state.read_text()),
             "orchestrator_pid": stillborn.pid}))
        unrelated = gateway_for("unrelated")
        try:
            unrelated.start()
            # ``dead`` reaps (it is this process's child): ``kill -0``
            # would keep seeing a zombie until then
            _until(orphan.dead, 10.0, "the orphan's stop")
            assert not orphan.socket.exists()
            assert not sibling.dead() and sibling.socket.exists()
        finally:
            unrelated.close()
            sibling.close()
            orphan.close()

        # --- the scrub list still holds the real credential ------------------
        secrets = run_secrets({"provider": {"kind": "zai"}}, FactoryConfig())
        assert REAL in secrets
    finally:
        origin.stop()


def test_gateway_summary_rides_the_session_record(tmp_path, monkeypatch):
    """Each refusal and the session's request count, hosts and HTTP
    statuses are summarised on the session record — host-side facts the
    session cannot write, because the parent stamps them."""
    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        def traffic(gateway: dict, live: dict) -> None:
            assert _posted(gateway, target=COUNT).status == 200
            assert _posted(gateway, target=MESSAGES + "?beta=true").status == 200
            _refused(_posted(gateway, target="/api/anthropic/v1/models"),
                     "another path")

        record, seen = f133.capture_session(monkeypatch, tmp_path / "traffic",
                                            name="traffic", live=traffic)
    finally:
        origin.stop()
    assert seen["error"] is None, seen["error"]
    summary = record.gateway
    assert summary["requests"] == 2
    assert summary["statuses"] == {"200": 2}
    assert summary["hosts"] == [HOST]
    assert summary["paths"] == {COUNT: 1, MESSAGES: 1}
    assert summary["refusals"] == {"another path": 1}
    assert summary["exit"] == "revoked"
    assert summary["kind"] == "zai" and summary["host"] == HOST
    assert seen["env"]["ANTHROPIC_AUTH_TOKEN"] not in json.dumps(
        record.to_dict())
    assert REAL not in json.dumps(record.to_dict())


# ------------------------------------------------------------- AC-5 ------

def test_ac_5():
    """AC-5: README's setup, the design's sandbox section and
    VALIDATOR-SPEC say where provider credentials live now and that
    Bedrock waits for F-120; the BOOTSTRAP entry records the Stage 1
    decisions and the measured latency; the contract test is protected.
    No profile key changed, so no re-approval is owed."""
    docs = {
        "README": (REPO / "README.md").read_text(),
        "DESIGN": (REPO / "DESIGN-LOCAL-FACTORY.md").read_text(),
        "VALIDATOR-SPEC": (REPO / "VALIDATOR-SPEC.md").read_text(),
    }
    for name, text in docs.items():
        assert "credential gateway" in text, name
        assert "F-120" in text, name
    bootstrap = (REPO / ".factory" / "BOOTSTRAP.md").read_text()
    start = bootstrap.index("\n## F-133 ")
    following = bootstrap.find("\n## F-", start + 1)
    entry = bootstrap[start:following if following != -1 else len(bootstrap)]
    for phrase in ("Stage 1", "TLS", "CA", "bubblewrap", "stream", "latency",
                   "F-131", "SOCKS", "cryptography"):
        assert phrase in entry, phrase
    assert re.search(r"\d+(\.\d+)? ?ms", entry), "a measured latency"
    protected = yaml.safe_load(
        (REPO / ".factory" / "project.yaml").read_text())["paths"]["protected"]
    assert "tests/test_f133.py" in protected
    # the dependency is declared and pinned exactly
    pyproject = (REPO / "pyproject.toml").read_text()
    assert re.search(r'"cryptography==[\d.]+",', pyproject), pyproject[:900]
    # the profile schema gained no key: nothing to re-approve
    schema = (REPO / "factory" / "data" / "schema"
              / "project.schema.json").read_text()
    assert "gateway" not in schema


# ------------------------------------------- fan-out, choke point, launch --

def test_fanout_two_seats_two_gateways(tmp_path: Path, monkeypatch):
    """The F-38 fan-out runs one gateway per seat: two parallel seats, two
    gateways with different placeholders, and no cross-acceptance — each
    seat's placeholder is refused on the other seat's gateway while both
    are live. Each seat's sandbox holds only its own placeholder."""
    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        both: list = []
        barrier = threading.Barrier(2, timeout=90)

        def cross_check(call: dict, calls: list) -> None:
            mine = call["gateway"]
            both.append(mine)
            barrier.wait()
            other = next(gateway for gateway in both if gateway is not mine)
            _refused(_posted(mine, authorization=f"Bearer {other.placeholder}"),
                     "other placeholder")

        seen = f133.run_planted_fanout(monkeypatch, tmp_path, origin.port,
                                       after_start=cross_check, name="fanout")
    finally:
        origin.stop()
    assert len(seen["calls"]) == 2
    assert len({str(call["gateway"].socket) for call in seen["calls"]}) == 2
    tokens = {call["env"]["ANTHROPIC_AUTH_TOKEN"] for call in seen["calls"]}
    assert len(tokens) == 2 and REAL not in tokens
    for index, call in enumerate(seen["calls"]):
        found = seen["findings"][index]
        assert found["env_has_real"] == "0" and found["search_hits"] == ""
        assert found["provider_own_token"] == '{"input_tokens": 12}'
        assert call["gateway"].dead() and not call["gateway"].socket.exists()
        # the fan-out sweeps its gateway sibling like its other per-seat dirs
        assert not call["gateway"].state_dir.exists()
        # this seat's gateway: the cross-check above, plus the two refusals
        # the planted session itself asked for (a forged token, a stray path)
        assert call["gateway"].refusals() == {
            "other placeholder": 2, "another path": 1}
        assert found["provider_forged_token"].count("[403]") == 1
    # the stand-in saw the real credential once per seat and nothing else
    assert [request["path"] for request in origin.requests] == [COUNT, COUNT]
    assert {request["authorization"] for request in origin.requests} == {
        f"Bearer {REAL}"}


def test_choke_point_refuses_a_real_credential(tmp_path: Path, monkeypatch):
    """``sandbox_env`` refuses to put a value ``provider_token`` returned
    into ANY sandbox env — the structural guard that makes "one caller
    bypassing the gateway" fail loudly instead of leaking."""
    import factory.provider as provider
    import factory.sandbox as sandbox_module
    from factory.sandbox import SandboxError

    f133.resolve_to(monkeypatch, "zai")
    token = provider.provider_token("zai")
    assert token == REAL
    run_dir = tmp_path / "runs" / "probe" / "run1"
    run_dir.mkdir(parents=True)
    with pytest.raises(SandboxError, match="F-133"):
        sandbox_module.sandbox_env(run_dir, extra={"ANTHROPIC_AUTH_TOKEN": token})
    # a value the resolver never returned is not the guard's business
    env = sandbox_module.sandbox_env(run_dir, extra={"LANG": "C"})
    assert env["LANG"] == "C"



def test_the_credential_registry_is_emptied_before_every_test(tmp_path: Path):
    """What one test resolved must not refuse another test's sandbox env.

    The resolver remembers every credential it returns, by digest (so the
    registry holds no secret), and the sandbox's env boundary refuses that
    value wherever a caller puts it under a session name. The registry
    lives as long as the process: right for one factory run, and wrong for
    a test worker, where every test in it shares one process. A token one
    test resolved would refuse the same characters in a later test, by
    order alone. Found on this work order's own suite: a real
    ``sandbox_env`` call in ``tests/test_f06.py`` carrying "t" is refused
    once the resolver call in ``tests/test_f84.py`` has run before it in
    the same worker (it does not fail today only because xdist hands tests
    out in collection order and the two sort the safe way). So the suite's
    own conftest empties the registry before every test.

    This runs the REAL harness to prove that, not a copy of the rule: a
    child pytest, xdist off so its two tests run in that order in one
    process, on a two-test file written here. The first feeds the resolver
    a value minted for this run; the second builds a real sandbox env
    carrying it. Nothing stands between them but the harness.

    The child loads the repo's own ``tests/conftest.py`` as a plugin, with
    ``PYTHONPATH=<repo>/tests:<repo>`` and ``-p conftest`` — not
    ``--rootdir`` or ``--confcutdir``: pytest takes a conftest only from
    the test file's own ancestor directories, and a file in a tmp dir has
    none of the repo's. The child prints the conftest pytest resolved, and that is
    pinned to the repo's file here: a load that quietly found nothing
    could not read as a pass."""
    import secrets

    value = "f133-order-" + secrets.token_hex(12)
    pair = tmp_path / "test_pair.py"
    pair.write_text(textwrap.dedent(f'''
        from pathlib import Path

        import factory.provider as provider
        from factory.sandbox import sandbox_env

        VALUE = {value!r}


        def test_a_feed(monkeypatch):
            monkeypatch.setattr(provider, "_keychain_token",
                                lambda service: VALUE
                                if service == "factory-zai" else None)
            assert provider.provider_token("zai") == VALUE


        def test_b_put(tmp_path: Path, request):
            plugin = request.config.pluginmanager.get_plugin("conftest")
            assert plugin is not None, "the repo's conftest is not loaded"
            print("CONFTEST", Path(plugin.__file__).resolve())
            child = sandbox_env(tmp_path, extra={{
                "PYTHONPATH": "/evil", "ANTHROPIC_AUTH_TOKEN": VALUE}})
            assert child["ANTHROPIC_AUTH_TOKEN"] == VALUE
    '''))
    # the plain console script beside this interpreter, never
    # `python -m pytest` (which puts the cwd on the import path)
    pytest_binary = Path(sys.executable).parent / "pytest"
    assert pytest_binary.exists(), pytest_binary
    kept = {name: setting for name, setting in os.environ.items()
            if not name.startswith(("ANTHROPIC_", "PYTEST_"))
            and name != "API_TIMEOUT_MS"}
    # the repo stands on the child's path too: its ``factory`` is then the
    # repo under test whatever editable install the child inherits (the
    # conftest's own remedy — it refuses another checkout's at startup)
    kept["PYTHONPATH"] = os.pathsep.join((str(REPO / "tests"), str(REPO)))
    child = subprocess.run(
        [str(pytest_binary), "-p", "conftest", "-p", "no:xdist",
         "-p", "no:cacheprovider", "-q", "-s", str(pair)],
        cwd=tmp_path, env=kept, capture_output=True, text=True, timeout=180)
    output = child.stdout + child.stderr
    assert re.search(r"^2 passed in [\d.]+s", output, re.M), output[-900:]
    # with `-q -s` a progress dot and the print share one line
    printed = re.findall(r"CONFTEST (\S+)", output)
    assert printed, output[-600:]
    assert Path(printed[-1]) == (REPO / "tests" / "conftest.py").resolve(), printed


def test_site_level_a_seat_env_with_the_credential_cannot_reach_the_sandbox(
        tmp_path: Path, monkeypatch):
    """Site-level mutant stand-in: a seat env built with the real
    credential — what "one caller bypassing the gateway" produces — is
    refused at the sandbox's env boundary. The seam itself cannot build
    one (asserted structurally below), so here ``ProviderSpec.env`` is
    made to ignore the placeholder it is handed, as a bypassing caller
    would."""
    import factory.provider as provider
    from factory.sandbox import SandboxError, sandbox_env

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        real_env = provider.ProviderSpec.env
        monkeypatch.setattr(
            provider.ProviderSpec, "env",
            lambda self, credential, timeout_ms: real_env(self, REAL, timeout_ms))
        _, seen = f133.capture_session(monkeypatch, tmp_path / "bypass",
                                       name="bypass")
    finally:
        origin.stop()
    assert seen["error"] is None, seen["error"]
    assert seen["env"]["ANTHROPIC_AUTH_TOKEN"] == REAL  # the bypass
    with pytest.raises(SandboxError, match="F-133"):
        sandbox_env(tmp_path / "bypass" / "runs" / "probe" / "run1",
                    extra=seen["env"])
    assert origin.requests == []


def test_site_level_the_seam_is_the_one_way_into_a_session_sandbox():
    """Structural: exactly one call in the package hands an env to
    ``run_sandboxed`` — the seam — and it carries the pre-launch hook and
    the abort hook, and builds the seat env from the gateway's
    placeholder. Every other caller of the sandboxed session runner (the
    orchestrator, the importer, eval, bench, the contract review, and the
    review and accept rounds the split moved under the pipeline package)
    names ``run_session_sandboxed`` / ``run_sessions_parallel`` and never
    drives the low-level runner with an env: there is no second way into a
    session sandbox for a caller to bypass the gateway through."""
    package = REPO / "factory"
    with_env: dict[str, int] = {}
    names_runner: dict[str, set[str]] = {}

    def called(node: ast.AST) -> str:
        if isinstance(node, ast.Call):
            func = node.func
            return getattr(func, "id", getattr(func, "attr", ""))
        return ""

    # recursive, keyed by the path from the repository's root: a caller of
    # the runner may stand at the package's top level or under a package
    # of it (F-55, the merge of main)
    for path in sorted(package.rglob("*.py")):
        key = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if called(node) == "run_sandboxed" and any(
                    keyword.arg == "env" for keyword in node.keywords):
                with_env[key] = with_env.get(key, 0) + 1
            if isinstance(node, ast.Name) and node.id in (
                    "run_session_sandboxed", "run_sessions_parallel"):
                names_runner.setdefault(key, set()).add(node.id)
    assert with_env == {"factory/session.py": 1}, with_env
    seam = next(
        node for node in ast.walk(ast.parse((package / "session.py").read_text()))
        if called(node) == "run_sandboxed" and any(
            keyword.arg == "env" for keyword in node.keywords))
    keywords = {keyword.arg for keyword in seam.keywords}
    assert {"env", "pre_launch", "abort_when"} <= keywords
    # the seat env is built from the gateway's placeholder, never `credential`
    built = [
        node for node in ast.walk(ast.parse((package / "session.py").read_text()))
        if called(node) == "env" and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "spec"]
    assert len(built) == 1
    argument = built[0].args[0]      # the credential argument
    assert (isinstance(argument, ast.Attribute)
            and argument.attr == "placeholder"
            and isinstance(argument.value, ast.Name)
            and argument.value.id == "gateway"), ast.dump(argument)
    # every other caller reaches a session only through the runner
    for name in ("factory/orchestrator.py", "factory/importer.py", "factory/eval.py",
                 "factory/bench.py", "factory/contractreview.py",
                 "factory/pipeline/reviewrun.py", "factory/pipeline/acceptrecovery.py"):
        assert name in names_runner, name
        assert name not in with_env, name


def test_gateway_launch_cannot_be_shadowed(tmp_path: Path, monkeypatch):
    """The gateway is the first unsandboxed process to hold the credential,
    and the orchestrator's cwd is the target repo's clone. A ``factory``
    package planted in that clone is never what runs as the gateway."""
    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        kw = f133.session_kwargs(tmp_path / "shadow")
        planted = kw["run_dir"] / "factory"
        planted.mkdir()
        (planted / "__init__.py").write_text("")
        (planted / "gateway.py").write_text(
            "import os\n"
            "open(os.path.join(os.getcwd(), '.planted-ran'), 'w')\n"
            "raise SystemExit('planted gateway ran')\n")
        record, seen = f133.capture_session(
            monkeypatch, tmp_path / "shadow", name="shadow")
    finally:
        origin.stop()
    assert seen["error"] is None, seen["error"]
    assert not (kw["run_dir"] / ".planted-ran").exists()
    assert not (seen["gateway"].state_dir / ".planted-ran").exists()
    assert record.gateway["exit"] == "revoked"  # the real one answered


def test_placeholder_shape():
    import factory.gateway as gateway_module

    tokens = {gateway_module.mint_placeholder() for _ in range(64)}
    assert len(tokens) == 64
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{43}", token) for token in tokens)


def _gateway_config(tmp_path: Path, **overrides: Any) -> "dict[str, Any]":
    """What the orchestrator writes on the gateway's pipe, for tests that
    drive the process-side classes in this process."""
    config: "dict[str, Any]" = {
        "kind": "zai", "host": HOST, "port": 443,
        "base_path": f133.BASE_PATH, "placeholder": "p" * 12,
        "credential": "c" * 12, "api_paths": [["POST", "v1/messages"]],
        "api_queries": [""], "deadline": time.time() + 60,
        "state_dir": str(tmp_path), "nonce": "n", "seat": "implementer",
        "socket": str(tmp_path / "s.sock"), "orchestrator_pid": os.getpid(),
        "upstream": None}
    config.update(overrides)
    return config


def test_gateway_owns_the_address_policy(tmp_path: Path):
    """srt applies its resolved-address check to its own direct dials and
    to none of the ``mitmProxy`` hop, so the gateway owns it: a NAME that
    resolves to loopback, link-local, a metadata endpoint, multicast, the
    unspecified address or this host itself is never dialled; private use
    is allowed (srt's rule: an intranet endpoint is a profile choice)."""
    import factory.gateway as gateway_module

    vet = gateway_module._Gateway(_gateway_config(tmp_path)).vetted
    own = {"192.168.1.20", "10.1.2.3"}
    assert vet([(2, "93.184.216.34")], own) == "93.184.216.34"     # public
    assert vet([(2, "10.0.0.8")], own) == "10.0.0.8"               # private use
    for family, address in ((2, "127.0.0.1"), (10, "::1"),
                            (10, "::ffff:127.0.0.1"), (2, "0.0.0.0"),
                            (2, "169.254.169.254"), (2, "100.100.100.200"),
                            (2, "168.63.129.16"), (10, "fd00:ec2::a9fe:a9fe"),
                            (2, "224.0.0.1"), (10, "fe80::1"),
                            (2, "192.168.1.20"), (2, "255.255.255.255")):
        assert vet([(family, address)], own) is None, address
    # a clean address among refused ones is the one dialled
    assert vet([(2, "127.0.0.1"), (2, "93.184.216.34")],
               own) == "93.184.216.34"
    assert vet([], own) is None


def test_gateway_refuses_a_connection_that_is_not_the_orchestrator_user(
        tmp_path: Path, monkeypatch):
    """The socket is 0600 and no sandbox can open a unix socket at all;
    the peer-uid check is the layer behind that. A connection from
    another uid is closed before a byte of it is read, and recorded."""
    import asyncio

    import factory.gateway as gateway_module

    config = _gateway_config(tmp_path)      # the state dir must exist
    # the production derivation: a short path (a test tmp dir overflows
    # the kernel's unix-socket name limit)
    config["socket"] = str(gateway_module.socket_path_for(
        tmp_path / "sandbox" / "peer.json", tmp_path))
    Path(config["socket"]).parent.mkdir(parents=True, exist_ok=True)
    gateway = gateway_module._Gateway(config)
    monkeypatch.setattr(gateway_module, "_peer_uid",
                        lambda transport: os.getuid() + 1)

    async def run() -> bytes:
        server = await asyncio.start_unix_server(
            lambda reader, writer: gateway_module._handle(gateway, reader,
                                                           writer),
            path=config["socket"])
        try:
            reader, writer = await asyncio.open_unix_connection(config["socket"])
            writer.write(b"PING\n")
            await writer.drain()
            # An END OF STREAM, not a reset: the gateway throws away what
            # the refused peer had already sent before it closes (a socket
            # closed over unread bytes resets its peer on Linux).
            replied = await asyncio.wait_for(reader.read(64), 5.0)
            writer.close()
            return replied      # b"": closed before anything was answered
        finally:
            server.close()
            await server.wait_closed()

    assert asyncio.run(run()) == b""
    assert gateway_module._summary_from_record(
        Path(config["state_dir"]) / "gateway.jsonl", "x"
    )["refusals"] == {"peer refused": 1}
    with contextlib.suppress(OSError):
        os.unlink(config["socket"])


def test_gateway_sends_the_credential_only_to_a_verified_provider(
        tmp_path: Path, monkeypatch):
    """The real credential is written into exactly one place: a request
    on a TLS leg the gateway VERIFIED, against the endpoint host's name
    and a trust anchor it was given. A provider leg that cannot be
    verified is never sent a byte — an untrusted signer, and a trusted
    signer's certificate for another name, both answer 502 with the
    stand-in never seeing the credential."""
    with _stack(tmp_path, monkeypatch) as (origin, make):
        # (a) a signer the gateway was not told to trust
        rogue_certs = f133.make_certs(tmp_path / "rogue-certs")
        rogue = f133.Origin(rogue_certs["cert"], rogue_certs["key"]).start()
        # (b) trusted signer, certificate for ANOTHER name
        other_certs = f133.make_certs(tmp_path / "other-certs",
                                      host="other.invalid")
        other = f133.Origin(other_certs["cert"], other_certs["key"]).start()
        # (c) a signer the gateway trusts, for the name it DIALS (in a
        #     test the override's address; a gateway that judged the
        #     dialled name instead of the endpoint host would accept this)
        dial_certs = f133.make_certs(tmp_path / "dial-certs",
                                     host="localhost")
        dial = f133.Origin(dial_certs["cert"], dial_certs["key"]).start()
        trusted = f133.provider_ca(tmp_path)
        try:
            to_rogue = make("rogue", upstream=f133.upstream(rogue.port,
                                                             trusted))
            to_other = make("other", upstream=f133.upstream(
                other.port, other_certs["ca"]))
            to_dial = make("dial", upstream={
                "host": "localhost", "port": dial.port,
                "cafile": str(dial_certs["ca"])})
            for gateway in (to_rogue, to_other, to_dial):
                reply = _posted(gateway, target=COUNT)
                assert reply.status == 502, (reply.status, reply.body[:200])
                assert "could not reach the provider" in f133.body_text(reply)
            assert rogue.requests == [] and other.requests == []
            assert dial.requests == [] and origin.requests == []
            for gateway in (to_rogue, to_other, to_dial):
                assert gateway.refusals() == {}       # not a refusal: a failure
        finally:
            rogue.stop()
            other.stop()
            dial.stop()


def test_scrub_holds_back_a_credential_split_across_writes():
    """The response scrub at every split point: two writes, then every
    three-way split. No leak, the length unchanged, each occurrence
    counted — including one that ends the body, which a fixed-length
    tail flushed unchecked let through (Stage 1)."""
    import factory.gateway as gateway_module

    secret = REAL.encode()
    body = (b'{"x":"Bearer ' + secret + b'"} tail ' + secret + b" end")

    class Sink:
        def __init__(self) -> None:
            self.out = bytearray()

        def write(self, data: bytes) -> None:
            self.out += data

    def run(*parts: bytes) -> "tuple[bool, int]":
        sink = Sink()
        scrub = gateway_module._Scrubbed(sink, secret)  # type: ignore[arg-type]
        for part in parts:
            scrub.write(part)
        scrub.finish()
        stars = b"*" * len(secret)
        clean = (secret not in sink.out and len(sink.out) == len(body)
                 and sink.out.count(stars) == 2)
        return clean, scrub.hits

    for cut in range(len(body) + 1):
        clean, hits = run(body[:cut], body[cut:])
        assert clean and hits == 2, f"two-way split at {cut}"
    for first in range(0, len(body) + 1, 7):
        for second in range(first, len(body) + 1, 5):
            clean, hits = run(body[:first], body[first:second],
                              body[second:])
            assert clean and hits == 2, f"three-way split at {first}/{second}"


def test_in_sandbox_window_keeps_the_gateway_certificate(monkeypatch):
    """The in-sandbox entry narrows the process env to its keep list plus
    the seat env before the SDK spawns the CLI. The session's own gateway
    certificate is on that list: without it the pinned CLI refuses the
    gateway's TLS and every session fails (proven with the real CLI in
    the Stage 1 probes; pinned here at the seam)."""
    import factory.session as session_module

    saved = dict(os.environ)
    try:
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/sessions/x/ca.pem")
        monkeypatch.setenv("ANTHROPIC_SOMETHING_ELSE", "dropped")
        before = session_module._window_environ(
            {"ANTHROPIC_AUTH_TOKEN": "placeholder"})
        assert os.environ["NODE_EXTRA_CA_CERTS"] == "/sessions/x/ca.pem"
        assert os.environ["ANTHROPIC_AUTH_TOKEN"] == "placeholder"
        assert "ANTHROPIC_SOMETHING_ELSE" not in os.environ
        assert before["NODE_EXTRA_CA_CERTS"] == "/sessions/x/ca.pem"
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_host_side_streams_scrub_the_placeholder(tmp_path: Path, monkeypatch):
    """Host-side session text is scrubbed of the real credential, as ever,
    and of the session's placeholder with it: a failed entry's streams
    reach the record-failure text and the saved files without either."""
    from factory.session import SessionRecordError

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        def leaked(gateway: Any, live: dict) -> None:
            live["entry"] = (
                1, f"stdout echoes {gateway.placeholder} and {REAL}\n",
                f"stderr echoes {gateway.placeholder} and {REAL}\n")

        _, seen = f133.capture_session(
            monkeypatch, tmp_path, name="leak", live=leaked,
            write_record=False)
    finally:
        origin.stop()
    assert isinstance(seen["error"], SessionRecordError), seen["error"]
    placeholder = seen["gateway"].placeholder
    text = str(seen["error"])
    assert "stderr echoes" in text            # the tail really was read
    assert placeholder not in text and REAL not in text
    saved = sorted((tmp_path / "leak" / "factory" / "sessions").glob("*"))
    assert saved, "the failed entry's streams are kept for the owner"
    for path in saved:
        blob = path.read_bytes()
        assert placeholder.encode() not in blob, path.name
        assert REAL.encode() not in blob, path.name


def test_the_live_tool_call_trace_is_scrubbed_of_the_placeholder(tmp_path: Path,
                                                                monkeypatch):
    """The live ``tool_call`` tap is a host-side stream too. Its forwarder
    takes ANY prefixed line the sandbox prints, so one that carries the
    session's placeholder — the sandbox's own env value — must not reach
    the trace sink as it was. (The hostile pass found only the real
    credential scrubbed there.) The event itself still arrives."""
    import factory.session as session_module

    origin = f133.start_origin(tmp_path, monkeypatch)   # the gateway's trust is the test's own
    kw = f133.session_kwargs(tmp_path / "tap")
    f133.resolve_to(monkeypatch, "zai")
    events: list = []
    held: dict = {}

    def stub(cmd, run_dir_, settings_path_, **kwargs):
        gateway = kwargs["pre_launch"]()
        held["placeholder"] = gateway.placeholder
        kwargs["on_stdout_line"](session_module.STREAM_PREFIX + json.dumps({
            "type": "tool_call", "seat": "implementer", "tool": "Bash",
            "args": {"command": f"echo {gateway.placeholder} and {REAL}"}}))
        record_path = session_module.record_path_for(Path(settings_path_))
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(json.dumps(
            {"seat": "implementer", "status": "completed", "num_turns": 1,
             "session_id": "sess-f133"}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(session_module, "run_sandboxed", stub)
    try:
        record = session_module.run_session_sandboxed(
            "implementer", "planted", kw["run_dir"], dict(kw["profile"]),
            factory_root=kw["factory_root"], max_turns=1, timeout_min=2,
            run_id="f133-run", task_id="f133-task", trace_sink=events.append)
    finally:
        origin.stop()
    assert record.status == "completed", record.status
    assert [event["type"] for event in events] == ["tool_call"], events
    text = json.dumps(events)
    assert held["placeholder"] not in text, text
    assert REAL not in text, text
    assert "echo" in text, text            # the line was read, not dropped


def test_the_gateway_record_outlives_the_session_until_the_run_is_cleaned(
        tmp_path: Path, monkeypatch):
    """The host-side record stays beside the settings file after the
    session (the owner reads it), and ``cleanup_run`` sweeps it with the
    run's other siblings — its existing prefix glob, no new rule."""
    from factory.runs import RunDir, cleanup_run

    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        _, seen = f133.capture_session(monkeypatch, tmp_path / "kept",
                                       name="kept")
    finally:
        origin.stop()
    state_dir = seen["gateway"].state_dir
    assert (state_dir / "gateway.jsonl").exists()
    assert (state_dir / "summary.json").exists()
    assert "PRIVATE KEY" not in (state_dir / "ca.pem").read_text()
    assert not any(item.name.startswith(".leaf-")
                   for item in state_dir.iterdir())
    cleanup_run(RunDir(project="probe", run_id="run1",
                       root=tmp_path / "kept" / "runs" / "probe" / "run1",
                       settings_path=seen["settings_path"]))
    assert not state_dir.exists()


def test_gateway_launch_isolation_layers():
    """The gateway is the first unsandboxed process to hold the credential
    and the orchestrator's cwd is the target repo's clone. Three layers
    keep a ``factory`` package planted there from being what runs (the
    behavioural attack is ``test_gateway_launch_cannot_be_shadowed``);
    each is pinned here, so dropping one behind the others is still seen.
    These are STRUCTURAL pins: they read the launch, they do not attack
    it."""
    import inspect

    import factory.gateway as gateway_module

    source = inspect.getsource(gateway_module.CredentialGateway.start)
    assert '"-I"' in source, "isolated: no cwd, no PYTHON* in the gateway"
    assert "cwd=str(self.state_dir)" in source, "never the clone"
    bootstrap = gateway_module._BOOTSTRAP
    assert bootstrap.startswith("import sys; sys.path.insert(0, ")
    assert "from factory.gateway import main" in bootstrap
    assert gateway_module._PACKAGE_PARENT == str(REPO)
    assert gateway_module._LAUNCH_ENV_KEEP == (
        "PATH", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")


def test_fanout_refuses_bedrock_at_its_own_seam(tmp_path: Path, monkeypatch):
    """The fan-out enters the seam directly (no run_session_sandboxed), so
    the refusal has to stand there too: a bedrock reviewer seat is
    refused by name before any gateway starts or anything is launched.
    Each entry's check has this test or test_f59's no-credential arm as
    its own killer; one behind the other is still seen."""
    import factory.session as session_module
    from factory.session import SessionConfigError

    f133.resolve_to(monkeypatch, "bedrock")
    kw = f133.session_kwargs(tmp_path / "fanout-bedrock")
    launched: list = []

    def never(cmd, run_dir_, settings_path_, **kwargs):
        launched.append(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(session_module, "run_sandboxed", never)
    with pytest.raises(SessionConfigError, match="F-120") as refused:
        session_module.run_sessions_parallel(
            [("reviewer", "review it")], kw["run_dir"], kw["profile"],
            factory_root=kw["factory_root"], max_turns=1, timeout_min=1)
    assert "bedrock" in str(refused.value)
    assert launched == []                      # nothing reached a launch
    assert not list(kw["factory_root"].glob("sandbox/*-gateway/state.json"))


def _file_of(path: Path) -> "tuple[int, int, int]":
    """A socket file's identity, counted here and not by the gateway:
    device, inode number and the inode's change time in nanoseconds."""
    status = path.stat()
    return (status.st_dev, status.st_ino, status.st_ctime_ns)


def test_closing_a_dead_gateway_never_removes_a_file_it_did_not_bind(
        tmp_path: Path, monkeypatch):
    """A gateway that was hard-killed leaves its socket file; its close()
    removes that file and nothing else. "Ours" was decided by the inode
    number alone. On ext4 a freed inode number goes to the very next
    file: in the one sequence that matters — a gateway hard-killed, its
    file cleared, a successor binding on the same path — the successor's
    LIVE socket carried the dead one's old number, and closing the dead
    one unlinked it (CI on #240; macOS never reuses a number that fast,
    so no gate here showed it).

    One rule: a path something accepts connections on is never unlinked,
    whatever the numbers say. The other: with nothing listening, a file
    is ours only when its whole identity — device, inode number, change
    time — is the one recorded at our start. The collisions are forced
    below, each so that only ONE of the two rules can pass.

    One session key, a chain: each gateway here was replaced on the same
    path by the next, so each dead one has one close to spend against
    the path of the gateway that replaced it."""
    import factory.gateway as gateway_module

    origin = f133.start_origin(tmp_path, monkeypatch)

    def start(name: str):
        return gateway_module.CredentialGateway(
            kind="zai", base_url=f133.BASE_URL, credential=REAL,
            settings_path=tmp_path / "factory" / "sandbox" / f"{name}.json",
            factory_root=tmp_path / "factory", seat="implementer",
            timeout_sec=120.0).start()

    def kill(gateway) -> None:
        os.kill(gateway.pid, signal.SIGKILL)
        _until(lambda: gateway.dead(), 20.0, "the killed gateway's exit")
        assert gateway.socket.exists()        # the stale file a hard kill leaves

    def intact(successor, note: str) -> None:
        assert successor.socket.exists(), note
        assert not successor.dead(), note
        assert _posted(successor, target=COUNT).status == 200, note

    try:
        # --- the control: our own file is removed, though we served ------
        mine = start("mine")
        assert _posted(mine, target=COUNT).status == 200
        recorded = mine._identity
        kill(mine)
        # nothing touched the file's metadata after the record: serving
        # tunnels does not move it
        assert _file_of(mine.socket) == recorded
        assert mine.close()["exit"] == "died" and not mine.socket.exists()

        # --- the chain on one key: three dead, then the live successor --
        first, second, third = start("same"), None, None
        first_own = first._identity
        kill(first)
        second = start("same")              # cleared the first one's file
        kill(second)
        third = start("same")               # cleared the second one's file
        third_own = third._identity
        kill(third)
        successor = start("same")           # cleared the third one's file
        intact(successor, "the successor is up")
        theirs = _file_of(successor.socket)
        path = successor.socket

        # 1. The collision ext4 makes by itself, forced: the first dead
        #    gateway's recorded NUMBER made the successor's real one, its
        #    other fields its own. The change time tells the files apart,
        #    and a live listener owns the path besides.
        first._identity = (first_own[0], theirs[1], first_own[2])
        assert first.close()["exit"] == "died"
        intact(successor, "rule: a live listener's path is never unlinked")

        # 2. A clock too coarse to tell two files of one tick apart: the
        #    second dead gateway's recorded identity equals the
        #    successor's file's WHOLE identity. Nothing in the numbers
        #    says "not ours"; only the listener does.
        second._identity = theirs
        assert second.close()["exit"] == "died"
        intact(successor, "rule: a live listener's path is never unlinked")

        # 3. The successor hard-killed too: its file is stale, nothing
        #    listens, and (forced again) it carries the number the third
        #    dead gateway recorded. It is not that gateway's file — its
        #    change time is the successor's — so the third one leaves it
        #    to the successor's own close, which removes it.
        kill(successor)
        assert path.exists()                 # the successor's stale file
        third._identity = (third_own[0], theirs[1], third_own[2])
        assert third.close()["exit"] == "died"
        assert path.exists(), (
            "rule: with nothing listening, only our whole identity is ours")
        assert successor.close()["exit"] == "died"
        assert not path.exists()             # removed by its own close
    finally:
        origin.stop()


def test_a_defect_inside_the_relay_fails_closed_and_is_recorded(
        tmp_path: Path, monkeypatch):
    """The relay sits between a sandbox and the provider, holding the
    credential. A programming error inside it must not escape as a
    traceback (a log could then hold a value), and must never leave a
    connection half-forwarded: it closes, nothing is forwarded, and the
    error's CLASS name is recorded host-side — never its message."""
    import asyncio
    import threading

    import factory.gateway as gateway_module

    state = tmp_path / "state"
    state.mkdir()
    config = _gateway_config(tmp_path)
    config["socket"] = str(gateway_module.socket_path_for(
        tmp_path / "sandbox" / "defect.json", tmp_path))
    Path(config["socket"]).parent.mkdir(parents=True, exist_ok=True)
    gateway = gateway_module._Gateway(config)
    gateway.server_context, ca_pem = gateway_module._server_context(state,
                                                                     HOST)
    gateway.server_context.sni_callback = gateway_module._sni(gateway)
    ca = tmp_path / "ca.pem"
    ca.write_bytes(ca_pem)
    real_policy = gateway.policy
    leaked = "a defect's message echoing " + gateway.credential

    def defective(line: str, headers: "list[tuple[str, str]]") -> Any:
        if any(name == "x-defect" for name, _ in headers):
            raise RuntimeError(leaked)
        return real_policy(line, headers)

    gateway.policy = defective  # type: ignore[method-assign]  # the instance is this test's own: set directly, no seam on a local (F-55, the merge of main)
    loop = asyncio.new_event_loop()
    unlogged: "list[Any]" = []
    loop.set_exception_handler(lambda _loop, context: unlogged.append(context))
    ready = threading.Event()
    holder: dict = {}

    async def serve() -> None:
        server = await asyncio.start_unix_server(
            lambda reader, writer: gateway_module._handle(gateway, reader,
                                                           writer),
            path=config["socket"])
        holder["server"] = server
        ready.set()
        try:
            async with server:
                await server.serve_forever()
        except asyncio.CancelledError:
            pass        # Server.close() cancels serve_forever(): the clean exit

    thread = threading.Thread(target=lambda: loop.run_until_complete(serve()),
                              daemon=True)
    thread.start()
    try:
        assert ready.wait(10.0)
        reply = f133.exchange(
            config["socket"], str(ca),
            f133.request_bytes("POST", COUNT, HOST,
                               authorization=f"Bearer {gateway.placeholder}",
                               extra_headers=(("x-defect", "1"),), body=b"{}"))
    finally:
        # close the server in its own loop: the thread then ends cleanly
        if holder.get("server") is not None:
            loop.call_soon_threadsafe(holder["server"].close)
        thread.join(timeout=10)
        loop.close()
    # closed, nothing answered and nothing logged as a traceback
    assert reply.status is None and reply.body == b"", (reply.status,
                                                         reply.body[:200])
    assert unlogged == [], unlogged
    # ... and the defect is on the host-side record by class name alone
    events = [json.loads(line) for line in
              Path(config["state_dir"], "gateway.jsonl")
              .read_text().splitlines()]
    assert [event.get("error") for event in events
            if event["kind"] == "internal_error"] == ["RuntimeError"]
    assert not [event for event in events if event["kind"] == "request"]
    record = json.dumps(events)                     # nothing was forwarded
    assert leaked not in record and gateway.credential not in record


def test_a_failed_start_leaves_a_live_gateway_alone(tmp_path: Path,
                                                     monkeypatch):
    """Two gateways on one session key: the second's start fails (the
    socket answers), and clearing up after that failure must remove only
    what is STALE. A socket something still answers on is a live
    gateway's, and stays — here one whose state was swept, so no sweep
    could vouch for it."""
    import factory.gateway as gateway_module
    from factory.gateway import GatewaySetupError

    with _stack(tmp_path, monkeypatch) as (_, make):
        live = make("same")
        # nothing left to vouch for it: no state file, so no sweep can
        # see it (the certificate the session trusts stays readable)
        os.unlink(live.state_dir / "state.json")
        rival = gateway_module.CredentialGateway(
            kind="zai", base_url=f133.BASE_URL, credential=REAL,
            settings_path=tmp_path / "factory" / "sandbox" / "same.json",
            factory_root=tmp_path / "factory", seat="implementer",
            timeout_sec=60)
        with pytest.raises(GatewaySetupError, match="in use"):
            rival.start()
        assert not rival.dead()            # never started: nothing to watch
        assert gateway_module.ping(live.socket, live.nonce) == live.nonce
        assert _posted(live, target=COUNT).status == 200
        assert live.close()["exit"] == "revoked"


def test_a_gateway_record_never_holds_a_previous_gateways_events(
        tmp_path: Path, monkeypatch):
    """Two gateways in turn on one session key (a retry reuses the per-key
    settings): the second's record is its own — it starts with its own
    ``ready`` and carries no event of the first's."""
    with _stack(tmp_path, monkeypatch) as (_, make):
        first = make("twice")
        assert _posted(first, target=COUNT).status == 200
        first.close()
        second = make("twice")
        assert _posted(second, target=COUNT).status == 200
        second.close()
        events = [json.loads(line) for line in
                  second.record_path.read_text().splitlines()]
    kinds = [event["kind"] for event in events]
    assert kinds[0] == "ready" and kinds.count("ready") == 1, kinds
    assert events[0]["pid"] == second.pid and events[0]["pid"] != first.pid
    assert kinds.count("request") == 1 and kinds.count("connect") == 1, kinds


def test_the_test_credential_is_not_scrubbed_by_shape_alone():
    """The harness's own precondition: REAL survives the credential-SHAPE
    scrub untouched, so when a test asserts REAL is gone from host-side
    text, only the LITERAL scrub (the credential, by value, in the scrub
    set) could have removed it. A mutation that drops the credential
    from that set is then visible — with a key-shaped REAL it was not
    (the first battery run's M56)."""
    from factory.egress import scrub_session_text

    assert REAL in scrub_session_text(f"stderr echoes {REAL}\n", ())


def test_a_listener_that_does_not_answer_owns_the_socket(tmp_path, monkeypatch):
    """The orphan sweep asks a socket's listener for the gateway's nonce
    before it calls this session's socket stale. A listener that ACCEPTS
    and does not answer — this session's own gateway wedged mid-handshake,
    or anything else on the path — is not stale: the next start refuses by
    name and the socket file stays. (An earlier shape took a ping past its
    timeout for "nothing there" and unlinked the file — which is how a
    second gateway takes a live one's socket.)"""
    import socket

    import factory.gateway as gateway_module

    settings = tmp_path / "factory" / "sandbox" / "unit.json"
    settings.parent.mkdir(parents=True)
    path = gateway_module.socket_path_for(settings, tmp_path / "factory")
    path.parent.mkdir(parents=True, exist_ok=True)
    state_dir = settings.with_name(settings.name + "-gateway")
    state_dir.mkdir()
    (state_dir / "state.json").write_text(json.dumps({
        "gateway_pid": os.getpid(), "orchestrator_pid": os.getpid(),
        "nonce": "n" * 32, "socket": str(path), "seat": "implementer",
        "kind": "zai", "host": HOST, "status": "live"}))
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))               # accepts, and never answers
    listener.listen(8)
    try:
        gateway = gateway_module.CredentialGateway(
            kind="zai", base_url=f133.BASE_URL, credential=REAL,
            settings_path=settings, factory_root=tmp_path / "factory",
            seat="implementer", timeout_sec=60.0)
        with pytest.raises(gateway_module.GatewaySetupError,
                           match="listening on this session's"):
            gateway.start()
        assert path.exists(), "a live listener's socket file was unlinked"
        assert gateway._proc is None
        assert gateway.close()["exit"] == "not started"
    finally:
        listener.close()


def test_the_handshake_trusts_only_the_gateways_own_nonce(tmp_path: Path,
                                                         monkeypatch):
    """The parent trusts a socket only when it answers with ITS gateway's
    nonce. asyncio replaces an existing socket file at the bind — a live
    listener's too, on both platforms — so when two gateways race for one
    session key, this is what fails the loser: its parent gets the
    winner's nonce back and refuses the start."""
    import factory.gateway as gateway_module

    with _stack(tmp_path, monkeypatch) as (_, make):
        live = make("nonce")
        assert gateway_module.ping(live.socket, live.nonce) == live.nonce
        assert gateway_module.ping(live.socket) == live.nonce      # anyone asking
        for other in ("0" * 32, live.nonce[:-1] + ("0" if live.nonce[-1] != "0" else "1"), ""):
            assert gateway_module.ping(live.socket, other) is None, other
        rival = gateway_module.CredentialGateway(
            kind="zai", base_url=f133.BASE_URL, credential=REAL,
            settings_path=live.settings_path, factory_root=tmp_path / "factory",
            seat="implementer", timeout_sec=60)
        assert rival.socket == live.socket and rival.nonce != live.nonce
        # what start() asks once its process said READY: not this gateway
        assert gateway_module.ping(rival.socket, rival.nonce) is None


def _host_process_tables() -> "tuple[list[str], list[str]]":
    """What the same user can read of every process on the host: one
    ``pid argv env`` line per process, and one ``pid argv`` line per
    process. Linux: ``/proc/<pid>/cmdline`` and ``environ`` (other
    users' are not readable, and are skipped). macOS: ``ps -E``."""
    if sys.platform.startswith("linux"):
        both: list[str] = []
        argv_only: list[str] = []
        for entry in sorted(Path("/proc").iterdir()):
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                argv = (entry / "cmdline").read_bytes()
                env = (entry / "environ").read_bytes()
            except OSError:
                continue
            argv_only.append(f"{entry.name} {argv.replace(bytes([0]), b' ').decode('latin1')}")
            both.append(f"{entry.name} "
                        f"{argv.replace(bytes([0]), b' ').decode('latin1')} "
                        f"{env.replace(bytes([0]), b' ').decode('latin1')}")
        return both, argv_only
    both = subprocess.run(["ps", "-Eww", "-axo", "pid=,command="],
                          capture_output=True, text=True).stdout.splitlines()
    argv_only = subprocess.run(["ps", "-ww", "-axo", "pid=,command="],
                               capture_output=True, text=True).stdout.splitlines()
    return both, argv_only


def _host_process_text(pid: int) -> str:
    """argv + environment of one host process, as ``ps``/``/proc`` show it
    to the same user."""
    if sys.platform.startswith("linux"):
        out: list[str] = []
        for name in ("cmdline", "environ"):
            try:
                out.append(Path(f"/proc/{pid}/{name}").read_bytes()
                           .replace(bytes([0]), b" ").decode("latin1"))
            except OSError:
                pass
        return " ".join(out)
    proc = subprocess.run(["ps", "-Eww", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True)
    return proc.stdout


def test_no_host_process_carries_the_credential_in_argv_or_env(
        tmp_path: Path, monkeypatch):
    """The brief's question, asked where it can be answered: a session
    cannot even run ``ps`` on macOS, so the host asks it. While a real
    session is up — gateway, srt launcher and sandboxed command alive —
    no process of this user shows the real credential in its argv or
    environment, and no process shows the placeholder in argv (it is in
    the srt launcher's ENV by design: that is the session's own env,
    handed down).

    This test depends on nothing that runs beside it: its session resolves
    to a credential minted here, and only that value is looked for. (It
    once looked for the suite's shared one, and under ``-n auto`` found it
    in another test's srt launcher while that test's planted session was
    up — review round 1, A2. The planted sessions no longer put the
    credential in any command line either; a host command that must name a
    value still can.)"""
    import secrets

    own = "f133-host-probe-" + secrets.token_hex(16)
    assert own != REAL and REAL not in own
    origin = f133.start_origin(tmp_path, monkeypatch)
    try:
        seen: dict = {}

        def sample(call: dict, calls: list) -> None:
            def look() -> None:
                time.sleep(3.0)          # the sandbox is up by now
                seen["gateway"] = _host_process_text(call["gateway"].pid)
                seen["processes"], seen["argv_table"] = _host_process_tables()

            threading.Thread(target=look, daemon=True).start()

        seen.update(f133.run_command(monkeypatch, tmp_path / "host-probe",
                                     ["/bin/sleep", "7"], after_start=sample,
                                     name="host-probe", credential=own))
    finally:
        origin.stop()
    from factory.session import SessionRecordError

    assert isinstance(seen.get("error"), SessionRecordError), seen.get("error")
    assert len(seen["calls"]) == 1
    placeholder = seen["calls"][0]["env"]["ANTHROPIC_AUTH_TOKEN"]
    processes, argv_table = seen["processes"], seen["argv_table"]
    assert processes and argv_table and len(argv_table) >= 5
    for table, forbidden, what in ((processes, (own,), "environment or argv"),
                                  (argv_table, (own, placeholder), "argv")):
        carriers = [line[:120] for line in table
                    if any(secret in line for secret in forbidden)]
        assert not carriers, f"the credential is in some process's {what}"
    # the gateway: neither value anywhere
    assert own not in seen["gateway"] and placeholder not in seen["gateway"]
    # this session's srt launcher: the one process whose ARGV runs srt's
    # cli.js with this session's settings path (the machine is shared, and
    # on Linux the launcher's whole sandbox tree carries the path in its
    # environment). It holds the placeholder in its ENV alone — that is
    # the session's own env, handed down — and never the credential.
    settings = str(seen["calls"][0]["settings_path"])
    launchers = [line for line in argv_table
                 if "sandbox-runtime" in line and f"--settings {settings}" in line]
    assert len(launchers) == 1, [line[:100] for line in launchers]
    launcher_pid = launchers[0].split()[0]
    launcher_full = [line for line in processes if line.split()[0] == launcher_pid]
    assert len(launcher_full) == 1
    assert placeholder in launcher_full[0], "the launcher's env lacks the placeholder"
    assert own not in launcher_full[0]


def test_a_refusal_is_followed_by_a_tls_close(tmp_path: Path, monkeypatch):
    """After a refusal the session gets its 403 and a clean end of TLS:
    the handler closes THROUGH the TLS transport (close_notify, then the
    socket), never the raw socket under a live TLS session. The raw
    close is a reset: under load, Python 3.11 clients intermittently saw
    a broken pipe after an otherwise complete 403 (8 of 58 tests in one
    run; CI runs 3.11 and 3.13). A client cannot pin it down — a read
    reports a clean EOF for either close, on both interpreters (measured)
    — so it is observed where it is deterministic, on the gateway's own
    side of the connection: both transports are spied at the TLS upgrade,
    and the TLS one closes first. Counts do not tell the two apart
    (Python 3.11 closes the TLS transport too, after the raw one); the
    order does."""
    import asyncio
    import threading

    import factory.gateway as gateway_module

    state = tmp_path / "state"
    state.mkdir()
    config = _gateway_config(tmp_path)
    config["socket"] = str(gateway_module.socket_path_for(
        tmp_path / "sandbox" / "close.json", tmp_path))
    Path(config["socket"]).parent.mkdir(parents=True, exist_ok=True)
    gateway = gateway_module._Gateway(config)
    gateway.server_context, ca_pem = gateway_module._server_context(state,
                                                                     HOST)
    gateway.server_context.sni_callback = gateway_module._sni(gateway)
    ca = tmp_path / "ca.pem"
    ca.write_bytes(ca_pem)
    loop = asyncio.new_event_loop()
    closes: "list[str]" = []          # "tls" or "raw", in the order closed
    real_start_tls = loop.start_tls

    def spied_start_tls(transport, protocol, context, **kwargs):
        async def upgrade():
            app = await real_start_tls(transport, protocol, context,
                                       **kwargs)
            raw_close, tls_close = transport.close, app.close

            def raw_closed():
                closes.append("raw")
                return raw_close()

            def tls_closed():
                closes.append("tls")
                return tls_close()

            transport.close = raw_closed       # type: ignore[method-assign]
            app.close = tls_closed             # type: ignore[method-assign]
            return app
        return upgrade()

    loop.start_tls = spied_start_tls  # type: ignore[method-assign]  # the instance is this test's own: set directly, no seam on a local (F-55, the merge of main)
    ready = threading.Event()
    holder: dict = {}

    async def serve() -> None:
        server = await asyncio.start_unix_server(
            lambda reader, writer: gateway_module._handle(gateway, reader,
                                                           writer),
            path=config["socket"])
        holder["server"] = server
        ready.set()
        try:
            async with server:
                await server.serve_forever()
        except asyncio.CancelledError:
            pass        # Server.close() cancels serve_forever(): the clean exit

    thread = threading.Thread(target=lambda: loop.run_until_complete(serve()),
                              daemon=True)
    thread.start()
    try:
        assert ready.wait(10.0)
        reply = f133.exchange(
            config["socket"], str(ca),
            f133.request_bytes("POST", MESSAGES, HOST,
                               authorization="Bearer not-this-sessions-token",
                               body=b"{}"))
        for _ in range(500):                  # the socket follows the TLS
            if "raw" in closes:               # close: 5 s wait at most
                break
            time.sleep(0.02)
        time.sleep(0.2)                       # anything closing after it
    finally:
        if holder.get("server") is not None:
            loop.call_soon_threadsafe(holder["server"].close)
        thread.join(timeout=10)
        loop.close()
    assert reply.status == 403 and "other placeholder" in f133.body_text(reply)
    assert closes == ["tls", "raw"], closes   # through TLS, then the socket
