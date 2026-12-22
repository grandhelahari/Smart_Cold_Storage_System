"""Best-effort SMTP email notifications. Delivery failures never block alert creation."""
from __future__ import annotations

import smtplib
from email.message import EmailMessage

from flask import current_app


def send_email(to_address: str, subject: str, body: str) -> bool:
    host = current_app.config.get("SMTP_HOST", "")
    if not host or not to_address:
        return False
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = current_app.config.get("SMTP_FROM") or current_app.config.get("SMTP_USERNAME") or "no-reply@localhost"
    message["To"] = to_address
    message.set_content(body)
    try:
        port = int(current_app.config.get("SMTP_PORT", 587))
        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if current_app.config.get("SMTP_USE_TLS", True):
                smtp.starttls()
            username = current_app.config.get("SMTP_USERNAME", "")
            password = current_app.config.get("SMTP_PASSWORD", "")
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
        return True
    except (smtplib.SMTPException, OSError, ValueError):
        return False
