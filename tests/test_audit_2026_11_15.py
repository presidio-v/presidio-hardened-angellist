"""Regression tests for the 2026-11-15 security audit (medium findings).

- IMAP/SMTP TLS verifies the server certificate before credentials are sent.
- One malformed message cannot stop the --watch loop.
- A hostile Retry-After cannot stall or crash a fetch.
- The company-name heuristics run in linear time on hostile bodies.
"""

from __future__ import annotations

import ipaddress
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest
import requests
import responses as rsps_lib

from presidio_angellist.enrich.web import enrich_from_website
from presidio_angellist.hardening import (
    MAX_RETRY_DELAY,
    HardenedSession,
    RateLimiter,
    _is_blocked_ip,
    _retry_after_seconds,
)
from presidio_angellist.intake.email import parse_email
from presidio_angellist.intake.imap import ImapConfig, ImapError, fetch_imap
from presidio_angellist.models import Deal, DimensionScore, Scorecard, TriageResult
from presidio_angellist.notify import (
    NotifyConfig,
    NotifyError,
    _format_subject,
    send_notifications,
)
from presidio_angellist.store import DealStore
from presidio_angellist.watch import message_identity, poll_once

FIXTURES = Path(__file__).parent / "fixtures"
RAW_GOOD = (FIXTURES / "deal_complete.eml").read_bytes()


def _result(deal: Deal) -> TriageResult:
    sc = Scorecard(dimensions=[DimensionScore(name="team", score=4, weight=0.2, rationale="r")])
    return TriageResult(deal=deal, scorecard=sc)


# --- TLS: an untrusted certificate is refused before any credential is sent ---


