import smtplib
import ssl
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import SMTPTLSMode
from app.main import create_app
from app.services.notifications import EmailMessage, NoopNotificationSender, get_notification_sender
from app.services.smtp_sender import SMTPDeliveryError, SMTPNotificationSender

SENDER = "notifications@example.com"
RECIPIENT = "client@example.com"
MESSAGE = EmailMessage(RECIPIENT, "Автомобиль готов к выдаче", "Работа завершена.")


@pytest.fixture(autouse=True)
def isolate_smtp_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for field in ("HOST", "PORT", "FROM", "TLS_MODE", "USERNAME", "PASSWORD"):
        monkeypatch.delenv(f"SMTP_{field}", raising=False)
    get_notification_sender.cache_clear()
    try:
        yield
    finally:
        get_notification_sender.cache_clear()


def configure_smtp(monkeypatch: pytest.MonkeyPatch, mode: SMTPTLSMode) -> None:
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_PORT", "1025")
    monkeypatch.setenv("SMTP_FROM", SENDER)
    monkeypatch.setenv("SMTP_TLS_MODE", mode.value)


def test_missing_smtp_configuration_uses_noop_and_app_starts() -> None:
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
    assert isinstance(get_notification_sender(), NoopNotificationSender)


def test_env_file_enables_local_mailpit_without_credentials(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "SMTP_HOST=127.0.0.1\nSMTP_PORT=1025\n"
        "SMTP_FROM=notifications@example.com\nSMTP_TLS_MODE=none\n",
        encoding="utf-8",
    )
    sender = get_notification_sender()
    assert isinstance(sender, SMTPNotificationSender)
    assert (sender.host, sender.port, sender.from_address) == ("127.0.0.1", 1025, SENDER)
    assert sender.tls_mode == SMTPTLSMode.NONE
    assert sender.username is None and sender.password is None


@pytest.mark.parametrize("invalid", ["incomplete", "invalid_port", "plain_auth", "one_credential"])
def test_invalid_smtp_configuration_disables_delivery_without_exposing_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, invalid: str
) -> None:
    configure_smtp(monkeypatch, SMTPTLSMode.NONE)
    credential = uuid4().hex
    if invalid == "incomplete":
        monkeypatch.delenv("SMTP_FROM")
    elif invalid == "invalid_port":
        monkeypatch.setenv("SMTP_PORT", credential)
    else:
        monkeypatch.setenv("SMTP_USERNAME", credential)
        if invalid == "plain_auth":
            monkeypatch.setenv("SMTP_PASSWORD", uuid4().hex)

    assert isinstance(get_notification_sender(), NoopNotificationSender)
    assert "SMTP configuration is invalid; email sending is disabled" in caplog.text
    assert credential not in caplog.text
    assert SENDER not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("mode", list(SMTPTLSMode))
def test_smtp_env_selects_transport_and_encodes_utf8(
    monkeypatch: pytest.MonkeyPatch, mode: SMTPTLSMode
) -> None:
    configure_smtp(monkeypatch, mode)
    username, password = uuid4().hex, uuid4().hex
    if mode != SMTPTLSMode.NONE:
        monkeypatch.setenv("SMTP_USERNAME", username)
        monkeypatch.setenv("SMTP_PASSWORD", password)

    connection = MagicMock()
    connection.__enter__.return_value = connection
    plain = Mock(return_value=connection)
    secure = Mock(return_value=connection)
    monkeypatch.setattr("app.services.smtp_sender.smtplib.SMTP", plain)
    monkeypatch.setattr("app.services.smtp_sender.smtplib.SMTP_SSL", secure)
    sender = get_notification_sender()
    assert isinstance(sender, SMTPNotificationSender)
    assert username not in repr(sender) and password not in repr(sender)
    sender.send(MESSAGE)

    selected, unused = (secure, plain) if mode == SMTPTLSMode.SSL else (plain, secure)
    selected.assert_called_once()
    unused.assert_not_called()
    assert selected.call_args.args == ("127.0.0.1", 1025)
    assert selected.call_args.kwargs["timeout"] > 0
    steps = [call[0] for call in connection.method_calls]
    if mode == SMTPTLSMode.STARTTLS:
        assert steps == ["starttls", "ehlo", "login", "send_message"]
        context = connection.starttls.call_args.kwargs["context"]
    elif mode == SMTPTLSMode.SSL:
        assert steps == ["login", "send_message"]
        context = selected.call_args.kwargs["context"]
    else:
        assert steps == ["send_message"]
    if mode != SMTPTLSMode.NONE:
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        connection.login.assert_called_once_with(username, password)

    [message] = connection.send_message.call_args.args
    assert connection.send_message.call_args.kwargs == {
        "from_addr": SENDER,
        "to_addrs": [RECIPIENT],
    }
    assert message["From"] == SENDER
    assert message["To"] == RECIPIENT
    assert message["Subject"] == MESSAGE.subject
    assert message.get_content() == f"{MESSAGE.body}\n"
    assert message.get_content_charset() == "utf-8"
    assert message["Message-ID"] and message["Date"]


def test_smtp_error_exposes_no_server_details_and_is_attempted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure_smtp(monkeypatch, SMTPTLSMode.STARTTLS)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    secret = uuid4().hex
    connection.send_message.side_effect = smtplib.SMTPDataError(
        451, f"{RECIPIENT} {secret}".encode()
    )
    connect = Mock(return_value=connection)
    monkeypatch.setattr("app.services.smtp_sender.smtplib.SMTP", connect)

    with pytest.raises(SMTPDeliveryError, match="^SMTP delivery attempt failed$") as exc:
        get_notification_sender().send(MESSAGE)
    assert exc.value.__context__ is None
    assert secret not in str(exc.value) and RECIPIENT not in str(exc.value)
    connect.assert_called_once()
    connection.send_message.assert_called_once()


def test_starttls_refusal_never_sends_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_smtp(monkeypatch, SMTPTLSMode.STARTTLS)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.starttls.side_effect = smtplib.SMTPNotSupportedError("STARTTLS unavailable")
    monkeypatch.setattr("app.services.smtp_sender.smtplib.SMTP", Mock(return_value=connection))

    with pytest.raises(SMTPDeliveryError):
        get_notification_sender().send(MESSAGE)
    connection.login.assert_not_called()
    connection.send_message.assert_not_called()
