import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from tempfile import NamedTemporaryFile

import certifi
from flask import current_app


def send_verification_email(recipient, code):
    config = current_app.config
    message = EmailMessage()
    message["From"] = config["VERIFICATION_EMAIL_FROM"]
    message["To"] = recipient
    message["Subject"] = "Your ExpenseHQ confirmation code"
    message.set_content(
        f"Enter this code in ExpenseHQ to confirm your email address: {code}\n\n"
        "The code expires in 5 minutes. If you did not request it, you can ignore this email."
    )
    if config["VERIFICATION_OUTBOX"]:
        outbox = Path(config["VERIFICATION_OUTBOX"])
        outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=outbox, prefix="expensehq-", suffix=".eml", delete=False) as mail:
            mail.write(message.as_bytes())
        return
    if not config["SMTP_HOST"]:
        raise OSError("Email delivery is not configured")
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    with smtplib.SMTP(config["SMTP_HOST"], int(config["SMTP_PORT"]), timeout=10) as smtp:
        smtp.starttls(context=context)
        if config["SMTP_USERNAME"]:
            smtp.login(config["SMTP_USERNAME"], config["SMTP_PASSWORD"])
        smtp.send_message(message)