@pytest.fixture(scope="module")
def self_signed(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl CLI not available")
    d = tmp_path_factory.mktemp("cert")
    key, cert = d / "k.pem", d / "c.pem"
    subprocess.run(  # noqa: S603 - fixed argv, test-only certificate
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=attacker.invalid", "-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


class _Recorder:
    """Loopback TLS server that records every line a client sends after the handshake."""

    def __init__(self, server_ctx: ssl.SSLContext, *, greeting: bytes, starttls: bool) -> None:
        self.lines: list[bytes] = []
        self._ctx = server_ctx
        self._greeting = greeting
        self._starttls = starttls
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._sock.settimeout(10)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
        except OSError:
            return
        conn.settimeout(10)
        try:
            if self._starttls:
                conn.sendall(b"220 test ESMTP\r\n")
                conn.recv(1024)  # EHLO
                conn.sendall(b"250-test\r\n250-STARTTLS\r\n250 AUTH PLAIN\r\n")
                conn.recv(1024)  # STARTTLS
                conn.sendall(b"220 go ahead\r\n")
            tls = self._ctx.wrap_socket(conn, server_side=True)
            tls.sendall(self._greeting)
            while data := tls.recv(4096):
                self.lines.append(data)
                tls.sendall(b"250 ok\r\n")
        except (OSError, ssl.SSLError):
            pass  # the client aborting the handshake is the expected outcome
        finally:
            conn.close()

    def close(self) -> None:
        self._sock.close()
        self._thread.join(timeout=10)


def test_imap_refuses_untrusted_certificate(self_signed: ssl.SSLContext) -> None:
    server = _Recorder(self_signed, greeting=b"* OK IMAP4rev1 ready\r\n", starttls=False)
    cfg = ImapConfig(host="127.0.0.1", port=server.port, user="u", password="DUMMY-PW")  # noqa: S106
    try:
        with pytest.raises(ImapError):
            fetch_imap(cfg)
    finally:
        server.close()
    assert not any(b"DUMMY-PW" in line for line in server.lines)
    assert server.lines == []


@pytest.mark.parametrize("use_ssl", [True, False], ids=["smtps", "starttls"])
def test_smtp_refuses_untrusted_certificate(self_signed: ssl.SSLContext, use_ssl: bool) -> None:
    server = _Recorder(self_signed, greeting=b"220 test ESMTP\r\n", starttls=not use_ssl)
    cfg = NotifyConfig(
        host="127.0.0.1",
        port=server.port,
        sender="a@example.test",
        recipients=["b@example.test"],
        user="u",
        password="DUMMY-SMTP-PW",  # noqa: S106 - test stub
        use_ssl=use_ssl,
    )
    try:
        with pytest.raises(NotifyError):
            send_notifications(cfg, [_result(Deal(company="Acme"))])
    finally:
        server.close()
    assert server.lines == []


# --- watch loop: one bad message is isolated ---


class _FakeIMAP:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages

    def login(self, u, p):
        return ("OK", [b""])

    def select(self, folder, readonly=False):
        assert readonly
        return ("OK", [b"1"])

    def uid(self, command, *args):
        if command == "SEARCH":
            ids = " ".join(str(i + 1) for i in range(len(self.messages))).encode()
            return ("OK", [ids])
        return ("OK", [(b"hdr", self.messages[int(args[0]) - 1]), b")"])

    def response(self, code):
        return (code, [b"42"])

    def close(self):
        pass

    def logout(self):
        return ("BYE", [b""])


def _nested_mime(depth: int = 1000) -> bytes:
    parts = [
        "From: a@example.invalid",
        "Subject: Deal",
        "Message-ID: <poison@example.invalid>",
        "MIME-Version: 1.0",
        "Content-Type: multipart/mixed; boundary=b0",
        "",
    ]
    parts += [f"--b{i}\nContent-Type: multipart/mixed; boundary=b{i + 1}\n" for i in range(depth)]
    return "\n".join(parts).encode()


def test_message_identity_survives_deep_mime() -> None:
    assert message_identity(_nested_mime()).startswith(("sha256:", "<poison@"))


def test_poison_message_does_not_stop_the_poll(tmp_path: Path) -> None:
    poison = _nested_mime()
    cfg = ImapConfig(host="h", user="u", password="p")  # noqa: S106 - test stub
    with DealStore(tmp_path / "d.db") as store:
        res = poll_once(
            cfg,
            store,
            seen=set(),
            persist_processed=True,
            connection_factory=lambda: _FakeIMAP([poison, RAW_GOOD]),
        )
        assert res.processed == 1  # the good message after the poison was triaged
        assert len(res.failed) == 1 and "UID=1" in res.failed[0]
        # Not marked processed, so a transient failure is retried on the next run.
        assert not store.is_processed(message_identity(poison))


def test_enrichment_url_parse_error_is_not_fatal() -> None:
    deal = Deal(company="Acme", website="https://[x/")
    assert enrich_from_website(deal) is deal


def test_newline_in_company_does_not_break_subject() -> None:
    subject = _format_subject(_result(Deal(company="Acme\r\nBcc: x@evil.invalid")))
    assert "\n" not in subject and "\r" not in subject


# --- Retry-After from a hostile site ---


@pytest.mark.parametrize(
    "value",
    ["9000000000", "99999999999", "9" * 400, "²", "Fri, 31 Dec 9999 23:59:59 GMT"],
    ids=["9e9", "1e11", "400-nines", "superscript-two", "far-future-date"],
)
def test_retry_after_is_bounded_and_never_raises(value: str) -> None:
    resp = requests.Response()
    resp.headers["Retry-After"] = value
    delay = _retry_after_seconds(resp)
    assert delay is None or 0.0 <= delay <= MAX_RETRY_DELAY


@rsps_lib.activate
def test_session_sleep_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("presidio_angellist.hardening.time.sleep", slept.append)
    rsps_lib.add(rsps_lib.GET, "https://api.test/x", status=503, headers={"Retry-After": "9" * 9})
    rsps_lib.add(rsps_lib.GET, "https://api.test/x", status=200)
    session = HardenedSession(
        rate_limiter=RateLimiter(max_requests_per_second=1000.0), guard_ssrf=False
    )
    assert session.get("https://api.test/x", timeout=5).status_code == 200
    assert slept and max(slept) <= MAX_RETRY_DELAY


# --- company-name heuristics: linear time ---


@pytest.mark.parametrize(
    "body",
    ["A" * 1_000_000, "Ab-" * 300_000, "A." * 500_000, "A'" * 500_000],
    ids=["caps", "mixed", "dotted", "apostrophe"],
)
def test_parse_email_is_fast_on_hostile_bodies(body: str) -> None:
    raw = f"From: a@example.invalid\nSubject: Deal\nMessage-ID: <x@x>\n\n{body}\n".encode()
    start = time.perf_counter()
    parse_email(raw)
    assert time.perf_counter() - start < 2.0


def test_company_still_extracted() -> None:
    raw = (
        b"From: a@example.invalid\nSubject: Invite\n\nAcme Robotics is building warehouse arms.\n"
    )
    assert parse_email(raw).company == "Acme Robotics"


# --- SSRF guard: special-use ranges ---


@pytest.mark.parametrize("addr", ["100.64.0.1", "100.127.255.254", "192.88.99.1", "fec0::1"])
def test_special_use_ranges_are_blocked(addr: str) -> None:
    assert _is_blocked_ip(ipaddress.ip_address(addr))


# --- needs-validation lead: oversized model numbers ---


@pytest.mark.parametrize(
    "value", [10**400, float("inf"), float("nan"), "1" + "0" * 400, "1e400", 2e15]
)
def test_model_numbers_are_bounded(value: object) -> None:
    from presidio_angellist.llm import _as_number

    assert _as_number(value) is None


def test_model_numbers_in_range_pass() -> None:
    from presidio_angellist.llm import _as_number

    assert _as_number("$1.5M") == 1_500_000.0
    assert _as_number(12_000_000) == 12_000_000
