
"""Checks Gmail settings and sends a test email."""

import os
import smtplib
import ssl
from email.message import EmailMessage
from dotenv import load_dotenv

load_dotenv(override=True)

address = os.getenv("GMAIL_ADDRESS")
password = os.getenv("GMAIL_APP_PASSWORD")

clean = (password or "").replace(" ", "")

print("GMAIL_ADDRESS found:", bool(address))
print("GMAIL_APP_PASSWORD found:", bool(password))
print("Password length:", len(clean))

if not address or not password:
    raise SystemExit("Gmail credentials missing in .env")

msg = EmailMessage()
msg["From"] = address
msg["To"] = address
msg["Subject"] = "Test from Karachi Homes Realty"
msg.set_content("If you can read this, Gmail sending works.")

try:
    context = ssl.create_default_context()

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()

        server.login(address, clean)
        server.send_message(msg)

    print("SUCCESS: Test email sent!")
    print("Check your Gmail inbox or spam.")

except smtplib.SMTPAuthenticationError:
    print("Authentication failed. Check Gmail App Password.")

except Exception as e:
    print("Failed:", type(e).__name__, str(e))
