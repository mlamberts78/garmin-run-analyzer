from __future__ import annotations

import errno
import smtplib
import socket
import ssl
import uuid
from email.message import EmailMessage
from email.utils import formatdate
from typing import Protocol

from .config import AppError, Config
from .util import process_lock


class Transport(Protocol):
    def send(self, subject: str, body: str, message_id: str) -> None: ...


class LocalTransport:
    def send(self, subject: str, body: str, message_id: str) -> None:
        raise AppError("smtp_mode_required")


class SMTPTransport:
    def __init__(self, config: Config):
        self.config = config

    def send(self, subject: str, body: str, message_id: str) -> None:
        self._send(subject, body, message_id, self.config.check_smtp())

    def send_test(self) -> None:
        self._send(
            "GARMIN-RUN-TEST",
            '{"test":true}',
            f"<garmin-test-{uuid.uuid4().hex}@garmin-run-analyzer.invalid>",
            self.config.check_smtp(require_mode=False),
        )

    def _send(self, subject: str, body: str, message_id: str, password: str) -> None:
        with process_lock(self.config.data / ".smtp.lock", busy_code="smtp_lock_busy"):
            self._transmit(subject, body, message_id, password)

    def _transmit(self, subject: str, body: str, message_id: str, password: str) -> None:
        cfg = self.config
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        message = EmailMessage()
        message["From"], message["To"] = cfg.smtp_from, cfg.smtp_to
        message["Subject"], message["Message-ID"] = subject, message_id
        message["Date"] = formatdate(usegmt=True)
        message.set_content(
            body.encode("utf-8"),
            maintype="text",
            subtype="plain",
            cte="base64",
            params={"charset": "utf-8"},
        )

        client: smtplib.SMTP | None = None
        stage = "connect"
        try:
            if cfg.smtp_tls == "implicit":
                client = smtplib.SMTP_SSL(
                    cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout, context=context
                )
            else:
                client = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout)
                stage = "starttls"
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            stage = "authenticate"
            self._authenticate(client, password)
            stage = "send"
            refused = client.send_message(message, from_addr=cfg.smtp_from, to_addrs=[cfg.smtp_to])
            if refused:
                raise AppError("smtp_recipient_refused")
        except smtplib.SMTPResponseException as exc:
            code = f"smtp_status_{exc.smtp_code}"
            if stage == "authenticate" and exc.smtp_code == 534:
                detail = str(exc.smtp_error).casefold()
                if "application-specific password required" in detail:
                    code = "smtp_app_password_required"
                elif "web browser" in detail or "5.7.14" in detail:
                    code = "smtp_browser_sign_in_required"
            raise AppError(code, status=exc.smtp_code) from None
        except smtplib.SMTPRecipientsRefused:
            raise AppError("smtp_recipient_refused") from None
        except (OSError, ValueError) as exc:
            code = "smtp_delivery_uncertain" if stage == "send" else smtp_failure(exc, stage)
            raise AppError(code) from None
        finally:
            if client is not None:
                try:
                    client.close()
                except OSError:
                    # Closing a socket after DATA acceptance cannot invalidate that acceptance.
                    pass

    def _authenticate(self, client: smtplib.SMTP, password: str) -> None:
        cfg = self.config
        if cfg.smtp_host.casefold() == "smtp.gmail.com":
            client.ehlo_or_helo_if_needed()
            # A disconnect during AUTH PLAIN prevents smtplib.login from trying LOGIN.
            if "LOGIN" in client.esmtp_features.get("auth", "").upper().split():
                client.user, client.password = cfg.smtp_user, password
                client.auth("LOGIN", client.auth_login, initial_response_ok=False)
                return
        client.login(cfg.smtp_user, password)


def smtp_failure(error: OSError | ValueError, stage: str) -> str:
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return "smtp_starttls_unavailable" if stage == "starttls" else "smtp_auth_unavailable"
    if isinstance(error, smtplib.SMTPServerDisconnected) and isinstance(error.__context__, OSError):
        error = error.__context__
    if isinstance(error, socket.gaierror):
        return "smtp_dns_error"
    if isinstance(error, TimeoutError):
        return "smtp_connection_timeout"
    if isinstance(error, ConnectionRefusedError):
        return "smtp_connection_refused"
    if isinstance(error, OSError) and error.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}:
        return "smtp_network_unreachable"
    if isinstance(error, ssl.SSLCertVerificationError):
        return "smtp_certificate_error"
    if isinstance(error, ssl.SSLError):
        return "smtp_tls_error"
    if isinstance(error, (smtplib.SMTPServerDisconnected, ConnectionError)):
        return "smtp_disconnected"
    if stage == "authenticate":
        return "smtp_auth_error"
    return "smtp_connection_error"
