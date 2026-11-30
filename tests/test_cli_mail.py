from __future__ import annotations

import json
import smtplib
import socket
import ssl
from datetime import timedelta

import pytest
from conftest import START, synthetic_fit

from garmin_run_analyzer import cli
from garmin_run_analyzer.config import AppError, Config
from garmin_run_analyzer.garmin import Run
from garmin_run_analyzer.mail import SMTPTransport
from garmin_run_analyzer.store import open_store
from garmin_run_analyzer.util import process_lock


@pytest.mark.parametrize("mode,port", [("implicit", 465), ("starttls", 587)])
def test_smtp_tls_envelope_and_ambiguous_delivery(tmp_path, monkeypatch, mode, port):
    password = tmp_path / "smtp_app_password"
    password.write_text("test-password", encoding="utf-8")
    password.chmod(0o600)
    cfg = Config(
        data=tmp_path,
        secrets=tmp_path,
        mode="smtp",
        smtp_tls=mode,
        smtp_port=port,
        smtp_user="self@example.invalid",
        smtp_from="self@example.invalid",
        smtp_to="recipient@example.invalid",
    )
    events = []

    def verify(context):
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED

    class Connection:
        def __init__(self, host, port, *, timeout, context=None):
            assert host == "smtp.gmail.com" and port == cfg.smtp_port and timeout == cfg.timeout
            if context:
                verify(context)
            events.append("connect_tls" if context else "connect")
            self.esmtp_features = {"auth": "PLAIN"}

        def ehlo_or_helo_if_needed(self):
            pass

        def ehlo(self):
            events.append("ehlo")

        def starttls(self, *, context):
            verify(context)
            events.append("starttls")

        def login(self, user, value):
            assert user == cfg.smtp_user and value == "test-password"
            events.append("login")

        def send_message(self, message, *, from_addr, to_addrs):
            assert message.get_content_type() == "text/plain"
            assert message.get_content_charset() == "utf-8"
            assert from_addr == cfg.smtp_from and to_addrs == [cfg.smtp_to]
            assert message["Subject"] == "GARMIN-RUN 12"
            assert message["Message-ID"] == "<same@example.invalid>"
            assert message.get_content() == '{"activity_id":12}'
            events.append("send")
            raise smtplib.SMTPServerDisconnected("private synthetic details")

        def close(self):
            events.append("close")

    monkeypatch.setattr(smtplib, "SMTP", Connection)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Connection)
    with process_lock(tmp_path / ".smtp.lock"), pytest.raises(AppError, match="^smtp_lock_busy$"):
        SMTPTransport(cfg).send_test()
    assert not events
    with pytest.raises(AppError, match="^smtp_delivery_uncertain$"):
        SMTPTransport(cfg).send("GARMIN-RUN 12", '{"activity_id":12}', "<same@example.invalid>")
    assert events == (
        ["connect_tls"] if mode == "implicit" else ["connect", "ehlo", "starttls", "ehlo"]
    ) + ["login", "send", "close"]


@pytest.mark.parametrize(
    "reply,expected",
    [
        (None, "accepted"),
        (
            b"5.7.90 Application-specific password required. Private reply.",
            "smtp_app_password_required",
        ),
        (
            b"5.7.90 Please log in with your web browser. Private reply.",
            "smtp_browser_sign_in_required",
        ),
        (b"Private unrecognized 534 reply.", "smtp_status_534"),
    ],
)
def test_gmail_uses_advertised_login_and_reports_safe_534_reason(
    tmp_path, monkeypatch, capsys, reply, expected
):
    for key, value in {
        "GRA_DATA_DIR": str(tmp_path),
        "SMTP_PORT": "587",
        "SMTP_TLS_MODE": "starttls",
        "SMTP_USER": "sender@example.invalid",
        "SMTP_FROM": "sender@example.invalid",
        "SMTP_TO": "recipient@example.invalid",
        "SMTP_APP_PASSWORD": "synthetic-app-password",
    }.items():
        monkeypatch.setenv(key, value)
    events = []

    class Connection:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("smtp.gmail.com", 587) and timeout > 0
            self.esmtp_features = {}
            self.secure = False
            events.append("connect")

        def ehlo(self):
            if self.secure:
                self.esmtp_features["auth"] = "LOGIN PLAIN XOAUTH2"

        def starttls(self, *, context):
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            self.secure = True
            events.append("tls")

        def ehlo_or_helo_if_needed(self):
            assert self.secure and self.esmtp_features

        def auth_login(self, challenge):
            return self.user if challenge == b"Username:" else self.password

        def auth(self, mechanism, callback, *, initial_response_ok):
            assert self.secure and mechanism == "LOGIN" and not initial_response_ok
            assert callback(b"Username:") == "sender@example.invalid"
            assert callback(b"Password:") == "synthetic-app-password"
            events.append("auth")
            if reply is not None:
                raise smtplib.SMTPAuthenticationError(534, reply)
            return 235, b"Accepted"

        def send_message(self, message, *, from_addr, to_addrs):
            assert message["Subject"] == "GARMIN-RUN-TEST"
            events.append("send")
            return {}

        def close(self):
            events.append("close")

    monkeypatch.setattr(smtplib, "SMTP", Connection)
    result = cli.main(["test-mail"])
    captured = capsys.readouterr()
    if reply is None:
        assert result == 0 and json.loads(captured.out) == {"test_mail_accepted": True}
        assert events == ["connect", "tls", "auth", "send", "close"]
    else:
        assert result == 1 and captured.err == expected + "\n"
        assert events == ["connect", "tls", "auth", "close"]


