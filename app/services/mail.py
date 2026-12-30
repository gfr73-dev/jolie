import logging
import re
import smtplib
import time
from html import escape
from email.message import EmailMessage
from flask import current_app, g, has_request_context

log = logging.getLogger(__name__)
_EMAIL_SEPARATOR = re.compile(r"[;,]")


def split_email_addresses(addresses):
    """Expand address fields that contain one or more comma/semicolon-separated emails."""
    if addresses is None:
        return []
    if isinstance(addresses, str):
        values = [addresses]
    else:
        values = addresses
    result = []
    seen = set()
    for value in values:
        if not value:
            continue
        for address in _EMAIL_SEPARATOR.split(str(value)):
            address = address.strip()
            key = address.casefold()
            if address and key not in seen:
                seen.add(key)
                result.append(address)
    return result


def _initiator_email():
    user = getattr(g, "user", None) if has_request_context() else None
    email = getattr(user, "username", None)
    if email:
        return email
    # Email sends outside a logged-in request are system initiated.
    return current_app.config.get("MAIL_FROM", "")


class _DeadlineSMTP(smtplib.SMTP):
    """SMTP client whose socket operations share one wall-clock deadline."""

    def __init__(self, host, port, timeout):
        self._deadline = time.monotonic() + timeout
        super().__init__(host, port, timeout=timeout)

    def _apply_deadline(self):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SMTP send exceeded its time limit")
        if self.sock is not None:
            self.sock.settimeout(remaining)

    def send(self, data):
        self._apply_deadline()
        return super().send(data)

    def getreply(self):
        self._apply_deadline()
        return super().getreply()


def send_mail(to_addresses, subject, body, cc_addresses=None):
    recipients = split_email_addresses(to_addresses)
    recipient_keys = {address.casefold() for address in recipients}
    cc_recipients = [
        address for address in split_email_addresses(cc_addresses)
        if address.casefold() not in recipient_keys
    ]
    if not recipients:
        log.info("Email skipped, no recipients. Subject=%s", subject)
        return False

    if not current_app.config["SMTP_ENABLED"]:
        log.info("SMTP disabled. Would send to=%s subject=%s", recipients, subject)
        return False

    body = f"Criado por: {_initiator_email()}\n\n{body}"
    msg = EmailMessage()
    msg["From"] = current_app.config["MAIL_FROM"]
    msg["To"] = ", ".join(recipients)
    if cc_recipients:
        msg["Cc"] = ", ".join(cc_recipients)
    msg["Subject"] = subject
    msg.set_content(body)

    with _DeadlineSMTP(
        current_app.config["SMTP_HOST"],
        current_app.config["SMTP_PORT"],
        timeout=current_app.config.get("SMTP_TIMEOUT_SECONDS", 15),
    ) as smtp:
        if current_app.config["SMTP_USE_TLS"]:
            smtp.starttls()
        if current_app.config["SMTP_USER"]:
            smtp.login(current_app.config["SMTP_USER"], current_app.config["SMTP_PASSWORD"])
        smtp.send_message(msg, to_addrs=recipients + cc_recipients)
    return True


def send_html_mail(to_addresses, subject, html_body, text_body=None):
    recipients = [addr for addr in to_addresses if addr]
    if not recipients:
        log.info("HTML email skipped, no recipients. Subject=%s", subject)
        return False

    if not current_app.config["SMTP_ENABLED"]:
        log.info("SMTP disabled. Would send HTML email to=%s subject=%s", recipients, subject)
        return False

    initiator_email = _initiator_email()
    text_body = f"Criado por: {initiator_email}\n\n{text_body or 'Este pedido está disponível em formato HTML.'}"
    attribution = f"<p><strong>Criado por:</strong> {escape(initiator_email)}</p>"
    if "<body>" in html_body.lower():
        body_tag_end = html_body.lower().index("<body>") + len("<body>")
        html_body = html_body[:body_tag_end] + attribution + html_body[body_tag_end:]
    else:
        html_body = attribution + html_body
    msg = EmailMessage()
    msg["From"] = current_app.config["MAIL_FROM"]
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    with _DeadlineSMTP(
        current_app.config["SMTP_HOST"],
        current_app.config["SMTP_PORT"],
        timeout=current_app.config.get("SMTP_TIMEOUT_SECONDS", 15),
    ) as smtp:
        if current_app.config["SMTP_USE_TLS"]:
            smtp.starttls()
        if current_app.config["SMTP_USER"]:
            smtp.login(current_app.config["SMTP_USER"], current_app.config["SMTP_PASSWORD"])
        refused = smtp.send_message(msg)
    if refused:
        log.warning("HTML email recipient(s) refused: %s", sorted(refused))
        return False
    return True
