from __future__ import annotations

import smtplib
import ssl
import uuid
from email.message import EmailMessage
from email.utils import formatdate
from typing import Protocol

from .config import AppError, Config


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
        transmitting = False
        try:
            if cfg.smtp_tls == "implicit":
                client = smtplib.SMTP_SSL(
                    cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout, context=context
                )
            else:
                client = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=cfg.timeout)
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            client.login(cfg.smtp_user, password)
            transmitting = True
            refused = client.send_message(message, from_addr=cfg.smtp_from, to_addrs=[cfg.smtp_to])
            if refused:
                raise AppError("smtp_recipient_refused")
        except smtplib.SMTPResponseException as exc:
            raise AppError(f"smtp_status_{exc.smtp_code}", status=exc.smtp_code) from None
        except smtplib.SMTPRecipientsRefused:
            raise AppError("smtp_recipient_refused") from None
        except (OSError, smtplib.SMTPException, ValueError):
            raise AppError(
                "smtp_delivery_uncertain" if transmitting else "smtp_connection_error"
            ) from None
        finally:
            if client is not None:
                try:
                    client.close()
                except OSError:
                    # Closing a socket after DATA acceptance cannot invalidate that acceptance.
                    pass
