"""Sends email over SMTP."""

import asyncio
import smtplib
import socket
import threading
from contextlib import suppress
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.utils import formatdate

# Applies to connecting and to each read. A server that stops responding before it has accepted
# the email fails the attempt.
SMTP_TIMEOUT_SECONDS = 10

# How long a send may run before it is aborted. SMTP_TIMEOUT_SECONDS applies to each read, so
# a server that keeps answering slowly would otherwise block the worker. The worker's
# idle-in-transaction limit is derived from this value.
SEND_DEADLINE_SECONDS = 60

# Encodes a body that is not plain ASCII. Sending 8-bit text requires 8BITMIME, which smtplib
# requests only when an address needs SMTPUTF8.
_SEVEN_BIT = policy.default.clone(cte_type="7bit")


@dataclass(frozen=True, slots=True)
class Mailer:
    host: str
    port: int
    sender: str

    async def send(self, recipient: str, subject: str, body: str, message_id: str) -> None:
        """Send a plain-text email, in a thread because smtplib blocks."""
        message = EmailMessage(policy=_SEVEN_BIT)
        message["From"] = self.sender
        message["To"] = recipient
        message["Subject"] = subject
        # RFC 5322 requires a date, and neither EmailMessage nor smtplib adds one.
        message["Date"] = formatdate(usegmt=True)
        message["Message-ID"] = message_id
        message.set_content(body)
        await asyncio.to_thread(self._send, message, recipient)

    def _send(self, message: EmailMessage, recipient: str) -> None:
        smtp = smtplib.SMTP(timeout=SMTP_TIMEOUT_SECONDS)
        finished = threading.Event()
        threading.Thread(target=_abort_at_deadline, args=(smtp, finished)).start()
        try:
            code, reply = smtp.connect(self.host, self.port)
            if code != 220:
                raise smtplib.SMTPConnectError(code, reply)
            # Pass the recipient explicitly. smtplib would otherwise read it from the parsed To
            # header, which decodes RFC 2047 encoded words even inside an address: an email for
            # =?utf-8?q?ada?=@example.com would be sent to ada@example.com.
            smtp.send_message(message, to_addrs=[recipient])
            # The server has accepted the email. A later error must not fail the attempt,
            # because the job would send the email again. quit() ignores the server's reply,
            # whereas a `with` block raises unless it is 221. smtplib's errors are OSErrors.
            with suppress(OSError):
                smtp.quit()
        finally:
            finished.set()
            smtp.close()


def _abort_at_deadline(smtp: smtplib.SMTP, finished: threading.Event) -> None:
    """Abort the send at SEND_DEADLINE_SECONDS, unless it finishes first.

    Shutting down the socket makes the pending read fail, whereas closing it would wait for
    that read. A connection attempt cannot be aborted, so a send that is still connecting at the
    deadline is aborted as soon as it has a socket. SMTP_TIMEOUT_SECONDS limits the attempt for
    each address of the host.
    """
    if finished.wait(SEND_DEADLINE_SECONDS):
        return
    while (sock := smtp.sock) is None:
        if finished.wait(0.1):
            return
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
