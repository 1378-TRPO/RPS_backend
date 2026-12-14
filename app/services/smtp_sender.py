import smtplib
import ssl
from dataclasses import dataclass, field
from email.errors import MessageError
from email.message import EmailMessage as MIMEMessage
from email.utils import formatdate, make_msgid
from typing import TYPE_CHECKING

from pydantic import SecretStr

from app.core.config import SMTPTLSMode

if TYPE_CHECKING:
    from app.services.notifications import EmailMessage

SMTP_TIMEOUT_SECONDS = 5


class SMTPDeliveryError(RuntimeError):
    """A delivery attempt failed without exposing the SMTP server's response."""


@dataclass(frozen=True)
class SMTPNotificationSender:
    host: str
    port: int
    from_address: str
    tls_mode: SMTPTLSMode
    username: SecretStr | None = field(default=None, repr=False)
    password: SecretStr | None = field(default=None, repr=False)

    def send(self, message: "EmailMessage") -> None:
        try:
            email = MIMEMessage()
            email["From"] = self.from_address
            email["To"] = message.recipient
            email["Subject"] = message.subject
            email["Date"] = formatdate(usegmt=True)
            email["Message-ID"] = make_msgid(domain=self.from_address.rsplit("@", 1)[-1])
            email.set_content(message.body)

            if self.tls_mode == SMTPTLSMode.SSL:
                connection = smtplib.SMTP_SSL(
                    self.host,
                    self.port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                    context=ssl.create_default_context(),
                )
            else:
                connection = smtplib.SMTP(self.host, self.port, timeout=SMTP_TIMEOUT_SECONDS)

            with connection as smtp:
                if self.tls_mode == SMTPTLSMode.STARTTLS:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo()
                if self.tls_mode != SMTPTLSMode.NONE and self.username and self.password:
                    smtp.login(self.username.get_secret_value(), self.password.get_secret_value())
                smtp.send_message(email, from_addr=self.from_address, to_addrs=[message.recipient])
        except (MessageError, OSError, ValueError):
            # Server responses may include addresses or credentials.
            pass
        else:
            return
        raise SMTPDeliveryError("SMTP delivery attempt failed")
