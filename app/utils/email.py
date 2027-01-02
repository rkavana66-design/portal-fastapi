"""
Email sending for the Placement Portal.

Emails go out through a provider's HTTPS API, because free Render services
cannot send over SMTP. The provider is chosen by settings in Render:

  BREVO_API_KEY    -> uses Brevo
  RESEND_API_KEY   -> uses Resend (only if there is no Brevo key)
  EMAIL_PROVIDER   -> optional: "brevo" or "resend" to force one
  EMAIL_FROM       -> the verified sender address (plain address, or "Name <address>")
  EMAIL_FROM_NAME  -> display name (default "Setu")
"""

import html
import os
from email.utils import parseaddr
from typing import Optional

import httpx

TIMEOUT_SECONDS = 15


def _sender() -> tuple[str, str]:
    raw = os.environ.get("EMAIL_FROM", "").strip()
    name, address = parseaddr(raw)
    display = os.environ.get("EMAIL_FROM_NAME", "").strip() or name or "Setu"
    return display, address


def _provider() -> Optional[str]:
    forced = os.environ.get("EMAIL_PROVIDER", "").strip().lower()
    if forced in ("brevo", "resend"):
        return forced
    if os.environ.get("BREVO_API_KEY", "").strip():
        return "brevo"
    if os.environ.get("RESEND_API_KEY", "").strip():
        return "resend"
    return None


def _send_brevo(to_email: str, subject: str, html_body: str, sender_name: str, sender_email: str) -> bool:
    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    if not api_key:
        print("[EMAIL] BREVO_API_KEY is not set.", flush=True)
        return False
    resp = httpx.post(
        "https://api.brevo.com/v3/smtp/email",
        headers={
            "api-key": api_key,
            "accept": "application/json",
            "content-type": "application/json",
        },
        json={
            "sender": {"name": sender_name, "email": sender_email},
            "to": [{"email": to_email}],
            "subject": subject,
            "htmlContent": html_body,
        },
        timeout=TIMEOUT_SECONDS,
    )
    if resp.status_code in (200, 201, 202):
        return True
    print(f"[EMAIL] Brevo refused the email (HTTP {resp.status_code}): {resp.text[:200]}", flush=True)
    return False


def _send_resend(to_email: str, subject: str, html_body: str, sender_name: str, sender_email: str) -> bool:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        print("[EMAIL] RESEND_API_KEY is not set.", flush=True)
        return False
    resp = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "from": f"{sender_name} <{sender_email}>",
            "to": [to_email],
            "subject": subject,
            "html": html_body,
        },
        timeout=TIMEOUT_SECONDS,
    )
    if resp.status_code in (200, 201, 202):
        return True
    print(f"[EMAIL] Resend refused the email (HTTP {resp.status_code}): {resp.text[:200]}", flush=True)
    return False


def send_email(to_email: str, subject: str, html_body: str) -> bool:
    """
    Sends one email. Returns True if the provider accepted it, False otherwise.
    It never raises, so signup and forgot-password keep working even when the
    mail service is down; the real reason is written to the log.
    """
    try:
        provider = _provider()
        sender_name, sender_email = _sender()
        if provider is None:
            print("[EMAIL] No email provider is configured (set BREVO_API_KEY).", flush=True)
            return False
        if not sender_email:
            print("[EMAIL] EMAIL_FROM is not set or is not a valid address.", flush=True)
            return False
        print(f"[EMAIL] Trying to send with {provider}.", flush=True)
        send = _send_brevo if provider == "brevo" else _send_resend
        accepted = send(to_email, subject, html_body, sender_name, sender_email)
        if accepted:
            print(f"[EMAIL] Accepted by {provider}.", flush=True)
        return accepted
    except Exception as e:
        print(f"[EMAIL] Sending failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
        return False


def _layout(heading: str, intro: str, button_text: str, link: str, footer: str) -> str:
    safe_link = html.escape(link, quote=True)
    return f"""
<div style="font-family: Arial, Helvetica, sans-serif; max-width: 520px; margin: 0 auto; padding: 24px; color: #1f2937;">
  <h2 style="margin: 0 0 16px 0; color: #111827;">{html.escape(heading)}</h2>
  <p style="font-size: 15px; line-height: 1.5;">{intro}</p>
  <p style="margin: 24px 0;">
    <a href="{safe_link}" style="background: #4f46e5; color: #ffffff; padding: 12px 22px; border-radius: 6px; text-decoration: none; font-weight: bold; display: inline-block;">{html.escape(button_text)}</a>
  </p>
  <p style="font-size: 13px; color: #6b7280; line-height: 1.5;">If the button doesn't work, copy this link into your browser:<br>{safe_link}</p>
  <p style="font-size: 13px; color: #6b7280; line-height: 1.5;">{footer}</p>
</div>
"""


def verification_email_html(link: str, name: Optional[str] = None) -> str:
    who = html.escape(name) if name else "there"
    return _layout(
        heading="Verify your email",
        intro=f"Hello {who},<br><br>Thanks for signing up. Please confirm your email address to finish creating your account. The link works for 24 hours.",
        button_text="Verify my email",
        link=link,
        footer="If you didn't create this account, you can ignore this email.",
    )


def reset_password_email_html(link: str, name: Optional[str] = None) -> str:
    who = html.escape(name) if name else "there"
    return _layout(
        heading="Reset your password",
        intro=f"Hello {who},<br><br>We received a request to reset your password. Use the button below to choose a new one. The link works for 1 hour.",
        button_text="Reset my password",
        link=link,
        footer="If you didn't ask for this, you can ignore this email. Your password won't change.",
    )