def test_cli_doctor_status_and_preview(synthetic_key, monkeypatch, capsys):
    path = synthetic_key.parent
    monkeypatch.setenv("GRA_DATA_DIR", str(path))
    monkeypatch.setenv("GRA_SECRETS_DIR", str(path))
    monkeypatch.setattr(cli, "utcnow", lambda: START + timedelta(hours=1))
    seen = []

    class Garmin:
        def __init__(self, *_):
            self.session = self

        def check(self, day):
            seen.append(day)

        def list_runs(self, start, end):
            return [Run(42, "running", START, {})]

        def details(self, activity_id):
            return {}

        def download(self, activity_id):
            return synthetic_fit()

        def close(self):
            pass

    monkeypatch.setattr("garmin_run_analyzer.garmin.Garmin", Garmin)
    assert cli.main(["doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["garmin"] == "offline" and not seen
    assert cli.main(["doctor", "--online"]) == 0
    assert json.loads(capsys.readouterr().out)["garmin"] == "ok" and len(seen) == 1
    assert cli.main(["preview", "--latest"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["activity_id"] == 42 and not captured.err
    assert not (path / "analyzer.sqlite3").exists()
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["initialized"] is False
    previous = Run(41, "running", START - timedelta(days=2), {"distance_m": 5000})
    with open_store(path, write=True) as store, store.db:
        store.discover(previous, START.timestamp(), False)
    assert cli.main(["preview", "--latest"]) == 0
    assert json.loads(capsys.readouterr().out)["history"]["windows"][0]["run_count"] == 1


def test_test_mail_subject_and_local_mode_guard(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    assert cli.main(["test-mail"]) == 1
    assert "missing_smtp_settings" in capsys.readouterr().err
    sent = []

    monkeypatch.setattr(Config, "check_smtp", lambda self, *, require_mode: "test-password")

    def send(self, subject, body, message_id, password):
        assert self.config.mode == "local" and password == "test-password"
        sent.append((subject, json.loads(body)))

    monkeypatch.setattr(SMTPTransport, "_send", send)
    with process_lock(tmp_path / ".worker.lock"):
        assert cli.main(["test-mail"]) == 0
    assert sent == [("GARMIN-RUN-TEST", {"test": True})]


@pytest.mark.parametrize(
    "error,code",
    [
        (socket.gaierror("private DNS error"), "smtp_dns_error"),
        (TimeoutError("private timeout"), "smtp_connection_timeout"),
        (ConnectionRefusedError("private connection error"), "smtp_connection_refused"),
        (ssl.SSLCertVerificationError("private certificate"), "smtp_certificate_error"),
        (ssl.SSLError("private TLS detail"), "smtp_tls_error"),
        (smtplib.SMTPAuthenticationError(535, b"private server reply"), "smtp_status_535"),
    ],
)
def test_test_mail_reports_specific_error_without_server_details(
    tmp_path, monkeypatch, capsys, error, code
):
    monkeypatch.setenv("GRA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SMTP_USER", "sender@example.invalid")
    monkeypatch.setenv("SMTP_FROM", "sender@example.invalid")
    monkeypatch.setenv("SMTP_TO", "recipient@example.invalid")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "synthetic-password")

    def connection(*args, **kwargs):
        raise error

    monkeypatch.setattr(smtplib, "SMTP_SSL", connection)
    assert cli.main(["test-mail"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and captured.err == code + "\n"


def test_real_transport_requires_smtp_mode():
    with pytest.raises(AppError, match="smtp_mode_required"):
        SMTPTransport(Config()).send("GARMIN-RUN 1", "{}", "<id@example.invalid>")


def test_compose_credentials_and_file_fallback(synthetic_key, monkeypatch, capsys):
    path = synthetic_key.parent
    monkeypatch.setenv("GRA_DATA_DIR", str(path))
    monkeypatch.setenv("GRA_SECRETS_DIR", str(path))
    config = Config.load()
    assert config.secret("garmin_api_key") == "synthetic-key"
    monkeypatch.setenv("GARMIN_API_KEY", "inline-garmin-key")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "inline-dashboard-password")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "inline-smtp-password")
    assert config.secret("garmin_api_key") == "inline-garmin-key"
    assert config.secret("dashboard_password") == "inline-dashboard-password"
    assert config.secret("smtp_app_password") == "inline-smtp-password"
    assert cli.main(["doctor"]) == 0
    assert "inline-" not in capsys.readouterr().out
    monkeypatch.setenv("GARMIN_API_KEY", "invalid\ncredential")
    assert cli.main(["doctor"]) == 1
    assert capsys.readouterr().err.strip() == "invalid_garmin_api_key"


def test_health_distinguishes_worker_failure_upstream_and_stale(tmp_path):
    cfg = Config(data=tmp_path)
    value = {
        "initialized": True,
        "last_successful_poll": START.isoformat(),
        "last_listing_error": None,
    }
    path = tmp_path / "heartbeat.json"
    assert cli.health(cfg, value) == "worker_stalled_or_stopped"
    with process_lock(tmp_path / ".watch.lock"):
        cli.heartbeat(path, "working")
        assert cli.health(cfg, value) == "stale_listing"
        assert (
            cli.health(cfg, {**value, "last_listing_error": "garmin_http_403"})
            == "upstream_degraded"
        )
        assert (
            cli.health(cfg, {**value, "last_successful_poll": cli.utcnow().isoformat()})
            == "healthy"
        )
        cli.heartbeat(path, "cycle_error")
        assert cli.health(cfg, value) == "worker_cycle_failed"
        path.write_text(json.dumps({"at": START.timestamp(), "phase": "working", "pid": 1}))
        assert (
            cli.health(cfg, {**value, "last_successful_poll": cli.utcnow().isoformat()})
            == "worker_stalled_or_stopped"
        )
    assert cli.health(cfg, value) == "worker_stalled_or_stopped"
