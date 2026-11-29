"""Tests for SMTP deal notifications (SMTP mocked, no network)."""

from __future__ import annotations

import ssl
from email.utils import parsedate_to_datetime

import pytest

from presidio_angellist.models import Deal, DimensionScore, Scorecard, TriageResult
from presidio_angellist.notify import (
    NotifyConfig,
    NotifyError,
    build_message,
    notify_config_from_env,
    send_notifications,
    send_plain,
)

_SMTP_ENV = {
    "ANGELTRIAGE_SMTP_HOST": "smtp.example.com",
    "ANGELTRIAGE_SMTP_PORT": "465",
    "ANGELTRIAGE_SMTP_USER": "sender@example.com",
    "ANGELTRIAGE_SMTP_PASSWORD": "secret",  # noqa: S106 - test stub
    "ANGELTRIAGE_NOTIFY_TO": "a@example.com, b@example.com",
}


def _result(company: str = "Acme") -> TriageResult:
    deal = Deal(company=company, one_liner="does things", website="https://acme.example.com")
    sc = Scorecard(
        dimensions=[DimensionScore(name="team", score=4, weight=0.2, rationale="strong")]
    )
    return TriageResult(deal=deal, scorecard=sc, memo="memo body")


def _set_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in (
        "ANGELTRIAGE_SMTP_HOST",
        "ANGELTRIAGE_SMTP_PORT",
        "ANGELTRIAGE_SMTP_USER",
        "ANGELTRIAGE_SMTP_PASSWORD",
        "ANGELTRIAGE_SMTP_FROM",
        "ANGELTRIAGE_NOTIFY_TO",
        "ANGELTRIAGE_SMTP_STARTTLS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)


def _assert_verifying(ctx) -> None:
    # smtplib's own default context verifies nothing; ours must verify both.
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


class _FakeSMTP:
    """Records send_message / login calls; usable as a context manager."""

    instances: list[_FakeSMTP] = []

    def __init__(self, host: str, port: int, timeout: int = 0, context=None) -> None:
        self.host = host
        self.port = port
        self.context = context
        self.tls_context = None
        self.sent: list = []
        self.logged_in: tuple | None = None
        self.started_tls = False
        _FakeSMTP.instances.append(self)

    def __enter__(self) -> _FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def starttls(self, context=None) -> None:
        self.started_tls = True
        self.tls_context = context

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def send_message(self, msg) -> None:
        self.sent.append(msg)


class TestConfigFromEnv:
    def test_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set_env(monkeypatch, _SMTP_ENV)
        cfg = notify_config_from_env()
        assert cfg.host == "smtp.example.com"
        assert cfg.port == 465
        assert cfg.recipients == ["a@example.com", "b@example.com"]
        assert cfg.sender == "sender@example.com"
        assert cfg.use_ssl is True

    def test_missing_host_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = dict(_SMTP_ENV)
        del env["ANGELTRIAGE_SMTP_HOST"]
        _set_env(monkeypatch, env)
        with pytest.raises(NotifyError, match="ANGELTRIAGE_SMTP_HOST"):
            notify_config_from_env()

    def test_missing_recipients_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = dict(_SMTP_ENV)
        del env["ANGELTRIAGE_NOTIFY_TO"]
        _set_env(monkeypatch, env)
        with pytest.raises(NotifyError, match="ANGELTRIAGE_NOTIFY_TO"):
            notify_config_from_env()

    def test_bad_port_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = dict(_SMTP_ENV, ANGELTRIAGE_SMTP_PORT="notaport")
        _set_env(monkeypatch, env)
        with pytest.raises(NotifyError, match="must be an integer"):
            notify_config_from_env()

    def test_starttls_flag_disables_ssl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        env = dict(_SMTP_ENV, ANGELTRIAGE_SMTP_PORT="587", ANGELTRIAGE_SMTP_STARTTLS="1")
        _set_env(monkeypatch, env)
        cfg = notify_config_from_env()
        assert cfg.use_ssl is False


class TestBuildMessage:
    def test_headers_and_body(self) -> None:
        cfg = NotifyConfig(host="h", port=465, sender="from@x", recipients=["a@x", "b@x"])
        result = _result("Nimbus")
        msg = build_message(cfg, result)
        assert msg["To"] == "a@x, b@x"
        assert "Nimbus" in msg["Subject"]
        body = msg.get_content()
        assert "does things" in body
        assert "memo body" in body
        # Assert against the variable (not a host string literal) so this isn't
        # mistaken for incomplete URL-substring sanitization.
        assert result.deal.website is not None
        assert result.deal.website in body

    def test_sets_date_and_message_id(self) -> None:
        cfg = NotifyConfig(
            host="h", port=465, sender="Deals <from@example.org>", recipients=["a@x"]
        )
        msg = build_message(cfg, _result())
        assert parsedate_to_datetime(msg["Date"]).tzinfo is not None
        assert msg["Message-ID"].startswith("<")
        assert msg["Message-ID"].endswith("@example.org>")

    def test_message_ids_are_unique_per_message(self) -> None:
        cfg = NotifyConfig(host="h", port=465, sender="from@example.org", recipients=["a@x"])
        ids = {build_message(cfg, _result())["Message-ID"] for _ in range(5)}
        assert len(ids) == 5

    def test_message_id_without_sender_domain_still_valid(self) -> None:
        cfg = NotifyConfig(host="h", port=465, sender="localonly", recipients=["a@x"])
        msg = build_message(cfg, _result())
        assert msg["Message-ID"].startswith("<") and msg["Message-ID"].endswith(">")


class TestSendNotifications:
    def test_sends_each_via_ssl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeSMTP.instances.clear()
        monkeypatch.setattr("presidio_angellist.notify.smtplib.SMTP_SSL", _FakeSMTP)
        cfg = NotifyConfig(
            host="h",
            port=465,
            sender="from@x",
            recipients=["a@x"],
            user="u",
            password="p",  # noqa: S106 - test stub
            use_ssl=True,
        )
        sent = send_notifications(cfg, [_result("A"), _result("B")])
        assert sent == 2
        smtp = _FakeSMTP.instances[0]
        assert len(smtp.sent) == 2
        assert smtp.logged_in == ("u", "p")
        assert smtp.started_tls is False
        _assert_verifying(smtp.context)

    def test_starttls_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeSMTP.instances.clear()
        monkeypatch.setattr("presidio_angellist.notify.smtplib.SMTP", _FakeSMTP)
        cfg = NotifyConfig(host="h", port=587, sender="from@x", recipients=["a@x"], use_ssl=False)
        send_notifications(cfg, [_result("A")])
        assert _FakeSMTP.instances[0].started_tls is True
        _assert_verifying(_FakeSMTP.instances[0].tls_context)

    def test_empty_is_noop(self) -> None:
        cfg = NotifyConfig(host="h", port=465, sender="from@x", recipients=["a@x"])
        assert send_notifications(cfg, []) == 0

    def test_smtp_failure_raises_notifyerror(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import smtplib

        def boom(*a: object, **k: object):
            raise smtplib.SMTPException("server down")

        monkeypatch.setattr("presidio_angellist.notify.smtplib.SMTP_SSL", boom)
        cfg = NotifyConfig(host="h", port=465, sender="from@x", recipients=["a@x"])
        with pytest.raises(NotifyError, match="failed to send"):
            send_notifications(cfg, [_result("A")])


class TestNotifyConfigSecrecy:
    """Audit F-04: the SMTP password must not appear in a repr or log line."""

    def test_password_is_absent_from_repr(self) -> None:
        cfg = NotifyConfig(
            host="smtp.example",
            port=465,
            sender="me@example",
            recipients=["you@example"],
            user="me@example",
            password="hunter2",  # noqa: S106 - fixture value, see test_imap.py
        )
        assert "hunter2" not in repr(cfg)
        assert cfg.password == "hunter2"  # noqa: S105 - fixture value


class TestSendPlain:
    """The digest run's notice: plain text, attachments only when passed explicitly."""

    def _cfg(self, **kw: object) -> NotifyConfig:
        base = {"host": "h", "port": 465, "sender": "from@x", "recipients": ["a@x"]}
        base.update(kw)
        return NotifyConfig(**base)  # type: ignore[arg-type]

    def test_plain_notice_without_attachment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeSMTP.instances.clear()
        monkeypatch.setattr("presidio_angellist.notify.smtplib.SMTP_SSL", _FakeSMTP)
        send_plain(self._cfg(user="u", password="p"), "Subj\r\nBcc: x@y", "body")  # noqa: S106
        msg = _FakeSMTP.instances[0].sent[0]
        assert "\n" not in msg["Subject"] and "Bcc" not in msg
        assert not list(msg.iter_attachments())
        assert _FakeSMTP.instances[0].logged_in == ("u", "p")

    def test_attachment_and_starttls(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        _FakeSMTP.instances.clear()
        monkeypatch.setattr("presidio_angellist.notify.smtplib.SMTP", _FakeSMTP)
        pdf = tmp_path / "d.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        send_plain(self._cfg(port=587, use_ssl=False), "s", "b", attachments=[pdf])
        smtp = _FakeSMTP.instances[0]
        assert smtp.started_tls is True
        (att,) = list(smtp.sent[0].iter_attachments())
        assert att.get_filename() == "d.pdf"

    def test_failure_raises(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        with pytest.raises(NotifyError):
            send_plain(self._cfg(), "s", "b", attachments=[tmp_path / "missing.pdf"])
